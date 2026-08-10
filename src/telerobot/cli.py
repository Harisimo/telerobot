import argparse
import hashlib
from collections import deque
import math
import sys
import builtins
import logging
import os
import subprocess
import time
import threading
import urllib.request
import yaml

import cv2
import numpy as np
from pathlib import Path

from lerobot.utils.robot_utils import precise_sleep
from lerobot.utils.visualization_utils import init_rerun, log_rerun_data

from telerobot.config import load_robot
from telerobot.controller import build_controller
from telerobot.dataset import (
    setup_dataset,
    end_active_episode,
    discard_active_episode,
    record_step,
    finalize_dataset,
)
from telerobot.logger import get_logger, log_message, maybe_log_loop_timing
from telerobot.server import setup_webxr_server, setup_websocket_server


# A recording tick consumes at most one visual source frame.  Keeping this
# deliberately small bounds camera-to-dataset latency even when an attached
# camera produces faster than the fixed 30 Hz dataset timeline.
RECORDING_FRAME_QUEUE_SIZE = 4


def configure_v4l2_stream(source, width, height, fps, fourcc) -> bool:
    """Request one deterministic Linux UVC profile before OpenCV opens it."""
    if os.name != "posix" or width is None or height is None or fps is None:
        return False

    if isinstance(source, int):
        device = f"/dev/video{source}"
    elif str(source).startswith("/dev/video"):
        device = str(source)
    else:
        return False

    pixel_format = str(fourcc or "MJPG")
    try:
        result = subprocess.run(
            [
                "v4l2-ctl",
                f"--device={device}",
                (
                    f"--set-fmt-video=width={int(width)},height={int(height)},"
                    f"pixelformat={pixel_format}"
                ),
                f"--set-parm={int(fps)}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _reset_request_allowed(
    *, recording: bool, reset_action_active: bool, elapsed_s: float
) -> bool:
    return not recording and not reset_action_active and elapsed_s > 8.0


def _finalize_request_allowed(*, recording: bool, finalized: bool) -> bool:
    return not recording and not finalized


def _close_episode_before_reset(
    dataset,
    logger,
    *,
    discard: bool,
    reset_callback,
) -> None:
    """Close the recording buffer before any automatic robot reset begins."""
    if discard:
        discard_active_episode(dataset, logger)
        outcome = "discarded"
    else:
        end_active_episode(dataset, logger)
        outcome = "saved"
    try:
        reset_callback()
    except Exception as e:
        log_message(
            logger,
            f"Episode {outcome}, but automatic reset failed: {type(e).__name__}: {e}",
        )


def _load_action_secret():
    """Read and immediately remove the launcher's one-shot action secret file."""
    secret_path = os.environ.pop("TELEROBOT_ACTION_SECRET_FILE", None)
    if not secret_path:
        return None

    path = Path(secret_path)
    try:
        secret = path.read_text(encoding="utf-8").strip()
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError("Launcher action secret is invalid")
    return secret


def _move_controller_to_dataset_pose(controller, target_state):
    """Run the existing soft reset against a temporary AI-only target."""
    original_initial_obs = getattr(controller, "initial_obs", None)
    if original_initial_obs is None or not hasattr(controller, "soft_reset"):
        raise RuntimeError("Soft pose transition is unavailable")
    current_state = controller.robot.get_observation()
    deltas = [
        abs(float(target_state[key]) - float(current_state[key]))
        for key in target_state
        if key in current_state
    ]
    if len(deltas) != len(target_state):
        raise RuntimeError("Current robot state is incomplete")
    max_delta = max(deltas, default=0.0)
    steps = max(2, min(60, math.ceil(max_delta / 0.5)))
    print(
        "Dataset-derived pose move: "
        f"max delta {max_delta:.3f}, {steps} steps over 5 seconds.",
        flush=True,
    )
    controller.initial_obs = dict(target_state)
    try:
        controller.soft_reset(duration_s=5.0, steps=steps)
    finally:
        controller.initial_obs = original_initial_obs


# Resolve default config path relative to the project root
PROJECT_ROOT = Path(__file__).parent.parent.parent
DEFAULT_CONFIG_PATH = str(PROJECT_ROOT / "config.yaml")
RUNTIME_SETTINGS_PATH = PROJECT_ROOT / "runtime_settings.yaml"
SSL_CERT_FILE = str(PROJECT_ROOT / "ssl_cert" / "server.crt")
SSL_KEY_FILE = str(PROJECT_ROOT / "ssl_cert" / "server.key")


def make_mock_camera_frame(
    camera_name: str, loop_count: int, width: int = 640, height: int = 480
):
    """Generate a synthetic RGB frame for multi-camera testing."""
    palette = {
        "wrist": (40, 80, 220),
        "overhead": (40, 180, 80),
        "side": (220, 120, 40),
        "front": (180, 80, 200),
        "rear": (180, 180, 60),
    }

    color = palette.get(camera_name, (100, 100, 100))

    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, :] = color

    # Add simple motion so it is obvious the stream is live.
    x = int((loop_count * 7) % max(width - 80, 1))
    y = int(height * 0.65)
    cv2.rectangle(frame, (x, y), (x + 80, y + 50), (255, 255, 255), -1)

    label = f"MOCK CAMERA: {camera_name}"
    counter = f"Loop: {loop_count}"

    cv2.putText(
        frame,
        label,
        (30, 60),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.0,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )
    cv2.putText(
        frame,
        counter,
        (30, 105),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.8,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )

    return frame


def frame_content_fingerprint(frame):
    """Return a full-frame fingerprint for an exact visual-content check.

    A matching digest is confirmed with ``np.array_equal`` by the caller. This
    mirrors the Windows bridge's pre-JPEG duplicate rejection and protects
    direct V4L2 sources, so terminal rates mean distinct visual content.
    """
    try:
        arr = np.asarray(frame)
        if arr.ndim < 2:
            return None
        return hashlib.blake2b(np.ascontiguousarray(arr), digest_size=16).digest()
    except Exception:
        return None


def update_camera_fps_estimate(camera_stats: dict, camera_name: str, frame):
    """Estimate real camera update rate by detecting frame content changes.

    The full-frame comparison prevents duplicate callbacks from being reported
    as camera FPS. It remains an estimate based on content-change timing, not
    a hardware timestamp.
    """
    if frame is None:
        return

    fingerprint = frame_content_fingerprint(frame)
    if fingerprint is None:
        return

    now = time.perf_counter()
    stat = camera_stats.setdefault(
        camera_name,
        {
            "last_fingerprint": None,
            "last_frame": None,
            "last_change_time": None,
            "interval_ema": None,
            "changes": 0,
        },
    )

    if stat["last_fingerprint"] is None:
        stat["last_fingerprint"] = fingerprint
        stat["last_frame"] = np.asarray(frame).copy()
        stat["last_change_time"] = now
        return

    if (
        fingerprint == stat["last_fingerprint"]
        and stat.get("last_frame") is not None
        and np.array_equal(stat["last_frame"], frame)
    ):
        return

    last_time = stat.get("last_change_time")
    if last_time is not None:
        interval = now - last_time
        if 0.001 <= interval <= 5.0:
            if stat["interval_ema"] is None:
                stat["interval_ema"] = interval
            else:
                # Smooth the estimate so it does not jump too much.
                stat["interval_ema"] = stat["interval_ema"] * 0.8 + interval * 0.2

    stat["last_fingerprint"] = fingerprint
    stat["last_frame"] = np.asarray(frame).copy()
    stat["last_change_time"] = now
    stat["changes"] += 1


def update_recording_camera_cadence(
    camera_stats: dict,
    camera_readers: dict,
    sampled_frame_ids: dict | None = None,
    sampled_frame_statuses: dict | None = None,
    *,
    recorded_at: float | None = None,
) -> None:
    """Track the actual frames successfully handed to ``dataset.add_frame``.

    This deliberately runs *after* ``record_step``.  Its ``samples`` count is
    therefore the number of camera values stored in the episode buffer, not a
    camera property, a bridge target, or a display-rate estimate.
    """
    now = time.perf_counter() if recorded_at is None else float(recorded_at)
    for camera_name, reader in camera_readers.items():
        frame_id = (
            sampled_frame_ids.get(camera_name)
            if sampled_frame_ids is not None
            else reader.get_frame_id()
        )
        stat = camera_stats.setdefault(
            camera_name,
            {
                "samples": 0,
                "fresh": 0,
                "repeated": 0,
                "missing": 0,
                "last_frame_id": None,
                "first_recorded_at": now,
                "last_recorded_at": now,
            },
        )
        stat["samples"] += 1
        stat["last_recorded_at"] = now
        sample_status = (
            sampled_frame_statuses.get(camera_name)
            if sampled_frame_statuses is not None
            else None
        )
        if sample_status == "fresh":
            stat["fresh"] += 1
        elif sample_status == "missing":
            stat["missing"] += 1
        elif sample_status == "repeated":
            stat["repeated"] += 1
        elif stat["last_frame_id"] is None or frame_id != stat["last_frame_id"]:
            # Compatibility path for callers which do not yet expose queue
            # status.  The recording path always passes an explicit status.
            stat["fresh"] += 1
        else:
            stat["repeated"] += 1
        stat["last_frame_id"] = frame_id
        source_fps = reader.get_source_capture_fps()
        if source_fps > 0:
            stat["source_fps_sum"] = stat.get("source_fps_sum", 0.0) + source_fps
            stat["source_fps_samples"] = stat.get("source_fps_samples", 0) + 1
        saved_fps, fresh_fps, fresh_pct, repeated_pct = recording_camera_metrics(stat)
        stat["saved_fps"] = saved_fps
        stat["fresh_fps"] = fresh_fps
        stat["fresh_pct"] = fresh_pct
        stat["repeated_pct"] = repeated_pct
        stat["missing_pct"] = 100.0 * stat["missing"] / stat["samples"]


def read_recording_camera_batch(camera_readers: dict) -> tuple[dict, dict, dict]:
    """Sample all recording readers without delaying the teleop tick.

    Every reader owns a small queue of *distinct decoded images*.  Selecting
    the newest queued image at the record deadline minimizes image/action skew;
    source starvation is represented as an explicit repeat or missing value,
    not disguised as a newly delivered frame.
    """
    frames = {}
    frame_ids = {}
    sample_statuses = {}
    for camera_name, reader in camera_readers.items():
        frame, frame_id, status = reader.read_recording_frame()
        frames[camera_name] = frame
        frame_ids[camera_name] = frame_id
        sample_statuses[camera_name] = status
    return frames, frame_ids, sample_statuses


def recording_camera_metrics(stat: dict) -> tuple[float | None, float | None, float, float]:
    """Return saved/fresh cadence plus fresh and repeat sample percentages.

    Saved cadence is derived from timestamps surrounding successful
    ``dataset.add_frame`` calls: it is not the requested 30 FPS.  A one-frame
    sample has no measurable cadence yet, so that value is ``None``.
    """
    samples = int(stat.get("samples", 0))
    fresh = int(stat.get("fresh", 0))
    repeated = int(stat.get("repeated", 0))
    elapsed = float(stat.get("last_recorded_at", 0.0)) - float(
        stat.get("first_recorded_at", 0.0)
    )
    saved_fps = (samples - 1) / elapsed if samples >= 2 and elapsed > 0 else None
    fresh_pct = 100.0 * fresh / samples if samples else 0.0
    repeated_pct = 100.0 * repeated / samples if samples else 0.0
    fresh_fps = saved_fps * fresh_pct / 100.0 if saved_fps is not None else None
    return saved_fps, fresh_fps, fresh_pct, repeated_pct


def format_recording_camera_cadence(camera_stats: dict, target_fps: float) -> str:
    """Return only the distinct visual-frame rate saved for an episode."""
    summaries = []
    for camera_name, stat in camera_stats.items():
        samples = int(stat.get("samples", 0))
        if samples <= 0:
            continue
        _saved_fps, fresh_fps, _fresh_pct, _repeated_pct = recording_camera_metrics(stat)
        if fresh_fps is None:
            summaries.append(f"{camera_name} distinct FPS pending")
        else:
            summaries.append(f"{camera_name} {fresh_fps:.1f} distinct FPS")
    return "Camera cadence: " + ", ".join(summaries) if summaries else ""


def precision_mode_to_runtime_scales(mode: str) -> tuple[float, float]:
    """Convert launcher workspace scale label into live position/rotation scales."""
    mode = (mode or "").lower()

    if mode.startswith("2:1") or "delicate" in mode:
        return 0.5, 0.5

    return 1.0, 1.0


def load_runtime_settings(path: Path) -> dict:
    """Load runtime teleop settings from YAML. Returns empty dict if unavailable."""
    try:
        if not path.exists():
            return {}

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            return {}

        return data
    except Exception:
        return {}


def camera_source_from_obj(cam):
    """Best-effort extraction of OpenCV camera index/path from LeRobot camera objects."""
    for attr in ("index_or_path", "camera_index", "index", "source", "path"):
        value = getattr(cam, attr, None)
        if value is not None:
            return value

    config = getattr(cam, "config", None)
    if config is not None:
        for attr in ("index_or_path", "camera_index", "index", "source", "path"):
            value = getattr(config, attr, None)
            if value is not None:
                return value

    if hasattr(cam, "__dict__"):
        for key, value in cam.__dict__.items():
            if (
                key in ("index_or_path", "camera_index", "index", "source", "path")
                and value is not None
            ):
                return value

    return None


def _decode_fourcc(code):
    """Decode OpenCV FourCC int to readable string (e.g. 1196442377 -> MJPG)."""
    if code is None or code == 0:
        return "N/A"
    try:
        return "".join(chr((code >> (8 * i)) & 0xFF) for i in range(4))
    except Exception:
        return hex(code)


def is_url_camera_source(source):
    return isinstance(source, str) and source.startswith(("http://", "https://"))


def bridge_health_url(source):
    """Convert a Windows camera MJPEG URL to its authenticated health endpoint."""
    if not is_url_camera_source(source):
        return source
    return source.replace("/video.mjpg?", "/health?")


def _read_mjpeg_chunk(response, size=8192):
    """Read a small available MJPEG chunk without waiting for a large buffer."""
    read1 = getattr(response, "read1", None)
    if callable(read1):
        return read1(size)
    return response.read(size)


def _frame_fingerprint(frame):
    """Return a cheap-to-compare fingerprint for an exact decoded image.

    The digest avoids an array comparison for almost every new image.  A
    matching digest is always confirmed with ``np.array_equal`` before a frame
    is discarded, so a digest collision can never turn real visual data into a
    duplicate sample.
    """
    array = np.ascontiguousarray(frame)
    return hashlib.blake2b(array, digest_size=16).digest()


def _enqueue_distinct_recording_frame(reader, frame):
    """Publish one distinct visual image and retain it for recording.

    Returns ``True`` when ``frame`` differs exactly from the preceding decoded
    image.  The reader lock also protects the recording queue, ensuring a
    dataset tick cannot observe a partially published frame.
    """
    fingerprint = _frame_fingerprint(frame)
    with reader.lock:
        previous = getattr(reader, "_last_distinct_frame", None)
        if (
            fingerprint == getattr(reader, "_last_distinct_fingerprint", None)
            and previous is not None
            and np.array_equal(previous, frame)
        ):
            return False

        reader.latest_frame = frame
        reader.frame_id = getattr(reader, "frame_id", 0) + 1
        reader._last_distinct_fingerprint = fingerprint
        reader._last_distinct_frame = frame

        queue = getattr(reader, "_recording_frames", None)
        if queue is None:
            queue = deque()
            reader._recording_frames = queue
        if len(queue) >= RECORDING_FRAME_QUEUE_SIZE:
            queue.popleft()
            reader.recording_queue_drops = getattr(reader, "recording_queue_drops", 0) + 1
        queue.append((frame, reader.frame_id))
        return True


def _reset_reader_recording_queue(reader):
    """Start an episode from the camera image current at button press."""
    with reader.lock:
        queue = getattr(reader, "_recording_frames", None)
        if queue is None:
            reader._recording_frames = deque()
        else:
            queue.clear()
        reader._last_recording_frame = None
        reader._last_recording_frame_id = None
        reader.recording_queue_drops = 0
        # The bridge intentionally suppresses exact duplicate deliveries. If
        # the scene is stationary, waiting only for a future distinct image
        # would fill the beginning (or all) of an episode with black frames.
        # Seed one coherent image captured no later than the button press;
        # later 30 Hz ticks truthfully report repeats until content changes.
        current = getattr(reader, "latest_frame", None)
        current_id = getattr(reader, "frame_id", None)
        if current is not None and current_id is not None:
            reader._recording_frames.append((current, current_id))


def _read_reader_recording_frame(reader):
    """Take the next distinct frame, or report an explicit fixed-rate fallback.

    A dataset episode always has one image value per configured camera per
    timestamp.  An empty source queue therefore repeats the last source image;
    before any source image arrives it returns ``None`` so the caller can store
    its existing black placeholder.  Neither fallback is marked fresh.
    """
    with reader.lock:
        queue = getattr(reader, "_recording_frames", None)
        if queue:
            # Keep at most one fresh frame in reserve. This tiny jitter buffer
            # prevents two independent ~30 Hz clocks from alternately dropping
            # a frame and repeating on the next tick. If ingress genuinely
            # exceeds the dataset rate, discard only enough oldest frames to
            # bound camera/action latency to roughly one frame period.
            skipped = max(0, len(queue) - 2)
            for _ in range(skipped):
                queue.popleft()
            if skipped:
                reader.recording_queue_drops = (
                    getattr(reader, "recording_queue_drops", 0) + skipped
                )
            frame, frame_id = queue.popleft()
            reader._last_recording_frame = frame
            reader._last_recording_frame_id = frame_id
            return frame.copy(), frame_id, "fresh"

        frame = getattr(reader, "_last_recording_frame", None)
        if frame is not None:
            return frame.copy(), reader._last_recording_frame_id, "repeated"
        return None, None, "missing"


class _NativeMjpegReader:
    """Non-blocking MJPEG reader using urllib + cv2.imdecode. No FFmpeg, no 30s timeouts."""

    def __init__(self, url, name="unknown", timeout=5.0, expected_fps=60):
        self.url = url
        self.name = name
        self.timeout = timeout
        self.running = True
        self.disabled = False
        self.latest_frame = None
        self.lock = threading.Lock()
        # Do not rate-limit decoded ingress. The Windows bridge already owns
        # the configured output cadence, and rejecting a 30.5 FPS arrival
        # against an exact 1/30-second threshold discarded valid fresh frames.
        self.expected_fps = expected_fps
        self.frame_id = 0
        self._recording_frames = deque()
        self._last_recording_frame = None
        self._last_recording_frame_id = None
        self.recording_queue_drops = 0
        self._last_distinct_fingerprint = None
        self._last_distinct_frame = None
        # This is the rate of successfully decoded MJPEG images.  It is the
        # only ingress rate that matters for the dataset: negotiated camera
        # FPS and HTTP byte reads do not establish that WSL received an image.
        self.reader_fps = 0.0
        self._fps_window_start = time.perf_counter()
        self._fps_window_count = 0
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _publish_decoded_frame(self, frame, accepted_at=None):
        """Publish one distinct decoded MJPEG frame and measure its cadence."""
        now = time.perf_counter() if accepted_at is None else float(accepted_at)
        if not _enqueue_distinct_recording_frame(self, frame):
            return
        with self.lock:
            self._fps_window_count += 1
            elapsed = now - self._fps_window_start
            if elapsed >= 1.0:
                instant_fps = self._fps_window_count / elapsed
                self.reader_fps = (
                    instant_fps
                    if self.reader_fps <= 0
                    else self.reader_fps * 0.8 + instant_fps * 0.2
                )
                self._fps_window_start = now
                self._fps_window_count = 0

    def _loop(self):
        while self.running:
            try:
                resp = urllib.request.urlopen(self.url, timeout=self.timeout)
                buffer = b""
                while self.running:
                    # Large blocking reads batch multiple JPEGs before publishing
                    # them, making a 30 FPS bridge appear close to 15 FPS. Small
                    # read1() chunks preserve the source frame arrival cadence.
                    chunk = _read_mjpeg_chunk(resp)
                    if not chunk:
                        break
                    buffer += chunk
                    # Prevent unbounded buffer on bogus streams
                    if len(buffer) > 2 * 1024 * 1024:
                        break
                    while True:
                        soi = buffer.find(b"\xff\xd8")
                        if soi < 0:
                            break
                        eoi = buffer.find(b"\xff\xd9", soi + 2)
                        if eoi < 0:
                            buffer = buffer[soi:]
                            break
                        jpeg_data = buffer[soi : eoi + 2]
                        buffer = buffer[eoi + 2 :]
                        if len(jpeg_data) > 100:
                            frame = cv2.imdecode(
                                np.frombuffer(jpeg_data, np.uint8), cv2.IMREAD_COLOR
                            )
                            if frame is not None:
                                now = time.perf_counter()
                                self._publish_decoded_frame(frame, accepted_at=now)
                resp.close()
            except Exception:
                pass
            time.sleep(0.5)

    def read_latest(self):
        with self.lock:
            if self.latest_frame is None:
                return None
            return self.latest_frame.copy()

    def read_latest_with_id(self):
        """Return one frame and its source id from the same lock snapshot."""
        with self.lock:
            if self.latest_frame is None:
                return None, self.frame_id
            return self.latest_frame.copy(), self.frame_id

    def read_latest_after(self, previous_frame_id):
        """Copy a frame only when the MJPEG worker has decoded a newer one.

        The teleop loop runs much faster than a 30 FPS camera.  Returning a
        copy on every poll made two 640x480 streams contend with their own
        decoder/GIL work hundreds of times per second, even though the image
        had not changed.  Check the id while holding the same lock as the
        frame so duplicate polls are essentially free.
        """
        with self.lock:
            if self.latest_frame is None or self.frame_id == previous_frame_id:
                return None, self.frame_id
            return self.latest_frame.copy(), self.frame_id

    def get_frame_id(self):
        with self.lock:
            return self.frame_id

    def get_reader_fps(self):
        with self.lock:
            return float(self.reader_fps or 0.0)

    def reset_recording_queue(self):
        _reset_reader_recording_queue(self)

    def read_recording_frame(self):
        return _read_reader_recording_frame(self)

    def release(self):
        self.running = False
        self.disabled = True


class LatestUrlCameraReader:
    """Continuously read the latest frame from MJPEG or native camera sources."""

    def __init__(
        self, source, width=None, height=None, fps=None, fourcc=None, name=None
    ):
        self.source = source
        self.name = name or str(source)
        self._cam_width = width
        self._cam_height = height
        self._cam_fps = fps
        self._cam_fourcc = fourcc
        self.cap = None
        self.lock = threading.Lock()
        self.latest_frame = None
        self.running = False
        self.frame_count = 0
        self.frame_id = 0
        self._recording_frames = deque()
        self._last_recording_frame = None
        self._last_recording_frame_id = None
        self.recording_queue_drops = 0
        self._last_distinct_fingerprint = None
        self._last_distinct_frame = None
        self.reader_fps = 0.0
        self._fps_window_start = time.perf_counter()
        self._fps_window_count = 0
        self._consecutive_read_failures = 0
        self.healthy = True
        self._reopen_attempts = 0
        self._max_reopen_attempts = 5
        self._next_reopen_time = 0.0
        self._low_fps_since = None
        self._last_frame_time = time.perf_counter()
        self._post_reopen = False
        self._last_native_frame_id = -1
        self.disabled = False
        self._reader = None
        self.source_capture_fps = 0.0
        self._health_thread = None
        if is_url_camera_source(source):
            self._reader = _NativeMjpegReader(
                source, name=self.name, timeout=5.0, expected_fps=fps
            )
            self.running = True
            self.cap = None
        else:
            open_deadline = time.time() + 10.0
            while time.time() < open_deadline:
                configure_v4l2_stream(source, width, height, fps, fourcc)
                cap = cv2.VideoCapture(source)
                self._configure_capture(cap)
                if cap.isOpened():
                    self.cap = cap
                    self.running = True
                    break
                try:
                    cap.release()
                except Exception:
                    pass
                time.sleep(0.25)

        if self.running and self.cap is not None:
            self._diagnose_opening(label="open")
        if self.running:
            if (
                self._reader is not None
                and is_url_camera_source(self.source)
                and "/video.mjpg?" in self.source
            ):
                self._health_thread = threading.Thread(
                    target=self._bridge_health_loop, daemon=True
                )
                self._health_thread.start()
                # ``_NativeMjpegReader`` already owns a worker that reads,
                # decodes, and timestamps this URL.  Starting this class's
                # second polling worker adds a redundant frame copy and makes
                # its lagging polling estimate look like ingress.
                self.thread = None
            else:
                self.thread = threading.Thread(target=self._loop, daemon=True)
                self.thread.start()
        else:
            self.thread = None

    def _bridge_health_loop(self):
        import json
        import urllib.request

        url = bridge_health_url(self.source)
        while self.running and not self.disabled:
            try:
                with urllib.request.urlopen(url, timeout=0.5) as response:
                    info = json.loads(response.read().decode("utf-8", "replace"))
                self.source_capture_fps = float(info.get("capture_fps", 0.0) or 0.0)
            except Exception:
                pass
            time.sleep(2.0)

    def _record_frame(self, frame):
        now = time.perf_counter()
        if not _enqueue_distinct_recording_frame(self, frame):
            return
        with self.lock:
            # ``frame_count`` remains for compatibility with older callers;
            # both ids now refer to a distinct visual image, not a delivery.
            self.frame_count = self.frame_id
            self._fps_window_count += 1

            elapsed = now - self._fps_window_start
            if elapsed >= 1.0:
                instant_fps = self._fps_window_count / elapsed
                if self.reader_fps <= 0:
                    self.reader_fps = instant_fps
                else:
                    self.reader_fps = self.reader_fps * 0.8 + instant_fps * 0.2

                self._fps_window_start = now
                self._fps_window_count = 0
            self._last_frame_time = now

    def _configure_capture(self, cap):
        if self._cam_fourcc is not None:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*self._cam_fourcc))
        if self._cam_width is not None:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self._cam_width)
        if self._cam_height is not None:
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._cam_height)
        if self._cam_fps is not None:
            cap.set(cv2.CAP_PROP_FPS, self._cam_fps)

    def _loop(self):
        while self.running and not self.disabled:
            if getattr(self, "_reader", None) is not None:
                frame, current_id = self._reader.read_latest_after(
                    self._last_native_frame_id
                )
                if frame is not None:
                    self._last_native_frame_id = current_id
                    self._record_frame(frame)
                    self.healthy = True
                if time.perf_counter() - self._last_frame_time >= 5.0:
                    self._check_health_and_recover()
                time.sleep(0.005)
                continue
            try:
                ok, frame = self.cap.read()
            except Exception as e:
                self._check_health_and_recover()
                if not self.disabled:
                    import logging

                    logging.getLogger("telerobot.cli").warning(
                        f"Camera '{self.name}': read exception ({type(e).__name__}: {e})"
                    )
                time.sleep(0.01)
                continue

            if ok and frame is not None:
                self._record_frame(frame)
                self.healthy = True
                self._post_reopen = False
                self._check_health_and_recover()
            else:
                self._check_health_and_recover()
                if not self.disabled:
                    import logging

                    logging.getLogger("telerobot.cli").warning(
                        f"Camera '{self.name}': no frame"
                    )
                time.sleep(0.005)

    def _attempt_reopen(self):
        if getattr(self, "_reader", None) is not None:
            self._reader.release()
            self._reader = _NativeMjpegReader(
                self.source, name=self.name, timeout=5.0, expected_fps=60
            )
            self._next_reopen_time = time.perf_counter() + 10.0
            return
        self._reopen_attempts += 1
        backoff = 2**self._reopen_attempts  # 2, 4, 8, 16, 32 seconds
        self._next_reopen_time = time.perf_counter() + backoff
        import logging

        logger = logging.getLogger("telerobot.cli")
        logger.warning(
            f"Camera '{self.name}': attempting reopen {self._reopen_attempts}/{self._max_reopen_attempts} (backoff {backoff}s)..."
        )
        if self.cap is not None:
            try:
                self.cap.release()
            except Exception:
                pass
        configure_v4l2_stream(
            self.source,
            self._cam_width,
            self._cam_height,
            self._cam_fps,
            self._cam_fourcc,
        )
        cap = cv2.VideoCapture(self.source)
        if not cap.isOpened():
            try:
                cap.release()
            except Exception:
                pass
            logger.warning(
                f"Camera '{self.name}': reopen failed to open device, attempt {self._reopen_attempts}/{self._max_reopen_attempts}."
            )
            return
        self._configure_capture(cap)
        ok, frame = cap.read()
        if not ok or frame is None:
            try:
                cap.release()
            except Exception:
                pass
            logger.warning(
                f"Camera '{self.name}': reopen opened device but test frame failed, attempt {self._reopen_attempts}/{self._max_reopen_attempts}."
            )
            return
        self.cap = cap
        self._record_frame(frame)
        self._consecutive_read_failures = 0
        self.healthy = True
        self._post_reopen = True
        self._diagnose_opening(label="reopen")
        logger.warning(
            f"Camera '{self.name}': reopen confirmed, first frame received (shape={frame.shape})."
        )

    def _check_health_and_recover(self):
        now = time.perf_counter()

        # No-frame detection: 5 seconds without a successful frame read.
        if now - self._last_frame_time >= 5.0:
            self.healthy = False
            if (
                self._reopen_attempts < self._max_reopen_attempts
                and now >= self._next_reopen_time
            ):
                self._attempt_reopen()
            elif (
                self._reopen_attempts >= self._max_reopen_attempts and not self.disabled
            ):
                self.disabled = True
                import logging

                logging.getLogger("telerobot.cli").warning(
                    f"Camera '{self.name}' is not producing usable frames. Restart the server, replug/reselect cameras, lower resolution/FPS, or switch camera mode."
                )

        # Low-FPS degradation: reader_fps below 3.0 for 5 consecutive seconds.
        if self.reader_fps > 0 and self.reader_fps < 3.0:
            if self._low_fps_since is None:
                self._low_fps_since = now
            elif now - self._low_fps_since >= 5.0:
                self.healthy = False
                if (
                    self._reopen_attempts < self._max_reopen_attempts
                    and now >= self._next_reopen_time
                ):
                    self._attempt_reopen()
                elif (
                    self._reopen_attempts >= self._max_reopen_attempts
                    and not self.disabled
                ):
                    self.disabled = True
                    import logging

                    logging.getLogger("telerobot.cli").warning(
                        f"Camera '{self.name}' is not producing usable frames. Restart the server, replug/reselect cameras, lower resolution/FPS, or switch camera mode."
                    )
        else:
            self._low_fps_since = None

    def _diagnose_opening(self, label="open"):
        """One-shot diagnostic probe after camera open/reopen (TELEROBOT_DEBUG=1 only)."""
        import os

        if os.getenv("TELEROBOT_DEBUG", "0") != "1":
            return
        if self.cap is None or not self.cap.isOpened():
            return
        import logging

        logger = logging.getLogger("telerobot.cli")
        tag = "[WSL-CAMERA-DIAG]"
        logger.warning(
            f"{tag} role={self.name} source={self.source} label={label} "
            f"width={self.cap.get(cv2.CAP_PROP_FRAME_WIDTH)} "
            f"height={self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT)} "
            f"fps={self.cap.get(cv2.CAP_PROP_FPS)} "
            f"fourcc={_decode_fourcc(int(self.cap.get(cv2.CAP_PROP_FOURCC)))} "
            f"backend={self.cap.get(cv2.CAP_PROP_BACKEND)}"
        )
        for attempt in range(1, 6):
            t0 = time.perf_counter()
            ok, frame = self.cap.read()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            shape_info = frame.shape if (ok and frame is not None) else "None"
            delay_note = " (blocking)" if elapsed_ms >= 500 else ""
            logger.warning(
                f"{tag} role={self.name} probe={attempt}/5 ret={ok} "
                f"shape={shape_info} elapsed_ms={elapsed_ms:.0f}{delay_note}"
            )
            if not ok or frame is None:
                break
        src = str(self.source)
        if src.startswith("/dev/video"):
            try:
                import subprocess

                result = subprocess.run(
                    ["v4l2-ctl", "--device", src, "--list-formats-ext"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0 and result.stdout.strip():
                    logger.warning(
                        f"{tag} role={self.name} v4l2-formats:\n{result.stdout.strip()}"
                    )
            except Exception:
                pass

    def read_latest(self):
        if self.disabled:
            return None
        if getattr(self, "_reader", None) is not None:
            return self._reader.read_latest()
        with self.lock:
            if self.latest_frame is None:
                return None
            return self.latest_frame.copy()

    def read_latest_with_id(self):
        """Return one frame and its source id atomically."""
        if self.disabled:
            return None, self.get_frame_id()
        if getattr(self, "_reader", None) is not None:
            return self._reader.read_latest_with_id()
        with self.lock:
            frame_id = getattr(self, "frame_id", self.frame_count)
            if self.latest_frame is None:
                return None, frame_id
            return self.latest_frame.copy(), frame_id

    def read_latest_after(self, previous_frame_id):
        """Return a copy only if this reader has published a newer frame."""
        if self.disabled:
            return None, self.get_frame_id()
        if getattr(self, "_reader", None) is not None:
            return self._reader.read_latest_after(previous_frame_id)
        with self.lock:
            frame_id = getattr(self, "frame_id", self.frame_count)
            if self.latest_frame is None or frame_id == previous_frame_id:
                return None, frame_id
            return self.latest_frame.copy(), frame_id

    def read_fresh_after(self, previous_frame_id, timeout_s=0.02):
        """Briefly wait for a frame newer than the last dataset sample."""
        deadline = time.perf_counter() + max(0.0, float(timeout_s))
        while True:
            frame, frame_id = self.read_latest_with_id()
            if (
                frame is not None
                and (
                    previous_frame_id is None
                    or frame_id != previous_frame_id
                )
            ):
                return frame, frame_id
            if time.perf_counter() >= deadline:
                return frame, frame_id
            time.sleep(0.001)

    def reset_recording_queue(self):
        """Discard pre-episode/backlogged source images before recording."""
        if getattr(self, "_reader", None) is not None:
            return self._reader.reset_recording_queue()
        _reset_reader_recording_queue(self)

    def read_recording_frame(self):
        """Return the newest queued distinct image for this dataset tick."""
        if self.disabled:
            return None, None, "missing"
        if getattr(self, "_reader", None) is not None:
            return self._reader.read_recording_frame()
        return _read_reader_recording_frame(self)

    def get_reader_fps(self):
        if getattr(self, "_reader", None) is not None:
            return self._reader.get_reader_fps()
        with self.lock:
            return float(self.reader_fps or 0.0)

    def get_frame_id(self):
        if getattr(self, "_reader", None) is not None:
            return self._reader.get_frame_id()
        with self.lock:
            return getattr(self, "frame_id", self.frame_count)

    def get_source_capture_fps(self):
        return float(self.source_capture_fps or 0.0)

    def release(self):
        self.running = False
        self.disabled = True
        if getattr(self, "_reader", None) is not None:
            self._reader.release()
        try:
            if self.cap is not None:
                self.cap.release()
        except Exception:
            pass


def auto_accept_existing_calibration(prompt=""):
    """Auto-accept LeRobot calibration prompts in non-interactive launcher mode."""
    if os.getenv("TELEROBOT_DEBUG", "0") == "1":
        if prompt:
            print(prompt, end="", flush=True)
        print(
            "\nAuto-accepting existing calibration file in non-interactive launcher mode.",
            flush=True,
        )
    return ""


def main():
    logger = get_logger()

    parser = argparse.ArgumentParser(
        description="Telerobot — VR teleoperation for SO-ARM101"
    )
    parser.add_argument(
        "-c",
        "--config",
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to YAML config file (default: {DEFAULT_CONFIG_PATH})",
    )
    # --- DUMMY FLAG ---
    parser.add_argument(
        "--dummy",
        action="store_true",
        help="Run in dummy mode without requiring physical robot connection",
    )
    parser.add_argument(
        "--calibrate-only",
        action="store_true",
        help="Connect and calibrate the robot, then exit without starting teleoperation/server.",
    )

    args = parser.parse_args()
    action_secret = _load_action_secret()

    debug_logs = os.getenv("TELEROBOT_DEBUG", "0") == "1"
    mock_cameras = os.getenv("TELEROBOT_MOCK_CAMERAS", "0") == "1"

    logging.basicConfig(
        level=logging.INFO if debug_logs else logging.WARNING,
        format="%(levelname)s:%(name)s:%(message)s",
        force=True,
    )

    if not debug_logs:
        for noisy_logger in [
            "aioice",
            "aioice.ice",
            "aiortc",
            "websockets",
            "websockets.server",
            "aiohttp",
            "aiohttp.access",
            "telerobot.server.webxr_server",
            "lerobot",
            "lerobot.cameras.opencv.camera_opencv",
            "lerobot.robots.so_follower.so_follower",
            "av",
            "av.logging",
            "lerobot.common.video",
            "lerobot.datasets.image_writer",
        ]:
            logging.getLogger(noisy_logger).setLevel(logging.ERROR)

        try:
            import av

            av.logging.set_level(av.logging.FATAL)
        except ImportError:
            pass

    duo_robot, cfg = load_robot(args.config)

    if getattr(args, "calibrate_only", False):
        try:
            duo_robot.connect()
            print(
                "Calibration-only mode complete. Exiting before server/teleop starts."
            )
        finally:
            try:
                duo_robot.disconnect()
            except Exception:
                pass
        return

    # Initialize url_camera_readers before the WebSocket server is created so
    # the server holds a reference to the same dict. Readers are added later
    # (after arm/camera setup) and will be visible to the server via the shared
    # reference, since get_observation reads camera_readers lazily at request time.
    url_camera_readers = {}
    # Last source-frame forwarded to WebRTC for each manual reader.  The
    # control loop is intentionally much faster than the camera; retain the
    # latest frame in WebRTC instead of copying/converting the same image on
    # every control iteration.
    streamed_camera_frame_ids = {}
    inference_only = os.getenv("TELEROBOT_INFERENCE_ONLY", "0") == "1"

    camera_server = setup_webxr_server(
        duo_robot,
        logger,
        dataset_configured=cfg.dataset is not None,
        cert_file=SSL_CERT_FILE,
        key_file=SSL_KEY_FILE,
        action_secret=action_secret,
        inference_only=inference_only,
    )
    # Shared with the WebSocket gripper protocol so VR/reset dispatch cannot
    # overlap the one confirmed command or its after-state verification.
    robot_action_lock = threading.RLock()
    teleop_device = setup_websocket_server(
        cert_file=SSL_CERT_FILE,
        key_file=SSL_KEY_FILE,
        robot=duo_robot,
        camera_readers=url_camera_readers,
        action_secret=action_secret,
        action_lock=robot_action_lock,
        local_only=inference_only,
    )

    controller = build_controller(duo_robot, cfg)
    teleop_device.configure_reset(
        controller.soft_reset if hasattr(controller, "soft_reset") else controller.reset,
        lambda: getattr(controller, "initial_obs", None),
    )

    def _move_to_dataset_pose(target_state):
        """Reuse the existing soft reset without changing its stored target."""
        _move_controller_to_dataset_pose(controller, target_state)

    teleop_device.configure_dataset_pose(_move_to_dataset_pose)
    dataset = setup_dataset(duo_robot, cfg, logger)

    # --- DUMMY MODE HARDWARE BYPASS ---
    original_input = builtins.input
    bridge_url_cameras_for_manual_read = {}
    wsl_cameras_for_manual_read = {}
    failed_wsl_readers = set()

    # Remove direct WSL cameras from duo_robot.cameras so they are never
    # opened by LeRobot in either dummy or real-arm mode. They are handled
    # by TeLeRobot's non-blocking LatestUrlCameraReader background readers.
    if getattr(duo_robot, "cameras", None):
        for cam_name, cam in list(duo_robot.cameras.items()):
            try:
                source = camera_source_from_obj(cam)
            except Exception:
                source = None
            if source is not None and not is_url_camera_source(source):
                wsl_cameras_for_manual_read[cam_name] = cam
        for cam_name in wsl_cameras_for_manual_read:
            duo_robot.cameras.pop(cam_name, None)

    if args.dummy:
        builtins.input = original_input
        if debug_logs:
            log_message(logger, "Dummy Mode: skipped physical robot connection.")
    else:
        if not getattr(args, "calibrate_only", False) and not sys.stdin.isatty():
            builtins.input = auto_accept_existing_calibration

        try:
            # Windows-native cameras arrive as HTTP/MJPEG URLs.
            # LeRobot's OpenCVCamera tries to set capture width/height/fourcc on connect(),
            # which can fail for URL streams. Temporarily remove URL cameras during
            # physical robot connection, then restore them so TeLeRobot's low-latency
            # URL reader handles them in the main camera streaming loop.
            if getattr(duo_robot, "cameras", None):
                for cam_name, cam in list(duo_robot.cameras.items()):
                    try:
                        source = camera_source_from_obj(cam)
                    except Exception:
                        source = None

                    if is_url_camera_source(source):
                        bridge_url_cameras_for_manual_read[cam_name] = cam

                for cam_name in bridge_url_cameras_for_manual_read:
                    duo_robot.cameras.pop(cam_name, None)

                if bridge_url_cameras_for_manual_read:
                    log_message(
                        logger,
                        "Windows-native URL cameras will be opened by TeLeRobot's low-latency reader after arm connection.",
                    )

            duo_robot.connect()
        finally:
            # Keep Windows-native URL cameras out of duo_robot.cameras in real-arm mode.
            # LeRobot's SOFollower.is_connected includes camera connection state, and URL cameras
            # are intentionally handled by TeLeRobot's low-latency URL reader instead of LeRobot.
            robot_connected = bool(getattr(duo_robot, "is_connected", False))
            teleop_connected = bool(getattr(teleop_device, "is_connected", False))

            builtins.input = original_input

            if not robot_connected or not teleop_connected:
                raise ValueError("Robot or teleop is not connected!")

    if cfg.use_rerun:
        init_rerun(session_name="vr_lerobot_teleop")

    # Temporarily remove all cameras from duo_robot.cameras so
    # robot.get_observation() reads only arm joint state. Direct
    # WSL cameras can fail during camera reads; this ensures startup
    # succeeds even with unstable cameras. Cameras are restored
    # immediately after the observation is captured.
    saved_cameras = {}
    if getattr(duo_robot, "cameras", None):
        for cam_name, cam in list(duo_robot.cameras.items()):
            if cam_name in bridge_url_cameras_for_manual_read:
                continue
            # Re-remove WSL cameras in case duo_robot.connect() re-added them.
            if cam_name in wsl_cameras_for_manual_read:
                duo_robot.cameras.pop(cam_name, None)
                continue
            saved_cameras[cam_name] = duo_robot.cameras.pop(cam_name)

    try:
        controller.capture_initial_observations()
        if bridge_url_cameras_for_manual_read and debug_logs:
            log_message(
                logger,
                "Windows-native cameras: captured initial arm pose; URL cameras are handled by TeLeRobot's reader.",
            )
    except Exception as e:
        if args.dummy:
            if debug_logs:
                log_message(
                    logger,
                    "Dummy Mode: Skipped capturing initial hardware observations.",
                )
        else:
            raise e
    finally:
        for cam_name, cam in saved_cameras.items():
            duo_robot.cameras[cam_name] = cam

    recording = False
    finalized_dataset = False
    push_to_hub = cfg.dataset.push_to_hub if cfg.dataset else False

    def _publish_dataset_state() -> None:
        teleop_device.set_dataset_state(
            configured=dataset is not None,
            recording=recording,
            finalized=finalized_dataset,
        )

    _publish_dataset_state()

    def _reset_after_recording() -> None:
        if args.dummy:
            return
        with robot_action_lock:
            if hasattr(controller, "soft_reset"):
                controller.soft_reset()
            else:
                controller.reset()

    # Real-arm bridge mode: URL cameras were removed from duo_robot.cameras so LeRobot
    # keeps the arm connected. Open them here with TeLeRobot's low-latency URL reader.
    if bridge_url_cameras_for_manual_read and not mock_cameras:
        for cam_name, cam in bridge_url_cameras_for_manual_read.items():
            try:
                source = camera_source_from_obj(cam)

                if is_url_camera_source(source):
                    if debug_logs:
                        log_message(
                            logger,
                            f"Windows-native camera service: opening low-latency reader for '{cam_name}'...",
                        )
                    reader = LatestUrlCameraReader(source, name=cam_name)
                    if reader.running:
                        url_camera_readers[cam_name] = reader
                        if debug_logs:
                            log_message(
                                logger,
                                f"Windows-native camera service: reader for '{cam_name}' opened.",
                            )
                    else:
                        log_message(
                            logger,
                            f"Windows-native camera service: reader for '{cam_name}' failed to open or timed out.",
                        )
            except Exception as e:
                log_message(
                    logger,
                    f"Windows-native camera service: failed to open reader for '{cam_name}': {type(e).__name__}: {e}",
                )

    # Open direct WSL cameras via LatestUrlCameraReader so camera reads
    # never block the teleop loop (the same pattern as Windows-native cameras).
    if wsl_cameras_for_manual_read and not mock_cameras:
        for cam_name, cam in list(wsl_cameras_for_manual_read.items()):
            try:
                source = camera_source_from_obj(cam)
                cam_cfg = cfg.cameras.get(cam_name)
                reader = LatestUrlCameraReader(
                    source,
                    width=cam_cfg.width if cam_cfg else None,
                    height=cam_cfg.height if cam_cfg else None,
                    fps=cam_cfg.fps if cam_cfg else None,
                    fourcc=cam_cfg.fourcc if cam_cfg else None,
                    name=cam_name,
                )
                if reader.running:
                    url_camera_readers[cam_name] = reader
                    if debug_logs:
                        log_message(
                            logger, f"Direct WSL camera reader for '{cam_name}' opened."
                        )
                else:
                    log_message(
                        logger,
                        f"Direct WSL camera reader for '{cam_name}' failed to open.",
                    )
                    wsl_cameras_for_manual_read.pop(cam_name, None)
                    failed_wsl_readers.add(cam_name)
                    duo_robot.cameras.pop(cam_name, None)
            except Exception as e:
                log_message(
                    logger,
                    f"Direct WSL camera reader for '{cam_name}' failed: {type(e).__name__}: {e}",
                )
                wsl_cameras_for_manual_read.pop(cam_name, None)
                failed_wsl_readers.add(cam_name)
                duo_robot.cameras.pop(cam_name, None)

    # Dummy mode: connect cameras manually because robot.connect() is skipped.
    # Bridge URL cameras are opened through LatestUrlCameraReader (MJPEG via cv2.VideoCapture internally).
    # WSL cameras are handled above -- skip them here.
    if (
        getattr(args, "dummy", False)
        and not mock_cameras
        and getattr(duo_robot, "cameras", None)
    ):
        for cam_name, cam in duo_robot.cameras.items():
            try:
                source = camera_source_from_obj(cam)

                if cam_name in wsl_cameras_for_manual_read:
                    continue
                if is_url_camera_source(source):
                    if debug_logs:
                        log_message(
                            logger,
                            f"Dummy Mode: opening low-latency URL camera reader for '{cam_name}'...",
                        )
                    reader = LatestUrlCameraReader(source, name=cam_name)
                    if reader.running:
                        url_camera_readers[cam_name] = reader
                        if debug_logs:
                            log_message(
                                logger,
                                f"Dummy Mode: URL camera reader for '{cam_name}' opened.",
                            )
                    else:
                        log_message(
                            logger,
                            f"Dummy Mode: failed to open URL camera reader for '{cam_name}'.",
                        )
                    continue

                if hasattr(cam, "is_connected") and not cam.is_connected:
                    log_message(
                        logger, f"Dummy Mode: connecting camera '{cam_name}'..."
                    )
                    cam.connect(warmup=True)
                    log_message(logger, f"Dummy Mode: camera '{cam_name}' connected.")

            except Exception as e:
                log_message(
                    logger,
                    f"Dummy Mode: failed to connect camera '{cam_name}': {type(e).__name__}: {e}",
                )

    log_message(
        logger,
        "Starting teleop loop. Connect your VR headset to teleoperate the robot...",
    )
    loop_count = 0
    camera_fps_stats = {}
    recording_camera_cadence = {}
    last_reset_time = 0.0
    reset_action_active = False
    runtime_settings_mtime = None
    last_runtime_settings_check = 0.0
    last_vr_runtime_settings = None
    robot_io_failures = 0
    robot_io_failure_limit = 5

    try:
        while True:
            camera_server.inference_only = (
                inference_only or teleop_device.is_policy_active()
            )
            t0 = time.perf_counter()
            t_control = t_rerun = t_dataset = None

            # Poll runtime teleop settings without reconnecting hardware/cameras.
            now_runtime_check = time.perf_counter()
            if now_runtime_check - last_runtime_settings_check >= 0.5:
                last_runtime_settings_check = now_runtime_check

                try:
                    current_mtime = (
                        RUNTIME_SETTINGS_PATH.stat().st_mtime
                        if RUNTIME_SETTINGS_PATH.exists()
                        else None
                    )
                except Exception:
                    current_mtime = None

                if (
                    current_mtime is not None
                    and current_mtime != runtime_settings_mtime
                ):
                    runtime_settings_mtime = current_mtime
                    runtime_settings = load_runtime_settings(RUNTIME_SETTINGS_PATH)

                    workspace_scale = runtime_settings.get(
                        "workspace_scale",
                        getattr(cfg.teleop, "workspace_scale", "1:1 (Normal)"),
                    )
                    position_scale, rotation_scale = precision_mode_to_runtime_scales(
                        workspace_scale
                    )
                    gripper_trigger_mode = runtime_settings.get(
                        "gripper_trigger_mode",
                        getattr(
                            cfg.teleop, "gripper_trigger_mode", "Press Trigger to Open"
                        ),
                    )
                    motion_smoothing = runtime_settings.get(
                        "motion_smoothing",
                        getattr(cfg.teleop, "motion_smoothing", "Balanced"),
                    )
                    gripper_speed_mode = runtime_settings.get(
                        "gripper_speed_mode",
                        getattr(cfg.teleop, "gripper_speed_mode", "Normal"),
                    )
                    gripper_speed_scale = 0.25 if gripper_speed_mode == "Slow" else 1.0

                    if controller.update_runtime_settings(
                        position_scale=position_scale,
                        rotation_scale=rotation_scale,
                        gripper_trigger_mode=gripper_trigger_mode,
                        motion_smoothing=motion_smoothing,
                        gripper_speed_scale=gripper_speed_scale,
                    ):
                        log_message(
                            logger,
                            f"⚙️ Runtime controls updated: {workspace_scale}, {gripper_trigger_mode}, smoothing={motion_smoothing}, gripper_speed={gripper_speed_mode}",
                        )

            # Apply runtime settings sent from the VR/web UI.
            vr_runtime_settings = getattr(teleop_device, "last_runtime_settings", None)
            if isinstance(vr_runtime_settings, dict):
                vr_runtime_tuple = (
                    vr_runtime_settings.get("workspace_scale"),
                    vr_runtime_settings.get("gripper_trigger_mode"),
                    vr_runtime_settings.get("motion_smoothing"),
                    vr_runtime_settings.get("gripper_speed_mode"),
                )

                if vr_runtime_tuple != last_vr_runtime_settings:
                    workspace_scale = vr_runtime_settings.get(
                        "workspace_scale",
                        getattr(cfg.teleop, "workspace_scale", "1:1 (Normal)"),
                    )
                    gripper_trigger_mode = vr_runtime_settings.get(
                        "gripper_trigger_mode",
                        getattr(
                            cfg.teleop, "gripper_trigger_mode", "Press Trigger to Open"
                        ),
                    )
                    motion_smoothing = vr_runtime_settings.get(
                        "motion_smoothing",
                        getattr(cfg.teleop, "motion_smoothing", "Balanced"),
                    )
                    gripper_speed_mode = vr_runtime_settings.get(
                        "gripper_speed_mode",
                        getattr(cfg.teleop, "gripper_speed_mode", "Normal"),
                    )

                    position_scale, rotation_scale = precision_mode_to_runtime_scales(
                        workspace_scale
                    )

                    controller_kwargs = dict(
                        position_scale=position_scale,
                        rotation_scale=rotation_scale,
                        gripper_trigger_mode=gripper_trigger_mode,
                        motion_smoothing=motion_smoothing,
                    )
                    gripper_speed_scale = None
                    if gripper_speed_mode is not None:
                        gripper_speed_scale = (
                            0.25 if gripper_speed_mode == "Slow" else 1.0
                        )
                        controller_kwargs["gripper_speed_scale"] = gripper_speed_scale

                    if controller.update_runtime_settings(**controller_kwargs):
                        log_message(
                            logger,
                            f"⚙️ VR runtime controls updated: {workspace_scale}, {gripper_trigger_mode}, smoothing={motion_smoothing}, gripper_speed={gripper_speed_mode or '(unchanged)'}",
                        )

                    # Keep runtime_settings.yaml in sync so launcher/server state agrees.
                    try:
                        lines = (
                            "# Runtime teleop settings generated by VR/web UI\n"
                            f'workspace_scale: "{workspace_scale}"\n'
                            f'gripper_trigger_mode: "{gripper_trigger_mode}"\n'
                            f'motion_smoothing: "{motion_smoothing}"\n'
                        )
                        if gripper_speed_mode is not None:
                            lines += f'gripper_speed_mode: "{gripper_speed_mode}"\n'
                        RUNTIME_SETTINGS_PATH.write_text(lines, encoding="utf-8")
                        runtime_settings_mtime = RUNTIME_SETTINGS_PATH.stat().st_mtime
                    except Exception as e:
                        if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                            log_message(
                                logger,
                                f"Failed to sync VR runtime settings file: {type(e).__name__}: {e}",
                            )

                    last_vr_runtime_settings = vr_runtime_tuple

            # Get teleop action
            vr_obs = teleop_device.last_observation
            camera_frames = {}

            if vr_obs is None:
                pass
            else:
                action_str = vr_obs.get("action", "none")

                if action_str == "reset":
                    now_reset = time.perf_counter()

                    if recording and not reset_action_active:
                        log_message(
                            logger,
                            "Reset blocked while an episode is recording. Save or discard the episode first.",
                        )

                    # Safety guard:
                    # Accept reset only on the rising edge of a reset action,
                    # and never more often than once every 8 seconds.
                    reset_allowed = _reset_request_allowed(
                        recording=recording,
                        reset_action_active=reset_action_active,
                        elapsed_s=now_reset - last_reset_time,
                    )

                    reset_action_active = True

                    if reset_allowed:
                        last_reset_time = now_reset
                        if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                            log_message(logger, "🔄 Reset action accepted.")
                        if not args.dummy:
                            with robot_action_lock:
                                if hasattr(controller, "soft_reset"):
                                    controller.soft_reset()
                                else:
                                    controller.reset()
                    else:
                        if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                            log_message(
                                logger, "Ignored repeated/reset-cooldown reset action."
                            )
                elif action_str == "start_episode" and teleop_device.is_policy_active():
                    log_message(
                        logger,
                        "Start Episode ignored: stop autonomous policy control first.",
                    )
                elif action_str == "start_episode" and dataset is None:
                    log_message(logger, "Start Episode ignored: no dataset is configured.")
                elif action_str == "start_episode" and finalized_dataset:
                    log_message(
                        logger,
                        "Start Episode ignored: the dataset is already finalized. Restart the server to record more episodes.",
                    )
                elif action_str == "start_episode" and not recording:
                    log_message(
                        logger,
                        f"🔴 Recording episode...",
                    )
                    recording = True
                    recording_camera_cadence.clear()
                    for reader in url_camera_readers.values():
                        reader.reset_recording_queue()
                    _publish_dataset_state()
                    # Clear per-session diagnostics for the new episode
                    if hasattr(dataset, "_record_error_reported"):
                        dataset._record_error_reported = False
                    if hasattr(dataset, "_shape_warned"):
                        dataset._shape_warned.clear()
                elif action_str == "stop_episode" and recording:
                    try:
                        _close_episode_before_reset(
                            dataset,
                            logger,
                            discard=False,
                            reset_callback=_reset_after_recording,
                        )
                    except Exception as e:
                        log_message(
                            logger,
                            f"Episode save failed; reset was not started: {type(e).__name__}: {e}",
                        )
                    else:
                        cadence_summary = format_recording_camera_cadence(
                            recording_camera_cadence, cfg.fps
                        )
                        if cadence_summary:
                            log_message(logger, cadence_summary)
                        recording_camera_cadence.clear()
                        recording = False
                        _publish_dataset_state()
                elif action_str == "discard_episode" and recording:
                    try:
                        _close_episode_before_reset(
                            dataset,
                            logger,
                            discard=True,
                            reset_callback=_reset_after_recording,
                        )
                    except Exception as e:
                        log_message(
                            logger,
                            f"Episode discard failed; reset was not started: {type(e).__name__}: {e}",
                        )
                    else:
                        recording = False
                        _publish_dataset_state()
                elif action_str == "save_dataset" and recording:
                    log_message(
                        logger,
                        "Finalize Dataset blocked while an episode is recording. Save or discard the episode first.",
                    )
                elif action_str == "save_dataset" and _finalize_request_allowed(
                    recording=recording, finalized=finalized_dataset
                ):
                    finalize_dataset(dataset, push_to_hub, logger)
                    finalized_dataset = True
                    _publish_dataset_state()
                elif action_str in {
                    "start_episode",
                    "stop_episode",
                    "discard_episode",
                    "save_dataset",
                }:
                    # Repeated/invalid dataset-control pulses never fall through
                    # into the robot teleoperation processor.
                    pass
                else:
                    if action_str != "reset":
                        reset_action_active = False

                    if not args.dummy:
                        try:
                            with robot_action_lock:
                                result = controller.process_vr_observation(vr_obs)
                        except (ConnectionError, TimeoutError) as error:
                            robot_io_failures += 1
                            if robot_io_failures == 1:
                                log_message(
                                    logger,
                                    "Robot communication interrupted; motor commands are paused while the backend retries.",
                                )

                            if recording:
                                try:
                                    discard_active_episode(dataset, logger)
                                except Exception as discard_error:
                                    log_message(
                                        logger,
                                        f"Failed to discard interrupted episode: {type(discard_error).__name__}: {discard_error}",
                                    )
                                    recording = False
                                    _publish_dataset_state()
                                    break
                                recording = False
                                _publish_dataset_state()

                            if robot_io_failures >= robot_io_failure_limit:
                                log_message(
                                    logger,
                                    "Robot communication did not recover after 5 attempts. Stopping the backend safely; check arm power and USB before restarting.",
                                )
                                break

                            time.sleep(0.25)
                            continue
                        else:
                            if robot_io_failures:
                                log_message(logger, "Robot communication restored.")
                                robot_io_failures = 0
                        t_control = time.perf_counter()

                        if result is not None:
                            obs, action = result
                            for cam_name in duo_robot.cameras:
                                if cam_name in obs:
                                    camera_frames[cam_name] = obs[cam_name]

                            if cfg.use_rerun:
                                log_rerun_data(observation=obs, action=action)

                            t_rerun = time.perf_counter()

                            if recording:
                                obs_for_record = dict(obs)
                                recording_readers = {
                                    name: url_camera_readers[name]
                                    for name in (
                                        list(bridge_url_cameras_for_manual_read)
                                        + list(wsl_cameras_for_manual_read)
                                    )
                                    if name in url_camera_readers
                                }
                                (
                                    sampled_frames,
                                    sampled_camera_frame_ids,
                                    sampled_camera_statuses,
                                ) = read_recording_camera_batch(
                                    recording_readers,
                                )
                                for cam_name in recording_readers:
                                        frame = sampled_frames.get(cam_name)
                                        if frame is not None:
                                            frame = cv2.cvtColor(
                                                frame, cv2.COLOR_BGR2RGB
                                            )
                                            # Resize if actual frame shape doesn't match expected dataset feature
                                            feat_key = f"observation.images.{cam_name}"
                                            if (
                                                dataset is not None
                                                and feat_key in dataset.features
                                            ):
                                                feat_shape = dataset.features[
                                                    feat_key
                                                ].get("shape")
                                                if feat_shape and len(feat_shape) == 3:
                                                    expected_h, expected_w = (
                                                        feat_shape[0],
                                                        feat_shape[1],
                                                    )
                                                    actual_h, actual_w = frame.shape[:2]
                                                    if (actual_h, actual_w) != (
                                                        expected_h,
                                                        expected_w,
                                                    ):
                                                        if not getattr(
                                                            dataset, "_shape_warned", {}
                                                        ).get(cam_name):
                                                            log_message(
                                                                logger,
                                                                f"Resizing camera '{cam_name}' frames from ({actual_h},{actual_w}) to ({expected_h},{expected_w}) to match dataset schema. Consider using a supported camera resolution.",
                                                            )
                                                            if not hasattr(
                                                                dataset, "_shape_warned"
                                                            ):
                                                                dataset._shape_warned = {}
                                                            dataset._shape_warned[
                                                                cam_name
                                                            ] = True
                                                        frame = cv2.resize(
                                                            frame,
                                                            (expected_w, expected_h),
                                                        )
                                        else:
                                            if debug_logs:
                                                log_message(
                                                    logger,
                                                    f"Recording: camera '{cam_name}' reader returned no frame, using black placeholder",
                                                )
                                            cam_cfg = cfg.cameras.get(cam_name)
                                            h = cam_cfg.height if cam_cfg else 480
                                            w = cam_cfg.width if cam_cfg else 640
                                            frame = np.zeros((h, w, 3), dtype=np.uint8)
                                        obs_for_record[cam_name] = frame
                                try:
                                    record_step(dataset, cfg, obs_for_record, action)
                                    update_recording_camera_cadence(
                                        recording_camera_cadence,
                                        recording_readers,
                                        sampled_camera_frame_ids,
                                        sampled_camera_statuses,
                                    )
                                except Exception as e:
                                    if not getattr(
                                        dataset, "_record_error_reported", False
                                    ):
                                        log_message(
                                            logger,
                                            f"Dataset record error: {type(e).__name__}: {e}",
                                        )
                                        dataset._record_error_reported = True
                                    try:
                                        discard_active_episode(dataset, logger)
                                    except Exception as discard_error:
                                        log_message(
                                            logger,
                                            f"Failed to discard incomplete episode: {type(discard_error).__name__}: {discard_error}",
                                        )
                                    recording = False
                                    _publish_dataset_state()

            # Camera streaming
            if mock_cameras:
                for cam_name in duo_robot.cameras.keys():
                    frame = make_mock_camera_frame(cam_name, loop_count)
                    update_camera_fps_estimate(camera_fps_stats, cam_name, frame)
                    camera_server.update_camera_frame(cam_name, frame)
            else:
                stream_cameras = {}
                if getattr(duo_robot, "cameras", None):
                    stream_cameras.update(duo_robot.cameras)
                if bridge_url_cameras_for_manual_read:
                    stream_cameras.update(bridge_url_cameras_for_manual_read)
                if wsl_cameras_for_manual_read:
                    stream_cameras.update(wsl_cameras_for_manual_read)

                for cam_name, cam in stream_cameras.items():
                    if cam_name in failed_wsl_readers:
                        continue
                    try:
                        if cam_name in url_camera_readers:
                            reader = url_camera_readers[cam_name]
                            frame, frame_id = reader.read_latest_after(
                                streamed_camera_frame_ids.get(cam_name)
                            )
                            if frame is not None:
                                streamed_camera_frame_ids[cam_name] = frame_id
                                update_camera_fps_estimate(
                                    camera_fps_stats, cam_name, frame
                                )
                                # This is the measured WSL ingress rate from
                                # the bridge.  It is intentionally not capped
                                # to the configured recording profile.
                                camera_fps_stats.setdefault(cam_name, {})[
                                    "reader_fps"
                                ] = reader.get_reader_fps()
                                camera_server.update_camera_frame(cam_name, frame)
                            continue

                        source = camera_source_from_obj(cam)
                        if is_url_camera_source(source):
                            reader = LatestUrlCameraReader(source, name=cam_name)
                            if reader.running:
                                url_camera_readers[cam_name] = reader
                            continue

                        # Defensive: never route WSL cameras through the content path
                        if (
                            cam_name in wsl_cameras_for_manual_read
                            or cam_name in failed_wsl_readers
                        ):
                            continue

                        if hasattr(cam, "is_connected") and not cam.is_connected:
                            continue

                        frame = (
                            camera_frames.get(cam_name)
                            if camera_frames
                            else cam.async_read(timeout_ms=15000)
                        )

                        # LeRobot OpenCV camera frames are RGB, while WebXRServer.update_frame()
                        # normalizes OpenCV-style BGR input to RGB for WebRTC.
                        # Convert physical/LeRobot camera frames back to BGR here so the
                        # existing WebXR normalization does not swap red/blue channels.
                        try:
                            if frame is not None:
                                frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
                        except Exception:
                            pass

                        update_camera_fps_estimate(camera_fps_stats, cam_name, frame)
                        camera_server.update_camera_frame(cam_name, frame)

                    except Exception as e:
                        if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                            log_message(
                                logger,
                                f"Camera read failed for {cam_name}: {type(e).__name__}: {e}",
                            )

            t_camera = time.perf_counter()

            loop_count += 1
            manual_camera_names = (
                set(bridge_url_cameras_for_manual_read.keys())
                | set(wsl_cameras_for_manual_read.keys())
                | set(failed_wsl_readers)
                | set(url_camera_readers.keys())
            )
            maybe_log_loop_timing(
                logger,
                loop_count,
                t0,
                t_control,
                t_rerun,
                t_camera,
                camera_fps_stats,
                manual_camera_names=manual_camera_names,
                recording_camera_stats=(
                    recording_camera_cadence if recording else None
                ),
            )

            precise_sleep(max(1.0 / cfg.fps - (time.perf_counter() - t0), 0.0))

    except KeyboardInterrupt:
        log_message(logger, "\nStopping teleop...")
    finally:
        for reader in url_camera_readers.values():
            try:
                reader.release()
            except Exception:
                pass
        if recording:
            try:
                discard_active_episode(dataset, logger)
            except Exception as e:
                log_message(
                    logger,
                    f"Failed to discard active episode during shutdown: {type(e).__name__}: {e}",
                )
        finalize_dataset(dataset, push_to_hub, logger)


if __name__ == "__main__":
    main()

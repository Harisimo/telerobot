"""Camera acquisition, distinct-frame queues, and truthful cadence metrics."""

from __future__ import annotations

from collections import deque
import hashlib
import json
import logging
import os
import subprocess
import threading
import time
import urllib.parse
import urllib.request

import cv2
import numpy as np


_LOGGER = logging.getLogger("telerobot.cli")

# A recording tick consumes at most one visual source frame.  Keeping this
# deliberately small bounds camera-to-dataset latency even when an attached
# camera produces faster than the fixed 30 Hz dataset timeline.
RECORDING_FRAME_QUEUE_SIZE = 4

# The Windows camera bridge already measures the true callback/delivery rate
# at the sensor.  A reader polls that JSON snapshot on its own small daemon
# thread so the teleop loop never performs network I/O.  Three consecutive
# failures end polling permanently: a source without a bridge health API is
# simply not a bridge, and the backend must not keep hammering it.
BRIDGE_HEALTH_POLL_INTERVAL_SECONDS = 2.0
BRIDGE_HEALTH_POLL_TIMEOUT_SECONDS = 1.0
BRIDGE_HEALTH_MAX_CONSECUTIVE_FAILURES = 3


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


def recording_camera_sampled_rates(cadence: dict) -> dict[str, float]:
    """Return each camera's dataset-sampling rate (Hz) while recording.

    ``saved_fps`` is derived from timestamps surrounding successful
    ``dataset.add_frame`` calls and counts every stored sample, including the
    honest repeats of the newest source image.  It therefore tracks the loop's
    fixed dataset sampling cadence and is independent of scene content; it is
    never a camera delivery rate.  A pure accessor over the running
    ``recording_camera_cadence`` state fed by ``update_recording_camera_cadence``.
    Cameras with fewer than two recorded samples have no measurable cadence
    yet and are omitted.
    """
    rates = {}
    for camera_name, stat in cadence.items():
        saved_fps, _fresh_fps, _fresh_pct, _repeated_pct = recording_camera_metrics(
            stat
        )
        if saved_fps is not None:
            rates[camera_name] = saved_fps
    return rates


def format_recording_camera_cadence(camera_stats: dict) -> str:
    """Return the dataset-sampling cadence plus the visual-change subset.

    ``FPS sampled`` is the rate of images actually stored in the episode at the
    loop's fixed dataset sampling cadence (scene content irrelevant).  ``FPS
    visually distinct`` is the content-dependent subset whose pixels changed;
    it is a diagnostic only and never a camera delivery/source rate.
    """
    summaries = []
    for camera_name, stat in camera_stats.items():
        samples = int(stat.get("samples", 0))
        if samples <= 0:
            continue
        saved_fps, fresh_fps, _fresh_pct, _repeated_pct = recording_camera_metrics(stat)
        if saved_fps is None:
            summaries.append(f"{camera_name} sampling pending")
        else:
            summaries.append(
                f"{camera_name} {saved_fps:.1f} FPS sampled, "
                f"{fresh_fps:.1f} FPS visually distinct (content-dependent)"
            )
    return "Camera cadence: " + ", ".join(summaries) if summaries else ""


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


def bridge_health_url(video_url):
    """Return the camera bridge's ``/health`` URL for an MJPEG video URL.

    The Windows camera bridge serves its health JSON at ``/health`` on the
    same scheme/host/port and with the same token query string as
    ``/video.mjpg``.  ``None`` means *video_url* is not a usable absolute
    HTTP(S) URL, so the caller must not poll anything (a non-bridge source
    never receives health requests).
    """
    try:
        parsed = urllib.parse.urlparse(str(video_url))
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return urllib.parse.urlunparse(parsed._replace(path="/health"))


def _read_mjpeg_chunk(response, size=8192):
    """Read a small available MJPEG chunk without waiting for a large buffer."""
    read1 = getattr(response, "read1", None)
    if callable(read1):
        return read1(size)
    return response.read(size)


def _initialize_reader_frame_state(reader):
    """Initialize frame publication state shared by native camera readers."""
    reader.latest_frame = None
    reader.lock = threading.Lock()
    reader.frame_id = 0
    reader._recording_frames = deque()
    reader._last_recording_frame = None
    reader._last_recording_frame_id = None
    reader.recording_queue_drops = 0
    reader._last_distinct_fingerprint = None
    reader._last_distinct_frame = None
    reader.reader_fps = 0.0
    reader._fps_window_start = time.perf_counter()
    reader._fps_window_count = 0
    # MJPEG transport arrival window: counts every fully decoded image the
    # reader received, before the exact-duplicate gate below.  The bridge
    # publishes latest-wins visual changes only, so this measures what the
    # transport delivered, not what the scene contained.
    reader.transport_fps = 0.0
    reader._transport_window_start = time.perf_counter()
    reader._transport_window_count = 0


def _enqueue_distinct_recording_frame(reader, frame):
    """Publish one distinct visual image and retain it for recording.

    Returns ``True`` when ``frame`` differs exactly from the preceding decoded
    image.  The reader lock also protects the recording queue, ensuring a
    dataset tick cannot observe a partially published frame.
    """
    fingerprint = frame_content_fingerprint(frame)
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


def _note_transport_arrival(reader, accepted_at=None):
    """Record one fully decoded MJPEG image before the distinct-frame gate.

    The reader-side analogue of the bridge's delivered-callback counter:
    ``/video.mjpg`` is a single latest-wins HTTP connection, so the rate at
    which complete decoded images arrive here equals what the bridge actually
    transported.  Unlike ``reader_fps`` this deliberately includes frames the
    dedupe gate later classifies as duplicates.  Uses the same 1-second
    window/EMA shape as the visual-rate estimate and stays safe on instances
    constructed without ``__init__``.
    """
    now = time.perf_counter() if accepted_at is None else float(accepted_at)
    lock = getattr(reader, "lock", None)

    def _record():
        if getattr(reader, "_transport_window_start", None) is None:
            reader._transport_window_start = now
            reader._transport_window_count = 1
            return
        reader._transport_window_count = (
            getattr(reader, "_transport_window_count", 0) + 1
        )
        elapsed = now - reader._transport_window_start
        if elapsed >= 1.0:
            instant_fps = reader._transport_window_count / elapsed
            current = getattr(reader, "transport_fps", 0.0) or 0.0
            reader.transport_fps = (
                instant_fps if current <= 0 else current * 0.8 + instant_fps * 0.2
            )
            reader._transport_window_start = now
            reader._transport_window_count = 0

    if lock is None:
        _record()
    else:
        with lock:
            _record()


def _publish_distinct_reader_frame(
    reader, frame, accepted_at=None, mark_alive=False
):
    """Publish one distinct image and update its measured visual cadence."""
    now = time.perf_counter() if accepted_at is None else float(accepted_at)
    if not _enqueue_distinct_recording_frame(reader, frame):
        return False

    with reader.lock:
        reader._fps_window_count += 1
        elapsed = now - reader._fps_window_start
        if elapsed >= 1.0:
            instant_fps = reader._fps_window_count / elapsed
            reader.reader_fps = (
                instant_fps
                if reader.reader_fps <= 0
                else reader.reader_fps * 0.8 + instant_fps * 0.2
            )
            reader._fps_window_start = now
            reader._fps_window_count = 0
        if mark_alive:
            reader._last_frame_time = now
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

    def __init__(self, url, name="unknown", timeout=5.0):
        self.url = url
        self.name = name
        self.timeout = timeout
        self.running = True
        self.disabled = False
        _initialize_reader_frame_state(self)
        # Cached bridge health state.  Only a URL from which a bridge
        # /health endpoint can be derived (same host/port, same token query)
        # starts the poller; native or foreign MJPEG sources never do.
        self._bridge_health_url = bridge_health_url(url)
        self._bridge_health_lock = threading.Lock()
        self._bridge_health = None
        self._bridge_health_at = None
        self._bridge_health_failures = 0
        self._bridge_health_stop = False
        self._health_thread = None
        if self._bridge_health_url is not None:
            self._health_thread = threading.Thread(
                target=self._bridge_health_loop, daemon=True
            )
            self._health_thread.start()
        # This is the rate of successfully decoded MJPEG images.  It is the
        # only ingress rate that matters for the dataset: negotiated camera
        # FPS and HTTP byte reads do not establish that WSL received an image.
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _bridge_health_loop(self):
        """Poll the bridge health endpoint until release or the budget ends."""
        while self.running and not self._bridge_health_stop:
            if not self._poll_bridge_health_once():
                break
            time.sleep(BRIDGE_HEALTH_POLL_INTERVAL_SECONDS)

    def _poll_bridge_health_once(self):
        """Fetch, validate, and store one bridge ``/health`` snapshot.

        Returns whether polling should continue.  A payload counts as bridge
        health only when it is a JSON object carrying ``delivered_fps``;
        anything else (including any network/parse failure) is one
        consecutive failure.  After the bounded budget the poller stops
        permanently so a non-bridge source is never hammered.
        """
        if not self.running or self._bridge_health_stop:
            return False
        try:
            with urllib.request.urlopen(
                self._bridge_health_url,
                timeout=BRIDGE_HEALTH_POLL_TIMEOUT_SECONDS,
            ) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except Exception:
            payload = None
        if isinstance(payload, dict) and payload.get("delivered_fps") is not None:
            with self._bridge_health_lock:
                self._bridge_health = payload
                self._bridge_health_at = time.monotonic()
                self._bridge_health_failures = 0
            return True
        with self._bridge_health_lock:
            self._bridge_health_failures += 1
            stopping = (
                self._bridge_health_failures
                >= BRIDGE_HEALTH_MAX_CONSECUTIVE_FAILURES
            )
            if stopping:
                self._bridge_health_stop = True
        return not stopping

    def get_bridge_health(self):
        """Return a copy of the last accepted bridge health snapshot."""
        lock = getattr(self, "_bridge_health_lock", None)
        if lock is None:
            snapshot = getattr(self, "_bridge_health", None)
        else:
            with lock:
                snapshot = self._bridge_health
        return dict(snapshot) if isinstance(snapshot, dict) else None

    def get_delivered_fps(self):
        """Return the bridge's true callback/delivery rate (Hz) once measured.

        ``None`` while the bridge's own measurement gate
        (``capture_measurement_ready``) is closed, so "not enough samples
        yet" can never be printed as a false 0 Hz camera delivery rate.
        """
        snapshot = self.get_bridge_health()
        if not snapshot or not snapshot.get("capture_measurement_ready"):
            return None
        try:
            return float(snapshot["delivered_fps"])
        except (KeyError, TypeError, ValueError):
            return None

    def get_transport_fps(self):
        """Return the decoded MJPEG arrival rate (Hz) once a window measured it."""
        value = getattr(self, "transport_fps", 0.0) or 0.0
        return float(value) if value > 0 else None

    def _publish_decoded_frame(self, frame, accepted_at=None):
        """Count transport arrival, then publish one distinct decoded frame."""
        _note_transport_arrival(self, accepted_at=accepted_at)
        _publish_distinct_reader_frame(self, frame, accepted_at=accepted_at)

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
        _initialize_reader_frame_state(self)
        self.running = False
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
        if is_url_camera_source(source):
            self._reader = _NativeMjpegReader(
                source, name=self.name, timeout=5.0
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
            if self._reader is not None and is_url_camera_source(self.source):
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

    def _record_frame(self, frame):
        _publish_distinct_reader_frame(self, frame, mark_alive=True)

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
                    _LOGGER.warning(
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
                    _LOGGER.warning(f"Camera '{self.name}': no frame")
                time.sleep(0.005)

    def _attempt_reopen(self):
        if getattr(self, "_reader", None) is not None:
            self._reader.release()
            self._reader = _NativeMjpegReader(
                self.source, name=self.name, timeout=5.0
            )
            self._next_reopen_time = time.perf_counter() + 10.0
            return
        self._reopen_attempts += 1
        backoff = 2**self._reopen_attempts  # 2, 4, 8, 16, 32 seconds
        self._next_reopen_time = time.perf_counter() + backoff
        _LOGGER.warning(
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
            _LOGGER.warning(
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
            _LOGGER.warning(
                f"Camera '{self.name}': reopen opened device but test frame failed, attempt {self._reopen_attempts}/{self._max_reopen_attempts}."
            )
            return
        self.cap = cap
        self._record_frame(frame)
        self._consecutive_read_failures = 0
        self.healthy = True
        self._post_reopen = True
        self._diagnose_opening(label="reopen")
        _LOGGER.warning(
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
                _LOGGER.warning(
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
                    _LOGGER.warning(
                        f"Camera '{self.name}' is not producing usable frames. Restart the server, replug/reselect cameras, lower resolution/FPS, or switch camera mode."
                    )
        else:
            self._low_fps_since = None

    def _diagnose_opening(self, label="open"):
        """One-shot diagnostic probe after camera open/reopen (TELEROBOT_DEBUG=1 only)."""
        if os.getenv("TELEROBOT_DEBUG", "0") != "1":
            return
        if self.cap is None or not self.cap.isOpened():
            return
        tag = "[WSL-CAMERA-DIAG]"
        _LOGGER.warning(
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
            _LOGGER.warning(
                f"{tag} role={self.name} probe={attempt}/5 ret={ok} "
                f"shape={shape_info} elapsed_ms={elapsed_ms:.0f}{delay_note}"
            )
            if not ok or frame is None:
                break
        src = str(self.source)
        if src.startswith("/dev/video"):
            try:
                result = subprocess.run(
                    ["v4l2-ctl", "--device", src, "--list-formats-ext"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0 and result.stdout.strip():
                    _LOGGER.warning(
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

    def read_latest_after(self, previous_frame_id):
        """Return a copy only if this reader has published a newer frame."""
        if self.disabled:
            return None, self.get_frame_id()
        if getattr(self, "_reader", None) is not None:
            return self._reader.read_latest_after(previous_frame_id)
        with self.lock:
            frame_id = self.frame_id
            if self.latest_frame is None or frame_id == previous_frame_id:
                return None, frame_id
            return self.latest_frame.copy(), frame_id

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
            return self.frame_id

    def get_bridge_health(self):
        """Return the underlying bridge health snapshot for URL sources only.

        Native WSL/V4L2 cameras have no Windows camera bridge, so ``None``
        (no data) is truthful while a URL reader reports what its bridge
        measured at the sensor.
        """
        reader = getattr(self, "_reader", None)
        if reader is not None:
            return reader.get_bridge_health()
        return None

    def get_delivered_fps(self):
        """Return the bridge callback/delivery rate (Hz) for URL sources."""
        reader = getattr(self, "_reader", None)
        if reader is not None:
            return reader.get_delivered_fps()
        return None

    def get_transport_fps(self):
        """Return the MJPEG transport arrival rate (Hz) for URL sources."""
        reader = getattr(self, "_reader", None)
        if reader is not None:
            return reader.get_transport_fps()
        return None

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

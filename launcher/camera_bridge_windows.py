import argparse
import hashlib
import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import cv2
import numpy as np

# A camera can return a short burst of frames left in a driver buffer and then
# stop producing new ones.  Startup only needs to establish that MSMF is
# actively delivering frames; the actual rate belongs in runtime/recording
# telemetry once a full measurement window is available.
CAPTURE_RATE_WINDOW_SECONDS = 1.0
CAPTURE_RATE_MIN_SAMPLE_SECONDS = 0.9
CAPTURE_RATE_STARTUP_SECONDS = 1.0
CAPTURE_RATE_MAX_LAST_FRAME_AGE_SECONDS = 0.5
CAPTURE_ACTIVE_MIN_FRAMES = 3
CAPTURE_ACTIVE_MIN_SAMPLE_SECONDS = 0.1


class _UnavailableCapture:
    """Minimal closed capture used only when a non-Windows cv2 stub is imported."""

    def isOpened(self):
        return False

    def release(self):
        return None


def _ensure_capture_api():
    """Keep Windows-only modules importable under minimal OpenCV test builds.

    Some WSL OpenCV packages expose image helpers but omit the Windows capture
    constants and ``VideoCapture`` entirely.  They cannot capture Windows
    cameras, but the launcher must remain testable there.  A normal Windows
    OpenCV build already provides every one of these values unchanged.
    """
    constants = {
        "CAP_MSMF": 1400,
        "CAP_ANY": 0,
        "CAP_PROP_FRAME_WIDTH": 3,
        "CAP_PROP_FRAME_HEIGHT": 4,
        "CAP_PROP_FPS": 5,
        "CAP_PROP_FOURCC": 6,
        "CAP_PROP_BUFFERSIZE": 38,
        "IMWRITE_JPEG_QUALITY": 1,
    }
    for name, value in constants.items():
        if not hasattr(cv2, name):
            setattr(cv2, name, value)
    if not callable(getattr(cv2, "VideoCapture", None)):
        cv2.VideoCapture = lambda *_args, **_kwargs: _UnavailableCapture()
    if not callable(getattr(cv2, "VideoWriter_fourcc", None)):
        cv2.VideoWriter_fourcc = lambda *_args: 0


_ensure_capture_api()


def format_fourcc(fourcc_value):
    """Return a log-safe FourCC description from an OpenCV property value."""
    try:
        fourcc_int = int(fourcc_value or 0)
    except (TypeError, ValueError, OverflowError):
        return "unknown"

    text = "".join(chr((fourcc_int >> 8 * i) & 0xFF) for i in range(4))
    if all(" " <= char <= "~" for char in text):
        return text
    return f"0x{fourcc_int & 0xFFFFFFFF:08X}"


def consume_token_file(token_file):
    """Read and immediately remove the launcher's short-lived token handoff."""
    path = Path(token_file)
    try:
        token = path.read_text(encoding="utf-8").strip()
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    if len(token) < 24:
        raise RuntimeError("Camera service token is invalid")
    return token


def frame_content_fingerprint(frame):
    """Return a small, stable fingerprint for visually distinct raw frames.

    Drivers that duplicate a camera exposure generally return the exact same
    raw image. Hash the complete contiguous image before JPEG encoding so a
    repeated MSMF callback neither consumes encoder/HTTP work nor advances the
    camera's frame id. Callers confirm any matching digest with ``array_equal``
    before suppressing a frame, so a hash collision cannot hide real content.
    """
    try:
        array = np.ascontiguousarray(frame)
        return hashlib.blake2b(array, digest_size=16).digest()
    except (AttributeError, IndexError, TypeError, ValueError):
        return None


class CameraState:
    def __init__(
        self,
        index,
        width,
        height,
        fps,
        jpeg_quality,
        backend="auto",
        capture_target_fps=None,
        device_vidpid=None,
        powerline_hz=None,
    ):
        self.index = int(index)
        self.width = int(width)
        self.height = int(height)
        self.fps = int(fps)
        self.capture_target_fps = int(capture_target_fps or fps)
        self.jpeg_quality = int(jpeg_quality)
        self.backend = str(backend or "auto").lower()
        self.device_vidpid = str(device_vidpid or "").strip()
        self.powerline_hz = int(powerline_hz or 0)

        self.lock = threading.Lock()
        self.frame_available = threading.Condition(self.lock)
        self.latest_jpeg = None
        self.latest_ok = False
        self.running = True
        self.frame_count = 0
        self.error = ""
        self.open_attempts = 0
        self.backend_name = ""
        self.actual_width = 0
        self.actual_height = 0
        self.actual_fps = 0.0
        started_at = time.perf_counter()
        # The delivery history proves the camera callback is live.  Keep it
        # separate from content history: an unmoving scene can be connected
        # and valid while having no new visual information to report.
        self._published_measurement_started_at = started_at
        self._delivery_frame_times = deque()
        self._content_frame_times = deque()
        self._last_delivered_frame_at = None
        self._last_content_fingerprint = None
        self._last_content_frame = None
        self.actual_fourcc = ""
        self.exposure_priority = {
            "requested": False,
            "supported": None,
            "applied": False,
            "value": None,
            "message": "Windows automatic exposure retained",
        }
        self.powerline_frequency = {
            "requested_hz": self.powerline_hz or None,
            "supported": None,
            "applied": False,
            "value": None,
        }
        self.config_version = 0

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _reset_capture_measurement(self):
        """Start an FPS window after camera negotiation and warmup complete."""
        with self.lock:
            self._published_measurement_started_at = time.perf_counter()
            self._delivery_frame_times.clear()
            self._content_frame_times.clear()
            self._last_delivered_frame_at = None
            self._last_content_fingerprint = None
            self._last_content_frame = None

    def _capture_health_unlocked(self, now):
        """Return active-stream and measured-rate state under ``self.lock``.

        ``CAP_PROP_FPS`` only says what MSMF negotiated.  It does not prove
        that the bridge is receiving frames at that rate.  Likewise, a count
        of early warm-up frames can be stale by the time a dataset is started.
        Delivery timestamps establish that the source is still connected;
        only distinct raw-content timestamps establish the reported FPS.
        The delivered rate is returned alongside as pure diagnosis.
        """
        started_for = max(0.0, now - self._published_measurement_started_at)
        cutoff = now - CAPTURE_RATE_WINDOW_SECONDS
        while self._delivery_frame_times and self._delivery_frame_times[0] < cutoff:
            self._delivery_frame_times.popleft()
        while self._content_frame_times and self._content_frame_times[0] < cutoff:
            self._content_frame_times.popleft()

        if not self._delivery_frame_times:
            last_frame_age = (
                None
                if self._last_delivered_frame_at is None
                else max(0.0, now - self._last_delivered_frame_at)
            )
            return 0.0, 0.0, started_for, False, False, last_frame_age

        last_frame_age = max(0.0, now - self._delivery_frame_times[-1])
        delivery_span = self._delivery_frame_times[-1] - self._delivery_frame_times[0]
        stream_active = (
            len(self._delivery_frame_times) >= CAPTURE_ACTIVE_MIN_FRAMES
            and delivery_span >= CAPTURE_ACTIVE_MIN_SAMPLE_SECONDS
            and last_frame_age <= CAPTURE_RATE_MAX_LAST_FRAME_AGE_SECONDS
        )
        rate_measured = (
            stream_active
            and started_for >= CAPTURE_RATE_STARTUP_SECONDS
        )

        # Delivered rate: the same 1.0 s sliding-window math as the content
        # rate, but over every frame the capture/converter pipeline produced,
        # before the exact-duplicate gate.  delivered ~= distinct means the
        # sensor delivers mostly fresh frames at that rate; delivered >>
        # distinct means the driver repeats frames; low delivered with a high
        # negotiated actual_fps means an upstream delivery limit.  This
        # discriminates sensor limit vs converter starvation vs
        # dedup-over-suppression without new hardware.
        delivered_fps = 0.0
        if (
            rate_measured
            and len(self._delivery_frame_times) >= 2
            and delivery_span >= CAPTURE_RATE_MIN_SAMPLE_SECONDS
        ):
            delivered_fps = (len(self._delivery_frame_times) - 1) / delivery_span

        if not rate_measured:
            return (
                0.0,
                delivered_fps,
                started_for,
                stream_active,
                False,
                last_frame_age,
            )

        if len(self._content_frame_times) < 2:
            return (
                0.0,
                delivered_fps,
                started_for,
                stream_active,
                True,
                last_frame_age,
            )

        content_span = self._content_frame_times[-1] - self._content_frame_times[0]
        if content_span < CAPTURE_RATE_MIN_SAMPLE_SECONDS:
            return (
                0.0,
                delivered_fps,
                started_for,
                stream_active,
                False,
                last_frame_age,
            )

        # This is the rate of new visual content. It intentionally excludes
        # duplicate MSMF callbacks and is the only FPS emitted by the bridge.
        return (
            (len(self._content_frame_times) - 1) / content_span,
            delivered_fps,
            started_for,
            stream_active,
            True,
            last_frame_age,
        )

    def health_snapshot(self):
        """Return all health fields from one coherent camera-state snapshot."""
        with self.lock:
            now = time.perf_counter()
            (
                capture_fps,
                delivered_fps,
                measurement_seconds,
                stream_active,
                measurement_ready,
                last_frame_age,
            ) = (
                self._capture_health_unlocked(now)
            )
            # ``latest_ok`` means the last read worked.  A stale last read is
            # not a healthy live camera, even if it still has a JPEG cached.
            # A bridge may start as soon as it has recent, repeated delivery;
            # the full one-second rate is reported later instead of delaying
            # or rejecting a working camera during startup.
            ok = bool(self.latest_ok and stream_active)
            error = self.error
            if self.latest_ok and not stream_active:
                if last_frame_age is not None and (
                    last_frame_age > CAPTURE_RATE_MAX_LAST_FRAME_AGE_SECONDS
                ):
                    error = "Camera stream stalled after last camera callback"
                else:
                    error = "Waiting for recent camera callbacks"
            return {
                "ok": ok,
                "frames": self.frame_count,
                "error": error,
                "backend": self.backend_name,
                "width": self.width,
                "height": self.height,
                "fps_target": self.fps,
                "capture_fps_target": self.capture_target_fps,
                "jpeg_quality": self.jpeg_quality,
                "actual_width": self.actual_width,
                "actual_height": self.actual_height,
                "actual_fps": self.actual_fps,
                # Backward-compatible key; its value is explicitly distinct
                # visual-content FPS, never callback/delivery throughput.
                "capture_fps": capture_fps,
                # Diagnostic rate of every frame the pipeline delivered before
                # the exact-duplicate gate; never gates startup or recording.
                "delivered_fps": delivered_fps,
                "capture_measurement_seconds": measurement_seconds,
                "capture_measurement_ready": measurement_ready,
                "stream_active": stream_active,
                "last_frame_age_seconds": last_frame_age,
                "actual_fourcc": self.actual_fourcc,
                "exposure_priority": dict(self.exposure_priority),
                "powerline_frequency": dict(self.powerline_frequency),
                "open_attempts": self.open_attempts,
            }

    def _try_open_with_backend(self, backend_name, backend):
        cap = cv2.VideoCapture(self.index, backend)

        if not cap.isOpened():
            try:
                cap.release()
            except Exception:
                pass
            return None

        # Negotiate the requested media type first, then explicitly request
        # MJPG.  Keeping MJPG last makes the final requested format visible to
        # Media Foundation instead of accepting a raw fallback silently.
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        cap.set(cv2.CAP_PROP_FPS, self.capture_target_fps)
        try:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        except Exception:
            pass

        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass

        ok_frames = 0

        for _ in range(15):
            ok, frame = cap.read()

            if ok and frame is not None:
                ok_frames += 1

                if ok_frames >= 3:
                    self.backend_name = backend_name
                    self.actual_width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                    self.actual_height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                    self.actual_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)

                    self.actual_fourcc = format_fourcc(
                        cap.get(cv2.CAP_PROP_FOURCC)
                    )

                    # Log requested vs actual resolution
                    if self.actual_width != self.width or self.actual_height != self.height:
                        print(
                            f"[camera-bridge] Camera {self.index}: requested "
                            f"{self.width}x{self.height}@{self.capture_target_fps}, actual "
                            f"{self.actual_width}x{self.actual_height}@{self.actual_fps:.1f}. "
                            f"Frames will be resized to requested resolution."
                        )
                    else:
                        print(
                            f"[camera-bridge] Camera {self.index}: "
                            f"{self.width}x{self.height}@{self.capture_target_fps} OK"
                        )

                    return cap

            time.sleep(0.05)

        try:
            cap.release()
        except Exception:
            pass

        return None

    def _open_camera(self):
        backend_sets = {
            "msmf": [("MSMF", cv2.CAP_MSMF)],
            "any": [("ANY", cv2.CAP_ANY)],
            "auto": [
                ("MSMF", cv2.CAP_MSMF),
                ("ANY", cv2.CAP_ANY),
            ],
        }

        for backend_name, backend in backend_sets.get(self.backend, backend_sets["auto"]):
            cap = self._try_open_with_backend(backend_name, backend)

            if cap is not None:
                self._reset_capture_measurement()
                return cap

        return None

    def _accept_frame(self, frame):
        """Publish one decoded BGR image if it contains new visual content."""
        if frame.shape[1] != self.width or frame.shape[0] != self.height:
            frame = cv2.resize(frame, (self.width, self.height))
        now = time.perf_counter()
        fingerprint = frame_content_fingerprint(frame)
        with self.lock:
            self.latest_ok = True
            self._delivery_frame_times.append(now)
            self._last_delivered_frame_at = now
            duplicate = (
                fingerprint is not None
                and fingerprint == self._last_content_fingerprint
                and self._last_content_frame is not None
                and np.array_equal(self._last_content_frame, frame)
            )
            jpeg_quality = int(self.jpeg_quality)
        if duplicate:
            return
        ok_jpg, buf = cv2.imencode(
            ".jpg",
            frame,
            [int(cv2.IMWRITE_JPEG_QUALITY), jpeg_quality],
        )
        if not ok_jpg:
            return
        with self.frame_available:
            self._last_content_fingerprint = fingerprint
            self._last_content_frame = frame.copy()
            self.latest_jpeg = buf.tobytes()
            self.latest_ok = True
            self.frame_count += 1
            self._content_frame_times.append(time.perf_counter())
            self.error = ""
            self.frame_available.notify_all()

    def _loop_winrt(self):
        """Run the native Windows reader, falling back only when unavailable."""
        from windows_media_capture import run_media_capture, winrt_available

        if not self.device_vidpid or not winrt_available():
            raise RuntimeError("Windows MediaCapture dependencies or device identity unavailable")
        with self.lock:
            self.open_attempts += 1
            self.latest_ok = False
            self.error = f"Opening Windows MediaCapture device {self.device_vidpid}"

        def on_open(name, width, height, fps, subtype):
            with self.lock:
                self.backend_name = "WINRT"
                self.actual_width = width
                self.actual_height = height
                self.actual_fps = fps
                self.actual_fourcc = subtype
                self.error = ""
            self._reset_capture_measurement()
            print(
                f"[camera-bridge] {name}: native {width}x{height}@{fps:.1f} "
                f"{subtype}",
                flush=True,
            )

        def on_error(message):
            with self.lock:
                self.error = str(message)

        def on_powerline(status):
            with self.lock:
                self.powerline_frequency = dict(status)

        run_media_capture(
            device_vidpid=self.device_vidpid,
            width=self.width,
            height=self.height,
            powerline_hz=self.powerline_hz,
            running=lambda: self.running,
            on_open=on_open,
            on_frame=self._accept_frame,
            on_error=on_error,
            on_powerline=on_powerline,
        )

    def _loop(self):
        if self.backend == "winrt":
            try:
                self._loop_winrt()
                return
            except Exception as exc:
                with self.lock:
                    self.error = (
                        "Windows MediaCapture unavailable; falling back to MSMF: "
                        f"{type(exc).__name__}: {exc}"
                    )
                self.backend = "msmf"

        while self.running:
            with self.lock:
                local_version = self.config_version
                self.open_attempts += 1
                open_attempt = self.open_attempts
                self.latest_ok = False
                self.error = (
                    f"Opening Windows camera index {self.index} "
                    f"(attempt {open_attempt})"
                )

            cap = self._open_camera()

            if cap is None:
                with self.lock:
                    self.latest_ok = False
                    self.error = (
                        f"Could not open Windows camera index {self.index} "
                        f"after attempt {open_attempt}"
                    )
                time.sleep(0.25)
                continue

            while self.running:
                with self.lock:
                    if local_version != self.config_version:
                        break

                ok, frame = cap.read()

                if ok and frame is not None:
                    self._accept_frame(frame)
                else:
                    with self.lock:
                        self.latest_ok = False
                        self.error = "Camera read failed"

                    time.sleep(0.01)

            try:
                cap.release()
            except Exception:
                pass

    def snapshot(self):
        with self.lock:
            return (
                self.latest_jpeg,
                self.latest_ok,
                self.frame_count,
                self.error,
                self.backend_name,
                self.actual_width,
                self.actual_height,
                self.actual_fps,
                self.actual_fourcc,
            )

    def startup_attempts(self):
        """Return the number of bounded camera-open attempts so far."""
        with self.lock:
            return self.open_attempts

    def wait_for_frame(self, after_frame_count, timeout=1.0):
        """Wait for a capture newer than ``after_frame_count``."""
        with self.frame_available:
            self.frame_available.wait_for(
                lambda: not self.running or self.frame_count > after_frame_count,
                timeout=timeout,
            )
            return (
                self.latest_jpeg,
                self.latest_ok,
                self.frame_count,
                self.error,
                self.backend_name,
                self.actual_width,
                self.actual_height,
                self.actual_fps,
                self.actual_fourcc,
            )


def make_handler(state, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _authorized(self):
            qs = parse_qs(urlparse(self.path).query)
            return qs.get("token", [""])[0] == token

        def do_GET(self):
            parsed = urlparse(self.path)

            if not self._authorized():
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"Forbidden")
                return

            if parsed.path == "/health":
                body = json.dumps(state.health_snapshot()).encode("utf-8")

                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/shutdown":
                # Let the capture loop leave normally so MSMF releases the
                # device before a subsequent server launch.  TerminateProcess
                # can leave Windows Camera Frame Server wedged across restarts.
                with state.frame_available:
                    state.running = False
                    state.frame_available.notify_all()
                self.send_response(204)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            if parsed.path == "/video.mjpg":
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "multipart/x-mixed-replace; boundary=frame",
                )
                self.send_header("Cache-Control", "no-store")
                self.end_headers()

                last_sent_frame = -1
                while True:
                    jpg, ok, frames, _error, _backend, _actual_width, _actual_height, _actual_fps, _actual_fourcc = state.wait_for_frame(
                        last_sent_frame
                    )
                    if not state.running:
                        break

                    if ok and jpg is not None and frames > last_sent_frame:
                        try:
                            self.wfile.write(b"--frame\r\n")
                            self.wfile.write(b"Content-Type: image/jpeg\r\n")
                            self.wfile.write(
                                f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                            )
                            self.wfile.write(jpg)
                            self.wfile.write(b"\r\n")
                        except Exception:
                            break
                        last_sent_frame = frames

                return

            self.send_response(404)
            self.end_headers()

    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--height", type=int, default=480)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--capture-fps", type=int, default=None)
    parser.add_argument("--jpeg-quality", type=int, default=70)
    parser.add_argument("--backend", choices=["auto", "winrt", "msmf", "any"], default="auto")
    parser.add_argument("--device-vidpid", default="")
    parser.add_argument("--powerline-hz", type=int, choices=[0, 50, 60], default=0)

    args = parser.parse_args()
    token = consume_token_file(args.token_file)

    state = CameraState(
        args.index,
        args.width,
        args.height,
        args.fps,
        args.jpeg_quality,
        args.backend,
        args.capture_fps,
        args.device_vidpid,
        args.powerline_hz,
    )
    state.start()

    server = ThreadingHTTPServer(
        (args.host, args.port),
        make_handler(state, token),
    )

    print(
        f"CAMERA_BRIDGE_READY http://{args.host}:{args.port}/video.mjpg",
        flush=True,
    )

    try:
        server.serve_forever()
    finally:
        with state.frame_available:
            state.running = False
            state.frame_available.notify_all()
        server.server_close()


if __name__ == "__main__":
    main()

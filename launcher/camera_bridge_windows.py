import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import cv2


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
        raise RuntimeError("Camera Bridge token is invalid")
    return token


class CameraState:
    def __init__(
        self,
        index,
        width,
        height,
        fps,
        jpeg_quality,
        backend="auto",
        latency_overlay=False,
        capture_target_fps=None,
    ):
        self.index = int(index)
        self.width = int(width)
        self.height = int(height)
        self.fps = int(fps)
        self.capture_target_fps = int(capture_target_fps or fps)
        self.jpeg_quality = int(jpeg_quality)
        self.backend = str(backend or "auto").lower()
        self.latency_overlay = bool(latency_overlay)

        self.lock = threading.Lock()
        self.frame_available = threading.Condition(self.lock)
        self.latest_jpeg = None
        self.latest_ok = False
        self.running = True
        self.frame_count = 0
        self.error = ""
        self.backend_name = ""
        self.actual_width = 0
        self.actual_height = 0
        self.actual_fps = 0.0
        self.capture_fps = 0.0
        self._capture_window_start = time.perf_counter()
        self._capture_window_count = 0
        self.actual_fourcc = ""
        self.config_version = 0

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _try_open_with_backend(self, backend_name, backend):
        cap = cv2.VideoCapture(self.index, backend)

        if not cap.isOpened():
            try:
                cap.release()
            except Exception:
                pass
            return None

        # DirectShow can silently replace FOURCC when size/FPS changes. Match
        # LeRobot's Windows ordering and enforce MJPG after those properties.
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

                    fourcc_int = int(cap.get(cv2.CAP_PROP_FOURCC) or 0)
                    self.actual_fourcc = "".join(
                        chr((fourcc_int >> 8 * i) & 0xFF) for i in range(4)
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
            "dshow": [("DSHOW", cv2.CAP_DSHOW)],
            "msmf": [("MSMF", cv2.CAP_MSMF)],
            "any": [("ANY", cv2.CAP_ANY)],
            "auto": [
                ("DSHOW", cv2.CAP_DSHOW),
                ("MSMF", cv2.CAP_MSMF),
                ("ANY", cv2.CAP_ANY),
            ],
        }

        for backend_name, backend in backend_sets.get(self.backend, backend_sets["auto"]):
            cap = self._try_open_with_backend(backend_name, backend)

            if cap is not None:
                return cap

        return None

    def _draw_latency_overlay(self, frame):
        try:
            now_text = time.strftime("%H:%M:%S") + f".{int((time.time() % 1) * 1000):03d}"
            line1 = f"BRIDGE {now_text}"
            line2 = f"{self.width}x{self.height}@{self.fps} Q{self.jpeg_quality}"

            h, w = frame.shape[:2]
            scale = max(0.6, min(1.2, w / 1280.0))
            thickness = max(1, int(round(scale * 2)))
            x = 12
            y1 = 32
            y2 = 62

            # Draw black outline then bright text for readability.
            for dx, dy in [(-2, 0), (2, 0), (0, -2), (0, 2)]:
                cv2.putText(frame, line1, (x + dx, y1 + dy), cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), thickness + 2, cv2.LINE_AA)
                cv2.putText(frame, line2, (x + dx, y2 + dy), cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), thickness + 2, cv2.LINE_AA)

            cv2.putText(frame, line1, (x, y1), cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 255, 255), thickness, cv2.LINE_AA)
            cv2.putText(frame, line2, (x, y2), cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 255, 255), thickness, cv2.LINE_AA)
        except Exception:
            pass

        return frame

    def _loop(self):
        while self.running:
            with self.lock:
                local_version = self.config_version

            cap = self._open_camera()

            if cap is None:
                with self.lock:
                    self.latest_ok = False
                    self.error = f"Could not open Windows camera index {self.index}"
                time.sleep(0.25)
                continue

            publish_period = 1.0 / max(1, self.fps)
            next_publish_at = time.perf_counter()
            while self.running:
                with self.lock:
                    if local_version != self.config_version:
                        break
                    jpeg_quality = int(self.jpeg_quality)

                ok, frame = cap.read()

                if ok and frame is not None:
                    now = time.perf_counter()
                    self._capture_window_count += 1
                    capture_elapsed = now - self._capture_window_start
                    if capture_elapsed >= 1.0:
                        measured_fps = self._capture_window_count / capture_elapsed
                        self.capture_fps = (
                            measured_fps
                            if self.capture_fps <= 0
                            else self.capture_fps * 0.8 + measured_fps * 0.2
                        )
                        self._capture_window_start = now
                        self._capture_window_count = 0

                    # Capture with headroom, but only encode/publish the freshest
                    # frame at the dataset rate. Advancing a deadline instead of
                    # sleeping keeps 30 FPS output stable with a ~50 FPS source.
                    if now < next_publish_at:
                        continue
                    next_publish_at += publish_period
                    if next_publish_at < now - publish_period:
                        next_publish_at = now + publish_period

                    with self.lock:
                        latency_overlay = bool(getattr(self, "latency_overlay", False))

                    if latency_overlay:
                        frame = self._draw_latency_overlay(frame)

                    # Resize to requested resolution if camera delivered a different size
                    if frame.shape[1] != self.width or frame.shape[0] != self.height:
                        frame = cv2.resize(frame, (self.width, self.height))
                    ok_jpg, buf = cv2.imencode(
                        ".jpg",
                        frame,
                        [int(cv2.IMWRITE_JPEG_QUALITY), jpeg_quality],
                    )

                    if ok_jpg:
                        with self.frame_available:
                            self.latest_jpeg = buf.tobytes()
                            self.latest_ok = True
                            self.frame_count += 1
                            self.error = ""
                            self.frame_available.notify_all()
                else:
                    with self.lock:
                        self.latest_ok = False
                        self.error = "Camera read failed"

                    time.sleep(0.01)

            try:
                cap.release()
            except Exception:
                pass

    def reconfigure(self, width=None, height=None, fps=None, jpeg_quality=None, backend=None, latency_overlay=None):
        with self.lock:
            if width is not None:
                self.width = int(width)
            if height is not None:
                self.height = int(height)
            if fps is not None:
                self.fps = max(1, min(60, int(fps)))
            if jpeg_quality is not None:
                self.jpeg_quality = max(10, min(95, int(jpeg_quality)))
            if backend is not None:
                self.backend = str(backend or self.backend).lower()
            if latency_overlay is not None:
                self.latency_overlay = str(latency_overlay).lower() in ("1", "true", "yes", "on")

            self.latest_jpeg = None
            self.latest_ok = False
            self.error = "Reconfiguring camera"
            self.actual_width = 0
            self.actual_height = 0
            self.actual_fps = 0.0
            self.capture_fps = 0.0
            self._capture_window_start = time.perf_counter()
            self._capture_window_count = 0
            self.actual_fourcc = ""
            self.config_version += 1

            return {
                "ok": True,
                "width": self.width,
                "height": self.height,
                "fps_target": self.fps,
                "jpeg_quality": self.jpeg_quality,
                "backend": self.backend,
                "latency_overlay": self.latency_overlay,
                "config_version": self.config_version,
            }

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

            if parsed.path == "/set":
                qs = parse_qs(parsed.query)

                try:
                    info = state.reconfigure(
                        width=qs.get("width", [None])[0],
                        height=qs.get("height", [None])[0],
                        fps=qs.get("fps", [None])[0],
                        jpeg_quality=qs.get("jpeg_quality", [None])[0],
                        backend=qs.get("backend", [None])[0],
                        latency_overlay=qs.get("latency_overlay", [None])[0],
                    )
                    body = json.dumps(info).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as e:
                    body = json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)

                return

            if parsed.path == "/health":
                _jpg, ok, frames, error, backend, actual_width, actual_height, actual_fps, actual_fourcc = state.snapshot()

                body = json.dumps(
                    {
                        "ok": ok,
                        "frames": frames,
                        "error": error,
                        "backend": backend,
                        "width": state.width,
                        "height": state.height,
                        "fps_target": state.fps,
                        "capture_fps_target": state.capture_target_fps,
                        "jpeg_quality": state.jpeg_quality,
                        "latency_overlay": state.latency_overlay,
                        "actual_width": actual_width,
                        "actual_height": actual_height,
                        "actual_fps": actual_fps,
                        "capture_fps": state.capture_fps,
                        "actual_fourcc": actual_fourcc,
                    }
                ).encode("utf-8")

                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/snapshot.jpg":
                jpg, ok, _frames, _error, _backend, _actual_width, _actual_height, _actual_fps, _actual_fourcc = state.snapshot()

                if not ok or jpg is None:
                    self.send_response(503)
                    self.end_headers()
                    return

                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(jpg)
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
    parser.add_argument("--capture-fps", type=int, default=60)
    parser.add_argument("--jpeg-quality", type=int, default=70)
    parser.add_argument("--backend", choices=["auto", "dshow", "msmf", "any"], default="auto")
    parser.add_argument("--latency-overlay", action="store_true")

    args = parser.parse_args()
    token = consume_token_file(args.token_file)

    state = CameraState(
        args.index,
        args.width,
        args.height,
        args.fps,
        args.jpeg_quality,
        args.backend,
        args.latency_overlay,
        args.capture_fps,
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

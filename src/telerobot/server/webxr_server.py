import asyncio
from collections import deque
import ipaddress
import logging
import math
import os
import re
import ssl
import json
import tempfile
import threading
import time
import socket
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

import cv2
import numpy as np
from aiortc import RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from aiohttp import web
from aiohttp_cors import setup as cors_setup, ResourceOptions
import av

from telerobot import PACKAGE_DIR
from telerobot.logger import log_message


WEBXR_STARTUP_TIMEOUT_SECONDS = 10.0
D1B_UPLOAD_MAX_BYTES = 24 * 1024 * 1024
D1B_UPLOAD_MAX_RECORDS = 16384
D1B_RUNTIME_DIR = Path(__file__).resolve().parents[3] / "_runtime"


@web.middleware
async def _no_cache_bundles_middleware(request, handler):
    """Force revalidation of versioned /js/ bundles.

    The shell (index.html) carries its own ``Cache-Control: no-cache``
    header (see ``WebXRServer.index``); this hook covers the ``/js/``
    static responses so a new ``?v=`` tag is always revalidated and a
    headset never runs a stale cached bundle.
    """
    response = await handler(request)
    if request.path.startswith("/js/"):
        response.headers["Cache-Control"] = "no-cache"
    return response

def get_local_ip():
    configured = os.environ.get("TELEROBOT_LAN_IP", "").strip()
    if configured:
        try:
            address = ipaddress.ip_address(configured)
            if address.version == 4 and not address.is_unspecified:
                return str(address)
        except ValueError:
            pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "0.0.0.0"


def _reject_nonstandard_json_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


D3B_MAX_RAW_INTERVALS = 8192
D3B_MAX_ADMITTED_INTERVALS = 4096
D3B_MAX_FRAME_RATE_SAMPLES = 512
D3B_MAX_PROBES = 256
_D3B_TOP_KEYS = {"raw", "admitted", "same_frame", "frame_rate", "probes", "probe_summary"}
_D3B_PROBE_KEYS = {"probe_id", "t1_ms", "t2_ns", "t3_ns", "t4_ms", "rtt_ms", "offset_ms"}
_D3B_SUMMARY_KEYS = {"n", "rtt_min_ms", "rtt_median_ms", "rtt_p95_ms",
                     "offset_median_ms", "offset_min_ms", "offset_max_ms"}


def _d3b_is_finite_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _validate_d1b_d3_section(d3) -> None:
    """Structurally validate the optional D3 capture section (bounded lists, finite numbers)."""
    if not isinstance(d3, dict) or not set(d3) <= _D3B_TOP_KEYS:
        raise ValueError("invalid D1 capture d3 section")
    if "raw" in d3:
        raw = d3["raw"]
        if (
            not isinstance(raw, dict)
            or set(raw) != {"count", "intervals_ms"}
            or type(raw.get("count")) is not int
            or raw["count"] < 0
            or not isinstance(raw.get("intervals_ms"), list)
            or len(raw["intervals_ms"]) > D3B_MAX_RAW_INTERVALS
            or any(not _d3b_is_finite_number(item) for item in raw["intervals_ms"])
        ):
            raise ValueError("invalid D1 capture d3.raw section")
    if "admitted" in d3:
        admitted = d3["admitted"]
        if not isinstance(admitted, dict) or not set(admitted) <= {"left", "right"}:
            raise ValueError("invalid D1 capture d3.admitted section")
        for hand in ("left", "right"):
            if hand not in admitted:
                continue
            entry = admitted[hand]
            if (
                not isinstance(entry, dict)
                or set(entry) != {"count", "intervals_ms"}
                or type(entry.get("count")) is not int
                or entry["count"] < 0
                or not isinstance(entry.get("intervals_ms"), list)
                or len(entry["intervals_ms"]) > D3B_MAX_ADMITTED_INTERVALS
                or any(not _d3b_is_finite_number(item) for item in entry["intervals_ms"])
            ):
                raise ValueError(f"invalid D1 capture d3.admitted.{hand} section")
    if "same_frame" in d3:
        same_frame = d3["same_frame"]
        if (
            not isinstance(same_frame, dict)
            or set(same_frame) != {"send_count", "same_frame_sends"}
            or type(same_frame.get("send_count")) is not int
            or same_frame["send_count"] < 0
            or type(same_frame.get("same_frame_sends")) is not int
            or same_frame["same_frame_sends"] < 0
        ):
            raise ValueError("invalid D1 capture d3.same_frame section")
    if "frame_rate" in d3:
        frame_rate = d3["frame_rate"]
        if not isinstance(frame_rate, list) or len(frame_rate) > D3B_MAX_FRAME_RATE_SAMPLES:
            raise ValueError("invalid D1 capture d3.frame_rate section")
        for entry in frame_rate:
            if (
                not isinstance(entry, dict)
                or set(entry) != {"t_ms", "frame_rate"}
                or not _d3b_is_finite_number(entry.get("t_ms"))
                or (
                    entry.get("frame_rate") is not None
                    and not _d3b_is_finite_number(entry.get("frame_rate"))
                )
            ):
                raise ValueError("invalid D1 capture d3.frame_rate entry")
    if "probes" in d3:
        probes = d3["probes"]
        if not isinstance(probes, list) or len(probes) > D3B_MAX_PROBES:
            raise ValueError("invalid D1 capture d3.probes section")
        for entry in probes:
            if not isinstance(entry, dict) or set(entry) != _D3B_PROBE_KEYS:
                raise ValueError("invalid D1 capture d3.probes entry")
            probe_id = entry.get("probe_id")
            if not isinstance(probe_id, str) or not 1 <= len(probe_id) <= 64:
                raise ValueError("invalid D1 capture d3.probes entry")
            if (
                not _d3b_is_finite_number(entry.get("t1_ms"))
                or type(entry.get("t2_ns")) is not int
                or type(entry.get("t3_ns")) is not int
                or not _d3b_is_finite_number(entry.get("t4_ms"))
                or not _d3b_is_finite_number(entry.get("rtt_ms"))
                or not _d3b_is_finite_number(entry.get("offset_ms"))
            ):
                raise ValueError("invalid D1 capture d3.probes entry")
    if "probe_summary" in d3:
        summary = d3["probe_summary"]
        if (
            not isinstance(summary, dict)
            or set(summary) != _D3B_SUMMARY_KEYS
            or type(summary.get("n")) is not int
            or summary["n"] < 0
            or any(
                not _d3b_is_finite_number(summary.get(key))
                for key in _D3B_SUMMARY_KEYS - {"n"}
            )
        ):
            raise ValueError("invalid D1 capture d3.probe_summary section")


def _serialize_d1b_capture(body: bytes) -> str:
    payload = json.loads(body.decode("utf-8"), parse_constant=_reject_nonstandard_json_constant)
    if (
        not isinstance(payload, dict)
        or set(payload) not in ({"schema", "version", "records"}, {"schema", "version", "records", "d3"})
        or payload.get("schema") != "teleop_d1b_browser"
        or type(payload.get("version")) is not int
        or payload.get("version") != 1
        or not isinstance(payload.get("records"), list)
        or len(payload["records"]) > D1B_UPLOAD_MAX_RECORDS
        or any(not isinstance(record, dict) for record in payload["records"])
    ):
        raise ValueError("expected a teleop browser capture with a records list")
    if "d3" in payload:
        _validate_d1b_d3_section(payload["d3"])
    return json.dumps(payload, allow_nan=False, separators=(",", ":"))


def _write_d1b_capture(serialized: str, runtime_dir: Path) -> str:
    runtime_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    filename = f"teleop_trace_browser_{stamp}_{uuid.uuid4().hex[:8]}.json"
    destination = runtime_dir / filename
    temp_path = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=".d1b-browser-", suffix=".tmp", dir=runtime_dir)
        temp_path = Path(temp_name)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as capture_file:
            capture_file.write(serialized)
            capture_file.flush()
            os.fsync(capture_file.fileno())
        os.replace(temp_path, destination)
        temp_path = None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return filename

class CameraFrameSource:
    """Thread-safe latest frame shared by disposable WebRTC tracks."""

    def __init__(self, camera_name: str):
        self.camera_name = camera_name
        self.current_frame: Optional[np.ndarray] = None
        self.frame_lock = threading.Lock()
        
    def update_frame(self, frame: np.ndarray):
        """Store a normalized RGB uint8 frame for WebRTC.

        OpenCV/USB camera frames are commonly BGR. WebRTC output below uses
        av.VideoFrame.from_ndarray(..., format="rgb24"), so normalize here.
        """
        normalized = None

        if frame is not None:
            try:
                arr = np.asarray(frame)

                if arr.ndim == 2:
                    arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2RGB)
                elif arr.ndim == 3 and arr.shape[2] == 4:
                    arr = cv2.cvtColor(arr, cv2.COLOR_BGRA2RGB)
                elif arr.ndim == 3 and arr.shape[2] == 3:
                    arr = cv2.cvtColor(arr, cv2.COLOR_BGR2RGB)
                else:
                    arr = None

                if arr is not None:
                    if arr.dtype != np.uint8:
                        arr = np.clip(arr, 0, 255).astype(np.uint8)

                    normalized = np.ascontiguousarray(arr)

            except Exception:
                normalized = None

        with self.frame_lock:
            self.current_frame = normalized

    def latest(self) -> Optional[np.ndarray]:
        with self.frame_lock:
            return self.current_frame


class CameraStreamTrack(VideoStreamTrack):
    """One peer-owned track reading from a persistent camera frame source."""

    def __init__(self, source: CameraFrameSource):
        super().__init__()
        self.source = source
        self.camera_name = source.camera_name
    
    async def recv(self):
        pts, time_base = await self.next_timestamp()
        
        rgb_frame = self.source.latest()
        if rgb_frame is None:
            rgb_frame = np.zeros((480, 640, 3), dtype=np.uint8)
                
        frame = av.VideoFrame.from_ndarray(rgb_frame, format="rgb24")
        frame.pts = pts
        frame.time_base = time_base
        
        return frame

class WebXRServer:
    async def health_check(self, request):
        return web.json_response({"status": "ok", "cameras": list(self.camera_tracks.keys())})

    def __init__(self, host: str = "0.0.0.0", port: int = 8765, ssl_context=None,
                 dataset_configured: bool = False, action_secret: str | None = None,
                 inference_only: bool = False):
        self.host = host
        self.port = port
        self.ssl_context = ssl_context
        self.dataset_configured = dataset_configured
        self.action_secret = action_secret
        self.inference_only = bool(inference_only)
        self.app = web.Application()
        self.pcs: set = set()
        self.camera_tracks: Dict[str, CameraFrameSource] = {}
        self.terminal_lines = deque(maxlen=500)
        self.terminal_revision = 0
        self.terminal_last_progress = False
        # ``setup_webxr_server`` starts this server in a background thread, but
        # callers must not report it as ready until aiohttp has actually bound
        # the listening socket.  Keep the cross-thread startup state here.
        self._startup_event = threading.Event()
        self._startup_error: Optional[BaseException] = None
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._shutdown_event: Optional[asyncio.Event] = None
        self._runner: Optional[web.AppRunner] = None
        self._stop_requested = threading.Event()
        
        cors = cors_setup(self.app, defaults={
            "*": ResourceOptions(
                    allow_credentials=True,
                    expose_headers="*",
                    allow_headers="*",
                )
        })
        
        self.app.middlewares.append(_no_cache_bundles_middleware)

        self.app.router.add_get("/", self.index)
        self.app.router.add_post("/offer", self.offer)
        self.app.router.add_get("/cameras", self.get_cameras)
        self.app.router.add_get("/health", self.health_check)
        self.app.router.add_get("/api/control-terminal", self.get_control_terminal)
        self.app.router.add_post("/api/control-terminal", self.update_control_terminal)
        self.app.router.add_post("/api/d1b/capture", self.save_d1b_capture)
        self.app.router.add_get("/favicon.ico", self.favicon)
        
        web_ui_path = PACKAGE_DIR / "web_ui"
        if web_ui_path.exists():
            self.app.router.add_static("/js/", web_ui_path / "js", name="js")
        
        for route in list(self.app.router.routes()):
            cors.add(route)
            
        if os.getenv("TELEROBOT_DEBUG", "0") == "1":
            logging.basicConfig(level=logging.INFO)
        self.logger = logging.getLogger(__name__)
        
    def add_camera(self, camera_name: str):
        self.camera_tracks[camera_name] = CameraFrameSource(camera_name)
        self.logger.info(f"Added camera: {camera_name}")
    
    def update_camera_frame(self, camera_name: str, frame: np.ndarray):
        if camera_name in self.camera_tracks:
            self.camera_tracks[camera_name].update_frame(frame)
        else:
            self.logger.warning(f"Camera frame received for unknown camera: {camera_name}")
    
    async def index(self, request):
        html_path = PACKAGE_DIR / 'web_ui' / 'index.html'
        
        try:
            with open(html_path, 'r', encoding='utf-8') as f:
                html_content = f.read()
            config_script = (
                f'<script>window.telerobotConfig = '
                f'{{ "datasetConfigured": {str(self.dataset_configured).lower()}, '
                f'"d1bDiagnosticsEnabled": {str(os.getenv("TELEROBOT_D1B_DIAGNOSTICS", "0") == "1").lower()} }};</script>\n'
            )
            html_content = re.sub(
                r'<script src="js/websocket-manager\.js(\?[^"]*)?"></script>',
                config_script + r'    <script src="js/websocket-manager.js\1"></script>',
                html_content,
            )
            # Always revalidate the shell so the browser sees new ?v= bundle
            # tags instead of serving a heuristically cached index.html.
            response = web.Response(text=html_content, content_type='text/html')
            response.headers["Cache-Control"] = "no-cache"
            return response
        except FileNotFoundError:
            return web.Response(
                text="<h1>Error: web-ui/index.html not found</h1>", 
                content_type='text/html',
                status=404
            )
    
    async def favicon(self, request):
        return web.Response(status=204)

    async def get_cameras(self, request):
        return web.json_response(list(self.camera_tracks.keys()))

    async def get_control_terminal(self, request):
        response = web.json_response({
            "revision": self.terminal_revision,
            "lines": list(self.terminal_lines),
        })
        response.headers["Cache-Control"] = "no-store"
        return response

    async def update_control_terminal(self, request):
        """Accept launcher-filtered log updates; browsers only receive them."""
        supplied = request.headers.get("X-Telerobot-Action-Secret", "")
        if not self.action_secret or not secrets.compare_digest(
            supplied, self.action_secret
        ):
            raise web.HTTPUnauthorized()

        data = await request.json()
        snapshot = data.get("snapshot")
        if isinstance(snapshot, str):
            self.terminal_lines.clear()
            for line in snapshot.splitlines()[-500:]:
                self.terminal_lines.append(line[:2000])
            last = self.terminal_lines[-1] if self.terminal_lines else ""
            self.terminal_last_progress = "loop" in last[:20].lower()

        lines = data.get("lines", [])
        if not isinstance(lines, list):
            raise web.HTTPBadRequest(text="lines must be a list")
        for value in lines[:200]:
            if not isinstance(value, str):
                continue
            line = value.strip("\r\n")[:2000]
            if not line:
                continue
            is_progress = "loop" in line[:20].lower()
            if self.terminal_last_progress and is_progress and self.terminal_lines:
                self.terminal_lines[-1] = line
            else:
                self.terminal_lines.append(line)
            self.terminal_last_progress = is_progress

        self.terminal_revision += 1
        return web.json_response({"ok": True, "revision": self.terminal_revision})

    async def save_d1b_capture(self, request):
        """Accept a bounded browser diagnostic snapshot only in D1 mode."""
        if os.getenv("TELEROBOT_D1B_DIAGNOSTICS", "0") != "1":
            return web.json_response(
                {"ok": False, "error": "Teleop Trace is disabled"}, status=404
            )
        if request.content_type != "application/json":
            return web.json_response(
                {"ok": False, "error": "Content-Type must be application/json"}, status=415
            )
        if request.content_length is not None and request.content_length > D1B_UPLOAD_MAX_BYTES:
            return web.json_response(
                {"ok": False, "error": "Capture exceeds the server upload size limit"},
                status=413,
            )

        body = bytearray()
        async for chunk in request.content.iter_chunked(64 * 1024):
            body.extend(chunk)
            if len(body) > D1B_UPLOAD_MAX_BYTES:
                return web.json_response(
                    {"ok": False, "error": "Capture exceeds the server upload size limit"},
                    status=413,
                )
        try:
            serialized = await asyncio.to_thread(_serialize_d1b_capture, bytes(body))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
            return web.json_response(
                {"ok": False, "error": f"Invalid teleop capture: {str(exc)[:160]}"},
                status=400,
            )

        try:
            filename = await asyncio.to_thread(_write_d1b_capture, serialized, D1B_RUNTIME_DIR)
        except OSError:
            return web.json_response(
                {"ok": False, "error": "Could not save capture on the TeLeRobot PC"},
                status=500,
            )
        return web.json_response({"ok": True, "filename": filename})
    
    async def wait_for_ice_gathering_complete(self, pc, timeout: float = 5.0):
        if pc.iceGatheringState == "complete":
            return

        done = asyncio.Event()

        @pc.on("icegatheringstatechange")
        async def on_icegatheringstatechange():
            if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                self.logger.info(f"ICE gathering state: {pc.iceGatheringState}")
            if pc.iceGatheringState == "complete":
                done.set()

        try:
            await asyncio.wait_for(done.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self.logger.warning("ICE gathering wait timed out; continuing with current candidates.")

    async def offer(self, request):
        params = await request.json()
        camera_name = params.get('camera', 'default')
        
        offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])
        
        pc = RTCPeerConnection()
        self.pcs.add(pc)
        
        @pc.on("connectionstatechange")
        async def on_connectionstatechange():
            if pc.connectionState == "connected":
                print(f"✅ WebRTC camera connected: {camera_name}", flush=True)
            elif pc.connectionState == "failed":
                print(f"⚠️ WebRTC camera failed: {camera_name}", flush=True)
            elif os.getenv("TELEROBOT_DEBUG", "0") == "1":
                self.logger.info(f"Connection state for {camera_name}: {pc.connectionState}")
            if pc.connectionState == "failed":
                await pc.close()
            if pc.connectionState in {"failed", "closed"}:
                self.pcs.discard(pc)
        
        if camera_name in self.camera_tracks:
            # A MediaStreamTrack is single-peer lifecycle state. Reusing one
            # here meant closing a refreshed browser peer ended the camera for
            # every future peer. Each offer gets a disposable track while the
            # frame source remains shared and alive.
            pc.addTrack(CameraStreamTrack(self.camera_tracks[camera_name]))
        
        await pc.setRemoteDescription(offer)
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        # This app does not implement trickle ICE, so wait until candidates are in the SDP.
        await self.wait_for_ice_gathering_complete(pc)

        if os.getenv("TELEROBOT_DEBUG", "0") == "1":
            self.logger.info(f"Returning WebRTC answer for {camera_name}; ICE gathering={pc.iceGatheringState}")
        
        return web.json_response({
            "sdp": pc.localDescription.sdp,
            "type": pc.localDescription.type
        })
    
    async def start_server(self):
        @web.middleware
        async def logging_middleware(request, handler):
            if self.inference_only and request.remote not in {"127.0.0.1", "::1"}:
                return web.Response(
                    status=503,
                    text="WebXR is disabled while autonomous inference is active.",
                )
            start_time = time.time()
            try:
                if request.path != "/api/control-terminal":
                    self.logger.info(f"Incoming request: {request.method} {request.path} from {request.remote}")
                response = await handler(request)
                process_time = time.time() - start_time
                if request.path != "/api/control-terminal":
                    self.logger.info(f"Response: {response.status} in {process_time:.3f}s")
                return response
            except web.HTTPException:
                raise
            except Exception as e:
                self.logger.error(f"Error processing request: {e}")
                return web.Response(status=500, text=f"Server error: {str(e)}")
        
        self.app.middlewares.append(logging_middleware)
        
        # Middleware provides useful debug request logs. Disable aiohttp's
        # duplicate access logger so terminal-mirror POSTs cannot echo back
        # into the terminal and create a feedback loop.
        runner = web.AppRunner(self.app, access_log=None)
        try:
            await runner.setup()

            if self.ssl_context:
                site = web.TCPSite(
                    runner, self.host, self.port, ssl_context=self.ssl_context
                )
                protocol = "https"
            else:
                site = web.TCPSite(runner, self.host, self.port)
                protocol = "http"

            # This is the point at which the socket has actually been bound.
            # Do not let setup report success until it completes.
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise

        self._runner = runner
        self.logger.info(f"WebRTC Camera Server started on {protocol}://{self.host}:{self.port}")

    async def _cleanup_server(self):
        if self._runner is not None:
            runner, self._runner = self._runner, None
            await runner.cleanup()

    def run_in_thread(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        self._loop = loop

        async def run():
            self._shutdown_event = asyncio.Event()
            if self._stop_requested.is_set():
                self._shutdown_event.set()
            try:
                await self.start_server()
                # Signal only after ``site.start()`` has succeeded.
                self._startup_event.set()
                # Keep the existing daemon-server lifetime, while allowing
                # explicit shutdown in tests and future callers.
                await self._shutdown_event.wait()
            finally:
                await self._cleanup_server()

        try:
            loop.run_until_complete(run())
        except BaseException as exc:
            # Do not let an exception escape a daemon thread as an unhelpful
            # "Exception in thread" traceback.  The setup caller re-raises it
            # synchronously with bind context below.
            self._startup_error = exc
            self.logger.error(
                "WebXR server startup failed on %s:%s: %s: %s",
                self.host,
                self.port,
                type(exc).__name__,
                exc,
            )
        finally:
            self._startup_event.set()
            self._loop = None
            self._shutdown_event = None
            loop.close()

    def start_in_thread(self, timeout: float = WEBXR_STARTUP_TIMEOUT_SECONDS):
        """Start the background server and wait until its socket is bound.

        A bounded wait prevents launcher startup from hanging forever, and a
        startup exception is returned to the caller instead of being lost in a
        daemon thread.
        """
        if timeout <= 0:
            raise ValueError("WebXR startup timeout must be greater than zero")
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError("WebXR server is already starting or running")

        self._startup_event.clear()
        self._startup_error = None
        self._stop_requested.clear()
        self._thread = threading.Thread(target=self.run_in_thread, daemon=True)
        self._thread.start()

        if not self._startup_event.wait(timeout):
            # Do not leave a late-starting daemon server behind after the
            # caller has already treated startup as failed.
            self.stop(timeout=0)
            raise TimeoutError(
                "WebXR server did not become ready within "
                f"{timeout:.1f}s while binding {self.host}:{self.port}."
            )

        if self._startup_error is not None:
            error = self._startup_error
            raise RuntimeError(
                f"WebXR server failed to start on {self.host}:{self.port}: "
                f"{type(error).__name__}: {error}"
            ) from error

    def stop(self, timeout: float = 5.0):
        """Request an orderly stop without blocking indefinitely."""
        self._stop_requested.set()
        loop = self._loop
        shutdown_event = self._shutdown_event
        if loop is not None and shutdown_event is not None and loop.is_running():
            loop.call_soon_threadsafe(shutdown_event.set)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

def create_ssl_context(cert_file: str, key_file: str):
    ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ssl_context.load_cert_chain(cert_file, key_file)
    return ssl_context

def create_webxr_server(camera_names, use_https=False, cert_file=None, key_file=None,
                        dataset_configured: bool = False,
                        action_secret: str | None = None,
                        inference_only: bool = False) -> WebXRServer:
    ssl_context = None
    
    if use_https and cert_file and key_file:
        missing = [f for f in (cert_file, key_file) if not Path(f).exists()]
        if missing:
            raise FileNotFoundError(
                f"SSL certificate file(s) not found: {', '.join(missing)}\n"
            )
        ssl_context = create_ssl_context(cert_file, key_file)
        print(f"✅ SSL enabled with {cert_file}")
    
    server = WebXRServer(
        ssl_context=ssl_context,
        dataset_configured=dataset_configured,
        action_secret=action_secret,
        inference_only=inference_only,
    )
    
    for camera_name in camera_names:
        server.add_camera(camera_name)
    
    return server

def setup_webxr_server(robot, logger, dataset_configured: bool = False,
                      cert_file: str = "ssl_cert/server.crt",
                      key_file: str = "ssl_cert/server.key",
                      action_secret: str | None = None,
                      inference_only: bool = False,
                      startup_timeout: float = WEBXR_STARTUP_TIMEOUT_SECONDS):
    use_https = True

    camera_server = create_webxr_server(
        robot.cameras.keys(),
        use_https=use_https,
        cert_file=cert_file,
        key_file=key_file,
        dataset_configured=dataset_configured,
        action_secret=action_secret,
        inference_only=inference_only,
    )

    # ``start_in_thread`` does not return until aiohttp has bound the port, so
    # the success lines below can be trusted by the launcher and user.
    camera_server.start_in_thread(timeout=startup_timeout)

    local_ip = get_local_ip()

    if inference_only:
        log_message(logger, "🔒 Inference-only backend: remote WebXR access disabled")
    elif use_https:
        # Protocol/startup details stay debug/internal; the ready milestone
        # below is the single user-facing success line (no duplicate
        # "started" + "ready" + "access address" echoes of the same URL).
        logger.debug("🔒 HTTPS WebXR server started")
        log_message(logger, f"🌐 WebXR ready: https://{local_ip}:8765")
    else:
        logger.debug("🎥 HTTP WebXR server started")
        log_message(logger, f"🌐 WebXR ready: http://{local_ip}:8765")

    return camera_server

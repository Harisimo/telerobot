import os
import socket
import sys
import threading
import unittest
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.support import module_available, skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

WEBXR_MODULES = ("aiortc", "av", "aiohttp", "aiohttp_cors", "cv2", "numpy")
if all(module_available(name) for name in WEBXR_MODULES):
    webxr_server = import_module("telerobot.server.webxr_server")
    WebXRServer = webxr_server.WebXRServer
    CameraStreamTrack = webxr_server.CameraStreamTrack


@skip_unless_modules(*WEBXR_MODULES, purpose="optional WebXR/WebRTC startup tests")
class WebXRStartupHandshakeTests(unittest.TestCase):
    def test_each_peer_gets_a_fresh_track_over_the_shared_frame_source(self):
        server = WebXRServer(host="127.0.0.1", port=0)
        server.add_camera("right_wrist")
        source = server.camera_tracks["right_wrist"]

        first = CameraStreamTrack(source)
        second = CameraStreamTrack(source)
        first.stop()

        self.assertIsNot(first, second)
        self.assertIs(first.source, source)
        self.assertIs(second.source, source)
        self.assertEqual(first.readyState, "ended")
        self.assertEqual(second.readyState, "live")

    def test_configured_windows_lan_ip_wins_over_wsl_route_probe(self):
        with patch.dict(os.environ, {"TELEROBOT_LAN_IP": "192.168.8.112"}):
            self.assertEqual(webxr_server.get_local_ip(), "192.168.8.112")

    def test_reports_socket_bind_failure_to_setup_caller(self):
        """A busy port is returned synchronously instead of escaping a thread."""
        held_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        held_socket.bind(("127.0.0.1", 0))
        held_socket.listen()
        port = held_socket.getsockname()[1]
        server = WebXRServer(host="127.0.0.1", port=port)

        try:
            with self.assertRaisesRegex(RuntimeError, rf"127\.0\.0\.1:{port}") as raised:
                server.start_in_thread(timeout=1.0)
        finally:
            held_socket.close()

        self.assertIsInstance(raised.exception.__cause__, OSError)

    def test_returns_only_after_the_background_server_is_ready(self):
        server = WebXRServer(host="127.0.0.1", port=0)
        bound = threading.Event()

        async def successful_start():
            bound.set()

        with patch.object(server, "start_server", side_effect=successful_start):
            server.start_in_thread(timeout=1.0)
            self.assertTrue(bound.is_set())
            self.assertTrue(server._thread.is_alive())
            server.stop(timeout=1.0)

        self.assertFalse(server._thread.is_alive())

    def test_timeout_requests_stop_for_a_server_still_starting(self):
        server = WebXRServer(host="127.0.0.1", port=0)
        entered_start = threading.Event()

        async def blocked_start():
            entered_start.set()
            await server._shutdown_event.wait()

        with patch.object(server, "start_server", side_effect=blocked_start):
            with self.assertRaisesRegex(TimeoutError, "did not become ready"):
                server.start_in_thread(timeout=0.05)
            self.assertTrue(entered_start.is_set())
            server.stop(timeout=1.0)

        self.assertFalse(server._thread.is_alive())

    def test_setup_logs_access_details_only_after_handshake(self):
        camera_server = Mock()
        robot = SimpleNamespace(cameras={"workspace": object()})
        logger = Mock()

        with patch.object(
            webxr_server, "create_webxr_server", return_value=camera_server
        ), patch.object(webxr_server, "get_local_ip", return_value="192.168.1.2"):
            returned = webxr_server.setup_webxr_server(
                robot,
                logger,
                startup_timeout=0.25,
            )

        self.assertIs(returned, camera_server)
        camera_server.start_in_thread.assert_called_once_with(timeout=0.25)
        self.assertEqual(
            logger.info.call_args_list,
            [
                unittest.mock.call("🔒 HTTPS WebXR server started"),
                unittest.mock.call("🌐 Access address: https://192.168.1.2:8765"),
            ],
        )


if __name__ == "__main__":
    unittest.main()

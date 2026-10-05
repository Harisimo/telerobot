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
from launcher.log_filters import should_hide_log_line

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

    def test_setup_logs_concise_ready_line_and_keeps_details_for_debug(self):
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
        # One user-facing milestone: the ready line.  The protocol/startup
        # detail is debug/internal and the duplicate access-address echo is
        # gone.
        self.assertEqual(
            logger.info.call_args_list,
            [
                unittest.mock.call("🌐 WebXR ready: https://192.168.1.2:8765"),
            ],
        )
        logger.debug.assert_called_once_with("🔒 HTTPS WebXR server started")
        emitted = [call.args[0] for call in logger.info.call_args_list]
        emitted += [call.args[0] for call in logger.debug.call_args_list]
        self.assertEqual(
            [line for line in emitted if not should_hide_log_line(line)],
            ["🌐 WebXR ready: https://192.168.1.2:8765"],
        )
        self.assertEqual(
            [line for line in emitted if not should_hide_log_line(line, debug_enabled=True)],
            emitted,
        )

    def test_headset_terminal_collapses_recording_timing_line(self):
        """Idle and recording timing lines coalesce; ordinary lines still flush."""
        import asyncio

        server = WebXRServer(host="127.0.0.1", port=0, action_secret="sekret")
        idle = "⏱ Loop 4499 | visual changes: overhead 16.7 FPS | robot: 16.8 Hz"
        recording = "⏱ Recording loop 4500 | robot 16.8 Hz | work 59.2 ms"
        event = "Recording stopped: dataset/ep123"

        class _FakeRequest:
            headers = {"X-Telerobot-Action-Secret": "sekret"}

            def __init__(self, lines):
                self._lines = lines

            async def json(self):
                return {"lines": self._lines}

        # The first timing line occupies one collapsible progress slot.
        asyncio.run(server.update_control_terminal(_FakeRequest([idle])))
        self.assertEqual(list(server.terminal_lines), [idle])
        self.assertTrue(server.terminal_last_progress)

        # The recording timing line replaces it (coalesced) exactly like the idle
        # line did, and the following non-timing event still flushes on its own.
        asyncio.run(
            server.update_control_terminal(_FakeRequest([recording, event]))
        )
        self.assertEqual(list(server.terminal_lines), [recording, event])
        self.assertFalse(server.terminal_last_progress)


class WebXRHeadsetLogCollapseSourceTests(unittest.TestCase):
    """Guard the headset-terminal coalescer without importing the WebXR stack.

    The optional WebXR modules are absent in lightweight environments, so the
    behavioral collapse test above is skipped there. This source-level check
    always runs and pins the case-insensitive substring that lets a new
    ``⏱ Recording loop N`` timing line collapse like an idle ``⏱ Loop N`` line.
    """

    def test_collapse_predicate_is_case_insensitive(self):
        source = (
            PROJECT_ROOT / "src" / "telerobot" / "server" / "webxr_server.py"
        ).read_text(encoding="utf-8")
        # Snapshot-restore site (line ~232) and incremental-update site
        # (line ~243) must both use the identical case-insensitive predicate.
        self.assertIn(
            'self.terminal_last_progress = "loop" in last[:20].lower()', source
        )
        self.assertIn('is_progress = "loop" in line[:20].lower()', source)
        # Neither site may regress to the old case-sensitive form.
        self.assertNotIn('"Loop" in last[:20]', source)
        self.assertNotIn('"Loop" in line[:20]', source)

    def test_http_webxr_ready_uses_network_emoji(self):
        source = (
            PROJECT_ROOT / "src" / "telerobot" / "server" / "webxr_server.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'log_message(logger, f"🌐 WebXR ready: http://{local_ip}:8765")',
            source,
        )
        self.assertNotIn(
            'log_message(logger, f"🔒 WebXR ready: http://{local_ip}:8765")',
            source,
        )


if __name__ == "__main__":
    unittest.main()

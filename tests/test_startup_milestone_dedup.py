"""Startup milestone dedup: one user-facing success line per subsystem.

Final terminal/copy cleanup contract (source behavior is frozen; these
tests only pin it):

* USB attach: exactly one consolidated
  ``✅ Robot USB attached to WSL — BUSID …, …`` line on success, while
  every failure path (no arm found, attach failed, no serial port) still
  emits its ``⚠️`` line and no success line.
* WebXR setup: a single ``🌐 WebXR ready`` info line plus the debug
  protocol detail (no duplicate "Access address" echo); the bind-failure
  path still raises and emits no ready line.
* WebSocket: a single ``🌐 WebSocket server listening on …`` milestone
  printed once the server thread binds; the timeout and startup-error
  paths still raise.
* Rearm: the concise ``control.rearmed safely seq=… frame=…
  max_abs_delta=… clamped=… ee_clamped=…`` debug line carries no
  per-joint arrays (they stay computed but unprinted — the full maps are
  preserved instead as one structured ``rearm_detail`` Teleop Trace ring
  event).
* Warnings/errors are never gated; the final ``Teleop summary`` line is
  preserved; no renovated user-facing string mentions ``D1B``.
"""

import asyncio
import sys
import tempfile
import threading
import unittest
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from launcher.launcher_settings import LauncherSettings  # noqa: E402
from launcher.windows_physical_runtime import WindowsPhysicalRuntime  # noqa: E402
from telerobot.logger import format_teleop_summary  # noqa: E402
from tests.support import module_available, skip_unless_modules  # noqa: E402

websocket_server = import_module("telerobot.server.websocket_server")
WebSocketServer = websocket_server.WebSocketServer

WEBXR_MODULES = ("aiortc", "av", "aiohttp", "aiohttp_cors", "cv2", "numpy")
if all(module_available(name) for name in WEBXR_MODULES):
    webxr_server = import_module("telerobot.server.webxr_server")


def _cli_source():
    return (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
        encoding="utf-8"
    )


class UsbAttachMilestoneTests(unittest.TestCase):
    """Exactly one consolidated USB success line; failures still emit."""

    def _runtime(self, **overrides):
        root = Path(tempfile.mkdtemp())
        logs = []
        params = {
            "root_dir": root,
            "runtime_dir": root / "runtime",
            "config_path": root / "config.yaml",
            "runtime_settings_path": root / "runtime_settings.yaml",
            "wsl_venv_path": "/home/test/telerobot-venv-0.6",
            "log": logs.append,
            "process_factory": Mock(),
            "command_runner": Mock(),
            "sleep": Mock(),
            "ensure_shared": Mock(),
            "attach_device": Mock(return_value=(True, "attached")),
            "find_serial_port": Mock(return_value="/dev/ttyACM7"),
            "create_no_window": 0x08000000,
            "create_new_console": 0x10,
            "path_to_wsl": lambda _path: "/mnt/c/project",
        }
        params.update(overrides)
        runtime = WindowsPhysicalRuntime(**params)
        return runtime, logs

    def test_success_emits_exactly_one_consolidated_line(self):
        runtime, logs = self._runtime()
        ready = runtime.setup_robot_arm(
            "2-4  1a86:55d3  USB Serial", LauncherSettings()
        )
        self.assertTrue(ready)
        success = [line for line in logs if "Robot USB attached to WSL" in line]
        self.assertEqual(len(success), 1)
        self.assertEqual(
            success[0], "✅ Robot USB attached to WSL — BUSID 2-4, /dev/ttyACM7\n"
        )
        self.assertEqual(runtime.detected_port, "/dev/ttyACM7")

    def test_missing_arm_still_warns_without_success_line(self):
        runtime, logs = self._runtime()
        ready = runtime.setup_robot_arm(
            "1-2  1234:5678  Something else", LauncherSettings()
        )
        self.assertFalse(ready)
        self.assertTrue(
            any("No robot arm found via usbipd list" in line for line in logs)
        )
        self.assertTrue(any("⚠️" in line for line in logs))
        self.assertEqual(
            [line for line in logs if "Robot USB attached to WSL" in line], []
        )

    def test_attach_failure_still_warns_without_success_line(self):
        runtime, logs = self._runtime(
            attach_device=Mock(return_value=(False, "boom"))
        )
        ready = runtime.setup_robot_arm(
            "2-4  1a86:55d3  USB Serial", LauncherSettings()
        )
        self.assertFalse(ready)
        self.assertTrue(
            any("⚠️ Failed to attach Arm BUSID 2-4: boom" in line for line in logs)
        )
        self.assertEqual(
            [line for line in logs if "Robot USB attached to WSL" in line], []
        )

    def test_missing_serial_port_still_warns_without_success_line(self):
        runtime, logs = self._runtime(find_serial_port=Mock(return_value=None))
        ready = runtime.setup_robot_arm(
            "2-4  1a86:55d3  USB Serial", LauncherSettings()
        )
        self.assertFalse(ready)
        self.assertTrue(
            any("no ttyACM/ttyUSB serial port appeared" in line for line in logs)
        )
        self.assertTrue(any("⚠️" in line for line in logs))
        self.assertEqual(
            [line for line in logs if "Robot USB attached to WSL" in line], []
        )


@skip_unless_modules(*WEBXR_MODULES, purpose="optional WebXR startup tests")
class WebXRMilestoneDedupTests(unittest.TestCase):
    def test_single_ready_line_and_no_access_address_echo(self):
        camera_server = Mock()
        robot = SimpleNamespace(cameras={"workspace": object()})
        logger = Mock()
        with patch.object(
            webxr_server, "create_webxr_server", return_value=camera_server
        ), patch.object(webxr_server, "get_local_ip", return_value="192.168.1.2"):
            returned = webxr_server.setup_webxr_server(
                robot, logger, startup_timeout=0.25
            )
        self.assertIs(returned, camera_server)
        self.assertEqual(
            logger.info.call_args_list,
            [unittest.mock.call("🌐 WebXR ready: https://192.168.1.2:8765")],
        )
        logger.debug.assert_called_once_with("🔒 HTTPS WebXR server started")
        emitted = [call.args[0] for call in logger.info.call_args_list]
        emitted += [call.args[0] for call in logger.debug.call_args_list]
        self.assertFalse(any("Access address" in line for line in emitted))
        self.assertEqual(
            [line for line in emitted if "WebXR ready" in line],
            ["🌐 WebXR ready: https://192.168.1.2:8765"],
        )

    def test_bind_failure_raises_without_ready_line(self):
        camera_server = Mock()
        camera_server.start_in_thread.side_effect = RuntimeError(
            "127.0.0.1:8765 bind fail"
        )
        robot = SimpleNamespace(cameras={"workspace": object()})
        logger = Mock()
        with patch.object(
            webxr_server, "create_webxr_server", return_value=camera_server
        ):
            with self.assertRaisesRegex(RuntimeError, "bind fail"):
                webxr_server.setup_webxr_server(
                    robot, logger, startup_timeout=0.25
                )
        self.assertFalse(
            any("WebXR ready" in call.args[0] for call in logger.info.call_args_list)
        )


class WebSocketMilestoneDedupTests(unittest.TestCase):
    """Single listen milestone; timeout/startup-error paths intact."""

    def _fake_listener(self):
        class _FakeListener:
            async def wait_closed(self):
                return None

        async def _fake_serve(*_args, **_kwargs):
            return _FakeListener()

        return _fake_serve

    def test_success_prints_single_listen_milestone(self):
        server = WebSocketServer(use_ssl=False)
        with patch.object(
            websocket_server, "_websockets",
            SimpleNamespace(serve=self._fake_listener()),
        ), patch("builtins.print") as printed:
            server.connect()
            try:
                self.assertTrue(server.connected)
            finally:
                asyncio.run(server.disconnect())
        listen = [
            call.args[0]
            for call in printed.call_args_list
            if "WebSocket server listening on" in call.args[0]
        ]
        self.assertEqual(len(listen), 1)
        self.assertIn("🌐 WebSocket server listening on", listen[0])

    def test_timeout_still_raises(self):
        server = WebSocketServer(use_ssl=False)
        blocker = threading.Event()
        server._run_server_thread = lambda: blocker.wait(10)
        try:
            with patch.object(
                websocket_server,
                "WEBSOCKET_STARTUP_TIMEOUT_SECONDS",
                0.05,
            ):
                with self.assertRaisesRegex(
                    TimeoutError, "did not become ready"
                ):
                    server.connect()
        finally:
            blocker.set()
            server._thread.join(5)
        self.assertFalse(server._thread.is_alive())

    def test_startup_error_still_raises_with_cause(self):
        async def _failing_serve(*_args, **_kwargs):
            raise OSError("bind fail")

        server = WebSocketServer(use_ssl=False)
        with patch.object(
            websocket_server,
            "_websockets",
            SimpleNamespace(serve=_failing_serve),
        ), patch("builtins.print"):
            with self.assertRaisesRegex(
                RuntimeError, "failed to start"
            ) as raised:
                server.connect()
        self.assertIsInstance(raised.exception.__cause__, OSError)


class RearmLineConciseTests(unittest.TestCase):
    """The rearm line is a scalar summary; per-joint arrays stay unprinted."""

    REARM_FORMAT = (
        "control.rearmed safely seq=%s frame=%s max_abs_delta=%s "
        "clamped=%s ee_clamped=%s"
    )

    def test_rearm_format_is_the_single_concise_scalar_line(self):
        source = _cli_source()
        self.assertEqual(source.count(self.REARM_FORMAT), 1)
        debug_idx = source.index(self.REARM_FORMAT)
        logger_debug_idx = source.rindex("logger.debug(", 0, debug_idx)
        call_window = source[logger_debug_idx: debug_idx + 600]
        for array in ("per_joint_delta=", "first_req_vs_meas=", "first_sent_vs_meas="):
            self.assertNotIn(array, call_window)
        for scalar in ("max_abs_delta=", "clamped=", "ee_clamped="):
            self.assertIn(scalar, call_window)

    def test_per_joint_deltas_are_computed_but_not_persisted(self):
        # The per-joint maps are computed for the summary max and never
        # printed to the terminal; the full maps are preserved instead as
        # ONE structured ``rearm_detail`` event in the Teleop Trace ring
        # (pinned in detail by tests/test_rearm_trace_detail.py).
        source = _cli_source()
        self.assertIn("per_joint_delta[key] = ", source)
        self.assertIn("first_sent_vs_meas[key] = ", source)
        self.assertIn("first_req_vs_meas[key] = ", source)
        self.assertIn('"kind": "rearm_detail"', source)


class WarningsAndSummaryPreservedTests(unittest.TestCase):
    def test_usb_and_server_failure_strings_still_exist(self):
        runtime_source = (
            PROJECT_ROOT / "launcher" / "windows_physical_runtime.py"
        ).read_text(encoding="utf-8")
        for warning in (
            "⚠️ WARNING: No robot arm found via usbipd list.",
            "⚠️ Failed to attach Arm BUSID",
            "no ttyACM/ttyUSB serial port appeared",
        ):
            self.assertIn(warning, runtime_source)
        ws_source = (
            PROJECT_ROOT / "src" / "telerobot" / "server" / "websocket_server.py"
        ).read_text(encoding="utf-8")
        self.assertIn("WebSocket server did not become ready", ws_source)
        self.assertIn("WebSocket server failed to start", ws_source)
        webxr_source = (
            PROJECT_ROOT / "src" / "telerobot" / "server" / "webxr_server.py"
        ).read_text(encoding="utf-8")
        self.assertIn("WebXR server did not become ready", webxr_source)

    def test_final_teleop_summary_is_preserved(self):
        summary = format_teleop_summary(
            {
                "target_hz": 30.0,
                "actual_hz": 29.8,
                "work_ms": 4.2,
                "jitter_p95_ms": 1.1,
                "overruns": 2,
                "cycle_count": 100,
                "control_completed": 100,
                "control_attempts": 100,
                "quest_receive_age_ms": 3.0,
                "ik_ms": 0.7,
                "robot_read_ms": 1.0,
                "robot_send_ms": 0.4,
                "command_path_ms": 2.5,
            }
        )
        self.assertTrue(summary.startswith("Teleop summary | "))
        self.assertIn("actual=29.8Hz", summary)
        self.assertIn("work=4.2ms", summary)
        self.assertIsNone(format_teleop_summary(None))

    def test_no_user_facing_d1b_in_the_renovated_strings(self):
        milestone_files = {
            "🌐 WebXR ready:": PROJECT_ROOT
            / "src"
            / "telerobot"
            / "server"
            / "webxr_server.py",
            "🌐 WebSocket server listening on": PROJECT_ROOT
            / "src"
            / "telerobot"
            / "server"
            / "websocket_server.py",
            "✅ Robot USB attached to WSL": PROJECT_ROOT
            / "launcher"
            / "windows_physical_runtime.py",
            "control.rearmed safely": PROJECT_ROOT / "src" / "telerobot" / "cli.py",
            "Teleop summary | ": PROJECT_ROOT / "src" / "telerobot" / "logger.py",
            "Teleop trace saved:": PROJECT_ROOT / "src" / "telerobot" / "cli.py",
            "Teleop trace export failed:": PROJECT_ROOT
            / "src"
            / "telerobot"
            / "cli.py",
        }
        for marker, path in milestone_files.items():
            with self.subTest(marker=marker):
                lines = [
                    line
                    for line in path.read_text(encoding="utf-8").splitlines()
                    if marker in line
                ]
                self.assertTrue(lines, f"renovated string missing: {marker}")
                for line in lines:
                    self.assertNotIn("D1B", line)


if __name__ == "__main__":
    unittest.main()

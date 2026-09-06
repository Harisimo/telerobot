import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.support import module_available, skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if module_available("yaml"):
    from launcher.headless_windows_main import (  # noqa: E402
        DashboardPresenceMonitor,
        _wsl_venv_path,
        build_application,
        ensure_dashboard_port_available,
        verify_runtime_provenance,
    )
    from launcher.supervisor_contract import ALL_COMMANDS  # noqa: E402


@skip_unless_modules("yaml", purpose="Windows dashboard composition settings tests")
class HeadlessWindowsMainTests(unittest.TestCase):
    def test_runtime_provenance_accepts_this_checkout(self):
        with mock.patch.dict(
            os.environ,
            {"TELEROBOT_PROJECT_ROOT": str(PROJECT_ROOT)},
            clear=False,
        ):
            verify_runtime_provenance()

    def test_runtime_provenance_rejects_neighbor_checkout(self):
        with mock.patch.dict(
            os.environ,
            {"TELEROBOT_PROJECT_ROOT": str(PROJECT_ROOT.parent / "telerobot-fork")},
            clear=False,
        ):
            with self.assertRaisesRegex(RuntimeError, "provenance mismatch"):
                verify_runtime_provenance()

    def test_wsl_environment_path_uses_the_real_linux_home(self):
        completed = SimpleNamespace(
            stdout="/home/robot-operator", stderr="", returncode=0
        )
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("launcher.headless_windows_main.os.name", "nt"),
            mock.patch(
                "launcher.headless_windows_main.subprocess.run", return_value=completed
            ) as run,
        ):
            self.assertEqual(
                _wsl_venv_path(),
                "/home/robot-operator/telerobot-venv-0.6",
            )
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_presence_monitor_bounds_first_ui_and_post_disconnect_waits(self):
        now = [10.0]
        monitor = DashboardPresenceMonitor(60, clock=lambda: now[0])
        now[0] = 309.9
        self.assertFalse(monitor.expired())
        now[0] = 310.0
        self.assertTrue(monitor.expired())
        monitor.mark_seen()
        now[0] += 59.9
        self.assertFalse(monitor.expired())
        now[0] += 0.1
        self.assertTrue(monitor.expired())

    def test_default_batch_targets_headless_entrypoint_only(self):
        batch = (PROJECT_ROOT / "Run_UI.bat").read_text(encoding="utf-8")
        self.assertIn("-m launcher.headless_windows_main", batch)
        self.assertNotIn("launcher.py\" --browser-only", batch)

    def test_launch_uses_checkout_mutex_and_port_provenance_gate(self):
        source = (
            PROJECT_ROOT / "launcher" / "headless_windows_main.py"
        ).read_text(encoding="utf-8")
        self.assertIn("project_mutex_name(ROOT_DIR)", source)
        self.assertIn("ensure_dashboard_port_available()", source)

    def test_dashboard_port_gate_rejects_listener(self):
        class FakeSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def settimeout(self, _timeout):
                pass

            def connect_ex(self, _address):
                return 0

        with mock.patch("launcher.headless_windows_main.socket.socket", return_value=FakeSocket()):
            with self.assertRaisesRegex(RuntimeError, "refusing to adopt"):
                ensure_dashboard_port_available()

    def test_entrypoint_composes_camera_coordinator_and_preview_provider(self):
        source = (
            PROJECT_ROOT / "launcher" / "headless_windows_main.py"
        ).read_text(encoding="utf-8")
        self.assertIn("BrowserCameraCoordinator(", source)
        self.assertIn("camera_coordinator=coordinator", source)
        self.assertIn("camera_preview_provider=", source)

    def test_camera_bridge_waits_for_preview_handle_release(self):
        source = (
            PROJECT_ROOT / "launcher" / "headless_windows_main.py"
        ).read_text(encoding="utf-8")
        self.assertIn("def settle_camera_handoff()", source)
        self.assertIn("camera_runtime.settle_preview_handoff(", source)
        self.assertIn("before_start=settle_camera_handoff", source)

    def test_default_composition_exposes_the_complete_dashboard_contract(self):
        app = build_application()
        self.assertEqual(app.supervisor.supported_commands, ALL_COMMANDS)
        app.supervisor.stop()

    def test_normal_launch_opens_the_local_browser_dashboard(self):
        source = (
            PROJECT_ROOT / "launcher" / "headless_windows_main.py"
        ).read_text(encoding="utf-8")
        self.assertIn("target=webbrowser.open", source)
        self.assertIn('args=("https://127.0.0.1:8770/",)', source)

    def test_restart_successor_reuses_the_existing_browser_tab(self):
        source = (
            PROJECT_ROOT / "launcher" / "headless_windows_main.py"
        ).read_text(encoding="utf-8")
        self.assertIn('parser.add_argument("--restart-successor"', source)
        self.assertIn("if not args.restart_successor:", source)
        self.assertIn('"--restart-successor",', source)

    def test_headless_runtime_imports_without_tk_or_retired_launcher(self):
        script = textwrap.dedent(
            f"""
            import importlib.abc, sys
            class Block(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path=None, target=None):
                    if name in {{'tkinter', 'customtkinter'}}:
                        raise ImportError('blocked: ' + name)
            sys.meta_path.insert(0, Block())
            for name in (
                'launcher.browser_recording_target',
                'launcher.headless_browser_supervisor',
                'launcher.headless_windows_platform',
                'launcher.supervisor_host',
                'launcher.windows_backend_process',
                'launcher.windows_launch_pipeline',
                'launcher.windows_native_camera_setup',
                'launcher.windows_physical_runtime',
                'launcher.windows_supervisor_backend',
                'launcher.headless_windows_main',
            ):
                __import__(name)
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_real_api_dummy_smoke_path(self):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "launcher.headless_windows_main",
                "--smoke-test",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()

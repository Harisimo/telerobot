import subprocess
import sys
import textwrap
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from headless_windows_main import (  # noqa: E402
    DashboardPresenceMonitor,
    build_application,
)
from supervisor_contract import ALL_COMMANDS  # noqa: E402


class HeadlessWindowsMainTests(unittest.TestCase):
    def test_presence_monitor_waits_for_first_ui_then_expires(self):
        now = [10.0]
        monitor = DashboardPresenceMonitor(60, clock=lambda: now[0])
        now[0] = 1000.0
        self.assertFalse(monitor.expired())
        monitor.mark_seen()
        now[0] += 59.9
        self.assertFalse(monitor.expired())
        now[0] += 0.1
        self.assertTrue(monitor.expired())

    def test_default_batch_targets_headless_entrypoint_only(self):
        batch = (PROJECT_ROOT / "Run_UI.bat").read_text(encoding="utf-8")
        self.assertIn("headless_windows_main.py", batch)
        self.assertNotIn("launcher.py\" --browser-only", batch)

    def test_entrypoint_composes_camera_coordinator_and_preview_provider(self):
        source = (
            PROJECT_ROOT / "launcher" / "headless_windows_main.py"
        ).read_text(encoding="utf-8")
        self.assertIn("BrowserCameraCoordinator(", source)
        self.assertIn("camera_coordinator=coordinator", source)
        self.assertIn("camera_preview_provider=", source)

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
                    if name in {{'tkinter', 'customtkinter', 'launcher'}}:
                        raise ImportError('blocked: ' + name)
            sys.meta_path.insert(0, Block())
            sys.path.insert(0, r'{PROJECT_ROOT / 'launcher'}')
            for name in (
                'browser_recording_target',
                'headless_browser_supervisor',
                'headless_windows_platform',
                'supervisor_host',
                'windows_backend_process',
                'windows_launch_pipeline',
                'windows_native_camera_setup',
                'windows_physical_runtime',
                'windows_supervisor_backend',
                'headless_windows_main',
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
                str(PROJECT_ROOT / "launcher" / "headless_windows_main.py"),
                "--smoke-test",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()

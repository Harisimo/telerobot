import ssl
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from dashboard_presence import DashboardPresenceMonitor  # noqa: E402
from linux_instance_guard import acquire_linux_instance  # noqa: E402
from linux_main import build_application, run_preflight  # noqa: E402


class LinuxMainTests(unittest.TestCase):
    def test_native_https_dashboard_starts_with_safe_first_run_settings(self):
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = build_application(
                root_dir=PROJECT_ROOT,
                runtime_dir=root / "runtime",
                config_path=root / "config.yaml",
                settings_path=root / "desired.yaml",
                host="127.0.0.1",
                port=0,
                public_host="127.0.0.1",
            )
            host, port = app.start()
            try:
                with urllib.request.urlopen(
                    f"https://{host}:{port}/healthz", timeout=3, context=context
                ) as response:
                    self.assertEqual(response.status, 200)
                snapshot = app.snapshot()
                toggles = snapshot["settings"]["desired"]["launcher_toggles"]
                self.assertEqual(
                    toggles,
                    {
                        "dummy_mode": True,
                        "no_cameras_mode": True,
                        "debug_logs": False,
                    },
                )
                self.assertFalse(
                    snapshot["settings"]["desired"]["recording_config"]["enabled"]
                )
            finally:
                app.stop()

    def test_instance_guard_is_exclusive_and_reacquirable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "launcher.lock"
            first = acquire_linux_instance(path)
            self.assertIsNotNone(first)
            self.assertIsNone(acquire_linux_instance(path))
            first.close()
            second = acquire_linux_instance(path)
            self.assertIsNotNone(second)
            second.close()

    def test_presence_never_expires_before_first_client(self):
        now = [10.0]
        monitor = DashboardPresenceMonitor(timeout=5, clock=lambda: now[0])
        now[0] = 100.0
        self.assertFalse(monitor.expired())
        monitor.mark_seen()
        now[0] = 106.0
        self.assertTrue(monitor.expired())

    def test_native_preflight_rejects_a_wsl_mounted_checkout(self):
        self.assertTrue(PROJECT_ROOT.as_posix().startswith("/mnt/"))
        self.assertEqual(run_preflight(), 1)


if __name__ == "__main__":
    unittest.main()

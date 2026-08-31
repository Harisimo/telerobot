import argparse
import io
import json
import os
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

from tests.support import module_available

PROJECT_ROOT = Path(__file__).resolve().parents[1]

LINUX_MAIN_AVAILABLE = os.name == "posix" and module_available("yaml")
if LINUX_MAIN_AVAILABLE:
    from launcher.dashboard_presence import DashboardPresenceMonitor  # noqa: E402
    from launcher.linux_instance_guard import acquire_linux_instance  # noqa: E402
    from launcher.linux_main import (  # noqa: E402
        _dashboard_port,
        _open_linux_directory,
        _positive_seconds,
        _terminate_linux_training_process,
        build_application,
        run_preflight,
    )


@unittest.skipUnless(
    LINUX_MAIN_AVAILABLE,
    "native Linux launcher tests require POSIX APIs and PyYAML",
)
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
                dataset_root=root / "datasets",
                calibration_root=root / "calibration",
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
                        "dummy_mode": False,
                        "no_cameras_mode": False,
                        "debug_logs": False,
                    },
                )
                self.assertTrue(
                    snapshot["settings"]["desired"]["recording_config"]["enabled"]
                )
                self.assertEqual(snapshot["settings"]["desired"]["dataset_library"], [])
                self.assertEqual(snapshot["validation"]["status"], "idle")
                self.assertIn("dataset.select", app.supervisor.supported_commands)
                self.assertEqual(snapshot["training"]["status"], "idle")
                self.assertIn("training.start", app.supervisor.supported_commands)
                self.assertIn("policy.start", app.supervisor.supported_commands)
                self.assertIn("server.reset_pose", app.supervisor.supported_commands)
                self.assertIn("calibration.import", app.supervisor.supported_commands)
                self.assertIn("health.refresh", app.supervisor.supported_commands)
                self.assertIn("camera.profile.restart", app.supervisor.supported_commands)
                self.assertIn("launcher.restart", app.supervisor.supported_commands)
                self.assertIn("calibration-export", app.supervisor.supported_reads)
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

    def test_native_dashboard_selects_and_rejects_an_invalid_local_dataset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dataset = root / "datasets" / "recorded" / "invalid"
            (dataset / "meta").mkdir(parents=True)
            (dataset / "meta" / "info.json").write_text(
                json.dumps({"total_episodes": 1, "total_frames": 1, "fps": 30}),
                encoding="utf-8",
            )
            app = build_application(
                root_dir=PROJECT_ROOT,
                runtime_dir=root / "runtime",
                config_path=root / "config.yaml",
                settings_path=root / "desired.yaml",
                dataset_root=root / "datasets",
                calibration_root=root / "calibration",
                host="127.0.0.1",
                port=0,
                public_host="127.0.0.1",
            )
            app.start()
            try:
                response = app.dispatch_command(
                    "dataset.select",
                    {
                        "command_id": str(uuid.uuid4()),
                        "payload": {"path": str(dataset)},
                    },
                )
                self.assertEqual(response["status"], "accepted")
                deadline = time.monotonic() + 3
                while app.snapshot()["validation"]["status"] in {"idle", "running"}:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                snapshot = app.snapshot()
                self.assertEqual(snapshot["validation"]["status"], "failed")
                self.assertEqual(snapshot["dataset"]["path"], str(dataset.resolve()))
            finally:
                app.stop()

    def test_presence_has_a_long_first_client_grace_period(self):
        now = [10.0]
        monitor = DashboardPresenceMonitor(timeout=5, clock=lambda: now[0])
        now[0] = 100.0
        self.assertFalse(monitor.expired())
        now[0] = 310.0
        self.assertTrue(monitor.expired())
        monitor.mark_seen()
        now[0] = 316.0
        self.assertTrue(monitor.expired())

    def test_linux_dashboard_log_sink_appends_backend_output_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = build_application(
                root_dir=PROJECT_ROOT,
                runtime_dir=root / "runtime",
                config_path=root / "config.yaml",
                settings_path=root / "desired.yaml",
                dataset_root=root / "datasets",
                calibration_root=root / "calibration",
                host="127.0.0.1",
                port=0,
                public_host="127.0.0.1",
            )
            with mock.patch("launcher.linux_main.sys.stdout", io.StringIO()):
                app.supervisor._apply_event(
                    {"type": "backend_output", "line": "ONE_LOG_ENTRY"}
                )
            entries = app.logs(after=0, limit=20)["entries"]

        self.assertEqual(
            [entry["line"] for entry in entries if entry["line"] == "ONE_LOG_ENTRY"],
            ["ONE_LOG_ENTRY"],
        )

    def test_linux_cli_bounds_ports_and_timeouts(self):
        self.assertEqual(_dashboard_port("8770"), 8770)
        self.assertEqual(_positive_seconds("2.5"), 2.5)
        for value in ("0", "65536", "invalid"):
            with self.assertRaises(argparse.ArgumentTypeError):
                _dashboard_port(value)
        for value in ("0", "-1", "invalid"):
            with self.assertRaises(argparse.ArgumentTypeError):
                _positive_seconds(value)

    def test_training_shutdown_targets_only_the_captured_process_group(self):
        process = mock.Mock(pid=123)
        process.poll.return_value = None
        process.wait.side_effect = [
            subprocess.TimeoutExpired("training", 5),
            0,
        ]
        with mock.patch("launcher.linux_main.os.getpgid", return_value=456), mock.patch(
            "launcher.linux_main.os.killpg"
        ) as kill_group:
            _terminate_linux_training_process(process)

        self.assertEqual(
            kill_group.call_args_list,
            [mock.call(456, signal.SIGINT), mock.call(456, signal.SIGTERM)],
        )

    def test_training_output_opener_is_bounded_to_an_existing_directory(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "launcher.linux_main.shutil.which", return_value="/usr/bin/xdg-open"
        ), mock.patch("launcher.linux_main.subprocess.Popen") as popen:
            self.assertTrue(_open_linux_directory(directory))
            self.assertEqual(popen.call_args.args[0], ["/usr/bin/xdg-open", directory])
            self.assertFalse(_open_linux_directory(Path(directory) / "missing"))
            self.assertEqual(popen.call_count, 1)

    def test_native_preflight_rejects_a_wsl_mounted_checkout(self):
        self.assertTrue(PROJECT_ROOT.as_posix().startswith("/mnt/"))
        self.assertEqual(run_preflight(), 1)


if __name__ == "__main__":
    unittest.main()

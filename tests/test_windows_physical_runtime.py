import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.launcher_settings import LauncherSettings  # noqa: E402
from launcher.windows_physical_runtime import WindowsPhysicalRuntime  # noqa: E402


class WindowsPhysicalRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.logs = []
        self.run = Mock(return_value=SimpleNamespace(stdout="USB", stderr="", returncode=0))
        self.popen = Mock()
        self.runtime = WindowsPhysicalRuntime(
            root_dir=root,
            runtime_dir=root / "runtime",
            config_path=root / "config.yaml",
            runtime_settings_path=root / "runtime_settings.yaml",
            wsl_venv_path="/home/test/telerobot-venv-0.6",
            log=self.logs.append,
            process_factory=self.popen,
            command_runner=self.run,
            sleep=Mock(),
            ensure_shared=Mock(),
            attach_device=Mock(return_value=(True, "attached")),
            find_serial_port=Mock(return_value="/dev/ttyACM7"),
            create_no_window=0x08000000,
            create_new_console=0x10,
            path_to_wsl=lambda _path: "/mnt/c/project",
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_usb_scan_preserves_command_and_keepalive_lifecycle(self):
        self.assertEqual(self.runtime.scan_windows_usb_devices(), "USB")
        self.run.assert_called_once_with(
            ["usbipd", "list"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=0x08000000,
        )
        process = Mock()
        process.poll.return_value = None
        self.popen.return_value = process
        self.runtime.keep_wsl_alive_for_usbipd()
        self.runtime.keep_wsl_alive_for_usbipd()
        self.popen.assert_called_once_with(
            ["wsl", "--", "bash", "-lc", "sleep infinity"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,
        )
        self.runtime.stop_wsl_keepalive()
        process.terminate.assert_called_once_with()

    def test_robot_attach_preserves_usb_attempts_and_serial_probe(self):
        ready = self.runtime.setup_robot_arm(
            "2-4  1a86:55d3  USB Serial", LauncherSettings()
        )
        self.assertTrue(ready)
        self.runtime._ensure_shared.assert_called_once_with(self.runtime, "2-4", "Arm")
        self.runtime._attach_device.assert_called_once_with(
            self.runtime, "2-4", "Arm", attempts=3
        )
        self.runtime._find_serial_port.assert_called_once_with(
            self.runtime, attempts=12, delay_s=1.0
        )
        self.assertEqual(self.runtime.detected_port, "/dev/ttyACM7")

    def test_dummy_robot_skips_all_usb_work(self):
        self.assertTrue(
            self.runtime.setup_robot_arm("", LauncherSettings(dummy_mode=True))
        )
        self.runtime._ensure_shared.assert_not_called()
        self.runtime._attach_device.assert_not_called()
        self.runtime._find_serial_port.assert_not_called()

    def test_runtime_settings_and_config_use_plain_settings(self):
        settings = LauncherSettings(
            workspace_scale="1:2 (Fine)", motion_smoothing="Smooth"
        )
        self.runtime.write_runtime_settings(settings, backend_running=True)
        text = self.runtime.runtime_settings_path.read_text(encoding="utf-8")
        self.assertIn('workspace_scale: "1:2 (Fine)"', text)
        self.assertIn('motion_smoothing: "Smooth"', text)
        # Marker-aware writers stamp the post-migration schema so a stored
        # Off is an explicit choice, never a legacy default.
        self.assertIn("runtime_settings_schema: 2", text)

        writer = Mock()
        self.runtime._config_writer = writer
        self.runtime.save_config(settings, [{"name": "workspace", "index": 0}])
        snapshot, path = writer.call_args.args
        self.assertEqual(snapshot.detected_port, "/dev/ttyACM0")
        self.assertEqual(snapshot.detected_cameras[0]["name"], "workspace")
        self.assertEqual(snapshot.teleop_frequency, 30)
        self.assertEqual(path, self.runtime.config_path)

    def test_windows_native_bridge_urls_and_frequency_reach_backend_config(self):
        settings = LauncherSettings(teleop_frequency=50)
        cameras = [
            {
                "name": "right_wrist",
                "index": "http://127.0.0.1:8766/video.mjpg?token=right",
                "width": 960,
                "height": 720,
                "fps": 30,
                "fourcc": "MJPG",
                "backend": "ANY",
            },
            {
                "name": "overhead",
                "index": "http://127.0.0.1:8767/video.mjpg?token=overhead",
                "width": 960,
                "height": 720,
                "fps": 30,
                "fourcc": "MJPG",
                "backend": "ANY",
            },
        ]
        self.runtime.save_config(settings, cameras)
        text = self.runtime.config_path.read_text(encoding="utf-8")
        self.assertIn('index: "http://127.0.0.1:8766/video.mjpg?token=right"', text)
        self.assertIn('index: "http://127.0.0.1:8767/video.mjpg?token=overhead"', text)
        self.assertIn("cameras: [right_wrist, overhead]", text)
        self.assertIn("fps: 50", text)

    def test_calibration_check_is_fail_closed_with_exact_timeout(self):
        self.run.return_value = SimpleNamespace(
            stdout="NEEDS_CALIBRATION\n", stderr="", returncode=0
        )
        self.assertTrue(self.runtime.calibration_missing(LauncherSettings()))
        args, kwargs = self.run.call_args
        self.assertEqual(args[0][:4], ["wsl", "--", "bash", "-lc"])
        self.assertEqual(kwargs["timeout"], 10)
        self.assertEqual(kwargs["creationflags"], 0x08000000)

        self.run.side_effect = OSError("wsl unavailable")
        self.assertTrue(self.runtime.calibration_missing(LauncherSettings()))
        self.assertIn("Could not check robot calibration state", self.logs[-1])

    def test_calibration_gate_writes_and_opens_existing_batch_flow(self):
        self.run.return_value = SimpleNamespace(
            stdout="NEEDS_CALIBRATION\n", stderr="", returncode=0
        )
        aborted = Mock()
        self.assertTrue(
            self.runtime.handle_first_time_calibration_if_needed(
                LauncherSettings(), aborted
            )
        )
        batch = self.runtime.runtime_dir / "run_first_time_calibration.bat"
        text = batch.read_text(encoding="ascii")
        self.assertIn("telerobot --config config.yaml --calibrate-only", text)
        self.assertIn("wsl --shutdown", text)
        self.popen.assert_called_once_with(
            ["cmd.exe", "/c", str(batch)], creationflags=0x10
        )
        aborted.assert_called_once()

if __name__ == "__main__":
    unittest.main()

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.launcher_settings import LauncherSettings  # noqa: E402
from launcher.windows_launch_pipeline import (  # noqa: E402
    LaunchStatus,
    WindowsLaunchPipeline,
)


class WindowsLaunchPipelineTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.stages = []
        self.cancelled_stages = set()
        self.abort = Mock(side_effect=lambda message: self.calls.append(("abort", message)))
        self.start_backend = Mock(
            side_effect=lambda settings: self.calls.append(
                ("backend", settings.dataset_name)
            )
        )
        self.pipeline = WindowsLaunchPipeline(
            begin_launch=lambda: self._call("begin") or True,
            cancel_requested=lambda: self._cancel(),
            scan_windows_usb_devices=lambda: self._call("scan") or "USB LIST",
            prepare_camera_role_selection=lambda out: self._call(("roles", out)) or True,
            keep_wsl_alive_for_usbipd=lambda: self._call("keepalive"),
            setup_robot_arm=lambda out: self._call(("arm", out)) or True,
            setup_physical_cameras=lambda out: self._call(("cameras", out)) or True,
            validate_cameras_before_launch=lambda: self._call("validate") or True,
            has_detected_cameras=lambda: self._call("has_cameras") or True,
            write_runtime_settings=lambda: self._call("runtime_settings"),
            save_config=lambda: self._call("save_config"),
            handle_first_time_calibration=lambda: self._call("calibration") or False,
            start_backend_server=self.start_backend,
            stop_camera_bridge=lambda: self._call("stop_cameras"),
            abort_launch=self.abort,
            stage_changed=self.stages.append,
        )

    def _call(self, value):
        self.calls.append(value)
        return False

    def _cancel(self):
        stage = self.calls[-1] if self.calls else "begin"
        if isinstance(stage, tuple):
            stage = {"scan": "scan_usb", "roles": "camera_roles", "arm": "robot_arm", "cameras": "physical_cameras"}[stage[0]]
        return stage in self.cancelled_stages

    def test_runs_established_stages_in_order_and_starts_backend(self):
        result = self.pipeline.launch(LauncherSettings())

        self.assertEqual(result.status, LaunchStatus.STARTED)
        self.assertEqual(
            self.stages,
            [
                "begin", "scan_usb", "camera_roles", "wsl_keepalive",
                "robot_arm", "physical_cameras", "camera_validation",
                "settings_saved", "calibration", "backend",
            ],
        )
        self.assertEqual(
            self.calls,
            [
                "begin", "scan", ("roles", "USB LIST"), "keepalive", ("arm", "USB LIST"),
                ("cameras", "USB LIST"), "validate", "has_cameras", "runtime_settings",
                "save_config", "calibration", ("backend", "telerobot_data"),
            ],
        )
        self.abort.assert_not_called()

    def test_cancellation_stops_at_boundary_without_later_hardware_work(self):
        self.cancelled_stages.add("physical_cameras")

        result = self.pipeline.launch(LauncherSettings())

        self.assertEqual((result.status, result.stage), (LaunchStatus.CANCELLED, "physical_cameras"))
        self.assertIn(("cameras", "USB LIST"), self.calls)
        self.assertNotIn("validate", self.calls)
        self.start_backend.assert_not_called()
        self.abort.assert_not_called()

    def test_preserves_failure_messages_and_backend_cleanup(self):
        start_backend = Mock(side_effect=RuntimeError("boom"))
        stop_camera_bridge = Mock()
        abort_launch = Mock()
        failing = WindowsLaunchPipeline(
            begin_launch=lambda: True,
            cancel_requested=lambda: False,
            scan_windows_usb_devices=lambda: "USB",
            prepare_camera_role_selection=lambda _out: True,
            keep_wsl_alive_for_usbipd=lambda: None,
            setup_robot_arm=lambda _out: True,
            setup_physical_cameras=lambda _out: True,
            validate_cameras_before_launch=lambda: True,
            has_detected_cameras=lambda: True,
            write_runtime_settings=lambda: None,
            save_config=lambda: None,
            handle_first_time_calibration=lambda: False,
            start_backend_server=start_backend,
            stop_camera_bridge=stop_camera_bridge,
            abort_launch=abort_launch,
        )

        result = failing.launch(LauncherSettings())

        self.assertEqual((result.status, result.stage), (LaunchStatus.FAILED, "backend"))
        stop_camera_bridge.assert_called_once_with()
        abort_launch.assert_called_once_with("Backend failed to start: RuntimeError: boom")

    def test_no_camera_mode_skips_presence_requirement_and_calibration_is_explicit(self):
        self.pipeline._has_detected_cameras = lambda: self._call("has_cameras") or False
        self.pipeline._handle_first_time_calibration = lambda: self._call("calibration") or True

        result = self.pipeline.launch(LauncherSettings(no_cameras_mode=True))

        self.assertEqual((result.status, result.stage), (LaunchStatus.CALIBRATION_REQUIRED, "calibration"))
        self.assertNotIn("has_cameras", self.calls)
        self.start_backend.assert_not_called()

    def test_dummy_no_camera_mode_skips_robot_usb_stages_but_keeps_camera_stage(self):
        result = self.pipeline.launch(
            LauncherSettings(dummy_mode=True, no_cameras_mode=True)
        )

        self.assertEqual(result.status, LaunchStatus.STARTED)
        self.assertNotIn("scan", self.calls)
        self.assertNotIn("keepalive", self.calls)
        self.assertFalse(any(isinstance(call, tuple) and call[0] == "arm" for call in self.calls))
        self.assertIn(("cameras", ""), self.calls)
        self.assertEqual(
            self.stages,
            [
                "begin", "camera_roles", "physical_cameras", "camera_validation",
                "settings_saved", "calibration", "backend",
            ],
        )

    def test_rejects_non_settings_value(self):
        with self.assertRaises(TypeError):
            self.pipeline.launch(object())


if __name__ == "__main__":
    unittest.main()

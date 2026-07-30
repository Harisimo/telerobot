import sys
import types
import unittest
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock

from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

fake_ctk = sys.modules.setdefault("customtkinter", types.ModuleType("customtkinter"))
fake_ctk.CTk = object
fake_ctk.set_appearance_mode = lambda *_args: None
fake_ctk.set_default_color_theme = lambda *_args: None
fake_tkinter = sys.modules.setdefault("tkinter", types.ModuleType("tkinter"))
fake_tkinter.filedialog = getattr(fake_tkinter, "filedialog", types.SimpleNamespace())

launcher_module = import_module("launcher")


class LauncherSupervisorCommandTests(unittest.TestCase):
    def _app(self, *, recording=False):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.enable_dataset_var = SimpleNamespace(get=lambda: recording)
        app._shutdown_in_progress = False
        app._supervisor_commands = Mock()
        app._publish_supervisor_observation = Mock()
        app.launch_server = Mock()
        app.stop_server = Mock()
        app.log_to_terminal = Mock()
        return app

    @staticmethod
    def _command(command_type):
        return {"command_id": "command", "type": command_type}

    def test_web_start_uses_existing_launcher_start_on_tk_thread(self):
        app = self._app()
        app._camera_server_running = Mock(side_effect=[False, True])

        app._execute_supervisor_command(self._command("server.start"))

        app.launch_server.assert_called_once_with()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

    def test_web_start_cannot_bypass_recording_dataset_confirmation(self):
        app = self._app(recording=True)
        app._camera_server_running = Mock(return_value=False)

        app._execute_supervisor_command(self._command("server.start"))

        app.launch_server.assert_not_called()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["reason_code"], "recording_start_requires_desktop")

    def test_web_stop_uses_existing_immediate_stop_path(self):
        app = self._app()
        app._camera_server_running = Mock(return_value=True)

        app._execute_supervisor_command(self._command("server.stop"))

        app.stop_server.assert_called_once_with()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

    def test_web_camera_profile_updates_existing_launcher_settings_when_stopped(self):
        app = self._app()
        app._camera_server_running = Mock(return_value=False)
        app._camera_profile_transition_active = Mock(return_value=False)
        app.camera_resolution_var = Mock()
        app.camera_fps_var = Mock()
        app.save_config = Mock()
        app._refresh_camera_profile_controls = Mock()
        command = {
            **self._command("camera.profile"),
            "payload": {"resolution": "960x720", "fps": 30},
        }

        app._execute_supervisor_command(command)

        app.camera_resolution_var.set.assert_called_once_with("960x720")
        app.camera_fps_var.set.assert_called_once_with("30")
        app.save_config.assert_called_once_with()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

    def test_web_camera_profile_cannot_change_while_server_runs(self):
        app = self._app()
        app._camera_server_running = Mock(return_value=True)
        app._camera_profile_transition_active = Mock(return_value=False)
        command = {
            **self._command("camera.profile"),
            "payload": {"resolution": "960x720", "fps": 30},
        }

        app._execute_supervisor_command(command)

        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["reason_code"], "server_must_be_stopped")

    def test_web_camera_profile_restart_uses_controlled_launcher_shutdown(self):
        app = self._app()
        app._camera_server_running = Mock(return_value=True)
        app._camera_profile_transition_active = Mock(return_value=False)
        app._camera_profile_busy_reason = Mock(return_value=None)
        app._query_backend_dataset_state = Mock(
            return_value={"recording": False, "configured": True}
        )
        app.camera_resolution_var = Mock()
        app.camera_fps_var = Mock()
        app._selected_camera_profile = Mock(return_value=(960, 720, 30))
        app._active_camera_profile = (640, 480, 30)
        app.save_config = Mock()
        app._refresh_camera_profile_controls = Mock()
        app._request_shutdown = Mock()

        app._execute_supervisor_command(
            {
                **self._command("camera.profile.restart"),
                "payload": {
                    "resolution": "960x720",
                    "fps": 30,
                    "confirmed": True,
                },
            }
        )

        self.assertTrue(app._camera_profile_restart_pending)
        self.assertTrue(app._camera_profile_requires_new_dataset)
        app._request_shutdown.assert_called_once_with(close_after=False)
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

    def test_web_camera_scan_and_roles_reuse_launcher_persistence(self):
        app = self._app()
        app._camera_server_running = Mock(return_value=False)
        app.scan_windows_usb_devices = Mock(return_value="usb listing")
        candidate = {
            "busid": "6-1",
            "vidpid": "1234:5678",
            "usb_name": "Camera A",
        }
        app.build_windows_camera_candidates = Mock(return_value=[candidate])
        app._camera_role_key = Mock(return_value="camera-key")
        app._load_camera_roles = Mock(return_value={"camera-key": "right_wrist"})
        app._save_camera_roles = Mock()
        app._start_supervisor_camera_previews = Mock()
        app._supervisor_camera_candidates = []
        app._supervisor_camera_scan_status = "idle"

        app._execute_supervisor_command(self._command("camera.scan"))

        self.assertEqual(app._supervisor_camera_scan_status, "running")
        app._start_supervisor_camera_previews.assert_called_once_with()
        self.assertEqual(
            app._supervisor_camera_candidates[0]["role"], "right_wrist"
        )
        app._supervisor_camera_scan_status = "succeeded"

        roles = {
            **self._command("camera.roles"),
            "payload": {
                "assignments": [
                    {"key": "camera-key", "role": "overhead"}
                ]
            },
        }
        app._execute_supervisor_command(roles)

        app._save_camera_roles.assert_called_once()
        self.assertEqual(app.pending_camera_roles[0]["role"], "overhead")
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

    def test_web_teleop_settings_use_existing_live_runtime_path(self):
        app = self._app()
        app.precision_var = Mock()
        app.gripper_trigger_mode_var = Mock()
        app.motion_smoothing_var = Mock()
        app.gripper_speed_mode_var = Mock()
        app.write_runtime_settings = Mock()
        payload = {
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Close",
            "motion_smoothing": "Smooth",
            "gripper_speed_mode": "Slow",
        }

        app._execute_supervisor_command(
            {
                **self._command("teleop.settings"),
                "payload": payload,
            }
        )

        app.precision_var.set.assert_called_once_with("2:1 (Delicate)")
        app.gripper_trigger_mode_var.set.assert_called_once_with(
            "Press Trigger to Close"
        )
        app.motion_smoothing_var.set.assert_called_once_with("Smooth")
        app.gripper_speed_mode_var.set.assert_called_once_with("Slow")
        app.write_runtime_settings.assert_called_once_with(quiet=False)

    def test_snapshot_reports_owned_lifecycle_and_configured_recording_state(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.server_process = SimpleNamespace(poll=lambda: None)
        app._shutdown_in_progress = False
        app._supervisor_backend_ready = True
        app._supervisor_server_started_at = "2026-07-30T10:00:00Z"
        app._supervisor_server_stopped_at = None
        app._supervisor_last_exit_code = None
        app._supervisor_last_error_code = None
        app._backend_session_id = "session"
        app._active_camera_profile = None
        app.detected_cameras = []
        app._dataset_validation_state = "not_validated"
        app._deep_validation_active = False
        app._train_process = None
        app._policy_process = None
        app._train_run_id = None
        app._train_step = 0
        app._train_total = 0
        app._train_loss = None
        app._train_stop_requested = False
        app._reset_executing = False
        app._ckpt_valid = False
        app._camera_profile_restart_pending = False
        app._camera_profile_requires_new_dataset = False
        app.enable_dataset_var = SimpleNamespace(get=lambda: True)
        app.dataset_name_var = SimpleNamespace(get=lambda: "recording")
        app.train_policy_var = SimpleNamespace(get=lambda: "act")
        app._selected_camera_profile = Mock(return_value=(640, 480, 30))
        app._camera_profile_busy_reason = Mock(return_value=None)
        app.current_runtime_settings = Mock(return_value={})
        app._supervisor_logs = Mock()
        app._supervisor_logs.read.return_value = {"latest_cursor": 7}
        app._supervisor_bridge = Mock()

        app._publish_supervisor_observation()

        observation = app._supervisor_bridge.publish.call_args.args[0]
        self.assertEqual(observation["server"]["status"], "running")
        self.assertEqual(
            observation["server"]["started_at"], "2026-07-30T10:00:00Z"
        )
        self.assertEqual(observation["recording"]["status"], "configured")
        self.assertEqual(
            observation["settings"]["desired"]["camera_profile"],
            {
                "resolution": "640x480",
                "fps": 30,
                "resolution_options": ["640x480", "960x720", "1280x960"],
                "fps_options": [15, 20, 30, 60],
            },
        )


if __name__ == "__main__":
    unittest.main()

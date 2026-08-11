import sys
import queue
import tempfile
import threading
import types
import unittest
from datetime import datetime, timezone
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

fake_ctk = sys.modules.setdefault("customtkinter", types.ModuleType("customtkinter"))
fake_ctk.CTk = object
fake_ctk.set_appearance_mode = lambda *_args: None
fake_ctk.set_default_color_theme = lambda *_args: None
fake_tkinter = sys.modules.setdefault("tkinter", types.ModuleType("tkinter"))
fake_tkinter.filedialog = getattr(fake_tkinter, "filedialog", types.SimpleNamespace())
fake_tkinter.TclError = getattr(
    fake_tkinter, "TclError", type("TclError", (Exception,), {})
)

launcher_module = import_module("launcher")


def attached_lifecycle(process, session_id="session", *, ready=False, clock=None):
    """Create the sole backend owner state required by a launcher test."""
    lifecycle = launcher_module.BackendLifecycle(clock=clock)
    lifecycle.begin()
    lifecycle.attach_process(process, session_id)
    if ready:
        lifecycle.mark_ready(process)
    return lifecycle


class LauncherSupervisorCommandTests(unittest.TestCase):
    def _app(self, *, recording=False):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.enable_dataset_var = SimpleNamespace(get=lambda: recording)
        app._backend_lifecycle = launcher_module.BackendLifecycle()
        app._supervisor_commands = Mock()
        app._publish_supervisor_observation = Mock()
        app.launch_server = Mock()
        app.stop_server = Mock()
        app.log_to_terminal = Mock()
        return app

    @staticmethod
    def _command(command_type):
        return {"command_id": "command", "type": command_type}

    def test_dashboard_commands_are_drained_when_state_publish_fails(self):
        app = self._app()
        command = self._command("server.start")
        app._publish_supervisor_observation.side_effect = RuntimeError("bad state")
        app._supervisor_commands.take.side_effect = [command, None]
        app._execute_supervisor_command = Mock()
        app.after = Mock()

        app._poll_supervisor_runtime()

        app._execute_supervisor_command.assert_called_once_with(command)
        app.after.assert_called_once_with(200, app._poll_supervisor_runtime)

    def test_browser_owner_loop_runs_cycles_without_tk_after(self):
        app = Mock()
        app._root_destroy_expected = False
        app.tk.dooneevent.return_value = 0

        def stop_after_two_cycles():
            if app._run_supervisor_cycle.call_count >= 2:
                app._root_destroy_expected = True

        app._run_supervisor_cycle.side_effect = stop_after_two_cycles

        launcher_module._run_browser_supervisor_loop(
            app, tick_seconds=0, sleep_seconds=0
        )

        app.tk.dooneevent.assert_called_once()
        self.assertEqual(app._run_supervisor_cycle.call_count, 2)
        app.after.assert_not_called()

    def test_browser_lifecycle_presentation_does_not_touch_hidden_controls(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._browser_only = True
        app._launcher_settings = launcher_module.LauncherSettings()
        app.btn_launch = Mock()
        app.btn_estop = Mock()
        app.btn_return_start = Mock()
        app.btn_policy_stop_server = Mock()
        app.camera_resolution_menu = Mock()
        app.camera_fps_menu = Mock()
        app.btn_apply_camera_profile = Mock()
        app.camera_profile_status_label = Mock()

        app._show_server_idle_controls()
        app._show_server_starting_controls()
        app._show_server_running_controls()
        app._show_server_stopping_controls()
        app._refresh_camera_profile_controls()
        app._update_reset_button_state()
        app._update_policy_server_button_visibility()
        app._set_launcher_settings(recording_enabled=True)

        self.assertTrue(app._launcher_settings.recording_enabled)
        for control in (
            app.btn_launch,
            app.btn_estop,
            app.btn_return_start,
            app.btn_policy_stop_server,
            app.camera_resolution_menu,
            app.camera_fps_menu,
            app.btn_apply_camera_profile,
            app.camera_profile_status_label,
        ):
            control.configure.assert_not_called()
            control.set.assert_not_called()

    def test_browser_owner_loop_finishes_shutdown_before_exiting(self):
        app = Mock()
        app._root_destroy_expected = False

        def finish_after_two_cycles():
            if app._run_supervisor_cycle.call_count >= 2:
                app._root_destroy_expected = True

        app._run_supervisor_cycle.side_effect = finish_after_two_cycles
        app.tk.dooneevent.return_value = 0

        launcher_module._run_browser_supervisor_loop(
            app, tick_seconds=0, sleep_seconds=0
        )

        self.assertEqual(app._run_supervisor_cycle.call_count, 2)

    def test_browser_owner_loop_bounds_continuous_tk_events(self):
        app = Mock()
        app._root_destroy_expected = False
        app.tk.dooneevent.return_value = 1

        def stop_after_two_cycles():
            if app._run_supervisor_cycle.call_count >= 2:
                app._root_destroy_expected = True

        app._run_supervisor_cycle.side_effect = stop_after_two_cycles

        launcher_module._run_browser_supervisor_loop(
            app, tick_seconds=0, sleep_seconds=0, max_tk_events=3
        )

        self.assertEqual(app._run_supervisor_cycle.call_count, 2)
        self.assertEqual(app.tk.dooneevent.call_count, 3)

    def test_browser_owner_loop_uses_the_shared_host_when_present(self):
        app = Mock()
        app._root_destroy_expected = False
        app._supervisor_host = Mock()
        app.tk.dooneevent.return_value = 0

        def finish_after_two_cycles():
            if app._supervisor_host.run_once.call_count >= 2:
                app._root_destroy_expected = True

        app._supervisor_host.run_once.side_effect = finish_after_two_cycles

        launcher_module._run_browser_supervisor_loop(
            app, tick_seconds=0, sleep_seconds=0
        )

        self.assertEqual(app._supervisor_host.run_once.call_count, 2)
        app._run_supervisor_cycle.assert_not_called()

    def test_browser_owner_loop_does_not_hide_unexpected_tcl_failure(self):
        app = Mock()
        app._root_destroy_expected = False
        app.tk.dooneevent.side_effect = launcher_module.tkinter.TclError(
            "unexpected"
        )

        with self.assertRaises(launcher_module.tkinter.TclError):
            launcher_module._run_browser_supervisor_loop(
                app, tick_seconds=0, sleep_seconds=0
            )

    def test_dashboard_command_completes_when_final_state_publish_fails(self):
        app = self._app()
        app._publish_supervisor_observation.side_effect = RuntimeError("bad state")

        app._execute_supervisor_command(self._command("unknown"))

        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["reason_code"], "unknown_command")
        app.log_to_terminal.assert_called_once_with(
            "Remote dashboard state update failed: RuntimeError: bad state\n"
        )

    def test_apply_command_returns_a_result_without_owning_queue_completion(self):
        app = self._app()

        result = app._apply_supervisor_command(self._command("unknown"))

        self.assertEqual(
            result, {"status": "rejected", "reason_code": "unknown_command"}
        )
        app._supervisor_commands.complete.assert_not_called()
        app._publish_supervisor_observation.assert_not_called()

    def test_accepted_dashboard_command_never_calls_tk_from_https_worker(self):
        app = self._app()
        app._supervisor_state = SimpleNamespace(instance_id="supervisor")
        app._supervisor_commands.submit.return_value = {"status": "accepted"}
        app.after = Mock()

        result = app._dispatch_supervisor_command(
            "health.refresh", {"command_id": "health-1", "payload": {}}
        )

        self.assertEqual(result["status"], "accepted")
        app.after.assert_not_called()

    def test_browser_dashboard_dispatch_routes_through_shared_host(self):
        app = self._app()
        app._supervisor_host = Mock()
        app._supervisor_host.dispatch_command.return_value = {
            "status": "accepted",
            "operation_id": "start-1",
        }
        app._supervisor_debug_logs_enabled = False

        result = app._dispatch_supervisor_command(
            "start", {"command_id": "start-1", "payload": {}}
        )

        self.assertEqual(result["status"], "accepted")
        app._supervisor_host.dispatch_command.assert_called_once_with(
            "start", {"command_id": "start-1", "payload": {}}
        )
        app._supervisor_commands.submit.assert_not_called()

    def test_browser_host_reuses_launcher_runtime_and_owns_start_admission(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._supervisor_state = launcher_module.SupervisorStateStore()
        app._supervisor_logs = launcher_module.FilteredLogBuffer()
        app._supervisor_ai_logs = launcher_module.FilteredLogBuffer()
        app._supervisor_bridge = launcher_module.LauncherStateBridge(
            app._supervisor_state
        )
        app._supervisor_commands = launcher_module.SupervisorCommandQueue(
            app._supervisor_state.instance_id
        )
        app._supervisor_events = queue.Queue()
        app._backend_lifecycle = launcher_module.BackendLifecycle()
        app._startup_stop_event = threading.Event()
        app._startup_in_progress = False
        app._windows_camera_assignments = launcher_module.CameraAssignmentState()
        app._supervisor_debug_logs_enabled = False
        app._apply_supervisor_command = Mock(return_value={"status": "succeeded"})
        app._build_supervisor_observation = Mock(
            return_value={"server": {"status": "starting", "ready": False}}
        )
        app._apply_supervisor_event = Mock()
        app._recover_supervisor_cycle = Mock()

        app._supervisor_host = app._create_supervisor_host()
        response = app._dispatch_supervisor_command(
            "start", {"command_id": "start-1", "payload": {}}
        )

        self.assertEqual(response["status"], "accepted")
        self.assertTrue(app._startup_in_progress)
        self.assertEqual(app._backend_lifecycle.snapshot()["status"], "starting")
        self.assertIs(app._supervisor_host.state_store, app._supervisor_state)
        self.assertIs(app._supervisor_host.command_queue, app._supervisor_commands)
        self.assertIs(app._supervisor_host.events, app._supervisor_events)
        self.assertIs(app._supervisor_host.lifecycle, app._backend_lifecycle)

        app._supervisor_host.run_once()
        app._apply_supervisor_command.assert_called_once()

    def test_headless_lifecycle_logs_still_reach_dashboard_buffer(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.terminal = None
        app._launcher_settings = launcher_module.LauncherSettings()
        app._supervisor_logs = launcher_module.FilteredLogBuffer()
        app._terminal_log_compactor = launcher_module.NormalModeLogCompactor()
        app._webxr_log_active = False

        app.log_to_terminal("Server lifecycle message\n")

        entries = app._supervisor_logs.read(after=0, limit=10)["entries"]
        self.assertEqual(entries[0]["line"], "Server lifecycle message")

    def test_supervisor_event_is_applied_by_runtime_poll(self):
        app = self._app()
        app._supervisor_events = queue.Queue()
        app._supervisor_commands.take.return_value = None
        app.after = Mock()
        app._finish_supervisor_camera_scan = Mock()
        event = {"type": "camera_scan_finished"}

        app._queue_supervisor_event(event)
        app._finish_supervisor_camera_scan.assert_not_called()
        app._poll_supervisor_runtime()

        app._finish_supervisor_camera_scan.assert_called_once_with(event)
        app.after.assert_called_once_with(200, app._poll_supervisor_runtime)

    def test_backend_ready_output_is_applied_as_a_supervisor_event(self):
        app = self._app()
        process = object()
        identity = object()
        app.server_process = process
        app._backend_lifecycle = attached_lifecycle(process)
        app._supervisor_events = queue.Queue()
        app._on_backend_ready = Mock()
        app._process_is_live = Mock(return_value=True)

        app._queue_supervisor_event(
            {
                "type": "backend_output",
                "process": process,
                "line": "Starting teleop loop.\n",
            }
        )
        app._queue_supervisor_event(
            {"type": "backend_ready", "process": process, "identity": identity}
        )
        app._drain_supervisor_events()

        app.log_to_terminal.assert_called_once_with("Starting teleop loop.\n")
        app._on_backend_ready.assert_called_once_with(identity)

    def test_stale_backend_events_do_not_affect_replacement_process(self):
        app = self._app()
        old_process = Mock()
        replacement_process = object()
        app.server_process = replacement_process
        app._backend_lifecycle = attached_lifecycle(replacement_process)
        app._supervisor_events = queue.Queue()
        app._on_backend_ready = Mock()
        app._finish_backend_output = Mock()

        for event_type in ("backend_output", "backend_ready", "backend_exited"):
            event = {"type": event_type, "process": old_process}
            if event_type == "backend_output":
                event["line"] = "Starting teleop loop.\n"
            app._queue_supervisor_event(event)
        app._drain_supervisor_events()

        app.log_to_terminal.assert_not_called()
        app._on_backend_ready.assert_not_called()
        app._finish_backend_output.assert_not_called()

    def test_backend_reader_attaches_identity_to_ready_and_exit_events(self):
        app = self._app()
        process = SimpleNamespace(
            stdout=SimpleNamespace(
                readline=iter(["Starting teleop loop\n", ""]).__next__,
                close=Mock(),
            ),
            wait=Mock(),
        )
        identity = object()
        app._supervisor_events = queue.Queue()

        app.read_process_output(process, identity)

        events = [app._supervisor_events.get_nowait() for _ in range(3)]
        self.assertEqual(events[0]["type"], "backend_output")
        self.assertIs(events[0]["identity"], identity)
        self.assertEqual(events[1], {
            "type": "backend_ready",
            "process": process,
            "identity": identity,
        })
        self.assertEqual(events[2], {
            "type": "backend_exited",
            "process": process,
            "identity": identity,
        })

    def test_web_start_uses_existing_launcher_start_on_tk_thread(self):
        app = self._app()
        app._camera_server_running = Mock(side_effect=[False, True])

        app._execute_supervisor_command(self._command("server.start"))

        app.launch_server.assert_called_once_with()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

    def test_web_system_toggles_update_plain_settings_and_desktop_controls(self):
        app = self._app()
        app._camera_server_running = Mock(return_value=False)
        app.dummy_var = Mock()
        app.no_cameras_var = Mock()
        app.debug_logs_var = Mock()

        app._execute_supervisor_command(
            {
                **self._command("launcher.toggles"),
                "payload": {
                    "dummy_mode": True,
                    "no_cameras_mode": True,
                    "debug_logs": False,
                },
            }
        )

        app.dummy_var.set.assert_called_once_with(True)
        app.no_cameras_var.set.assert_called_once_with(True)
        app.debug_logs_var.set.assert_called_once_with(False)
        self.assertTrue(app._launcher_settings.dummy_mode)
        self.assertTrue(app._launcher_settings.no_cameras_mode)
        self.assertFalse(app._launcher_settings.debug_logs)
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["status"], "succeeded"
        )

    def test_web_recording_start_requires_an_explicit_resume_or_new_decision(self):
        app = self._app(recording=True)
        app._camera_server_running = Mock(return_value=False)
        app.dataset_name_var = Mock()
        app.dataset_name_var.get.return_value = "pick_plush"
        app.repo_var = Mock()
        app.repo_var.get.return_value = "my_org/pick_plush"
        app._camera_profile_requires_new_dataset = False

        app._execute_supervisor_command(self._command("server.start"))

        app.launch_server.assert_not_called()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["reason_code"], "recording_target_confirmation_required")

    def test_web_recording_resume_uses_existing_launch_path_after_validation(self):
        app = self._app(recording=True)
        app._camera_server_running = Mock(side_effect=[False, True])
        app.dataset_name_var = Mock()
        app.dataset_name_var.get.return_value = "pick_plush"
        app.repo_var = Mock()
        app.repo_var.get.return_value = "my_org/pick_plush"
        app._camera_profile_requires_new_dataset = False
        with tempfile.TemporaryDirectory() as temp_root:
            config = Path(temp_root) / "config.yaml"
            target = Path(temp_root) / "datasets" / "recorded" / "my_org__pick_plush"
            (target / "meta").mkdir(parents=True)
            (target / "meta" / "info.json").write_text("{}", encoding="utf-8")
            with patch.object(launcher_module, "CONFIG_PATH", config):
                app._execute_supervisor_command(
                    {**self._command("server.start"), "payload": {"recording_mode": "resume"}}
                )

        app.launch_server.assert_called_once_with(recording_target_confirmed=True)
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

    def test_web_recording_new_name_must_not_overwrite_existing_dataset(self):
        app = self._app(recording=True)
        app._camera_server_running = Mock(return_value=False)
        app.dataset_name_var = Mock()
        app.dataset_name_var.get.return_value = "pick_plush"
        app.repo_var = Mock()
        app.repo_var.get.return_value = "my_org/pick_plush"
        app._camera_profile_requires_new_dataset = False
        with tempfile.TemporaryDirectory() as temp_root:
            config = Path(temp_root) / "config.yaml"
            target = Path(temp_root) / "datasets" / "recorded" / "my_org__other"
            target.mkdir(parents=True)
            with patch.object(launcher_module, "CONFIG_PATH", config):
                app._execute_supervisor_command(
                    {
                        **self._command("server.start"),
                        "payload": {"recording_mode": "new", "new_dataset_name": "other"},
                    }
                )
        app.launch_server.assert_not_called()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["reason_code"], "dataset_already_exists")

    def test_web_stop_uses_captured_shutdown_request(self):
        app = self._app()
        process = Mock()
        app._backend_lifecycle = attached_lifecycle(process, ready=True)
        app._windows_supervisor_backend = None
        app._camera_server_running = Mock(return_value=True)
        app._begin_shutdown = Mock()

        app._execute_supervisor_command(self._command("server.stop"))

        shutdown_request = app._begin_shutdown.call_args.args[0]
        self.assertIs(shutdown_request.process, process)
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
        candidate = {
            "name": "Windows Camera 4",
            "windows_index": 4,
            "camera_key": "windows-index:4",
            "preview_id": "0123456789abcdef",
            "preview_status": "ready",
            "key": "camera-key",
            "role": "right_wrist",
        }
        app._save_camera_roles = Mock()
        app._start_supervisor_windows_camera_scan = Mock()
        app._camera_assignments().candidates = [candidate]
        app._camera_assignments().scan_status = "idle"

        app._execute_supervisor_command(self._command("camera.scan"))

        self.assertEqual(app._camera_assignments().scan_status, "running")
        app._start_supervisor_windows_camera_scan.assert_called_once_with()
        app._camera_assignments().candidates = [candidate]
        app._camera_assignments().scan_status = "succeeded"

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
        self.assertEqual(app.pending_camera_roles[0]["windows_index"], 4)
        self.assertIsNone(app.pending_camera_roles[0]["busid"])
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

    def test_web_camera_scan_rejects_an_overlapping_scan(self):
        app = self._app()
        app._camera_server_running = Mock(return_value=False)
        app._camera_assignments().scan_status = "running"
        app._start_supervisor_windows_camera_scan = Mock()

        app._execute_supervisor_command(self._command("camera.scan"))

        app._start_supervisor_windows_camera_scan.assert_not_called()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["reason_code"], "camera_scan_active")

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

    def test_web_recording_config_only_updates_stopped_launcher_settings(self):
        app = self._app()
        app.enable_dataset_var = Mock()
        app._camera_server_running = Mock(return_value=False)
        app.dataset_name_var = Mock()
        app.repo_var = Mock()
        app.push_hub_var = Mock()
        app.save_config = Mock()
        payload = {
            "enabled": True,
            "dataset_name": "pick_plush_v1",
            "repository_id": "my_org/pick_plush_v1",
            "push_to_hub": False,
        }

        app._execute_supervisor_command(
            {**self._command("recording.config"), "payload": payload}
        )

        app.enable_dataset_var.set.assert_called_once_with(True)
        app.dataset_name_var.set.assert_called_once_with("pick_plush_v1")
        app.repo_var.set.assert_called_once_with("my_org/pick_plush_v1")
        app.push_hub_var.set.assert_called_once_with(False)
        app.save_config.assert_called_once_with()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

    def test_web_deep_validation_uses_existing_launcher_actions(self):
        app = self._app()
        app._deep_validation_active = False
        app._validate_thread = None
        app.dataset_path_var = SimpleNamespace(get=lambda: "C:/datasets/selected")
        app.deep_validate_dataset = Mock()

        app._execute_supervisor_command(self._command("validation.deep.start"))

        app.deep_validate_dataset.assert_called_once_with()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

        app._deep_validation_active = True
        app.cancel_deep_validation = Mock()
        app._execute_supervisor_command(self._command("validation.deep.cancel"))
        app.cancel_deep_validation.assert_called_once_with()

    def test_web_policy_controls_reuse_existing_launcher_motion_paths(self):
        app = self._app()
        app._policy_process = None
        app._policy_start_after_backend = False
        app._policy_start_after_pose = False
        app._dataset_pose_executing = False
        app._ckpt_valid = True
        app._dataset_validation_state = "valid"
        app.start_policy_rollout = Mock()
        app.move_to_dataset_start_pose = Mock(return_value=True)
        app.log_ai = Mock()

        app._execute_supervisor_command(
            {
                **self._command("policy.start"),
                "payload": {"pose_notice_acknowledged": True},
            }
        )
        app.start_policy_rollout.assert_called_once_with()
        self.assertTrue(app._inference_pose_notice_acknowledged)
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["status"],
            "succeeded",
        )

        app._execute_supervisor_command(
            {
                **self._command("policy.pose"),
                "payload": {"pose_notice_acknowledged": True},
            }
        )
        app.move_to_dataset_start_pose.assert_called_once_with(auto_confirm=True)
        self.assertTrue(app._manual_pose_notice_acknowledged)

    def test_web_policy_stop_cancels_pending_start_without_new_motion(self):
        app = self._app()
        app._policy_process = None
        app._policy_start_after_backend = False
        app._policy_start_after_pose = True
        app.log_ai = Mock()

        app._execute_supervisor_command(self._command("policy.stop"))

        self.assertFalse(app._policy_start_after_pose)
        app.log_ai.assert_called_once()
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["status"],
            "succeeded",
        )

    def test_web_server_start_pose_reuses_existing_confirmed_reset(self):
        app = self._app()
        app._camera_server_running = Mock(return_value=True)
        app._backend_lifecycle = attached_lifecycle(object())
        app._reset_executing = False
        app._camera_profile_busy_reason = Mock(return_value=None)
        app.return_to_server_start_pose = Mock(
            side_effect=lambda **_kwargs: setattr(app, "_reset_executing", True)
        )

        app._execute_supervisor_command(
            {
                **self._command("server.reset_pose"),
                "payload": {"pose_notice_acknowledged": True},
            }
        )

        app.return_to_server_start_pose.assert_called_once_with(auto_confirm=True)
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["status"],
            "succeeded",
        )

    def test_web_can_import_an_existing_host_dataset(self):
        app = self._app()
        app._deep_validation_active = False
        app._validate_thread = None
        app.dataset_path_var = Mock()
        app.validate_selected_dataset = Mock()
        app._select_latest_trained_run_for_current_dataset = Mock()
        app.log_ai = Mock()
        app._supervisor_dataset_library_refresh_at = 10.0
        with tempfile.TemporaryDirectory() as temp_root:
            root = Path(temp_root)
            source = root / "external" / "run_a"
            source.mkdir(parents=True)
            (source / "marker.txt").write_text("dataset", encoding="utf-8")
            datasets = root / "project" / "datasets"
            (datasets / "imported").mkdir(parents=True)
            app._ensure_datasets_folders = Mock(return_value=datasets)

            app._execute_supervisor_command(
                {**self._command("dataset.import_path"), "payload": {"path": str(source)}}
            )
            imported = datasets / "imported" / "run_a"
            self.assertTrue((imported / "marker.txt").is_file())
            self.assertEqual(app._supervisor_dataset_library_refresh_at, 0.0)
            app._select_latest_trained_run_for_current_dataset.assert_called_once_with()

    def test_dataset_selection_prefers_latest_remembered_training(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._refresh_trained_run_choices = Mock()
        app._trained_run_choices = {
            "latest / 100000": "/home/pavlo/latest/checkpoints/100000",
            "older / 050000": "/home/pavlo/older/checkpoints/050000",
        }
        app._select_trained_run = Mock()

        app._select_latest_trained_run_for_current_dataset()

        app._select_trained_run.assert_called_once_with("latest / 100000")

    def test_web_manual_checkpoint_path_reuses_checkpoint_inspection(self):
        app = self._app()
        app.ckpt_path_var = Mock()
        app._ckpt_valid = True
        app.inspect_checkpoint_basic = Mock()

        with patch.object(
            launcher_module,
            "to_wsl_path",
            return_value="/home/pavlo/run/checkpoints/050000",
        ):
            app._execute_supervisor_command(
                {
                    **self._command("checkpoint.select_path"),
                    "payload": {"path": "C:/run/checkpoints/050000"},
                }
            )

        app.ckpt_path_var.set.assert_called_once_with(
            "/home/pavlo/run/checkpoints/050000"
        )
        app.inspect_checkpoint_basic.assert_called_once_with()
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["status"],
            "succeeded",
        )

    def test_web_calibration_import_and_delete_require_a_stopped_server(self):
        content = {
            name: {
                "id": index,
                "drive_mode": 0,
                "homing_offset": 0,
                "range_min": 100,
                "range_max": 3900,
            }
            for index, name in enumerate(launcher_module.CALIBRATION_JOINT_ORDER, start=1)
        }
        app = self._app()
        app._camera_server_running = Mock(return_value=False)
        app._import_supervisor_calibration = Mock()
        app._delete_supervisor_calibration = Mock()

        app._execute_supervisor_command(
            {
                **self._command("calibration.import"),
                "payload": {"filename": "single_arm_right.json", "content": content},
            }
        )
        app._import_supervisor_calibration.assert_called_once_with(
            "single_arm_right.json", content
        )
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["status"],
            "succeeded",
        )

        app._execute_supervisor_command(self._command("calibration.delete"))
        app._delete_supervisor_calibration.assert_called_once_with()

        app._camera_server_running.return_value = True
        app._execute_supervisor_command(
            {
                **self._command("calibration.import"),
                "payload": {"filename": "single_arm_right.json", "content": content},
            }
        )
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["reason_code"],
            "server_must_be_stopped",
        )

    def test_calibration_document_requires_exact_six_joint_structure(self):
        valid = {
            name: {
                "id": index,
                "drive_mode": 0,
                "homing_offset": 0,
                "range_min": 100,
                "range_max": 3900,
            }
            for index, name in enumerate(launcher_module.CALIBRATION_JOINT_ORDER, start=1)
        }
        normalized = launcher_module.TelerobotLauncher._validate_calibration_document(valid)
        self.assertEqual(normalized, valid)
        invalid = dict(valid)
        invalid["gripper"] = {**valid["gripper"], "id": True}
        with self.assertRaises(ValueError):
            launcher_module.TelerobotLauncher._validate_calibration_document(invalid)

    def test_web_dataset_selection_is_confined_to_project_library_and_validates(self):
        app = self._app()
        app._deep_validation_active = False
        app._validate_thread = None
        app.dataset_path_var = Mock()
        app.validate_selected_dataset = Mock()
        with tempfile.TemporaryDirectory() as temp_root:
            root = Path(temp_root) / "datasets"
            selected = root / "recorded" / "run_a"
            selected.mkdir(parents=True)
            app._ensure_datasets_folders = Mock(return_value=root)
            app._execute_supervisor_command(
                {
                    **self._command("dataset.select"),
                    "payload": {"path": str(selected)},
                }
            )
            app.dataset_path_var.set.assert_called_once_with(str(selected.resolve()))
            app.validate_selected_dataset.assert_called_once_with()
            result = app._supervisor_commands.complete.call_args.args[1]
            self.assertEqual(result["status"], "succeeded")

            app._execute_supervisor_command(
                {
                    **self._command("dataset.select"),
                    "payload": {"path": str(root / "recorded")},
                }
            )
            result = app._supervisor_commands.complete.call_args.args[1]
            self.assertEqual(result["reason_code"], "dataset_not_in_library")

            app._execute_supervisor_command(
                {
                    **self._command("dataset.select"),
                    "payload": {"path": str(Path(temp_root) / "outside")},
                }
            )
            result = app._supervisor_commands.complete.call_args.args[1]
            self.assertEqual(result["reason_code"], "dataset_not_in_library")

    def test_supervisor_dataset_library_is_cached_between_state_publishes(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._supervisor_dataset_library_cache = []
        app._supervisor_dataset_library_refresh_at = 0.0
        with tempfile.TemporaryDirectory() as temp_root:
            root = Path(temp_root) / "datasets"
            item = root / "recorded" / "run_a"
            item.mkdir(parents=True)
            (root / "imported").mkdir()
            app.datasets_root = root
            with patch.object(
                launcher_module.time, "monotonic", return_value=100.0
            ):
                first = app._supervisor_dataset_library()
            self.assertEqual(first[0]["name"], "run_a")
            item.rmdir()
            with patch.object(
                launcher_module.time, "monotonic", return_value=101.0
            ):
                cached = app._supervisor_dataset_library()
            self.assertEqual(cached, first)
            with patch.object(
                launcher_module.time, "monotonic", return_value=103.0
            ):
                refreshed = app._supervisor_dataset_library()
            self.assertEqual(refreshed, [])

    def test_snapshot_reports_owned_lifecycle_and_configured_recording_state(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        process = SimpleNamespace(poll=lambda: None)
        app.server_process = process
        app._backend_lifecycle = attached_lifecycle(
            process,
            ready=True,
            clock=lambda: datetime(2026, 7, 30, 10, 0, tzinfo=timezone.utc),
        )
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
        app._supervisor_view_state = launcher_module.HeadlessSupervisorState(
            dataset_status_text="Dataset Status: Valid",
            dataset_summary_text="Episodes: 4\nFrames: 120\nStatus: PASS",
        )
        app._supervisor_view_state.training.policy = "act"
        app._launcher_settings = launcher_module.LauncherSettings(
            recording_enabled=True, dataset_name="recording"
        )
        app._selected_camera_profile = Mock(return_value=(640, 480, 30))
        app._camera_profile_busy_reason = Mock(return_value=None)
        app.current_runtime_settings = Mock(return_value={})
        app._supervisor_logs = Mock()
        app._supervisor_logs.read.return_value = {"latest_cursor": 7}
        app._supervisor_bridge = Mock()

        built = app._build_supervisor_observation()
        app._supervisor_bridge.publish.assert_not_called()

        published = app._publish_supervisor_observation()

        observation = app._supervisor_bridge.publish.call_args.args[0]
        self.assertEqual(built, published)
        self.assertEqual(observation["server"]["status"], "running")
        self.assertEqual(
            observation["server"]["started_at"], "2026-07-30T10:00:00Z"
        )
        self.assertEqual(observation["recording"]["status"], "configured")
        self.assertEqual(
            observation["validation"]["summary"],
            {
                "lines": ["Episodes: 4", "Frames: 120", "Status: PASS"],
                "status_text": "Dataset Status: Valid",
            },
        )
        self.assertEqual(
            observation["settings"]["desired"]["camera_profile"],
            {
                "resolution": "640x480",
                "fps": 30,
                "resolution_options": ["640x480", "960x720", "1280x960"],
                "fps_options": [15, 20, 30, 60],
            },
        )

    def test_dataset_change_resets_headless_pose_projection(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._supervisor_view_state = launcher_module.HeadlessSupervisorState(
            dataset_pose_status="Dataset start pose: ready"
        )
        app.dataset_path_var = SimpleNamespace(get=lambda: "/datasets/new")
        app._on_policy_runtime_context_changed = Mock()
        app._refresh_trained_run_choices = Mock()

        app._on_dataset_runtime_context_changed()

        self.assertEqual(app._supervisor_view_state.dataset_path, "/datasets/new")
        self.assertEqual(
            app._supervisor_view_state.dataset_pose_status,
            "Dataset start pose: not prepared",
        )


if __name__ == "__main__":
    unittest.main()

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from tests.support import module_available, skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if module_available("yaml"):
    from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor  # noqa: E402


class _Camera:
    def __init__(self):
        self.start_callback = None
        self.state = type(
            "State",
            (),
            {"pending_start": None, "scan_status": "idle", "candidates": []},
        )()
        self.queued = []
        self.state.workflow = "idle"
        self.state.launch_id = None

    def queue_start(self, payload):
        self.queued.append(dict(payload))
        self.state.pending_start = {"launch_id": "launch-1"}
        return True

    def cancel(self, launch_id=None, *, stop_scan=False):
        if self.state.pending_start is None:
            return False
        self.state.pending_start = None
        return True

    def start_scan(self):
        return True

    def apply_scan_event(self, _event):
        self.state.pending_start = None
        self.state.launch_id = None
        return "failed"

    def apply_probe_event(self, _event):
        self.state.pending_start = None
        self.state.launch_id = None
        return "failed"


@skip_unless_modules("yaml", purpose="headless supervisor settings tests")
class HeadlessBrowserSupervisorTests(unittest.TestCase):
    def test_fusion_commands_reach_controller_through_real_owner_queue(self):
        from launcher.dataset_fusion import FusionSnapshot
        from launcher.dataset_validation_controller import DatasetValidationController
        from launcher.dataset_workspace import DatasetWorkspaceService
        with tempfile.TemporaryDirectory() as directory:
            fusion = Mock()
            fusion.active = False
            fusion.snapshot.return_value = FusionSnapshot()
            validation = DatasetValidationController(
                event_sink=lambda _event: None, project_root=directory,
                command_builder=lambda *_args: [],
            )
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: False, stop_server=lambda *_args: None,
                dataset_workspace=DatasetWorkspaceService(Path(directory) / "datasets"),
                dataset_validation=validation, dataset_fusion=fusion,
            )
            for action, payload, method in (
                ("review", {"sources": ["source-a", "source-b"]}, "start_review"),
                ("start", {"sources": ["source-a", "source-b"], "name": "combined", "mode": "all", "seed": 0}, "start"),
                ("cancel", {}, "cancel"),
            ):
                response = supervisor.dispatch_command(
                    f"dataset.fusion.{action}", {"command_id": action, "payload": payload}
                )
                self.assertEqual(response["status"], "accepted")
                supervisor.run_once()
                getattr(fusion, method).assert_called_once()

    def test_fresh_session_resets_only_startup_switches(self):
        from launcher.launcher_settings import LauncherSettings

        saved = LauncherSettings(
            dummy_mode=True, no_cameras_mode=True, recording_enabled=False,
            dataset_name="keep_dataset", task="Keep the task", debug_logs=True,
            camera_resolution="960x720", reset_after_recording=False,
        )
        repository = Mock()
        repository.load.return_value = saved
        with tempfile.TemporaryDirectory() as directory:
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                settings_repository=repository,
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
            )
            self.assertEqual(supervisor.settings, saved.updated(
                dummy_mode=False, no_cameras_mode=False, recording_enabled=True,
            ))
            repository.save.assert_not_called()

    def test_server_restart_keeps_current_session_switches(self):
        from types import SimpleNamespace

        launches = []
        with tempfile.TemporaryDirectory() as directory:
            def launch(settings, *_args):
                launches.append(settings)
                lifecycle = supervisor.backend.lifecycle
                identity = lifecycle.attach_process(
                    SimpleNamespace(poll=lambda: None, returncode=None), "test",
                )
                lifecycle.mark_ready(identity)
                return True

            def stop(request):
                supervisor.backend.lifecycle.finish_shutdown(request.generation, exit_code=0)

            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=launch, stop_server=stop,
            )
            supervisor.update_settings(
                dummy_mode=True, no_cameras_mode=True, recording_enabled=False,
            )
            chosen = supervisor.settings
            for cycle in range(2):
                for action in ("start", "stop"):
                    supervisor.dispatch_command(action, self._command(action, f"{action}-{cycle}"))
                    supervisor.run_once()
                self.assertEqual(supervisor.backend.lifecycle.snapshot()["status"], "idle")
            self.assertEqual(launches, [chosen, chosen])
            self.assertEqual(supervisor.settings, chosen)

    def _supervisor(
        self, directory, *, no_cameras=True, camera=None, request_exit=None
    ):
        launches = []
        supervisor = HeadlessBrowserSupervisor(
            config_path=Path(directory) / "config.yaml",
            launch_server=lambda settings, event, payload, assignments: (
                launches.append((settings, event, dict(payload), list(assignments))) or True
            ),
            stop_server=lambda _request: None,
            camera_coordinator=camera,
            request_exit=request_exit,
        )
        supervisor.update_settings(
            no_cameras_mode=no_cameras,
            recording_enabled=False,
        )
        return supervisor, launches

    @staticmethod
    def _command(action, command_id):
        return {"command_id": command_id, "payload": {}}

    @staticmethod
    def _apply(supervisor, command_type, payload, command_id):
        submitted = supervisor.host.submit_command(
            {
                "command_id": command_id,
                "type": command_type,
                "supervisor_instance_id": supervisor.host.state_store.instance_id,
                "payload": payload,
            }
        )
        assert submitted["status"] == "accepted"
        supervisor.run_once()
        return supervisor.host.submit_command(
            {
                "command_id": command_id,
                "type": command_type,
                "supervisor_instance_id": supervisor.host.state_store.instance_id,
                "payload": payload,
            }
        )["result"]

    def test_normal_logs_hide_technical_lines_but_debug_logs_keep_them(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            hidden = [
                "Remote dashboard queued: server.start",
                "  Camera ready for 'workspace' on port 8766.",
                "  Connecting camera 'workspace'...",
                "[camera-bridge] Camera 0: 640x480@60 OK",
                "⏳ Connecting the robot arm…",
                ">> Scanning Windows for USB Devices...",
                ">> Setting up Robot Arm...",
            ]
            for line in hidden:
                supervisor.host.log_buffer.append(line)
            self.assertEqual(
                supervisor.host.log_buffer.read(after=0, limit=20)["entries"], []
            )
            supervisor.update_settings(debug_logs=True)
            line = hidden[0]
            supervisor.host.log_buffer.append(line)
            self.assertEqual(
                supervisor.host.log_buffer.read(after=0, limit=20)["entries"][0]["line"],
                line,
            )

    def test_observation_reports_platform_camera_state(self):
        with tempfile.TemporaryDirectory() as directory:
            cameras = [{"role": "right_wrist", "status": "ready"}]
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                camera_snapshot=lambda: cameras,
            )
            observation = supervisor._build_observation()
            self.assertEqual(observation["cameras"], cameras)
            self.assertIsNot(observation["cameras"][0], cameras[0])

    def test_backend_output_publishes_truthful_session_quality(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            supervisor._settings = supervisor.settings.updated(recording_enabled=True)
            supervisor._runtime_telemetry.begin_session(recording_enabled=True)
            for line in (
                "⏱ Loop 400 | camera: workspace 27.5fps, right_wrist 29.6fps | loop fps: 900.0",
                "🔴 Recording episode...",
                "✅ Episode 1 saved (300 total frames)",
                "Camera cadence: workspace 27.1 distinct FPS, right_wrist 29.4 distinct FPS",
            ):
                supervisor._apply_event({"type": "backend_output", "line": line})
            observation = supervisor._build_observation()
            telemetry = observation["settings"]["desired"]["runtime_telemetry"]
            self.assertEqual(telemetry["control_target_hz"], 30)
            self.assertEqual(telemetry["camera_distinct_fps"]["right_wrist"], 29.6)
            self.assertEqual(telemetry["last_saved_camera_fps"]["right_wrist"], 29.4)
            self.assertEqual(observation["recording"]["status"], "finalized")
            self.assertEqual(observation["recording"]["episode_index"], 1)
            supervisor.run_once()
            public = supervisor.host.snapshot()
            self.assertEqual(
                public["settings"]["desired"]["runtime_telemetry"], telemetry
            )
            self.assertEqual(public["recording"]["status"], "finalized")

    def test_direct_camera_free_start_uses_host_backend_and_immutable_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, launches = self._supervisor(directory)
            response = supervisor.dispatch_command("start", self._command("start", "start-1"))
            self.assertEqual(response["status"], "accepted")
            supervisor.run_once()
            self.assertEqual(launches[0][0], supervisor.settings)
            self.assertEqual(launches[0][3], [])
            self.assertEqual(supervisor.backend.lifecycle.snapshot()["status"], "starting")

    def test_disabled_recording_ignores_stale_dataset_decision_on_first_start(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            supervisor.recording_target.prepare = Mock(side_effect=AssertionError("must not prepare"))
            supervisor.backend.execute_command = Mock(return_value={"status": "succeeded"})
            result = supervisor._start_backend(
                {"recording_mode": "new", "new_dataset_name": "stale", "task_instruction": "stale"}, []
            )
            self.assertEqual(result["status"], "succeeded")
            payload = supervisor.backend.execute_command.call_args.args[0]
            self.assertEqual(payload["payload"], {"camera_assignments": []})

    def test_camera_start_is_paused_for_existing_coordinator_not_reimplemented(self):
        with tempfile.TemporaryDirectory() as directory:
            camera = _Camera()
            supervisor, launches = self._supervisor(directory, no_cameras=False, camera=camera)
            response = supervisor.dispatch_command("start", self._command("start", "start-1"))
            self.assertEqual(response["status"], "accepted")
            supervisor.run_once()
            self.assertEqual(camera.queued, [{}])
            self.assertEqual(launches, [])
            self.assertEqual(supervisor.backend.lifecycle.snapshot()["status"], "starting")
            self.assertIs(camera.start_callback.__self__, supervisor)
            self.assertIs(camera.event_sink.__self__, supervisor)

    def test_failed_admitted_camera_event_aborts_lifecycle_and_allows_retry(self):
        for event_type in ("camera_scan_finished", "camera_probe_finished"):
            with self.subTest(event_type=event_type), tempfile.TemporaryDirectory() as directory:
                camera = _Camera()
                supervisor, _launches = self._supervisor(directory, no_cameras=False, camera=camera)
                self.assertIsNone(supervisor.backend.accept_start_request())
                camera.state.pending_start = {"launch_id": "launch-1"}
                supervisor._apply_event({"type": event_type, "process": object(), "generation": 1})
                self.assertEqual(supervisor.backend.lifecycle.snapshot()["status"], "idle")
                self.assertEqual(supervisor.backend.accept_start_request(), None)

    def test_stale_or_standalone_camera_failure_does_not_abort_start(self):
        for event_type, method in (("camera_scan_finished", "apply_scan_event"), ("camera_probe_finished", "apply_probe_event")):
            for result, pending in (("stale", {"launch_id": "new-launch"}), ("failed", None)):
                with self.subTest(event_type=event_type, result=result), tempfile.TemporaryDirectory() as directory:
                    camera = _Camera()
                    supervisor, _launches = self._supervisor(directory, no_cameras=False, camera=camera)
                    self.assertIsNone(supervisor.backend.accept_start_request())
                    camera.state.pending_start = pending
                    setattr(camera, method, Mock(return_value=result))
                    supervisor.backend.reject_admitted_start = Mock()
                    supervisor._apply_event({"type": event_type})
                    supervisor.backend.reject_admitted_start.assert_not_called()
                    self.assertEqual(supervisor.backend.lifecycle.snapshot()["status"], "starting")

    def test_rejected_recording_preflight_restores_idle_lifecycle(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, launches = self._supervisor(directory)
            supervisor._settings = supervisor.settings.updated(
                recording_enabled=True,
                dataset_name="existing_data",
            )

            response = supervisor.dispatch_command(
                "start", self._command("start", "start-rejected")
            )
            self.assertEqual(response["status"], "accepted")
            supervisor.run_once()

            self.assertEqual(launches, [])
            lifecycle = supervisor.backend.lifecycle.snapshot()
            self.assertEqual(lifecycle["status"], "idle")
            self.assertEqual(
                lifecycle["last_error_code"],
                "recording_target_confirmation_required",
            )

    def test_unsupported_commands_are_explicitly_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            result = supervisor.host.submit_command(
                {
                    "command_id": "policy-1",
                    "type": "policy.start",
                    "supervisor_instance_id": supervisor.host.state_store.instance_id,
                    "payload": {},
                }
            )
            self.assertEqual(result["status"], "accepted")
            supervisor.run_once()
            replay = supervisor.host.submit_command(
                {
                    "command_id": "policy-1",
                    "type": "policy.start",
                    "supervisor_instance_id": supervisor.host.state_store.instance_id,
                    "payload": {},
                }
            )
            self.assertEqual(replay["result"]["reason_code"], "unsupported_headless_command")

    def test_dispatch_rejects_unsupported_action_before_queue_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            result = supervisor.dispatch_command(
                "launcher.exit", {"command_id": "exit-1", "payload": {}}
            )
            self.assertEqual(
                result,
                {
                    "status": "rejected",
                    "reason_code": "unsupported_headless_command",
                },
            )
            self.assertIsNone(supervisor.host.command_queue.take())
            self.assertNotIn("camera.scan", supervisor.supported_commands)
            camera_result = supervisor.dispatch_command(
                "camera.scan", {"command_id": "scan-1", "payload": {}}
            )
            self.assertEqual(
                camera_result["reason_code"], "unsupported_headless_command"
            )
            capabilities = supervisor._build_observation()["settings"]["desired"][
                "capabilities"
            ]
            self.assertNotIn("camera.scan", capabilities["commands"])
            self.assertNotIn("camera-previews", capabilities["reads"])

    def test_exit_is_advertised_only_with_an_outer_intent_and_sets_it(self):
        with tempfile.TemporaryDirectory() as directory:
            exit_event = threading.Event()
            supervisor, _launches = self._supervisor(
                directory, request_exit=exit_event
            )
            self.assertIn("launcher.exit", supervisor.supported_commands)
            result = self._apply(supervisor, "launcher.exit", {}, "exit-1")
            self.assertEqual(
                result, {"command_id": "exit-1", "status": "succeeded"}
            )
            self.assertTrue(exit_event.is_set())

    def test_exit_requires_idle_server_and_no_pending_camera_assignment(self):
        with tempfile.TemporaryDirectory() as directory:
            exit_event = threading.Event()
            supervisor, _launches = self._supervisor(
                directory, request_exit=exit_event
            )
            supervisor.backend.lifecycle.begin()
            result = self._apply(supervisor, "launcher.exit", {}, "exit-active")
            self.assertEqual(result["reason_code"], "server_must_be_stopped")
            self.assertFalse(exit_event.is_set())

        with tempfile.TemporaryDirectory() as directory:
            camera = _Camera()
            camera.state.pending_start = {"launch_id": "launch-1"}
            supervisor, _launches = self._supervisor(
                directory,
                no_cameras=False,
                camera=camera,
                request_exit=exit_event,
            )
            result = self._apply(supervisor, "launcher.exit", {}, "exit-camera")
            self.assertEqual(result["reason_code"], "camera_assignment_active")

    def test_observation_matches_supported_dashboard_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            camera = _Camera()
            camera.state.workflow = "awaiting_roles"
            camera.state.launch_id = "a" * 32
            camera.state.pending_start = {"launch_id": camera.state.launch_id}
            camera.state.candidates = [
                {
                    "key": "camera-key",
                    "usb_name": "Wrist Camera",
                    "busid": "1-2",
                    "role": "right_wrist",
                    "preview_id": "0123456789abcdef",
                    "preview_status": "ready",
                }
            ]
            supervisor, _launches = self._supervisor(
                directory, no_cameras=False, camera=camera
            )
            unavailable = supervisor._build_observation()["settings"]["desired"]
            self.assertNotIn(
                "camera-previews", unavailable["capabilities"]["reads"]
            )
            self.assertIsNone(
                unavailable["camera_assignment"]["candidates"][0]["preview_url"]
            )
            supervisor.configure_read_capabilities(
                {"snapshot", "logs", "logs.ai", "camera-previews"}
            )
            observation = supervisor._build_observation()
            desired = observation["settings"]["desired"]
            self.assertEqual(desired["capabilities"]["version"], 1)
            self.assertIn("server.start", desired["capabilities"]["commands"])
            self.assertNotIn("launcher.exit", desired["capabilities"]["commands"])
            self.assertFalse(desired["capabilities"]["features"]["teleop_live"])
            self.assertEqual(
                desired["launcher_toggles"]["no_cameras_mode"], False
            )
            self.assertEqual(desired["camera_profile"]["fps_options"], [15, 20, 30, 60])
            self.assertIn("Smooth", desired["teleop_options"]["motion_smoothing"])
            self.assertEqual(
                desired["camera_assignment"]["candidates"][0]["preview_url"],
                "/api/v1/cameras/previews/0123456789abcdef.jpg",
            )
            self.assertTrue(desired["camera_assignment"]["resume_pending"])
            self.assertEqual(
                desired["recording_config"]["dataset_name"],
                supervisor.settings.dataset_name,
            )
            self.assertIn("decision", desired["recording_target"])

    def test_dashboard_settings_commands_persist_immutable_values(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            toggles = self._apply(
                supervisor,
                "launcher.toggles",
                {"dummy_mode": True, "no_cameras_mode": True, "debug_logs": True},
                "toggles-1",
            )
            teleop = self._apply(
                supervisor,
                "teleop.settings",
                {
                    "workspace_scale": "2:1 (Delicate)",
                    "gripper_trigger_mode": "Press Trigger to Close",
                    "motion_smoothing": "Smooth",
                    "gripper_speed_mode": "Slow",
                    "teleop_frequency": 24,
                },
                "teleop-1",
            )
            profile = self._apply(
                supervisor,
                "camera.profile",
                {"resolution": "960x720", "fps": 30},
                "profile-1",
            )
            recording = self._apply(
                supervisor,
                "recording.config",
                {
                    "enabled": False,
                    "dataset_name": "pick_plush_v1",
                    "repository_id": "my_org/pick_plush_v1",
                    "push_to_hub": False,
                    "reset_after_recording": False,
                },
                "recording-1",
            )
            self.assertEqual(
                [toggles["status"], teleop["status"], profile["status"], recording["status"]],
                ["succeeded"] * 4,
            )
            self.assertTrue(supervisor.settings.dummy_mode)
            self.assertEqual(supervisor.settings.camera_resolution, "960x720")
            self.assertEqual(supervisor.settings.camera_fps, "30")
            self.assertEqual(supervisor.settings.dataset_name, "pick_plush_v1")
            self.assertFalse(supervisor.settings.reset_after_recording)
            self.assertEqual(supervisor.settings.teleop_frequency, 24)

    def test_settings_validation_and_idle_interlock_use_dashboard_reason_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            camera = _Camera()
            supervisor, _launches = self._supervisor(directory, camera=camera)
            self.assertEqual(
                self._apply(
                    supervisor,
                    "camera.profile",
                    {"resolution": "320x200", "fps": 30},
                    "bad-profile",
                )["reason_code"],
                "unsupported_camera_profile",
            )
            self.assertEqual(
                self._apply(
                    supervisor,
                    "teleop.settings",
                    {"workspace_scale": "unsafe"},
                    "bad-teleop",
                )["reason_code"],
                "unsupported_teleop_setting",
            )
            self.assertEqual(
                self._apply(
                    supervisor,
                    "teleop.settings",
                    {
                        "workspace_scale": "1:1 (Normal)",
                        "gripper_trigger_mode": "Press Trigger to Open",
                        "motion_smoothing": "Balanced",
                        "gripper_speed_mode": "Normal",
                        "teleop_frequency": 61,
                    },
                    "bad-frequency",
                )["reason_code"],
                "unsupported_teleop_setting",
            )
            self.assertEqual(
                self._apply(
                    supervisor,
                    "recording.config",
                    {
                        "enabled": False,
                        "dataset_name": "../bad",
                        "repository_id": "my_org/bad",
                        "push_to_hub": False,
                        "reset_after_recording": True,
                    },
                    "bad-recording",
                )["reason_code"],
                "invalid_dataset_name",
            )
            camera.state.pending_start = {"launch_id": "launch-1"}
            self.assertEqual(
                self._apply(
                    supervisor,
                    "launcher.toggles",
                    {"dummy_mode": False, "no_cameras_mode": False, "debug_logs": False},
                    "blocked-toggles",
                )["reason_code"],
                "camera_assignment_active",
            )

    def test_unplanned_backend_exit_releases_cameras_once(self):
        with tempfile.TemporaryDirectory() as directory:
            cleanup = Mock()
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                backend_exit_cleanup=cleanup,
            )
            process = object()
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(process, "session")
            supervisor.backend.lifecycle.mark_ready(identity)

            supervisor._apply_event(
                {"type": "backend_exited", "identity": identity, "process": process}
            )
            supervisor._apply_event(
                {"type": "backend_exited", "identity": identity, "process": process}
            )

            cleanup.assert_called_once_with()
            self.assertEqual(
                supervisor.backend.lifecycle.snapshot()["status"], "idle"
            )

    def test_explicit_shutdown_exit_does_not_repeat_camera_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            cleanup = Mock()
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                backend_exit_cleanup=cleanup,
            )
            process = object()
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(process, "session")
            supervisor.backend.lifecycle.mark_ready(identity)
            request = supervisor.backend.lifecycle.request_shutdown()
            self.assertIsNotNone(request)

            supervisor._apply_event(
                {"type": "backend_exited", "identity": identity, "process": process}
            )
            self.assertEqual(cleanup.call_count, 0)

    def test_backend_exit_reports_success_only_after_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            cleanup = Mock()
            supervisor._backend_exit_cleanup = cleanup
            process = object()
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(process, "session")
            supervisor.backend.lifecycle.mark_ready(identity)
            supervisor._apply_event(
                {"type": "backend_exited", "identity": identity, "process": process}
            )
            cleanup.assert_called_once_with()
            lines = supervisor.host.log_buffer.read(after=0, limit=20)["entries"]
            self.assertTrue(any("Windows cameras were released" in item["line"] for item in lines))

    def test_backend_exit_cleanup_failure_is_not_reported_as_success(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            cleanup = Mock(side_effect=RuntimeError("camera stop failed"))
            supervisor._backend_exit_cleanup = cleanup
            process = object()
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(process, "session")
            supervisor.backend.lifecycle.mark_ready(identity)
            supervisor._apply_event(
                {"type": "backend_exited", "identity": identity, "process": process}
            )
            lines = supervisor.host.log_buffer.read(after=0, limit=20)["entries"]
            self.assertTrue(any("cleanup needs attention" in item["line"] for item in lines))
            self.assertFalse(any("Windows cameras were released" in item["line"] for item in lines))

if __name__ == "__main__":
    unittest.main()

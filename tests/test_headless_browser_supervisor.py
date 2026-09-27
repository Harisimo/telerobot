import subprocess
import json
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
        self.cancel_calls = []
        self.state.workflow = "idle"
        self.state.launch_id = None

    def queue_start(self, payload):
        self.queued.append(dict(payload))
        self.state.pending_start = {"launch_id": "launch-1"}
        return True

    def cancel(self, launch_id=None, *, stop_scan=False):
        self.cancel_calls.append((launch_id, stop_scan))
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


class _RecordingFusionController:
    """Fusion controller double for the browser-visible id-contract tests.

    It honors the same identity contract as the real controller: an id supplied
    by the submitting client becomes the snapshot identity on every path (and is
    recorded so a test can assert the handler actually forwarded it), while an
    omitted id mints a fresh hex.  A handler that dropped the client id would
    therefore make the browser's admission response and the polled snapshot
    disagree -- exactly the U2 gap this double is built to catch.  Cancellation
    is scoped to the expected id and the guarded failure never clobbers a live
    operation, mirroring the real B1/ownership semantics.
    """

    def __init__(self):
        import uuid

        from launcher.dataset_fusion import FusionSnapshot

        self._uuid = uuid
        self._fusion_snapshot = FusionSnapshot
        self._snapshot = FusionSnapshot()
        self.calls: list[tuple[str, str | None]] = []

    @property
    def active(self):
        return self._snapshot.status in {"reviewing", "running"}

    def snapshot(self):
        return self._snapshot

    def preload(self, status, operation_id):
        """Seed a live operation with a foreign id (another tab's run)."""
        self._snapshot = self._fusion_snapshot(status=status, operation_id=operation_id)

    def _resolve(self, operation_id):
        return str(operation_id) if operation_id else self._uuid.uuid4().hex

    def start(self, request, operation_id=None):
        self.calls.append(("start", operation_id))
        if self.active:
            return False
        self._snapshot = self._fusion_snapshot(
            status="running", operation_id=self._resolve(operation_id)
        )
        return True

    def start_review(self, sources, operation_id=None):
        self.calls.append(("start_review", operation_id))
        if self.active:
            return False
        self._snapshot = self._fusion_snapshot(
            status="reviewing", operation_id=self._resolve(operation_id)
        )
        return True

    def fail(self, error, operation_id=None):
        self.calls.append(("fail", operation_id))
        if self._snapshot.status in {"reviewing", "running"}:
            return  # B1 guard: never clobber a live (possibly foreign) operation
        self._snapshot = self._fusion_snapshot(
            status="failed", operation_id=self._resolve(operation_id), error=str(error)
        )

    def cancel(self, operation_id=None):
        self.calls.append(("cancel", operation_id))
        if self._snapshot.status not in {"reviewing", "running"}:
            return False
        if operation_id is not None and self._snapshot.operation_id != str(operation_id):
            return False
        self._snapshot = self._fusion_snapshot(
            status="cancelled", operation_id=self._snapshot.operation_id
        )
        return True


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

    def _fusion_supervisor(self, directory, fusion, training=None):
        from launcher.dataset_validation_controller import DatasetValidationController
        from launcher.dataset_workspace import DatasetWorkspaceService
        return HeadlessBrowserSupervisor(
            config_path=Path(directory) / "config.yaml",
            launch_server=lambda *_args: True, stop_server=lambda _request: None,
            dataset_workspace=DatasetWorkspaceService(Path(directory) / "datasets"),
            dataset_validation=DatasetValidationController(
                event_sink=lambda _event: None, project_root=directory,
                command_builder=lambda *_args: [],
            ),
            dataset_fusion=fusion, training=training,
        )

    def test_training_and_deep_validation_wait_for_an_active_fusion(self):
        # B5: the conflict gate must be symmetric — fusion already refuses to
        # start while training/validation run, so training and the deep
        # validator must refuse to start while a multi-minute fusion owns the
        # same volumes.
        training = Mock()
        with tempfile.TemporaryDirectory() as directory:
            fusion = Mock()
            fusion.active = True
            supervisor = self._fusion_supervisor(directory, fusion, training=training)
            training_result = self._apply(
                supervisor, "training.start", {}, "training-fusion-gate"
            )
            self.assertEqual(training_result["status"], "rejected")
            self.assertEqual(training_result["reason_code"], "dataset_fusion_active")
            training.start.assert_not_called()
            validation_result = self._apply(
                supervisor, "validation.deep.start", {}, "deep-fusion-gate"
            )
            self.assertEqual(validation_result["status"], "rejected")
            self.assertEqual(validation_result["reason_code"], "dataset_fusion_active")

    def test_review_rejected_during_running_fusion_uses_fusion_active(self):
        # B6: a review rejected because a fusion is running must surface the
        # accurate "fusion_active" message, not the running snapshot's stale
        # (often None) error under fusion_review_unavailable.
        from launcher.dataset_fusion import FusionSnapshot
        with tempfile.TemporaryDirectory() as directory:
            fusion = Mock()
            fusion.active = True
            fusion.start_review.return_value = False
            fusion.snapshot.return_value = FusionSnapshot(
                status="running", operation_id="live-op", error=None,
            )
            supervisor = self._fusion_supervisor(directory, fusion)
            result = self._apply(
                supervisor, "dataset.fusion.review",
                {"sources": ["source-a", "source-b"]}, "review-during-fusion",
            )
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["reason_code"], "fusion_active")

    def test_handler_execution_result_reports_the_controller_operation_id(self):
        # Handler-layer unit test -- NOT browser-visible evidence. ``_apply``
        # executes the queued command and reads the queue's internal ``_results``
        # cache; the browser never fetches that. So this only proves the handler's
        # executed result carries the controller's committed operation id and that
        # the handler threads the client's minted id into the controller call. The
        # browser-visible equality (admission response body vs polled snapshot) is
        # asserted by test_browser_sees_the_operation_id_the_fusion_snapshot_reports.
        from launcher.dataset_fusion import FusionSnapshot
        for action, method, status in (
            ("review", "start_review", "reviewing"),
            ("start", "start", "running"),
        ):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                fusion = Mock()
                fusion.active = False
                getattr(fusion, method).return_value = True
                fusion.snapshot.return_value = FusionSnapshot(
                    status=status, operation_id="client-op-77",
                )
                supervisor = self._fusion_supervisor(directory, fusion)
                client_id = "client-op-77"
                payload = (
                    {"sources": ["source-a", "source-b"], "operation_id": client_id}
                    if action == "review"
                    else {"sources": ["source-a", "source-b"], "name": "combined",
                          "mode": "all", "seed": 0, "operation_id": client_id}
                )
                result = self._apply(supervisor, f"dataset.fusion.{action}", payload, client_id)
                self.assertEqual(result["status"], "succeeded")
                self.assertEqual(result["operation_id"], "client-op-77")
                # The client's minted id is forwarded to the controller call, so
                # the snapshot the browser later polls can name the same operation.
                forwarded = getattr(fusion, method).call_args.args[1]
                self.assertEqual(forwarded, client_id)

    def _fusion_api_harness(self, directory, fusion):
        """Wire a real SupervisorApi to a real host/queue around a stub fusion.

        Returns ``(supervisor, api, post)`` where ``post`` performs a genuine
        authenticated HTTP POST exactly as the browser does and returns
        ``(status_code, decoded_body)``.  The API shares the host's state store so
        the expected-revision check passes, and ``supervisor.run_once`` stands in
        for the owner loop that executes the queued command.
        """
        import json
        from datetime import datetime, timedelta, timezone
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        from launcher.supervisor_api import FilteredLogBuffer, SupervisorAPIServer

        supervisor = self._fusion_supervisor(directory, fusion)
        api = SupervisorAPIServer(
            supervisor.host.state_store,
            log_buffer=FilteredLogBuffer(capacity=8),
            command_token="test-token",
            command_dispatch=supervisor.dispatch_command,
        )
        host, port = api.start()

        def post(path, payload, command_id):
            now = datetime.now(timezone.utc)
            envelope = {
                # The API requires command_id to be a UUID (app.js uses
                # crypto.randomUUID).  For review/start the browser reuses its
                # minted operation id here so the host's admission response
                # (operation_id = command_id) matches the snapshot; for cancel it
                # is a fresh id and the target operation rides in the payload.
                "command_id": command_id,
                "expected_revision": supervisor.host.state_store.revision,
                "issued_at": now.isoformat().replace("+00:00", "Z"),
                "expires_at": (now + timedelta(seconds=20)).isoformat().replace("+00:00", "Z"),
                "payload": payload,
            }
            request = Request(
                f"http://{host}:{port}{path}",
                data=json.dumps(envelope).encode(),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Telerobot-Supervisor-Token": "test-token",
                },
            )
            try:
                with urlopen(request, timeout=5) as response:
                    return response.code, json.loads(response.read())
            except HTTPError as response:
                return response.code, json.loads(response.read())

        return supervisor, api, post

    def test_browser_sees_the_operation_id_the_fusion_snapshot_reports(self):
        # FIX 1f (mandatory integration, right layer): drive the real SupervisorApi
        # + the real host/queue + a fusion controller double, and assert the
        # browser-visible POST body operation_id equals the id the fusion snapshot
        # reports after the queued command executes -- the exact equality the
        # dashed-UUID admission id vs uuid4().hex snapshot id gap broke.
        import uuid
        for action, path, extra, method, status in (
            ("review", "/api/v1/datasets/fusion/review", {}, "start_review", "reviewing"),
            ("start", "/api/v1/datasets/fusion/start",
             {"name": "combined", "mode": "all", "seed": 0}, "start", "running"),
        ):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                fusion = _RecordingFusionController()
                supervisor, api, post = self._fusion_api_harness(directory, fusion)
                try:
                    operation_id = str(uuid.uuid4())
                    code, body = post(
                        path,
                        {"sources": ["source-a", "source-b"], **extra, "operation_id": operation_id},
                        operation_id,
                    )
                    self.assertEqual(code, 202)
                    self.assertEqual(body["status"], "accepted")
                    # The body the browser reads names the client's minted id.
                    self.assertEqual(body["operation_id"], operation_id)
                    supervisor.run_once()
                    # The handler forwarded that exact id to the controller...
                    forwarded = [op for name, op in fusion.calls if name == method]
                    self.assertEqual(forwarded, [operation_id])
                    # ...so the snapshot the browser later polls agrees.
                    self.assertEqual(fusion.snapshot().status, status)
                    self.assertEqual(fusion.snapshot().operation_id, body["operation_id"])
                    self.assertEqual(fusion.snapshot().operation_id, operation_id)
                finally:
                    api.stop()

    def test_scoped_cancel_cannot_kill_another_clients_operation(self):
        # FIX 1e/1f: cancellation is scoped to the expected operation id. A tab
        # that submits a cancel whose payload names an id that is not the live
        # operation must leave that foreign operation untouched -- the ownership
        # bug that let one tab kill another's run -- while the owning id still
        # cancels it. As in the browser, each cancel is a fresh command_id UUID
        # and the target operation id is carried in the payload.
        import uuid
        with tempfile.TemporaryDirectory() as directory:
            fusion = _RecordingFusionController()
            supervisor, api, post = self._fusion_api_harness(directory, fusion)
            try:
                foreign_id = str(uuid.uuid4())  # another tab's live operation
                fusion.preload(status="running", operation_id=foreign_id)
                mine = str(uuid.uuid4())  # this tab believes it owns a different op
                code, body = post(
                    "/api/v1/datasets/fusion/cancel",
                    {"operation_id": mine},
                    str(uuid.uuid4()),
                )
                self.assertEqual(code, 202)
                # The body names the cancel command's own id, not the target op.
                self.assertNotEqual(body["operation_id"], foreign_id)
                supervisor.run_once()
                # A mismatched id is refused: the foreign run survives intact.
                self.assertEqual(
                    [op for name, op in fusion.calls if name == "cancel"], [mine]
                )
                self.assertTrue(fusion.active)
                self.assertEqual(fusion.snapshot().operation_id, foreign_id)
                self.assertEqual(fusion.snapshot().status, "running")
                # The owning id cancels the operation it names.
                code2, _body2 = post(
                    "/api/v1/datasets/fusion/cancel",
                    {"operation_id": foreign_id},
                    str(uuid.uuid4()),
                )
                self.assertEqual(code2, 202)
                supervisor.run_once()
                self.assertFalse(fusion.active)
                self.assertEqual(fusion.snapshot().status, "cancelled")
            finally:
                api.stop()

    def test_admission_rejection_names_the_same_operation_id_the_browser_received(self):
        # FIX 2/FIX 1f: a review rejected by the owner-loop conflict gate only
        # reaches the browser as a 202 admission, so the client recovers by
        # matching its minted id in the polled snapshot. The guarded failure must
        # therefore land under that same id so the client can resolve its own
        # operation instead of stranding on a foreign panel.
        import uuid
        with tempfile.TemporaryDirectory() as directory:
            fusion = _RecordingFusionController()
            supervisor, api, post = self._fusion_api_harness(directory, fusion)
            try:
                # Force a conflict that is not a live fusion, so the handler calls
                # fail(conflict, client_id) while the controller is idle.
                supervisor._runtime_telemetry.recording_status = "recording"
                operation_id = str(uuid.uuid4())
                code, body = post(
                    "/api/v1/datasets/fusion/review",
                    {"sources": ["source-a", "source-b"], "operation_id": operation_id},
                    operation_id,
                )
                self.assertEqual(code, 202)
                self.assertEqual(body["status"], "accepted")
                self.assertEqual(body["operation_id"], operation_id)
                supervisor.run_once()
                # The client id reached fail() and the resulting snapshot agrees
                # with the id the browser already holds.
                self.assertEqual(
                    [op for name, op in fusion.calls if name == "fail"], [operation_id]
                )
                self.assertEqual(fusion.snapshot().status, "failed")
                self.assertEqual(fusion.snapshot().operation_id, body["operation_id"])
                self.assertEqual(fusion.snapshot().operation_id, operation_id)
            finally:
                api.stop()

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

    def test_camera_probe_mismatch_stays_quiet_if_rescan_auto_resumes(self):
        for scan_result, should_warn in (("resumed", False), ("awaiting_roles", True)):
            with self.subTest(scan_result=scan_result), tempfile.TemporaryDirectory() as directory:
                camera = _Camera()
                camera.state.pending_start = {"launch_id": "launch-1"}
                camera.apply_probe_event = Mock(return_value="scan_started")
                camera.apply_scan_event = Mock(return_value=scan_result)
                supervisor, _launches = self._supervisor(
                    directory, no_cameras=False, camera=camera
                )

                supervisor._apply_event({"type": "camera_probe_finished"})
                supervisor._apply_event({"type": "camera_scan_finished"})
                entries = supervisor.host.log_buffer.read(after=0, limit=20)["entries"]
                warning_lines = [
                    entry["line"] for entry in entries
                    if "camera roles require confirmation" in entry["line"]
                ]
                self.assertEqual(bool(warning_lines), should_warn)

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

    def test_initial_observation_is_published_when_optional_wsl_is_unavailable(self):
        from launcher.optional_policy_lifecycle import (
            OptionalPolicyEnvironmentService,
            OptionalPolicyTarget,
            WslEnvironmentOperations,
        )

        target = OptionalPolicyTarget(
            family="smolvla", lerobot_extra="smolvla", health_modules=("transformers",)
        )
        calls = []

        def unavailable_runner(command, timeout):
            calls.append((command, timeout))
            raise subprocess.TimeoutExpired(command, timeout)

        optional = OptionalPolicyEnvironmentService(
            targets=(target,),
            operations=WslEnvironmentOperations(
                "/home/user/.local/share/telerobot/optional-policies",
                "Ubuntu-24.04",
                unavailable_runner,
            ),
            command_builder=lambda *_args, **_kwargs: [],
            health_command_builder=lambda *_args: [],
            runner=unavailable_runner,
        )
        with tempfile.TemporaryDirectory() as directory:
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                optional_policy_environments=optional,
            )

            supervisor.run_once()
            public = supervisor.host.snapshot()

        self.assertGreater(public["revision"], 0)
        desired = public["settings"]["desired"]
        self.assertIn("workspace_scale", desired)
        self.assertEqual(calls, [])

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

    def test_unpowered_robot_traceback_is_compacted_in_normal_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            process = type("ExitedProcess", (), {"returncode": 1})()
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(process, "session")
            traceback_lines = [
                "Traceback (most recent call last):",
                '  File "/venv/lerobot/robots/so_follower.py", line 98, in connect',
                "RuntimeError: FeetechMotorsBus motor check failed on port '/dev/ttyACM0':",
                "Missing motor IDs:",
                *[f"  - {motor_id} (expected model: 777)" for motor_id in range(1, 7)],
                "Full expected motor list (id: model_number):",
                "{1: 777, 2: 777, 3: 777, 4: 777, 5: 777, 6: 777}",
                "Full found motor list (id: model_number):",
                "{}",
            ]
            for line in traceback_lines:
                supervisor._apply_event({"type": "backend_output", "line": line})

            self.assertEqual(
                supervisor.host.log_buffer.read(after=0, limit=30)["entries"], []
            )
            supervisor._apply_event(
                {"type": "backend_exited", "identity": identity, "process": process}
            )

            lines = [
                item["line"]
                for item in supervisor.host.log_buffer.read(after=0, limit=30)["entries"]
            ]
            self.assertTrue(any("power supply is switched on" in line for line in lines))
            self.assertFalse(any("Traceback" in line for line in lines))
            self.assertFalse(any("Missing motor IDs" in line for line in lines))

    def test_debug_mode_keeps_robot_connection_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            supervisor.update_settings(debug_logs=True)
            supervisor._apply_event(
                {"type": "backend_output", "line": "Traceback (most recent call last):"}
            )
            supervisor._apply_event(
                {"type": "backend_output", "line": "RuntimeError: motor handshake failed"}
            )

            lines = [
                item["line"]
                for item in supervisor.host.log_buffer.read(after=0, limit=10)["entries"]
            ]
            self.assertIn("Traceback (most recent call last):", lines)
            self.assertIn("RuntimeError: motor handshake failed", lines)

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

    def test_camera_assignment_cancel_aborts_admitted_start_and_releases_preview(self):
        with tempfile.TemporaryDirectory() as directory:
            camera = _Camera()
            supervisor, launches = self._supervisor(directory, no_cameras=False, camera=camera)
            start = supervisor.dispatch_command("start", self._command("start-1", "start-1"))
            self.assertEqual(start["status"], "accepted")
            supervisor.run_once()
            self.assertEqual(supervisor.backend.lifecycle.snapshot()["status"], "starting")
            self.assertIsNotNone(camera.state.pending_start)

            cancel = supervisor.dispatch_command(
                "camera.assignment.cancel",
                {
                    "command_id": "cancel-1",
                    "payload": {"launch_id": "launch-1"},
                },
            )
            self.assertEqual(cancel["status"], "accepted")
            supervisor.run_once()

            self.assertIsNone(camera.state.pending_start)
            self.assertEqual(camera.cancel_calls, [("launch-1", True)])
            self.assertEqual(supervisor.backend.lifecycle.snapshot()["status"], "idle")
            self.assertFalse(supervisor.backend._cancelled_start_stop_pending)
            self.assertEqual(launches, [])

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
            self.assertTrue(desired["capabilities"]["features"]["teleop_live"])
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
                    "wrist_roll_speed_mode": "Slow",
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

    def test_debug_mode_toggle_round_trip_drives_diagnostics_gate(self):
        from launcher.linux_backend_process import LinuxBackendProcess
        from launcher.supervisor_runtime import BackendLifecycle

        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            result = self._apply(
                supervisor,
                "launcher.toggles",
                {"dummy_mode": False, "no_cameras_mode": False, "debug_logs": True},
                "toggles-debug-on",
            )
            self.assertEqual(result["status"], "succeeded")
            self.assertTrue(supervisor.settings.debug_logs)
            desired = supervisor._build_observation()["settings"]["desired"]
            self.assertTrue(desired["launcher_toggles"]["debug_logs"])
            backend = LinuxBackendProcess(
                root_dir=Path(directory),
                runtime_dir=Path(directory) / "runtime",
                config_path=Path(directory) / "config.yaml",
                python_executable="python3",
                lifecycle=BackendLifecycle(),
                emit_event=lambda _event: None,
                base_environment={},
            )
            environment = backend.build_environment(
                supervisor.settings,
                detected_port="dummy",
                inference_only=False,
                secret_path=Path(directory) / "secret.txt",
            )
            self.assertEqual(environment["TELEROBOT_DEBUG"], "1")
            self.assertEqual(environment["TELEROBOT_D1B_DIAGNOSTICS"], "1")
            off = self._apply(
                supervisor,
                "launcher.toggles",
                {"dummy_mode": False, "no_cameras_mode": False, "debug_logs": False},
                "toggles-debug-off",
            )
            self.assertEqual(off["status"], "succeeded")
            self.assertFalse(supervisor.settings.debug_logs)
            disabled = backend.build_environment(
                supervisor.settings,
                detected_port="dummy",
                inference_only=False,
                secret_path=Path(directory) / "secret.txt",
            )
            self.assertEqual(disabled["TELEROBOT_D1B_DIAGNOSTICS"], "0")

    def test_stopped_frequency_is_durable_for_next_backend_and_telemetry(self):
        from launcher.launcher_settings_repository import LauncherSettingsRepository
        from telerobot.config import load_config

        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            payload = {
                "workspace_scale": supervisor.settings.workspace_scale,
                "gripper_trigger_mode": supervisor.settings.gripper_trigger_mode,
                "motion_smoothing": supervisor.settings.motion_smoothing,
                "gripper_speed_mode": supervisor.settings.gripper_speed_mode,
                "wrist_roll_speed_mode": supervisor.settings.wrist_roll_speed_mode,
                "teleop_frequency": 50,
            }
            result = self._apply(supervisor, "teleop.settings", payload, "freq-50")
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(
                LauncherSettingsRepository(Path(directory) / "config.yaml")
                .load()
                .teleop_frequency,
                50,
            )
            self.assertEqual(load_config(Path(directory) / "config.yaml").fps, 50)
            self.assertEqual(supervisor._runtime_telemetry.control_target_hz, 50)

    def test_live_teleop_controls_are_runtime_only_across_fresh_supervisor(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            payload = {
                "workspace_scale": "2:1 (Delicate)",
                "gripper_trigger_mode": "Press Trigger to Close",
                "motion_smoothing": "Smooth",
                "gripper_speed_mode": "Slow",
                "wrist_roll_speed_mode": "Slow",
                "teleop_frequency": supervisor.settings.teleop_frequency,
            }
            result = self._apply(supervisor, "teleop.settings", payload, "live-only")
            self.assertEqual(result["status"], "succeeded")
            runtime = (Path(directory) / "runtime_settings.yaml").read_text(
                encoding="utf-8"
            )
            self.assertIn('workspace_scale: "2:1 (Delicate)"', runtime)
            self.assertIn('gripper_speed_mode: "Slow"', runtime)
            self.assertIn('wrist_roll_speed_mode: "Slow"', runtime)
            persisted = (Path(directory) / "config.yaml").read_text(encoding="utf-8")
            self.assertIn('workspace_scale: "1:1 (Normal)"', persisted)
            self.assertNotIn('workspace_scale: "2:1 (Delicate)"', persisted)
            # E1.1 durable speeds: the session-only workspace choice resets,
            # but the selected speeds persist into config.yaml.
            self.assertIn('gripper_speed_mode: "Slow"', persisted)
            self.assertIn('wrist_roll_speed_mode: "Slow"', persisted)

            fresh = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
            )
            self.assertEqual(fresh.settings.workspace_scale, "1:1 (Normal)")
            self.assertEqual(
                fresh.settings.gripper_trigger_mode, "Press Trigger to Open"
            )
            self.assertEqual(fresh.settings.motion_smoothing, "Balanced")
            # E1.1: speeds are durable, so the fresh supervisor keeps them.
            self.assertEqual(fresh.settings.gripper_speed_mode, "Slow")
            self.assertEqual(fresh.settings.wrist_roll_speed_mode, "Slow")

    def test_applied_vr_clamps_are_promoted_durably_but_session_controls_reset(self):
        from launcher.launcher_settings import LauncherSettings

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            class Repository:
                def __init__(self):
                    self.value = LauncherSettings()
                def load(self):
                    return self.value
                def save(self, value):
                    self.value = value
            repository = Repository()
            supervisor = HeadlessBrowserSupervisor(
                config_path=config,
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                settings_repository=repository,
            )
            result = Path(directory) / ".runtime_settings_applied.json"
            result.write_text(json.dumps({
                "generation": 1,
                "status": "applied",
                "settings": {
                    "workspace_scale": "2:1 (Delicate)",
                    "gripper_trigger_mode": "Press Trigger to Close",
                    "motion_smoothing": "Smooth",
                    "gripper_speed_mode": "Slow",
                    "joint_movement_clamp": "High",
                    "joint_movement_clamp_custom_deg": 8.0,
                    "end_effector_movement_clamp": "Low",
                    "end_effector_movement_clamp_custom_cm": 3.0,
                },
            }), encoding="utf-8")
            supervisor.run_once()
            persisted = repository.load()
            self.assertEqual(persisted.joint_movement_clamp, "High")
            self.assertEqual(persisted.end_effector_movement_clamp, "Low")
            self.assertEqual(persisted.end_effector_movement_clamp_custom_cm, 3.0)
            # E1.1: the applied speed is durable, so promotion persists it.
            self.assertEqual(persisted.gripper_speed_mode, "Slow")
            fresh = HeadlessBrowserSupervisor(
                config_path=config,
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                settings_repository=repository,
            )
            self.assertEqual(fresh.settings.joint_movement_clamp, "High")
            self.assertEqual(fresh.settings.end_effector_movement_clamp, "Low")
            self.assertEqual(fresh.settings.workspace_scale, "1:1 (Normal)")
            self.assertEqual(fresh.settings.gripper_trigger_mode, "Press Trigger to Open")
            self.assertEqual(fresh.settings.motion_smoothing, "Balanced")
            # E1.1: the applied Slow gripper speed persists (durable); the
            # wrist mode was absent from the old-style result file, so it
            # falls back to the previous Normal default.
            self.assertEqual(fresh.settings.gripper_speed_mode, "Slow")
            self.assertEqual(fresh.settings.wrist_roll_speed_mode, "Normal")

    def test_applied_result_wrist_roll_speed_falls_back_and_normalizes(self):
        from launcher.launcher_settings import LauncherSettings

        class Repository:
            def __init__(self):
                self.value = LauncherSettings()
            def load(self):
                return self.value
            def save(self, value):
                self.value = value

        def applied_for(extra_settings):
            with tempfile.TemporaryDirectory() as directory:
                repository = Repository()
                supervisor = HeadlessBrowserSupervisor(
                    config_path=Path(directory) / "config.yaml",
                    launch_server=lambda *_args: True,
                    stop_server=lambda _request: None,
                    settings_repository=repository,
                )
                result = Path(directory) / ".runtime_settings_applied.json"
                settings = {
                    "workspace_scale": "1:1 (Normal)",
                    "gripper_trigger_mode": "Press Trigger to Open",
                    "motion_smoothing": "Balanced",
                    "gripper_speed_mode": "Normal",
                    "joint_movement_clamp": "High",
                    "joint_movement_clamp_custom_deg": 10.0,
                    "end_effector_movement_clamp": "High",
                    "end_effector_movement_clamp_custom_cm": 10.0,
                }
                settings.update(extra_settings)
                result.write_text(json.dumps({
                    "generation": 1,
                    "status": "applied",
                    "settings": settings,
                }), encoding="utf-8")
                supervisor.run_once()
                return supervisor._applied_teleop_settings

        # E1: a pre-E1 result file without the wrist key still applies,
        # falling back to the previous value.
        self.assertEqual(
            applied_for({})["wrist_roll_speed_mode"], "Normal"
        )
        # A present value rides through; an unknown one normalizes to Normal.
        self.assertEqual(
            applied_for({"wrist_roll_speed_mode": "Fast"})["wrist_roll_speed_mode"],
            "Fast",
        )
        self.assertEqual(
            applied_for({"wrist_roll_speed_mode": "Turbo"})["wrist_roll_speed_mode"],
            "Normal",
        )

    def test_stored_garbage_wrist_speed_never_reaches_runtime_file(self):
        # Reviewer finding #1: _teleop_field_value normalizes the wrist mode,
        # so a stored garbage value cannot propagate raw into the runtime
        # YAML writer (which reads through the same helper).
        from launcher.headless_browser_supervisor import _teleop_field_value
        from launcher.launcher_settings import LauncherSettings

        for bad in ("slow", "TURBO", "", "Medium", None):
            settings = LauncherSettings(wrist_roll_speed_mode=bad)
            self.assertEqual(
                _teleop_field_value(settings, "wrist_roll_speed_mode"),
                "Normal",
                msg=f"stored={bad!r}",
            )
        settings = LauncherSettings(wrist_roll_speed_mode="Fast")
        self.assertEqual(
            _teleop_field_value(settings, "wrist_roll_speed_mode"), "Fast"
        )

    def test_speeds_survive_restart_cycle_while_precision_resets_off(self):
        # E1.1 (g): set Gripper=Fast + Wrist=Slow through the real settings
        # path, save, simulate restart (repository round-trip + session
        # reset + config/runtime reload), and verify both speeds survive.
        # Precision state is never serialized anywhere, so a restart always
        # resolves it OFF (fresh backend/mapper defaults + missing flag).
        from launcher.launcher_settings_repository import LauncherSettingsRepository

        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            payload = {
                "workspace_scale": "2:1 (Delicate)",
                "gripper_trigger_mode": "Press Trigger to Close",
                "motion_smoothing": "Smooth",
                "gripper_speed_mode": "Fast",
                "wrist_roll_speed_mode": "Slow",
                "teleop_frequency": supervisor.settings.teleop_frequency,
            }
            result = self._apply(supervisor, "teleop.settings", payload, "speeds-1")
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(supervisor.settings.gripper_speed_mode, "Fast")
            self.assertEqual(supervisor.settings.wrist_roll_speed_mode, "Slow")
            config_path = Path(directory) / "config.yaml"
            runtime_path = Path(directory) / "runtime_settings.yaml"
            config_text = config_path.read_text(encoding="utf-8")
            self.assertIn('gripper_speed_mode: "Fast"', config_text)
            self.assertIn('wrist_roll_speed_mode: "Slow"', config_text)
            # No precision state key is serialized in either file (the
            # binding action id may appear inside control_bindings, but no
            # mode/state key exists at any level).
            for text in (config_text, runtime_path.read_text(encoding="utf-8")):
                self.assertNotIn("precision_mode_active", text)
                self.assertNotIn("precision_active", text)
            # Simulate restart: repository round-trip + fresh supervisor.
            repository = LauncherSettingsRepository(config_path)
            reloaded = repository.load()
            self.assertEqual(reloaded.gripper_speed_mode, "Fast")
            self.assertEqual(reloaded.wrist_roll_speed_mode, "Slow")
            self.assertFalse(hasattr(reloaded, "precision_mode_active"))
            fresh = HeadlessBrowserSupervisor(
                config_path=config_path,
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                settings_repository=repository,
            )
            self.assertEqual(fresh.settings.gripper_speed_mode, "Fast")
            self.assertEqual(fresh.settings.wrist_roll_speed_mode, "Slow")
            # Session-only choices still reset; precision has no field to
            # restore, so it resolves OFF by construction.
            self.assertEqual(fresh.settings.workspace_scale, "1:1 (Normal)")
            self.assertFalse(hasattr(fresh.settings, "precision_mode_active"))
            self.assertFalse(hasattr(fresh.settings, "precision_active"))

    def test_backend_stop_resets_live_controls_before_next_start(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            payload = {
                "workspace_scale": "2:1 (Delicate)",
                "gripper_trigger_mode": "Press Trigger to Close",
                "motion_smoothing": "Smooth",
                "gripper_speed_mode": "Slow",
                "wrist_roll_speed_mode": "Slow",
                "teleop_frequency": supervisor.settings.teleop_frequency,
            }
            self.assertEqual(
                self._apply(supervisor, "teleop.settings", payload, "before-stop")["status"],
                "succeeded",
            )
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(
                SimpleNamespace(poll=lambda: None, returncode=0), "stop-session"
            )
            supervisor.backend.lifecycle.mark_ready(identity)
            request = supervisor.backend.lifecycle.request_shutdown()
            self.assertIsNotNone(request)
            supervisor._apply_event(
                {
                    "type": "shutdown_finished",
                    "generation": request.generation,
                    "errors": (),
                    "exit_code": 0,
                }
            )
            self.assertEqual(supervisor.settings.workspace_scale, "1:1 (Normal)")
            self.assertEqual(supervisor.settings.motion_smoothing, "Balanced")
            # E1.1: speeds are durable, so the backend-stop session reset
            # keeps the selected speeds while clearing session-only choices.
            self.assertEqual(supervisor.settings.gripper_speed_mode, "Slow")
            self.assertEqual(supervisor.settings.wrist_roll_speed_mode, "Slow")

    def test_running_frequency_change_is_rejected_without_telemetry_drift(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            current = supervisor.settings
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(
                SimpleNamespace(poll=lambda: None, returncode=None), "freq-session"
            )
            supervisor.backend.lifecycle.mark_ready(identity)
            payload = {
                "workspace_scale": current.workspace_scale,
                "gripper_trigger_mode": current.gripper_trigger_mode,
                "motion_smoothing": current.motion_smoothing,
                "gripper_speed_mode": current.gripper_speed_mode,
                "wrist_roll_speed_mode": current.wrist_roll_speed_mode,
                "teleop_frequency": current.teleop_frequency + 1,
            }
            result = self._apply(supervisor, "teleop.settings", payload, "freq-live")
            self.assertEqual(
                result["reason_code"], "teleop_frequency_restart_required"
            )
            self.assertEqual(
                supervisor._runtime_telemetry.control_target_hz,
                current.teleop_frequency,
            )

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
                        "wrist_roll_speed_mode": "Normal",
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

    def test_backend_exit_drops_live_telemetry_but_keeps_history(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            supervisor._apply_event({
                "type": "backend_output",
                "line": "⏱ Loop 400 | camera: workspace 27.5fps, right_wrist 29.6fps | loop fps: 900.0",
            })
            supervisor._apply_event({
                "type": "backend_output",
                "line": "⏱ Recording loop 450 | robot 30.0 Hz | Camera delivery: workspace 29.9 FPS",
            })
            process = object()
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(process, "session")
            supervisor.backend.lifecycle.mark_ready(identity)

            supervisor._apply_event(
                {"type": "backend_exited", "identity": identity, "process": process}
            )

            lines = [
                item["line"]
                for item in supervisor.host.log_buffer.read(after=0, limit=20)["entries"]
            ]
            self.assertFalse(any("Loop 400" in line for line in lines))
            self.assertTrue(any("Recording loop 450" in line for line in lines))

if __name__ == "__main__":
    unittest.main()

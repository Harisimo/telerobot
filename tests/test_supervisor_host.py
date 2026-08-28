import queue
import sys
import threading
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.supervisor_host import SupervisorHost  # noqa: E402
from launcher.supervisor_api import FilteredLogBuffer  # noqa: E402
from launcher.supervisor_runtime import (  # noqa: E402
    BackendLifecycle,
    LauncherStateBridge,
    SupervisorCommandQueue,
)
from launcher.supervisor_state import SupervisorStateStore  # noqa: E402
from launcher.windows_supervisor_backend import WindowsSupervisorBackend  # noqa: E402


class SupervisorHostTests(unittest.TestCase):
    @staticmethod
    def _observation():
        return {"server": {"status": "idle", "ready": False}}

    def _host(self, *, execute_command=None, apply_event=None, recover=None, **kwargs):
        return SupervisorHost(
            execute_command=execute_command or (lambda _command: {"status": "succeeded"}),
            build_observation=self._observation,
            apply_event=apply_event or (lambda _event: None),
            recover=recover or (lambda _exc: None),
            cycle_interval=0.01,
            **kwargs,
        )

    def test_host_can_share_one_existing_runtime_owner(self):
        state = SupervisorStateStore()
        logs = FilteredLogBuffer()
        ai_logs = FilteredLogBuffer()
        commands = SupervisorCommandQueue(state.instance_id)
        events = queue.Queue()
        lifecycle = BackendLifecycle()
        bridge = LauncherStateBridge(state)

        host = self._host(
            state_store=state,
            log_buffer=logs,
            ai_log_buffer=ai_logs,
            command_queue=commands,
            events=events,
            lifecycle=lifecycle,
            state_bridge=bridge,
        )

        self.assertIs(host.state_store, state)
        self.assertIs(host.log_buffer, logs)
        self.assertIs(host.ai_log_buffer, ai_logs)
        self.assertIs(host.command_queue, commands)
        self.assertIs(host.events, events)
        self.assertIs(host.lifecycle, lifecycle)
        self.assertIs(host.state_bridge, bridge)

        other_state = SupervisorStateStore()
        with self.assertRaises(ValueError):
            self._host(
                state_store=state,
                command_queue=SupervisorCommandQueue(other_state.instance_id),
            )

    def test_cycle_applies_events_then_publishes_then_executes_commands(self):
        calls = []
        host = SupervisorHost(
            apply_event=lambda event: calls.append(("event", event["type"])),
            execute_command=lambda command: (
                calls.append(("command", command["type"])) or {"status": "succeeded"}
            ),
            build_observation=lambda: (
                calls.append(("publish", None)) or self._observation()
            ),
            recover=lambda _exc: None,
            cycle_interval=0.01,
        )
        host.queue_event({"type": "backend_ready"})
        submitted = host.submit_command(
            {
                "command_id": "start-1",
                "type": "server.start",
                "supervisor_instance_id": host.state_store.instance_id,
            }
        )

        self.assertEqual(submitted["status"], "accepted")
        self.assertTrue(host.run_once())
        self.assertEqual(
            calls,
            [
                ("event", "backend_ready"),
                ("publish", None),
                ("command", "server.start"),
                ("publish", None),
            ],
        )
        replay = host.submit_command(
            {
                "command_id": "start-1",
                "type": "server.start",
                "supervisor_instance_id": host.state_store.instance_id,
            }
        )
        self.assertEqual(replay["status"], "already_applied")
        self.assertEqual(replay["result"]["status"], "succeeded")

    def test_stop_dispatch_latches_cancellation_before_owner_execution(self):
        cancelled = threading.Event()
        executed = []
        host = self._host(
            execute_command=lambda command: (
                executed.append(command["type"]) or {"status": "succeeded"}
            ),
            on_stop_requested=cancelled.set,
        )

        response = host.dispatch_command(
            "stop", {"command_id": "stop-1", "payload": {}}
        )

        self.assertEqual(response["status"], "accepted")
        self.assertTrue(cancelled.is_set())
        self.assertEqual(executed, [])
        host.run_once()
        self.assertEqual(executed, ["server.stop"])

    def test_stop_admission_hook_failure_does_not_lose_accepted_command(self):
        executed = []
        recovered = []
        host = self._host(
            execute_command=lambda command: (
                executed.append(command["type"]) or {"status": "succeeded"}
            ),
            on_stop_requested=lambda: (_ for _ in ()).throw(RuntimeError("latch")),
            recover=recovered.append,
        )

        response = host.dispatch_command(
            "stop", {"command_id": "stop-hook-error", "payload": {}}
        )

        self.assertEqual(response["status"], "accepted")
        host.run_once()
        self.assertEqual(executed, ["server.stop"])
        self.assertEqual([type(error).__name__ for error in recovered], ["RuntimeError"])

    def test_rejected_stop_does_not_latch_cancellation(self):
        cancelled = threading.Event()
        host = self._host(on_stop_requested=cancelled.set, command_capacity=1)
        host.submit_command(
            {
                "command_id": "start-1",
                "type": "server.start",
                "supervisor_instance_id": host.state_store.instance_id,
            }
        )

        response = host.dispatch_command("stop", {"command_id": "stop-1"})

        self.assertEqual(response["status"], "rejected")
        self.assertFalse(cancelled.is_set())

    def test_start_admission_rejects_without_leaving_a_queued_command(self):
        executed = []
        host = self._host(
            execute_command=lambda command: (
                executed.append(command) or {"status": "succeeded"}
            ),
            on_start_accepted=lambda: "launcher_busy",
        )
        envelope = {"command_id": "start-1", "payload": {}}

        response = host.dispatch_command("start", envelope)

        self.assertEqual(response["status"], "rejected")
        self.assertEqual(response["reason_code"], "launcher_busy")
        host.run_once()
        self.assertEqual(executed, [])
        replay = host.submit_command(
            {
                "command_id": "start-1",
                "type": "server.start",
                "supervisor_instance_id": host.state_store.instance_id,
                "payload": {},
            }
        )
        self.assertEqual(replay["status"], "already_applied")
        self.assertEqual(replay["result"]["status"], "rejected")

    def test_owner_cannot_take_start_until_admission_finishes(self):
        admitted = threading.Event()
        release_admission = threading.Event()
        published = threading.Event()
        executed = []

        def admit_start():
            admitted.set()
            self.assertTrue(release_admission.wait(1))
            return None

        host = SupervisorHost(
            execute_command=lambda command: (
                executed.append(command["type"]) or {"status": "succeeded"}
            ),
            build_observation=lambda: (published.set() or self._observation()),
            apply_event=lambda _event: None,
            recover=lambda _exc: None,
            on_start_accepted=admit_start,
            cycle_interval=0.01,
        )
        response = []
        dispatcher = threading.Thread(
            target=lambda: response.append(
                host.dispatch_command("start", {"command_id": "start-1", "payload": {}})
            )
        )
        dispatcher.start()
        self.assertTrue(admitted.wait(1))

        owner = threading.Thread(target=host.run_once)
        owner.start()
        self.assertTrue(published.wait(1))
        self.assertTrue(owner.is_alive())
        self.assertEqual(executed, [])

        release_admission.set()
        dispatcher.join(1)
        owner.join(1)
        self.assertFalse(dispatcher.is_alive())
        self.assertFalse(owner.is_alive())
        self.assertEqual(response[0]["status"], "accepted")
        self.assertEqual(executed, ["server.start"])

    def test_preaccepted_start_then_stop_cancels_before_owner_launch(self):
        launches = []
        backend = WindowsSupervisorBackend(
            launch_server=lambda *_args: launches.append(True) or True,
            stop_server=lambda _request: self.fail(
                "stop callback should not run"
            ),
        )
        host = SupervisorHost(
            execute_command=backend.execute_command,
            build_observation=lambda: {"server": backend.lifecycle.snapshot()},
            apply_event=lambda _event: None,
            recover=lambda _exc: None,
            on_start_accepted=backend.accept_start_request,
            on_stop_requested=backend.request_stop_cancellation,
            cycle_interval=0.01,
        )
        start_envelope = {"command_id": "start-1", "payload": {}}
        stop_envelope = {"command_id": "stop-1", "payload": {}}

        self.assertEqual(
            host.dispatch_command("start", start_envelope)["status"], "accepted"
        )
        self.assertEqual(
            host.dispatch_command("stop", stop_envelope)["status"], "accepted"
        )
        self.assertTrue(backend.startup_cancel_event.is_set())
        self.assertTrue(host.run_once())

        self.assertEqual(launches, [])
        self.assertEqual(backend.lifecycle.snapshot()["status"], "idle")
        for command_id, command_type, expected in (
            ("start-1", "server.start", "cancelled"),
            ("stop-1", "server.stop", "succeeded"),
        ):
            replay = host.submit_command(
                {
                    "command_id": command_id,
                    "type": command_type,
                    "supervisor_instance_id": host.state_store.instance_id,
                    "payload": {},
                }
            )
            with self.subTest(command_id=command_id):
                self.assertEqual(replay["status"], "already_applied")
                self.assertEqual(replay["result"]["status"], expected)

    def test_duplicate_pending_start_does_not_repeat_admission(self):
        admissions = []
        host = self._host(
            on_start_accepted=lambda: admissions.append("start") or None
        )
        envelope = {"command_id": "start-1", "payload": {}}

        first = host.dispatch_command("start", envelope)
        duplicate = host.dispatch_command("start", envelope)

        self.assertEqual(first["status"], "accepted")
        self.assertEqual(duplicate["status"], "accepted")
        self.assertEqual(admissions, ["start"])

    def test_failed_recovery_cannot_strand_a_command_result(self):
        def fail_command(_command):
            raise RuntimeError("command failed")

        host = self._host(
            execute_command=fail_command,
            recover=lambda _exc: (_ for _ in ()).throw(RuntimeError("log failed")),
        )
        command = {
            "command_id": "start-1",
            "type": "server.start",
            "supervisor_instance_id": host.state_store.instance_id,
        }
        self.assertEqual(host.submit_command(command)["status"], "accepted")

        self.assertTrue(host.run_once())
        replay = host.submit_command(command)
        self.assertEqual(replay["status"], "already_applied")
        self.assertEqual(replay["result"]["status"], "failed")

    def test_observation_failure_cannot_strand_an_accepted_command(self):
        executed = []
        host = SupervisorHost(
            execute_command=lambda command: (
                executed.append(command["type"]) or {"status": "succeeded"}
            ),
            build_observation=lambda: (_ for _ in ()).throw(
                RuntimeError("state failed")
            ),
            apply_event=lambda _event: None,
            recover=lambda _exc: None,
        )
        command = {
            "command_id": "start-1",
            "type": "server.start",
            "supervisor_instance_id": host.state_store.instance_id,
            "payload": {},
        }
        self.assertEqual(host.submit_command(command)["status"], "accepted")

        self.assertTrue(host.run_once())
        self.assertEqual(executed, ["server.start"])
        self.assertEqual(host.submit_command(command)["status"], "already_applied")

    def test_bad_event_does_not_block_later_events_or_commands(self):
        calls = []

        def apply_event(event):
            if event["type"] == "bad":
                raise ValueError("bad event")
            calls.append(event["type"])

        host = self._host(
            apply_event=apply_event,
            execute_command=lambda command: (
                calls.append(command["type"]) or {"status": "succeeded"}
            ),
        )
        host.queue_event({"type": "bad"})
        host.queue_event({"type": "good"})
        host.submit_command(
            {
                "command_id": "stop-1",
                "type": "server.stop",
                "supervisor_instance_id": host.state_store.instance_id,
                "payload": {},
            }
        )

        self.assertTrue(host.run_once())
        self.assertEqual(calls, ["good", "server.stop"])

    def test_training_snapshot_scopes_preset_options_to_general_presets(self):
        from launcher.supervisor_snapshot import project_supervisor_observation
        from launcher.training_checkpoint_controller import TrainingCheckpointSnapshot
        from launcher.launcher_settings import LauncherSettings
        from launcher.browser_recording_target import RecordingTargetDescription
        from launcher.runtime_telemetry import RuntimeTelemetry
        from launcher.policy_pose_controller import PolicyPoseSnapshot
        from launcher.training_configuration import GENERAL_TRAINING_PRESETS

        observation = project_supervisor_observation(
            lifecycle={},
            settings=LauncherSettings(),
            recording=RecordingTargetDescription(enabled=False, decision="new"),
            runtime_telemetry=RuntimeTelemetry(),
            assignment=None,
            supported_commands=set(),
            supported_reads=set(),
            profile_requires_new_dataset=False,
            validation={"status": "succeeded"},
            selected_dataset=None,
            dataset_library=[],
            training_snapshot=TrainingCheckpointSnapshot(
                policy_type="smolvla", preset="SmolVLA Reference: 20,000 steps"
            ),
            trained_runs={},
            system_health=None,
            calibration=None,
            policy_snapshot=PolicyPoseSnapshot(),
            cameras=[],
            last_error=None,
        )
        preset_options = observation["settings"]["desired"]["training_config"]["preset_options"]
        # The snapshot emits only the general presets; the dashboard scoping
        # appends the selected policy's reference preset client-side.
        self.assertEqual(set(preset_options), set(GENERAL_TRAINING_PRESETS))
        self.assertNotIn("SmolVLA Reference: 20,000 steps", preset_options)
        self.assertEqual(len(preset_options), 4)

        trained = observation["settings"]["desired"]["trained_runs"]
        self.assertEqual(trained["choices"], [])
        self.assertFalse(observation["settings"]["desired"]["training_config"]["resume_available"])

    def test_owner_thread_stops_and_joins_cleanly(self):
        published = threading.Event()
        host = SupervisorHost(
            execute_command=lambda _command: {"status": "succeeded"},
            build_observation=lambda: (published.set() or self._observation()),
            apply_event=lambda _event: None,
            recover=lambda _exc: None,
            cycle_interval=0.01,
        )

        self.assertTrue(host.start())
        self.assertFalse(host.start())
        self.assertTrue(published.wait(1))
        with self.assertRaises(RuntimeError):
            host.run_once()
        host.stop()
        self.assertTrue(host.join(1))
        self.assertFalse(host.is_running)


if __name__ == "__main__":
    unittest.main()

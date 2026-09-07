import json
import sys
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.supervisor_runtime import (  # noqa: E402
    BackendLifecycle,
    LauncherStateBridge,
    SupervisorCommandQueue,
    SupervisorOwnerCycle,
)
from launcher.supervisor_state import SupervisorStateStore  # noqa: E402


class SupervisorRuntimeTests(unittest.TestCase):
    def test_queue_accepts_every_catalogued_command_type(self):
        from launcher.supervisor_contract import ALL_COMMANDS
        for command_type in ALL_COMMANDS:
            with self.subTest(command=command_type):
                queue = SupervisorCommandQueue("test-instance")
                result = queue.submit({"command_id": "test", "type": command_type,
                                       "supervisor_instance_id": "test-instance", "payload": {}})
                self.assertEqual(result["status"], "accepted")

    def _lifecycle(self):
        timestamps = iter(
            [
                datetime(2026, 8, 11, 10, 0, 0, tzinfo=timezone.utc),
                datetime(2026, 8, 11, 10, 0, 1, tzinfo=timezone.utc),
                datetime(2026, 8, 11, 10, 0, 2, tzinfo=timezone.utc),
            ]
        )
        return BackendLifecycle(clock=lambda: next(timestamps))

    def test_lifecycle_owns_current_process_and_rejects_stale_events(self):
        lifecycle = self._lifecycle()
        process = object()

        self.assertIsNone(lifecycle.begin())
        self.assertIsNone(lifecycle.snapshot()["session_id"])
        identity = lifecycle.attach_process(process, "session-1")
        self.assertFalse(lifecycle.mark_ready(object()))
        self.assertTrue(lifecycle.mark_ready(identity))
        self.assertFalse(lifecycle.backend_exited(object(), 7))
        self.assertTrue(lifecycle.backend_exited(process, 0))

        snapshot = lifecycle.snapshot()
        self.assertEqual(snapshot["status"], "idle")
        self.assertFalse(snapshot["ready"])
        self.assertIsNone(snapshot["session_id"])
        self.assertEqual(snapshot["started_at"], "2026-08-11T10:00:00Z")
        self.assertEqual(snapshot["stopped_at"], "2026-08-11T10:00:01Z")
        self.assertEqual(snapshot["last_exit_code"], 0)
        self.assertIsNone(snapshot["last_error_code"])
        self.assertFalse(snapshot["process_attached"])
        json.dumps(snapshot, allow_nan=False)

    def test_lifecycle_abort_only_applies_to_processless_launch_preparation(self):
        lifecycle = self._lifecycle()

        lifecycle.begin()
        self.assertTrue(lifecycle.abort())
        self.assertEqual(lifecycle.snapshot()["last_error_code"], "launch_aborted")
        self.assertEqual(lifecycle.snapshot()["stopped_at"], "2026-08-11T10:00:00Z")

        lifecycle.begin()
        lifecycle.attach_process(object(), "session-2")
        self.assertFalse(lifecycle.abort())
        self.assertEqual(lifecycle.snapshot()["status"], "starting")

    def test_idle_abort_can_update_or_clear_a_rejected_start_reason(self):
        lifecycle = self._lifecycle()

        self.assertTrue(lifecycle.abort(error_code="server_busy"))
        self.assertEqual(lifecycle.snapshot()["last_error_code"], "server_busy")
        self.assertTrue(lifecycle.abort(error_code=None))
        self.assertIsNone(lifecycle.snapshot()["last_error_code"])

    def test_lifecycle_shutdown_is_exactly_once_and_generation_guarded(self):
        lifecycle = self._lifecycle()
        process = object()
        lifecycle.begin()
        identity = lifecycle.attach_process(process, "session-1")

        request = lifecycle.request_shutdown()
        self.assertIsNotNone(request)
        self.assertIs(request.process, process)
        self.assertEqual(request.generation, 1)
        self.assertIsNone(lifecycle.request_shutdown(close_after=True))
        self.assertFalse(lifecycle.backend_exited(identity, 9))
        self.assertFalse(lifecycle.finish_shutdown(0, exit_code=9))
        self.assertTrue(lifecycle.finish_shutdown(1, errors=("WSL shutdown",), exit_code=9))

        snapshot = lifecycle.snapshot()
        self.assertEqual(snapshot["status"], "idle")
        self.assertFalse(snapshot["shutdown_in_progress"])
        self.assertEqual(snapshot["shutdown_generation"], 1)
        self.assertTrue(snapshot["close_after_shutdown"])
        self.assertEqual(snapshot["last_exit_code"], 9)
        self.assertEqual(snapshot["last_error_code"], "shutdown_incomplete")

    def test_lifecycle_allows_only_one_concurrent_shutdown_worker(self):
        lifecycle = BackendLifecycle()
        lifecycle.begin()
        lifecycle.attach_process(object(), "session")
        barrier = threading.Barrier(8)
        requests = []
        requests_lock = threading.Lock()

        def request_shutdown():
            barrier.wait()
            request = lifecycle.request_shutdown()
            if request is not None:
                with requests_lock:
                    requests.append(request)

        workers = [threading.Thread(target=request_shutdown) for _ in range(8)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].generation, 1)

    def test_owner_cycle_runs_bounded_stages_in_safety_order(self):
        calls = []
        cycle = SupervisorOwnerCycle(
            lambda: calls.append("events"),
            lambda: calls.append("publish"),
            lambda: calls.append("commands"),
            lambda _exc: calls.append("recover"),
        )

        self.assertTrue(cycle.run())
        self.assertEqual(calls, ["events", "publish", "commands"])

    def test_owner_cycle_stops_after_a_stage_failure_and_recovers_once(self):
        calls = []

        def fail_publish():
            calls.append("publish")
            raise RuntimeError("unavailable")

        cycle = SupervisorOwnerCycle(
            lambda: calls.append("events"),
            fail_publish,
            lambda: calls.append("commands"),
            lambda exc: calls.append(f"recover:{type(exc).__name__}"),
        )

        self.assertFalse(cycle.run())
        self.assertEqual(calls, ["events", "publish", "recover:RuntimeError"])

    def test_owner_cycle_swallows_a_recovery_failure(self):
        cycle = SupervisorOwnerCycle(
            lambda: (_ for _ in ()).throw(RuntimeError("events")),
            lambda: self.fail("publish should not run"),
            lambda: self.fail("commands should not run"),
            lambda _exc: (_ for _ in ()).throw(RuntimeError("recovery")),
        )

        self.assertFalse(cycle.run())

    def test_queue_checks_instance_and_processes_a_command_once(self):
        commands = SupervisorCommandQueue("boot", capacity=1)
        bad = commands.submit(
            {
                "command_id": "x",
                "type": "server.start",
                "supervisor_instance_id": "old",
            }
        )
        self.assertEqual(bad["reason_code"], "stale_supervisor_instance")
        command = {
            "command_id": "x",
            "type": "server.start",
            "supervisor_instance_id": "boot",
        }
        accepted = commands.submit(command)
        duplicate = commands.submit(command)
        self.assertTrue(accepted["newly_accepted"])
        self.assertFalse(duplicate["newly_accepted"])
        self.assertEqual(commands.take(), command)
        result = commands.complete("x", {"status": "succeeded"})
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(commands.submit(command)["status"], "already_applied")
        with self.assertRaises(ValueError):
            commands.complete("x", {"status": "succeeded"})

    def test_bridge_maps_observation_and_fails_invalid_status_closed(self):
        store = SupervisorStateStore(instance_id="boot")
        bridge = LauncherStateBridge(store)
        bridge.publish(
            {
                "server": {"status": "running", "ready": True},
                "robot": {"status": "nonsense"},
                "training": {"status": "nonsense"},
                "cameras": [{"role": "front"}],
                "log_cursor": 4,
            }
        )
        snapshot = store.snapshot()
        self.assertEqual(snapshot["server"]["status"], "running")
        self.assertEqual(snapshot["robot"]["status"], "unknown")
        self.assertEqual(snapshot["training"]["status"], "unknown")
        self.assertEqual(snapshot["cameras"], [{"role": "front"}])
        self.assertEqual(snapshot["logs"]["cursor"], 4)

    def test_bridge_keeps_settings_when_private_nested_metadata_is_present(self):
        store = SupervisorStateStore(instance_id="boot")
        bridge = LauncherStateBridge(store)
        bridge.publish(
            {
                "settings": {
                    "desired": {
                        "teleop_frequency": 30,
                        "policy_addons": {
                            "pi": {
                                "status": "not_installed",
                                "environment_path": "/private/optional/pi",
                            }
                        },
                    },
                    "applied": {},
                    "revisions": {},
                }
            }
        )
        desired = store.snapshot()["settings"]["desired"]
        self.assertEqual(desired["teleop_frequency"], 30)
        self.assertNotIn("environment_path", desired["policy_addons"]["pi"])


if __name__ == "__main__":
    unittest.main()

import sys
import threading
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from supervisor_host import SupervisorHost  # noqa: E402
from windows_supervisor_backend import WindowsSupervisorBackend  # noqa: E402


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

    def test_host_module_has_no_tk_dependencies(self):
        source = (PROJECT_ROOT / "launcher" / "supervisor_host.py").read_text(
            encoding="utf-8"
        )

        self.assertNotIn("tkinter", source)
        self.assertNotIn("customtkinter", source)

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
            [("event", "backend_ready"), ("publish", None), ("command", "server.start")],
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
            build_observation=backend.build_observation,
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

import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from windows_supervisor_backend import WindowsSupervisorBackend  # noqa: E402


class WindowsSupervisorBackendTests(unittest.TestCase):
    @staticmethod
    def _command(command_type, payload=None):
        return {"type": command_type, "payload": payload or {}}

    def test_accepted_start_receives_immutable_plain_settings_and_payload(self):
        calls = []

        def launch(settings, cancel_event, payload):
            calls.append((settings, cancel_event.is_set(), dict(payload)))
            return True

        backend = WindowsSupervisorBackend(
            launch_server=launch, stop_server=lambda _request: None
        )
        backend.update_settings(dummy_mode=True, dataset_name="fresh_data")

        result = backend.execute_command(
            self._command("server.start", {"recording_mode": "new"})
        )

        self.assertEqual(result, {"status": "succeeded"})
        self.assertEqual(calls[0][0].dataset_name, "fresh_data")
        self.assertTrue(calls[0][0].dummy_mode)
        self.assertFalse(calls[0][1])
        self.assertEqual(calls[0][2], {"recording_mode": "new"})
        self.assertEqual(backend.lifecycle.snapshot()["status"], "starting")

    def test_busy_or_active_start_is_rejected_without_launching(self):
        launched = []
        backend = WindowsSupervisorBackend(
            launch_server=lambda *_args: launched.append(True) or True,
            stop_server=lambda _request: None,
            busy_reason=lambda: "camera assignment is active",
        )

        busy = backend.execute_command(self._command("server.start"))

        self.assertEqual(busy["reason_code"], "launcher_busy")
        self.assertEqual(launched, [])
        self.assertEqual(backend.lifecycle.snapshot()["status"], "idle")

        backend = WindowsSupervisorBackend(
            launch_server=lambda *_args: launched.append(True) or True,
            stop_server=lambda _request: None,
        )
        backend.lifecycle.begin()
        active = backend.execute_command(self._command("server.start"))
        self.assertEqual(active["reason_code"], "server_transition_active")

    def test_stop_synchronously_latches_processless_start_cancellation(self):
        stop_calls = []
        backend = WindowsSupervisorBackend(
            launch_server=lambda *_args: True,
            stop_server=lambda request: stop_calls.append(request),
        )
        backend.lifecycle.begin()

        result = backend.execute_command(self._command("server.stop"))

        self.assertEqual(result, {"status": "succeeded"})
        self.assertTrue(backend.startup_cancel_event.is_set())
        self.assertEqual(stop_calls, [])
        self.assertEqual(backend.lifecycle.snapshot()["status"], "starting")

    def test_callback_exceptions_fail_closed_and_restore_lifecycle(self):
        backend = WindowsSupervisorBackend(
            launch_server=lambda *_args: (_ for _ in ()).throw(RuntimeError("launch")),
            stop_server=lambda _request: None,
        )

        start = backend.execute_command(self._command("server.start"))

        self.assertEqual(start, {"status": "failed", "reason_code": "RuntimeError"})
        self.assertEqual(backend.lifecycle.snapshot()["status"], "idle")
        self.assertEqual(
            backend.lifecycle.snapshot()["last_error_code"], "backend_start_failed"
        )

        backend = WindowsSupervisorBackend(
            launch_server=lambda *_args: True,
            stop_server=lambda _request: (_ for _ in ()).throw(RuntimeError("stop")),
        )
        process = object()
        backend.lifecycle.begin()
        identity = backend.lifecycle.attach_process(process, "session")
        backend.lifecycle.mark_ready(identity)

        stop = backend.execute_command(self._command("server.stop"))

        self.assertEqual(stop, {"status": "failed", "reason_code": "RuntimeError"})
        self.assertEqual(backend.lifecycle.snapshot()["status"], "idle")
        self.assertEqual(
            backend.lifecycle.snapshot()["last_error_code"], "shutdown_incomplete"
        )

    def test_backend_module_has_no_tk_dependencies(self):
        source = (
            PROJECT_ROOT / "launcher" / "windows_supervisor_backend.py"
        ).read_text(encoding="utf-8")

        self.assertNotIn("tkinter", source)
        self.assertNotIn("customtkinter", source)


if __name__ == "__main__":
    unittest.main()

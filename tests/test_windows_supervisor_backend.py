import sys
import threading
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.windows_supervisor_backend import WindowsSupervisorBackend  # noqa: E402
from launcher.launcher_settings import LauncherSettings  # noqa: E402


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

    def test_shared_cancel_event_and_fresh_settings_provider_are_used(self):
        shared_cancel_event = threading.Event()
        desired = {"settings": LauncherSettings(dataset_name="first")}
        observed = []
        backend = WindowsSupervisorBackend(
            launch_server=lambda settings, event, _payload: (
                observed.append((settings.dataset_name, event)) or True
            ),
            stop_server=lambda _request: None,
            settings_provider=lambda: desired["settings"],
            startup_cancel_event=shared_cancel_event,
        )

        self.assertIsNone(backend.accept_start_request())
        desired["settings"] = LauncherSettings(dataset_name="fresh")
        self.assertEqual(
            backend.execute_command(self._command("server.start")),
            {"status": "succeeded"},
        )
        self.assertEqual(observed[0][0], "fresh")
        self.assertIs(observed[0][1], shared_cancel_event)

    def test_outer_preflight_rejection_releases_start_admission(self):
        backend = WindowsSupervisorBackend(
            launch_server=lambda *_args: True,
            stop_server=lambda _request: None,
        )

        self.assertIsNone(backend.accept_start_request())
        self.assertTrue(backend.reject_admitted_start("invalid_recording_choice"))
        snapshot = backend.lifecycle.snapshot()
        self.assertEqual(snapshot["status"], "idle")
        self.assertEqual(snapshot["last_error_code"], "invalid_recording_choice")

        # A corrected request must be admitted normally rather than inheriting
        # the abandoned request's private preaccepted flag.
        self.assertIsNone(backend.accept_start_request())
        self.assertEqual(
            backend.execute_command(self._command("server.start")),
            {"status": "succeeded"},
        )

    def test_stop_handles_starting_process_before_ready(self):
        stop_requests = []
        backend = WindowsSupervisorBackend(
            launch_server=lambda *_args: True,
            stop_server=stop_requests.append,
        )
        process = object()
        backend.lifecycle.begin()
        backend.lifecycle.attach_process(process, "session")

        result = backend.execute_command(self._command("server.stop"))

        self.assertEqual(result, {"status": "succeeded"})
        self.assertIs(stop_requests[0].process, process)
        self.assertEqual(backend.lifecycle.snapshot()["status"], "stopping")

    def test_stop_admission_race_still_stops_a_process_attached_before_owner_drain(self):
        stop_requests = []
        backend = WindowsSupervisorBackend(
            launch_server=lambda *_args: True,
            stop_server=stop_requests.append,
        )
        self.assertIsNone(backend.accept_start_request())
        self.assertTrue(backend.request_stop_cancellation())
        process = object()
        backend.lifecycle.attach_process(process, "session")

        result = backend.execute_command(self._command("server.stop"))

        self.assertEqual(result, {"status": "succeeded"})
        self.assertEqual(len(stop_requests), 1)
        self.assertIs(stop_requests[0].process, process)
        self.assertEqual(backend.lifecycle.snapshot()["status"], "stopping")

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

        def fail_with_specific_lifecycle_reason(*_args):
            backend.lifecycle.abort(error_code="camera_preflight_failed")
            raise RuntimeError("launch")

        backend = WindowsSupervisorBackend(
            launch_server=fail_with_specific_lifecycle_reason,
            stop_server=lambda _request: None,
        )

        start = backend.execute_command(self._command("server.start"))

        self.assertEqual(start, {"status": "failed", "reason_code": "RuntimeError"})
        self.assertEqual(
            backend.lifecycle.snapshot()["last_error_code"], "camera_preflight_failed"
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

if __name__ == "__main__":
    unittest.main()

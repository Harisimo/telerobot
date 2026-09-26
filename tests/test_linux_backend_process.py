import io
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.launcher_settings import LauncherSettings  # noqa: E402
from launcher.linux_backend_process import LinuxBackendProcess  # noqa: E402
from launcher.supervisor_runtime import BackendLifecycle, BackendProcessIdentity  # noqa: E402
from tests.support import assert_private_file


class CapturedThread:
    instances = []

    def __init__(self, target, args=(), **kwargs):
        self.target = target
        self.args = args
        self.kwargs = kwargs
        self.started = False
        self.__class__.instances.append(self)

    def start(self):
        self.started = True


class ImmediateWorkerThread(CapturedThread):
    """Run shutdown workers inline while leaving daemon readers captured."""

    def start(self):
        self.started = True
        if not self.kwargs.get("daemon", False):
            self.target(*self.args)


class FakeProcess:
    def __init__(self, output="", *, pid=4321, timeout_count=0):
        self.pid = pid
        self.stdout = io.StringIO(output)
        self.timeout_count = timeout_count
        self.wait_calls = []
        self.killed = False

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if self.timeout_count:
            self.timeout_count -= 1
            raise subprocess.TimeoutExpired("backend", timeout)
        return 0

    def poll(self):
        return None


class LinuxBackendProcessTests(unittest.TestCase):
    def setUp(self):
        CapturedThread.instances = []

    def _runtime(self, temporary, **changes):
        lifecycle = changes.pop("lifecycle", BackendLifecycle())
        defaults = {
            "root_dir": Path(temporary) / "project",
            "runtime_dir": Path(temporary) / "runtime",
            "config_path": Path(temporary) / "project" / "config.yaml",
            "python_executable": "/opt/telerobot-venv/bin/python",
            "lifecycle": lifecycle,
            "emit_event": lambda _event: None,
            "thread_factory": CapturedThread,
            "session_id_factory": lambda: "a" * 32,
            "secret_factory": lambda: "S" * 43,
            "base_environment": {"PATH": "/usr/bin"},
        }
        defaults.update(changes)
        return LinuxBackendProcess(**defaults), lifecycle

    def test_start_uses_argv_environment_owner_secret_and_new_session(self):
        process = FakeProcess()
        calls = []
        order = []

        def spawn(command, **kwargs):
            calls.append((command, kwargs))
            return process

        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=spawn,
                on_attached=lambda _handle: order.append("attached"),
                start_log_mirror=lambda secret: order.append(("mirror", secret)),
                public_host="192.168.1.20",
                library_dirs=(Path(temporary) / "native-libs",),
            )
            lifecycle.begin()
            handle = runtime.start(
                settings=LauncherSettings(dummy_mode=True, no_cameras_mode=True, debug_logs=True),
                detected_port="dummy",
                inference_only=True,
            )

            command, kwargs = calls[0]
            self.assertEqual(command[:4], [
                "/opt/telerobot-venv/bin/python", "-u", "-m", "telerobot.cli"
            ])
            self.assertEqual(command[-1], "--dummy")
            self.assertFalse(kwargs.get("shell", False))
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(kwargs["cwd"], str(Path(temporary) / "project"))
            self.assertEqual(kwargs["env"]["TELEROBOT_MOCK_CAMERAS"], "1")
            self.assertEqual(kwargs["env"]["TELEROBOT_DEBUG"], "1")
            self.assertEqual(kwargs["env"]["TELEROBOT_D1B_DIAGNOSTICS"], "1")
            self.assertEqual(kwargs["env"]["TELEROBOT_INFERENCE_ONLY"], "1")
            self.assertEqual(kwargs["env"]["TELEROBOT_LAN_IP"], "192.168.1.20")
            self.assertEqual(
                kwargs["env"]["PYTHONPATH"],
                str(Path(temporary) / "project" / "src"),
            )
            self.assertEqual(
                kwargs["env"]["LD_LIBRARY_PATH"],
                str(Path(temporary) / "native-libs"),
            )
            self.assertNotIn("S" * 43, repr(command) + repr(kwargs["env"]))
            assert_private_file(self, runtime.action_secret_path)
            self.assertEqual(order, ["attached", ("mirror", "S" * 43)])
            self.assertIs(handle.process, process)
            self.assertEqual(lifecycle.snapshot()["status"], "starting")

    def test_spawn_failure_removes_secret_and_releases_lifecycle(self):
        def fail(*_args, **_kwargs):
            raise OSError("spawn")

        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(temporary, process_factory=fail)
            lifecycle.begin()
            with self.assertRaises(OSError):
                runtime.start(settings=LauncherSettings(), detected_port="/dev/ttyACM0")

            self.assertIsNone(runtime.action_secret)
            self.assertEqual(lifecycle.snapshot()["status"], "idle")
            self.assertEqual(lifecycle.snapshot()["last_error_code"], "backend_spawn_failed")

    def test_debug_mode_off_overrides_ambient_diagnostics_env(self):
        calls = []

        def spawn(command, **kwargs):
            calls.append((command, kwargs))
            return FakeProcess()

        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=spawn,
                base_environment={
                    "PATH": "/usr/bin",
                    "TELEROBOT_DEBUG": "1",
                    "TELEROBOT_D1B_DIAGNOSTICS": "1",
                },
            )
            lifecycle.begin()
            runtime.start(
                settings=LauncherSettings(debug_logs=False),
                detected_port="/dev/ttyACM0",
            )
        environment = calls[0][1]["env"]
        self.assertEqual(environment["TELEROBOT_DEBUG"], "0")
        self.assertEqual(environment["TELEROBOT_D1B_DIAGNOSTICS"], "0")

    def test_stdout_emits_output_ready_and_exit_with_one_identity(self):
        events = []
        process = FakeProcess("hello\nStarting teleop loop now\n")
        with tempfile.TemporaryDirectory() as temporary:
            runtime, _lifecycle = self._runtime(temporary, emit_event=events.append)
            identity = BackendProcessIdentity(3)
            runtime.read_stdout(process, identity)

        self.assertEqual(
            [event["type"] for event in events],
            ["backend_output", "backend_output", "backend_ready", "backend_exited"],
        )
        self.assertTrue(all(event["identity"] is identity for event in events))

    @unittest.skipUnless(
        hasattr(signal, "SIGKILL"),
        "native Linux process-group signals are unavailable on this platform",
    )
    def test_shutdown_prefers_sigint_and_reports_clean_completion(self):
        signals = []
        events = []
        process = FakeProcess()
        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=lambda *_args, **_kwargs: process,
                thread_factory=ImmediateWorkerThread,
                signal_process_group=lambda proc, sig: signals.append((proc, sig)),
                emit_event=events.append,
            )
            lifecycle.begin()
            runtime.start(settings=LauncherSettings(), detected_port="/dev/ttyACM0")
            request = lifecycle.request_shutdown()
            runtime.begin_shutdown(request)

        self.assertEqual(signals, [(process, signal.SIGINT)])
        self.assertEqual(process.wait_calls, [15])
        self.assertEqual(events[-1]["errors"], ())
        self.assertEqual(events[-1]["exit_code"], 0)

    @unittest.skipUnless(
        hasattr(signal, "SIGKILL"),
        "native Linux process-group signals are unavailable on this platform",
    )
    def test_shutdown_escalates_only_after_bounded_timeouts(self):
        signals = []
        events = []
        process = FakeProcess(timeout_count=2)
        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=lambda *_args, **_kwargs: process,
                thread_factory=ImmediateWorkerThread,
                signal_process_group=lambda _proc, sig: signals.append(sig),
                emit_event=events.append,
            )
            lifecycle.begin()
            runtime.start(settings=LauncherSettings(), detected_port="/dev/ttyACM0")
            runtime.begin_shutdown(lifecycle.request_shutdown())

        self.assertEqual(signals, [signal.SIGINT, signal.SIGTERM, signal.SIGKILL])
        self.assertEqual(process.wait_calls, [15, 5, 2])
        self.assertEqual(events[-1]["exit_code"], 0)


if __name__ == "__main__":
    unittest.main()

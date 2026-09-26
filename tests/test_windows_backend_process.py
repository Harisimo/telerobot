import io
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.launcher_settings import LauncherSettings  # noqa: E402
from launcher.supervisor_runtime import BackendLifecycle, BackendProcessIdentity  # noqa: E402
from launcher.windows_backend_process import WindowsBackendProcess  # noqa: E402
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


class ImmediateThread(CapturedThread):
    def start(self):
        self.started = True
        self.target(*self.args)


class FakeProcess:
    def __init__(self, output="", *, pid=4321, exit_code=0):
        self.pid = pid
        self.stdout = io.StringIO(output)
        self.exit_code = exit_code
        self.killed = False
        self.wait_calls = []

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        return self.exit_code

    def poll(self):
        return self.exit_code


class WindowsBackendProcessTests(unittest.TestCase):
    def setUp(self):
        CapturedThread.instances = []

    def _runtime(self, temporary, **changes):
        lifecycle = changes.pop("lifecycle", BackendLifecycle())
        defaults = {
            "root_dir": Path(temporary) / "project",
            "runtime_dir": Path(temporary) / "runtime",
            "wsl_venv_path": "/home/test/telerobot-venv-0.6",
            "lifecycle": lifecycle,
            "emit_event": lambda _event: None,
            "thread_factory": CapturedThread,
            "session_id_factory": lambda: "a" * 32,
            "secret_factory": lambda: "S" * 43,
            "path_to_wsl": lambda value: (
                "/mnt/c/project"
                if Path(value).name == "project"
                else f"/mnt/c/runtime/{Path(value).name}"
            ),
        }
        defaults.update(changes)
        return WindowsBackendProcess(**defaults), lifecycle

    def test_start_creates_secure_secret_and_exact_backend_command(self):
        process = FakeProcess()
        popen_calls = []
        order = []

        def popen(command, **kwargs):
            popen_calls.append((command, kwargs))
            return process

        def thread_factory(*args, **kwargs):
            thread = CapturedThread(*args, **kwargs)
            start = thread.start

            def start_in_order():
                order.append("reader")
                start()

            thread.start = start_in_order
            return thread

        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=popen,
                thread_factory=thread_factory,
                on_attached=lambda handle: order.append(
                    ("attached", handle.process)
                ),
                stop_keepalive=lambda: order.append("keepalive"),
                start_log_mirror=lambda secret: order.append(("mirror", secret)),
                public_host="192.168.1.25",
            )
            lifecycle.begin()
            handle = runtime.start(
                settings=LauncherSettings(
                    dummy_mode=True,
                    debug_logs=True,
                    no_cameras_mode=True,
                ),
                detected_port="/dev/ttyACM0",
                inference_only=True,
            )

            secret_path = runtime.action_secret_path
            self.assertEqual(secret_path.name, f"action_secret_{'a' * 32}.txt")
            self.assertEqual(secret_path.read_text(encoding="utf-8"), "S" * 43)
            assert_private_file(self, secret_path)
            command, kwargs = popen_calls[0]
            self.assertEqual(command[:4], ["wsl.exe", "--", "bash", "-lc"])
            script = command[4]
            self.assertIn("cd /mnt/c/project", script)
            self.assertIn("export TELEROBOT_DEBUG=1", script)
            self.assertIn("export TELEROBOT_D1B_DIAGNOSTICS=1", script)
            self.assertIn("export TELEROBOT_WINDOWS_NATIVE=1", script)
            self.assertIn("export TELEROBOT_RUNTIME_SETTINGS_FRESH=1", script)
            self.assertIn("export TELEROBOT_ACTIVE_WSL_ROOT=/mnt/c/project", script)
            self.assertIn("export PYTHONPATH=/mnt/c/project/src", script)
            self.assertIn("wrong TeLeRobot import", script)
            self.assertIn("--config /mnt/c/project/config.yaml", script)
            self.assertIn("export TELEROBOT_MOCK_CAMERAS=1", script)
            self.assertIn("export TELEROBOT_INFERENCE_ONLY=1", script)
            self.assertIn("export TELEROBOT_LAN_IP=192.168.1.25", script)
            self.assertIn("export TELEROBOT_PORT=/dev/ttyACM0", script)
            self.assertIn(
                f"TELEROBOT_ACTION_SECRET_FILE=/mnt/c/runtime/{secret_path.name}",
                script,
            )
            self.assertIn("exec /home/test/telerobot-venv-0.6/bin/python", script)
            self.assertIn("-m telerobot.cli --dummy", script)
            self.assertNotIn("S" * 43, script)
            self.assertNotIn("shell", kwargs)
            self.assertIs(kwargs["stdout"], subprocess.PIPE)
            self.assertIs(kwargs["stderr"], subprocess.STDOUT)
            self.assertEqual(
                order,
                [
                    ("attached", process),
                    "keepalive",
                    ("mirror", "S" * 43),
                    "reader",
                ],
            )
            self.assertIs(handle.process, process)
            self.assertEqual(handle.session_id, "a" * 32)
            self.assertEqual(lifecycle.snapshot()["session_id"], "a" * 32)
            self.assertTrue(CapturedThread.instances[0].started)
            self.assertTrue(CapturedThread.instances[0].kwargs["daemon"])

    def test_debug_mode_off_emits_explicit_zero_diagnostics_exports(self):
        popen_calls = []
        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=lambda command, **kwargs: (
                    popen_calls.append((command, kwargs)) or FakeProcess()
                ),
            )
            lifecycle.begin()
            runtime.start(
                settings=LauncherSettings(debug_logs=False),
                detected_port="/dev/ttyACM0",
            )
        script = popen_calls[0][0][4]
        self.assertIn("export TELEROBOT_DEBUG=0", script)
        self.assertIn("export TELEROBOT_D1B_DIAGNOSTICS=0", script)
        self.assertNotIn("TELEROBOT_D1B_DIAGNOSTICS=1", script)

    def test_backend_command_quotes_paths_without_using_the_windows_shell(self):
        captured = []
        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=lambda command, **kwargs: (
                    captured.append((command, kwargs)) or FakeProcess()
                ),
                path_to_wsl=lambda value: (
                    "/mnt/c/O'Brien's Robot"
                    if Path(value).name == "project"
                    else "/mnt/c/runtime/action secret.txt"
                ),
            )
            lifecycle.begin()
            runtime.start(
                settings=LauncherSettings(dummy_mode=True),
                detected_port="/dev/serial/by-id/robot arm",
            )

        command, kwargs = captured[0]
        self.assertEqual(command[:4], ["wsl.exe", "--", "bash", "-lc"])
        self.assertIn("O'\"'\"'Brien", command[4])
        self.assertIn("'/mnt/c/runtime/action secret.txt'", command[4])
        self.assertNotIn("shell", kwargs)
        if shutil.which("bash"):
            probe = subprocess.run(
                ["bash", "--version"], capture_output=True, text=True
            )
            if probe.returncode != 0:
                self.skipTest("bash launcher is present but no usable Bash environment is available")
            checked = subprocess.run(
                ["bash", "-n", "-c", command[4]], capture_output=True, text=True
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_spawn_failure_cleans_secret_and_aborts_lifecycle(self):
        def fail_spawn(*_args, **_kwargs):
            raise OSError("spawn failed")

        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary, process_factory=fail_spawn
            )
            lifecycle.begin()

            with self.assertRaises(OSError):
                runtime.start(
                    settings=LauncherSettings(), detected_port="/dev/ttyACM0"
                )

            self.assertIsNone(runtime.action_secret)
            self.assertIsNone(runtime.action_secret_path)
            self.assertEqual(lifecycle.snapshot()["status"], "idle")
            self.assertEqual(
                lifecycle.snapshot()["last_error_code"], "backend_spawn_failed"
            )
            self.assertEqual(list((Path(temporary) / "runtime").iterdir()), [])

    def test_clear_secret_notifies_view_even_when_mirror_stop_fails(self):
        cleared = []
        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=lambda *_args, **_kwargs: FakeProcess(),
                stop_log_mirror=lambda: (_ for _ in ()).throw(RuntimeError("mirror")),
                on_secret_cleared=lambda: cleared.append(True),
            )
            lifecycle.begin()
            runtime.start(
                settings=LauncherSettings(), detected_port="/dev/ttyACM0"
            )
            secret_path = runtime.action_secret_path

            with self.assertRaisesRegex(RuntimeError, "mirror"):
                runtime.clear_action_secret()

            self.assertEqual(cleared, [True])
            self.assertIsNone(runtime.action_secret)
            self.assertIsNone(runtime.action_secret_path)
            self.assertFalse(secret_path.exists())

    def test_reader_start_failure_enters_normal_captured_shutdown(self):
        process = FakeProcess()
        events = []

        class FailingReaderThenImmediateShutdown(CapturedThread):
            calls = 0

            def start(self):
                self.__class__.calls += 1
                if self.__class__.calls == 1:
                    raise RuntimeError("reader failed")
                self.target(*self.args)

        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=lambda *_args, **_kwargs: process,
                thread_factory=FailingReaderThenImmediateShutdown,
                command_runner=lambda _args, _timeout: SimpleNamespace(returncode=0),
                emit_event=events.append,
            )
            lifecycle.begin()

            with self.assertRaisesRegex(RuntimeError, "reader failed"):
                runtime.start(
                    settings=LauncherSettings(), detected_port="/dev/ttyACM0"
                )

        self.assertFalse(process.killed)
        self.assertIn(15, process.wait_calls)
        self.assertEqual(lifecycle.snapshot()["status"], "stopping")
        self.assertEqual(events[-1]["type"], "shutdown_finished")
        self.assertIsNone(runtime.action_secret)

    def test_stdout_events_carry_one_immutable_process_identity(self):
        events = []
        process = FakeProcess("ordinary line\nStarting teleop loop now\n")
        identity = BackendProcessIdentity(7)
        with tempfile.TemporaryDirectory() as temporary:
            runtime, _lifecycle = self._runtime(
                temporary, emit_event=lambda event: events.append(event)
            )

            runtime.read_stdout(process, identity)

        self.assertEqual(
            [event["type"] for event in events],
            ["backend_output", "backend_output", "backend_ready", "backend_exited"],
        )
        self.assertTrue(all(event["identity"] is identity for event in events))
        self.assertTrue(all(event["process"] is process for event in events))
        self.assertEqual(process.wait_calls, [1])
        self.assertTrue(process.stdout.closed)

    def test_shutdown_preserves_immediate_and_worker_cleanup_order(self):
        calls = []
        events = []
        process = FakeProcess(exit_code=9)

        def kill():
            process.killed = True
            calls.append("kill")

        process.kill = kill

        def run_command(args, timeout):
            label = "taskkill" if args[0] == "taskkill" else " ".join(args[:2])
            calls.append((label, timeout))
            return SimpleNamespace(returncode=0)

        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=lambda *_args, **_kwargs: process,
                command_runner=run_command,
                thread_factory=ImmediateThread,
                stop_log_mirror=lambda: calls.append("secret"),
                stop_keepalive=lambda: calls.append("keepalive"),
                stop_camera=lambda: calls.append("camera"),
                stop_helpers=lambda: calls.append("helpers"),
                emit_event=lambda event: (calls.append("event"), events.append(event)),
            )
            lifecycle.begin()
            runtime.start(
                settings=LauncherSettings(), detected_port="/dev/ttyACM0"
            )
            calls.clear()
            request = lifecycle.request_shutdown()

            worker = runtime.begin_shutdown(request)

        self.assertTrue(worker.started)
        self.assertFalse(worker.kwargs["daemon"])
        self.assertEqual(
            calls,
            [
                "secret",
                "keepalive",
                "camera",
                ("wsl --", 5),
                "helpers",
                ("wsl --shutdown", 20),
                "event",
            ],
        )
        self.assertFalse(process.killed)
        self.assertIn(15, process.wait_calls)
        self.assertEqual(
            events[-1],
            {
                "type": "shutdown_finished",
                "generation": request.generation,
                "errors": (),
                "had_process": True,
                "exit_code": 0,
            },
        )

    def test_shutdown_failures_do_not_skip_later_cleanup(self):
        events = []
        calls = []
        results = [RuntimeError("graceful"), RuntimeError("taskkill"), RuntimeError("pkill"), 3]

        def run_command(args, _timeout):
            calls.append(tuple(args))
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return SimpleNamespace(returncode=result)

        with tempfile.TemporaryDirectory() as temporary:
            runtime, lifecycle = self._runtime(
                temporary,
                process_factory=lambda *_args, **_kwargs: FakeProcess(),
                command_runner=run_command,
                thread_factory=ImmediateThread,
                stop_helpers=lambda: calls.append(("helpers",)),
                emit_event=events.append,
            )
            lifecycle.begin()
            runtime.start(
                settings=LauncherSettings(), detected_port="/dev/ttyACM0"
            )
            request = lifecycle.request_shutdown()
            runtime.begin_shutdown(request)

        self.assertEqual(len(calls), 5)
        self.assertEqual(
            events[-1]["errors"],
            (
                "graceful backend stop: RuntimeError: graceful",
                "Windows backend process tree: RuntimeError: taskkill",
                "WSL backend kill: RuntimeError: pkill",
                "WSL shutdown: exit 3",
            ),
        )

if __name__ == "__main__":
    unittest.main()

import sys
import io
import subprocess
import threading
import types
import unittest
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

fake_ctk = types.ModuleType("customtkinter")
fake_ctk.CTk = object
fake_ctk.set_appearance_mode = lambda *_args: None
fake_ctk.set_default_color_theme = lambda *_args: None
sys.modules.setdefault("customtkinter", fake_ctk)
fake_tkinter = types.ModuleType("tkinter")
fake_tkinter.filedialog = types.SimpleNamespace()
sys.modules.setdefault("tkinter", fake_tkinter)

launcher_module = import_module("launcher")


class ImmediateThread:
    def __init__(self, target, args=(), **_kwargs):
        self.target = target
        self.args = args

    def start(self):
        self.target(*self.args)


class Result:
    returncode = 0


class LauncherShutdownSafetyTests(unittest.TestCase):
    def _launcher(self, failing_stage=None):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._shutdown_in_progress = False
        app._close_after_shutdown = False
        app._ai_process_lock = threading.RLock()
        app._ai_helper_processes = {}
        app._train_run_id = "training"
        app._train_stop_requested = False
        app._backend_session_id = "session"
        app._action_secret = "secret"
        app._action_secret_path = None
        app._gripper_context_generation = 0
        app._live_print_passed = True
        app._live_print_context = (0, "session")
        app._gripper_prepared = {"prepared": True}
        app.server_process = Mock(pid=4321)
        app.btn_estop = Mock()
        app.btn_launch = Mock()
        app.log_to_terminal = Mock()
        app.destroy = Mock()
        app.after = lambda _delay, callback: callback()

        calls = []

        def stage(name):
            def run():
                calls.append(name)
                if failing_stage == name:
                    raise RuntimeError(name)

            return run

        app._invalidate_gripper_safety_context = stage("invalidate")
        app._clear_action_secret = stage("secret")
        app.stop_wsl_keepalive = stage("keepalive")
        app.stop_camera_bridge = stage("bridge")
        app.server_process.kill = stage("kill")
        return app, calls

    @unittest.skipUnless(sys.platform == "win32", "Windows process-tree behavior")
    def test_output_deadline_terminates_tree_and_unregisters_process(self):
        app, _calls = self._launcher()
        process = Mock(pid=9876)
        process.stdout = io.StringIO("partial output\n")
        process.stderr = io.StringIO("")
        process.poll.return_value = None
        process.wait.side_effect = [
            subprocess.TimeoutExpired("helper", 1),
            None,
        ]
        app._register_ai_process("offline test", process)

        with patch.object(launcher_module.subprocess, "run", return_value=Result()) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                app._collect_ai_process_output(process, 1)

        self.assertEqual(app._ai_helper_processes, {})
        commands = [call.args[0][0] for call in run.call_args_list]
        self.assertIn("taskkill", commands)
        self.assertIn("wsl.exe", commands)

    def test_backend_exit_reports_success_and_failure_distinctly(self):
        for returncode, expected in ((0, "normally (code 0)"), (7, "unexpectedly (code 7)")):
            with self.subTest(returncode=returncode):
                app, _calls = self._launcher()
                process = app.server_process
                process.poll.return_value = returncode

                app._handle_backend_exit(process)

                message = app.log_to_terminal.call_args.args[0]
                self.assertIn(expected, message)
                self.assertIsNone(app.server_process)

    def test_bridge_mode_releases_only_enabled_camera_buses_before_start(self):
        app, _calls = self._launcher()
        app.no_cameras_var = Mock()
        app.no_cameras_var.get.return_value = False
        app.camera_bridge_var = Mock()
        app.camera_bridge_var.get.return_value = True
        app.camera_roles_prompted_before_attach = True
        app.pending_camera_roles = [
            {"busid": "1-2", "role": "overhead"},
            {"busid": "3-4", "role": "disabled"},
            {"busid": "5-6", "role": "right_wrist"},
        ]
        app.release_camera_buses_to_windows = Mock(return_value=True)
        app.start_camera_bridges = Mock(
            return_value={
                "overhead": "http://127.0.0.1:8766/video.mjpg?token=one",
                "right_wrist": "http://127.0.0.1:8767/video.mjpg?token=two",
            }
        )

        ready = app.setup_physical_cameras("unused usbipd output")

        self.assertTrue(ready)
        app.release_camera_buses_to_windows.assert_called_once_with(["1-2", "5-6"])
        app.start_camera_bridges.assert_called_once_with(
            [("overhead", 0), ("right_wrist", 2)]
        )

    def test_output_collection_drains_both_streams(self):
        app, _calls = self._launcher()
        process = Mock(pid=9877)
        process.stdout = io.StringIO("one\ntwo\n")
        process.stderr = io.StringIO("warning\n")
        process.wait.return_value = 0
        app._register_ai_process("test", process)
        progress = []

        stdout, stderr = app._collect_ai_process_output(
            process, 5, lambda line: progress.append(line.strip())
        )

        self.assertEqual(stdout, "one\ntwo\n")
        self.assertEqual(stderr, "warning\n")
        self.assertEqual(progress, ["one", "two"])
        self.assertEqual(app._ai_helper_processes, {})

    def test_bridge_tokens_are_scrubbed_from_config_and_memory(self):
        app, _calls = self._launcher()
        token = "camera-secret-value"
        app.camera_bridge_tokens = {"wrist": token}
        app.detected_cameras = [
            {
                "index": f"http://127.0.0.1:8766/video.mjpg?token={token}",
            }
        ]

        class MemoryConfig:
            def __init__(self, content):
                self.content = content

            def exists(self):
                return True

            def read_text(self, **_kwargs):
                return self.content

            def write_text(self, content, **_kwargs):
                self.content = content

        config_path = MemoryConfig(
            f'index: "http://127.0.0.1:8766/video.mjpg?token={token}"\n'
        )
        with patch.object(launcher_module, "CONFIG_PATH", config_path):
            app._scrub_camera_bridge_tokens()
            persisted = config_path.content

        self.assertNotIn(token, persisted)
        self.assertNotIn(token, app.detected_cameras[0]["index"])
        self.assertIn("token=REDACTED", persisted)

    def test_failure_in_each_immediate_stage_does_not_skip_later_cleanup(self):
        for failing_stage in ("invalidate", "secret", "keepalive", "kill", "bridge"):
            with self.subTest(failing_stage=failing_stage):
                app, calls = self._launcher(failing_stage)
                worker_calls = []

                def worker(process, errors):
                    worker_calls.append(process)
                    app._finish_shutdown(errors)

                app._shutdown_worker = worker
                with patch.object(launcher_module.threading, "Thread", ImmediateThread):
                    app._request_shutdown()

                self.assertIn("bridge", calls)
                self.assertEqual(len(worker_calls), 1)
                self.assertIsNone(app.server_process)
                self.assertIsNone(app._backend_session_id)
                self.assertFalse(app._shutdown_in_progress)

    def test_close_waits_for_cleanup_then_destroys(self):
        app, _calls = self._launcher()
        with patch.object(launcher_module.threading, "Thread", ImmediateThread):
            with patch.object(launcher_module.subprocess, "run", return_value=Result()):
                app._request_shutdown(close_after=True)

        app.destroy.assert_called_once_with()
        self.assertFalse(app._shutdown_in_progress)

    def test_estop_kills_backend_before_bounded_helper_cleanup(self):
        app, calls = self._launcher()
        app._terminate_all_ai_processes = lambda: calls.append("helpers")
        with patch.object(launcher_module.threading, "Thread", ImmediateThread):
            with patch.object(launcher_module.subprocess, "run", return_value=Result()):
                app._request_shutdown()

        self.assertLess(calls.index("kill"), calls.index("helpers"))
        self.assertLess(calls.index("bridge"), calls.index("helpers"))

    def test_subprocess_stage_failures_do_not_skip_wsl_shutdown(self):
        app, calls = self._launcher()
        results = [RuntimeError("taskkill"), RuntimeError("pkill"), Result()]
        errors = []
        run_calls = []

        def fake_run(args, timeout):
            run_calls.append((args, timeout))
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        app._run_shutdown_command = fake_run
        launcher_module.TelerobotLauncher._shutdown_worker(
            app, app.server_process, errors
        )

        self.assertEqual(len(run_calls), 3)
        self.assertEqual(len(errors), 2)
        self.assertFalse(app._shutdown_in_progress)


if __name__ == "__main__":
    unittest.main()

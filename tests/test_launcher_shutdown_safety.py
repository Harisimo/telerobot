import sys
import io
import queue
import subprocess
import tempfile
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
fake_tkinter.TclError = type("TclError", (Exception,), {})
sys.modules.setdefault("tkinter", fake_tkinter)

launcher_module = import_module("launcher")


class ImmediateThread:
    def __init__(self, target, args=(), **_kwargs):
        self.target = target
        self.args = args

    def start(self):
        self.target(*self.args)


class CapturedThread:
    instances = []

    def __init__(self, target, args=(), **_kwargs):
        self.target = target
        self.args = args
        self.__class__.instances.append(self)

    def start(self):
        return None


class Result:
    returncode = 0


class LauncherShutdownSafetyTests(unittest.TestCase):
    def _launcher(self, failing_stage=None):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._backend_lifecycle = launcher_module.BackendLifecycle()
        app._windows_camera_runtime = launcher_module.WindowsCameraRuntime(
            role_store_path=launcher_module.CAMERA_ROLES_PATH
        )
        app._ai_process_lock = threading.RLock()
        app._ai_helper_processes = {}
        app._train_run_id = "training"
        app._train_stop_requested = False
        app._action_secret = "secret"
        app._action_secret_path = None
        app._supervisor_events = queue.Queue()
        app.server_process = Mock(pid=4321)
        app.server_process.poll.return_value = 0
        app._backend_lifecycle.begin()
        app._backend_lifecycle.attach_process(app.server_process, "session")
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

        app._stop_webxr_log_mirror = stage("secret")
        app.stop_wsl_keepalive = stage("keepalive")
        app.stop_camera_bridge = stage("bridge")
        app.server_process.kill = stage("kill")
        return app, calls

    def test_existing_instance_exits_before_constructing_launcher(self):
        launcher_module._launcher_instance_guard = None
        with (
            patch.object(launcher_module, "acquire_launcher_instance", return_value=None),
            patch.object(launcher_module, "_show_existing_launcher_message") as show,
            patch.object(launcher_module, "TelerobotLauncher") as launcher_class,
        ):
            result = launcher_module.run_launcher([])

        self.assertEqual(result, 2)
        show.assert_called_once_with()
        launcher_class.assert_not_called()

    def test_backend_start_delegates_one_immutable_settings_snapshot(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._launcher_settings = launcher_module.LauncherSettings(
            dummy_mode=True, debug_logs=True
        )
        app.detected_port = "/dev/ttyACM9"
        app._policy_start_after_backend = True
        app._windows_backend_process = Mock()

        result = app.start_backend_server()

        self.assertIsNone(result)
        app._windows_backend_process.start.assert_called_once_with(
            settings=app._launcher_settings,
            detected_port="/dev/ttyACM9",
            inference_only=True,
        )

    def test_physical_runtime_is_authoritative_behind_compatibility_properties(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._windows_physical_runtime = None
        app.runtime_dir = launcher_module.RUNTIME_DIR
        app.log_to_terminal = Mock()
        keepalive = object()
        app.detected_port = "/dev/ttyUSB4"
        app.wsl_keepalive_process = keepalive

        runtime = app._physical_runtime()

        self.assertEqual(runtime.detected_port, "/dev/ttyUSB4")
        self.assertIs(runtime.wsl_keepalive_process, keepalive)
        self.assertNotIn("_detected_port", app.__dict__)
        self.assertNotIn("_wsl_keepalive_process", app.__dict__)
        runtime.detected_port = "/dev/ttyACM8"
        self.assertEqual(app.detected_port, "/dev/ttyACM8")
        replacement = object()
        app.wsl_keepalive_process = replacement
        self.assertIs(runtime.wsl_keepalive_process, replacement)

    def test_cached_physical_runtime_resolves_launcher_dependencies_late(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._windows_physical_runtime = None
        app.runtime_dir = launcher_module.RUNTIME_DIR
        first_log = Mock()
        app.log_to_terminal = first_log
        runtime = app._physical_runtime()
        late_log = Mock()
        app.log_to_terminal = late_log
        result = types.SimpleNamespace(stdout="late usb", stderr="", returncode=0)
        late_run = Mock(return_value=result)

        with (
            patch.object(launcher_module.subprocess, "run", late_run),
            patch.object(launcher_module, "to_wsl_path", return_value="/late/path") as path,
        ):
            self.assertEqual(runtime.scan_windows_usb_devices(), "late usb")
            self.assertEqual(runtime._path_to_wsl(Path("project")), "/late/path")

        late_run.assert_called_once()
        path.assert_called_once()
        late_log.assert_called_once_with(">> Scanning Windows for USB Devices...\n")
        first_log.assert_not_called()

    def test_attached_process_view_is_published_before_running_controls(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        process = object()
        path = Path("secret.txt")
        app._windows_backend_process = types.SimpleNamespace(
            action_secret="s" * 43, action_secret_path=path
        )
        app._startup_in_progress = True
        observed = []
        app._show_server_running_controls = lambda: observed.append(app.server_process)

        app._on_backend_process_attached(
            launcher_module.BackendProcessHandle(process, object(), "session")
        )

        self.assertEqual(observed, [process])
        self.assertIs(app.server_process, process)
        self.assertEqual(app._action_secret, "s" * 43)
        self.assertIs(app._action_secret_path, path)
        self.assertFalse(app._startup_in_progress)

    def test_successful_dashboard_handoff_does_not_open_a_second_browser_tab(self):
        token = "a" * 43
        app = Mock()
        app._root_destroy_expected = True
        guard = Mock()
        with tempfile.TemporaryDirectory() as temporary:
            runtime_dir = Path(temporary)
            from restart_handoff import create_restart_handoff

            handoff_id = create_restart_handoff(runtime_dir, token)
            launcher_module._launcher_instance_guard = None
            with (
                patch.object(launcher_module, "RUNTIME_DIR", runtime_dir),
                patch.object(
                    launcher_module,
                    "acquire_launcher_instance",
                    return_value=guard,
                ),
                patch.object(
                    launcher_module, "TelerobotLauncher", return_value=app
                ) as launcher_class,
            ):
                result = launcher_module.run_launcher(
                    ["--browser-only", f"--dashboard-handoff={handoff_id}"]
                )

        self.assertEqual(result, 0)
        launcher_class.assert_called_once_with(
            browser_only=True, supervisor_command_token=token
        )
        app.withdraw.assert_called_once_with()
        app.open_web_dashboard.assert_not_called()
        app.after.assert_not_called()
        app.mainloop.assert_not_called()
        guard.close.assert_called_once_with()

    def test_regular_browser_only_launch_still_opens_the_dashboard(self):
        app = Mock()
        app._root_destroy_expected = True
        guard = Mock()
        with tempfile.TemporaryDirectory() as temporary:
            launcher_module._launcher_instance_guard = None
            with (
                patch.object(launcher_module, "RUNTIME_DIR", Path(temporary)),
                patch.object(
                    launcher_module,
                    "acquire_launcher_instance",
                    return_value=guard,
                ),
                patch.object(
                    launcher_module, "TelerobotLauncher", return_value=app
                ),
            ):
                result = launcher_module.run_launcher(["--browser-only"])

        self.assertEqual(result, 0)
        app.withdraw.assert_called_once_with()
        app.open_web_dashboard.assert_called_once_with()
        app.after.assert_not_called()
        app.mainloop.assert_not_called()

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
        app.start_camera_bridges = Mock(
            return_value={
                "overhead": "http://127.0.0.1:8766/video.mjpg?token=one",
                "right_wrist": "http://127.0.0.1:8767/video.mjpg?token=two",
            }
        )

        with patch.object(
            launcher_module,
            "release_usbipd_devices_to_windows",
            return_value=True,
        ) as release:
            ready = app.setup_physical_cameras("unused usbipd output")

        self.assertTrue(ready)
        release.assert_called_once_with(
            app, ["1-2", "5-6"], label="Camera", settle_s=2.0
        )
        app.start_camera_bridges.assert_called_once_with(
            [("overhead", 0), ("right_wrist", 2)]
        )

    def test_browser_bridge_uses_explicit_index_without_releasing_usb_buses(self):
        app, _calls = self._launcher()
        app._browser_only = True
        app.no_cameras_var = Mock()
        app.no_cameras_var.get.return_value = False
        app.camera_bridge_var = Mock()
        app.camera_bridge_var.get.return_value = True
        app.camera_roles_prompted_before_attach = True
        app.pending_camera_roles = [
            {"role": "overhead", "windows_index": 4},
            {"role": "right_wrist", "windows_index": 1},
        ]
        app.start_camera_bridges = Mock(
            return_value={
                "overhead": "http://127.0.0.1:8766/video.mjpg?token=one",
                "right_wrist": "http://127.0.0.1:8767/video.mjpg?token=two",
            }
        )

        with patch.object(
            launcher_module, "release_usbipd_devices_to_windows"
        ) as release:
            ready = app.setup_physical_cameras("unrelated usbipd output")

        self.assertTrue(ready)
        release.assert_not_called()
        app.start_camera_bridges.assert_called_once_with(
            [("overhead", 4), ("right_wrist", 1)]
        )

    def test_bridge_mode_keeps_healthy_camera_when_another_bridge_fails(self):
        app, calls = self._launcher()
        app.no_cameras_var = Mock()
        app.no_cameras_var.get.return_value = False
        app.camera_bridge_var = Mock()
        app.camera_bridge_var.get.return_value = True
        app.camera_roles_prompted_before_attach = True
        app.pending_camera_roles = [
            {"busid": "1-2", "role": "overhead"},
            {"busid": "5-6", "role": "right_wrist"},
        ]
        app.start_camera_bridges = Mock(
            return_value={
                "overhead": "http://127.0.0.1:8766/video.mjpg?token=one",
            }
        )
        app.abort_launch = Mock()

        with patch.object(
            launcher_module,
            "release_usbipd_devices_to_windows",
            return_value=True,
        ):
            ready = app.setup_physical_cameras("unused usbipd output")

        self.assertTrue(ready)
        self.assertNotIn("bridge", calls)
        app.abort_launch.assert_not_called()
        self.assertEqual(
            [camera["name"] for camera in app.detected_cameras], ["overhead"]
        )
        message = "".join(call.args[0] for call in app.log_to_terminal.call_args_list)
        self.assertIn("skipped failed roles: right_wrist", message)
        self.assertIn("Continuing with ready roles: overhead", message)

    def test_bridge_launch_uses_msmf_when_stable_device_identity_is_unknown(self):
        app, _calls = self._launcher()
        app.stop_camera_bridge = Mock()
        app.get_bridge_ui_settings = Mock(return_value=(640, 480, 30, 50))
        app._load_camera_roles = Mock(return_value={})
        with tempfile.TemporaryDirectory() as parent:
            app.runtime_dir = Path(parent)
            with patch.object(
                launcher_module.subprocess, "CREATE_NO_WINDOW", 0, create=True
            ), patch.object(
                launcher_module.subprocess,
                "Popen",
                side_effect=OSError("test bridge startup failure"),
            ) as popen:
                urls = app.start_camera_bridges([("workspace", 0)])

        self.assertEqual(urls, {})
        command = popen.call_args.args[0]
        backend_index = command.index("--backend")
        self.assertEqual(command[backend_index + 1], "msmf")
        capture_fps_index = command.index("--capture-fps")
        self.assertEqual(command[capture_fps_index + 1], "30")

    def test_bridge_launch_uses_native_media_capture_for_saved_usb_camera(self):
        app, _calls = self._launcher()
        app.stop_camera_bridge = Mock()
        app.get_bridge_ui_settings = Mock(return_value=(640, 480, 30, 50))
        app._load_camera_roles = Mock(
            return_value={"0c45:64ab|integrated camera not|2-2": "right_wrist"}
        )
        with tempfile.TemporaryDirectory() as parent:
            app.runtime_dir = Path(parent)
            with patch.object(
                launcher_module.subprocess, "CREATE_NO_WINDOW", 0, create=True
            ), patch.object(
                launcher_module.subprocess,
                "Popen",
                side_effect=OSError("test bridge startup failure"),
            ) as popen:
                urls = app.start_camera_bridges([("right_wrist", 1)])

        self.assertEqual(urls, {})
        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("--backend") + 1], "winrt")
        self.assertEqual(
            command[command.index("--device-vidpid") + 1], "0c45:64ab"
        )
        self.assertEqual(command[command.index("--powerline-hz") + 1], "60")

    def test_bridge_handoff_skips_settle_after_an_old_preview_release(self):
        app, _calls = self._launcher()
        app._camera_assignments().preview_process = None
        app._camera_assignments().preview_released_at = 10.0

        with patch.object(launcher_module.time, "monotonic", return_value=20.0), patch.object(
            launcher_module.time, "sleep"
        ) as sleep:
            app._settle_windows_camera_preview_handoff()

        sleep.assert_not_called()

    def test_camera_bridge_shutdown_releases_msmf_gracefully_before_fallback(self):
        app, _calls = self._launcher()
        process = Mock()
        process.wait.return_value = 0
        runtime = app._camera_runtime()
        runtime.processes = {"workspace": process}
        runtime.tokens = {"workspace": "secret token"}
        runtime.ports = {"workspace": 8766}
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)

        with patch.object(
            launcher_module.urllib.request, "urlopen", return_value=response
        ) as urlopen, patch.object(
            launcher_module.subprocess, "run"
        ), patch.object(
            launcher_module.time, "monotonic", return_value=42.0
        ):
            launcher_module.TelerobotLauncher.stop_camera_bridge(app)

        shutdown_url = urlopen.call_args.args[0]
        self.assertIn("http://127.0.0.1:8766/shutdown?", shutdown_url)
        self.assertIn("token=secret+token", shutdown_url)
        process.wait.assert_called_once_with(timeout=3)
        process.terminate.assert_not_called()
        process.kill.assert_not_called()
        self.assertEqual(runtime.processes, {})
        self.assertEqual(runtime.released_at, 42.0)

    def test_bridge_retries_once_when_health_never_receives_a_frame(self):
        app, _calls = self._launcher()
        app.stop_camera_bridge = Mock()
        app.get_bridge_ui_settings = Mock(return_value=(640, 480, 30, 50))
        runtime = app._camera_runtime()
        runtime.processes = {}
        runtime.tokens = {}
        runtime.ports = {}
        first = Mock()
        first.poll.return_value = None
        second = Mock()
        second.poll.return_value = None
        no_frame = Mock()
        no_frame.read.return_value = (
            b'{"ok": false, "frames": 0, "error": "Opening Windows camera index 0 (attempt 1)", '
            b'"backend": "MSMF", "width": 640, "height": 480, "fps_target": 30, '
            b'"capture_fps_target": 60}'
        )
        ready = Mock()
        ready.read.return_value = (
            b'{"ok": true, "frames": 31, "capture_fps": 30.0, "backend": "MSMF", '
            b'"width": 640, "height": 480, "fps_target": 30, "capture_fps_target": 60}'
        )
        first_response = Mock()
        first_response.__enter__ = Mock(return_value=no_frame)
        first_response.__exit__ = Mock(return_value=False)
        second_response = Mock()
        second_response.__enter__ = Mock(return_value=ready)
        second_response.__exit__ = Mock(return_value=False)

        with tempfile.TemporaryDirectory() as parent, patch.object(
            launcher_module.subprocess, "CREATE_NO_WINDOW", 0, create=True
        ), patch.object(
            launcher_module.subprocess, "Popen", side_effect=[first, second]
        ) as popen, patch(
            "urllib.request.urlopen", side_effect=[first_response, second_response]
        ), patch.object(
            launcher_module.time,
            "time",
            side_effect=[0.0, 0.0, 11.0, 20.0, 20.0],
        ), patch.object(launcher_module.time, "sleep"):
            app.runtime_dir = Path(parent)
            urls = app.start_camera_bridges([("workspace", 0)])

        self.assertEqual(popen.call_count, 2)
        self.assertEqual(set(urls), {"workspace"})
        first.terminate.assert_called_once()
        self.assertIn("retrying once", "".join(call.args[0] for call in app.log_to_terminal.call_args_list))

    def test_bridge_starts_when_repeated_fresh_frames_precede_rate_measurement(self):
        app, _calls = self._launcher()
        app.stop_camera_bridge = Mock()
        app.get_bridge_ui_settings = Mock(return_value=(640, 480, 30, 50))
        runtime = app._camera_runtime()
        runtime.processes = {}
        runtime.tokens = {}
        runtime.ports = {}
        first = Mock()
        first.poll.return_value = None
        second = Mock()
        second.poll.return_value = None
        unverified = Mock()
        unverified.read.return_value = (
            b'{"ok": true, "frames": 4, "capture_fps": 0.0, '
            b'"capture_measurement_ready": false, "last_frame_age_seconds": 0.1, '
            b'"stream_active": true, '
            b'"backend": "MSMF", "width": 640, "height": 480, "fps_target": 30, '
            b'"capture_fps_target": 30}'
        )
        ready = Mock()
        ready.read.return_value = (
            b'{"ok": true, "frames": 31, "capture_fps": 30.0, '
            b'"capture_measurement_ready": true, "last_frame_age_seconds": 0.02, '
            b'"backend": "MSMF", "width": 640, "height": 480, "fps_target": 30, '
            b'"capture_fps_target": 60}'
        )
        first_response = Mock()
        first_response.__enter__ = Mock(return_value=unverified)
        first_response.__exit__ = Mock(return_value=False)
        second_response = Mock()
        second_response.__enter__ = Mock(return_value=ready)
        second_response.__exit__ = Mock(return_value=False)

        with tempfile.TemporaryDirectory() as parent, patch.object(
            launcher_module.subprocess, "CREATE_NO_WINDOW", 0, create=True
        ), patch.object(
            launcher_module.subprocess, "Popen", side_effect=[first, second]
        ) as popen, patch(
            "urllib.request.urlopen", side_effect=[first_response, second_response]
        ), patch.object(
            launcher_module.time,
            "time",
            side_effect=[0.0, 0.0, 11.0, 20.0, 20.0],
        ), patch.object(launcher_module.time, "sleep"):
            app.runtime_dir = Path(parent)
            urls = app.start_camera_bridges([("workspace", 0)])

        self.assertEqual(popen.call_count, 1)
        self.assertEqual(set(urls), {"workspace"})
        first.terminate.assert_not_called()

    def test_stale_browser_camera_scan_worker_cannot_publish_over_newer_scan(self):
        app, _calls = self._launcher()
        app._camera_assignments().preview_process = None
        app._camera_assignments().candidates = [{"key": "newer-scan"}]
        app._camera_assignments().scan_status = "running"
        app._supervisor_events = queue.Queue()
        app._selected_camera_profile = Mock(return_value=(640, 480, 30))
        app.after = lambda _delay, callback: callback()
        CapturedThread.instances = []
        stale_process = Mock()
        stale_process.wait.return_value = None

        with tempfile.TemporaryDirectory() as parent, patch.object(
            launcher_module, "RUNTIME_DIR", Path(parent)
        ), patch.object(
            launcher_module.subprocess, "CREATE_NO_WINDOW", 0, create=True
        ), patch.object(
            launcher_module.subprocess, "Popen", return_value=stale_process
        ), patch.object(
            launcher_module.threading, "Thread", CapturedThread
        ):
            app._start_supervisor_windows_camera_scan()
            self.assertIs(app._camera_assignments().preview_process, stale_process)

            # Simulate a newer scan replacing this process before its event is
            # applied by the supervisor owner.
            newer_process = object()
            app._camera_assignments().preview_process = newer_process
            CapturedThread.instances[0].target(*CapturedThread.instances[0].args)
            app._drain_supervisor_events()

        self.assertIs(app._camera_assignments().preview_process, newer_process)
        self.assertEqual(app._camera_assignments().candidates, [{"key": "newer-scan"}])
        self.assertEqual(app._camera_assignments().scan_status, "running")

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
        app._camera_runtime().tokens = {"wrist": token}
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

    def test_shutdown_request_is_handed_off_once_to_cleanup(self):
        app, _calls = self._launcher()
        app._begin_shutdown = Mock()

        shutdown_request = app._request_shutdown(close_after=True)

        self.assertIsNotNone(shutdown_request)
        app._begin_shutdown.assert_called_once_with(shutdown_request)
        self.assertIsNone(app._request_shutdown())
        app._begin_shutdown.assert_called_once_with(shutdown_request)

    def test_shutdown_clears_launcher_action_secret_views(self):
        app, _calls = self._launcher()
        app._dataset_pose_verified_context = {"digest": "stale"}
        with patch.object(launcher_module.threading, "Thread", ImmediateThread):
            with patch.object(launcher_module.subprocess, "run", return_value=Result()):
                app._request_shutdown()

        self.assertIsNone(app._action_secret)
        self.assertIsNone(app._action_secret_path)
        self.assertIsNone(app._dataset_pose_verified_context)

    def test_failure_in_each_immediate_stage_does_not_skip_later_cleanup(self):
        for failing_stage in ("secret", "keepalive", "kill", "bridge"):
            with self.subTest(failing_stage=failing_stage):
                app, calls = self._launcher(failing_stage)
                worker_calls = []

                def worker(process, errors, shutdown_generation):
                    worker_calls.append(process)
                    app._lifecycle().finish_shutdown(
                        shutdown_generation, errors=errors
                    )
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
                app._drain_supervisor_events()

        app.destroy.assert_called_once_with()
        self.assertFalse(app._shutdown_in_progress)

    def test_browser_shutdown_never_schedules_tk_presentation(self):
        app, _calls = self._launcher()
        app._browser_only = True
        app.after = Mock(side_effect=AssertionError("browser shutdown used Tk after"))
        with patch.object(launcher_module.threading, "Thread", ImmediateThread):
            with patch.object(launcher_module.subprocess, "run", return_value=Result()):
                app._request_shutdown()
                app._drain_supervisor_events()

        app.after.assert_not_called()
        app.btn_launch.configure.assert_not_called()
        app.btn_estop.configure.assert_not_called()
        self.assertFalse(app._shutdown_in_progress)

    def test_estop_kills_backend_before_bounded_helper_cleanup(self):
        app, calls = self._launcher()
        app._terminate_all_ai_processes = lambda: calls.append("helpers")
        with patch.object(launcher_module.threading, "Thread", ImmediateThread):
            with patch.object(launcher_module.subprocess, "run", return_value=Result()):
                app._request_shutdown()
                app._drain_supervisor_events()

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
        shutdown_request = app._lifecycle().request_shutdown()
        launcher_module.TelerobotLauncher._shutdown_worker(
            app, shutdown_request.process, errors, shutdown_request.generation
        )
        app._drain_supervisor_events()

        self.assertEqual(len(run_calls), 3)
        self.assertEqual(len(errors), 2)
        self.assertFalse(app._shutdown_in_progress)

    def test_stale_shutdown_event_cannot_finish_newer_shutdown(self):
        app, _calls = self._launcher()
        first_request = app._lifecycle().request_shutdown()
        app._lifecycle().finish_shutdown(first_request.generation)
        app._lifecycle().begin()
        app._lifecycle().attach_process(app.server_process, "session-2")
        app._lifecycle().request_shutdown()
        app._finish_shutdown = Mock()
        app._queue_supervisor_event(
            {
                "type": "shutdown_finished",
                "generation": 1,
                "errors": (),
                "had_process": False,
                "exit_code": None,
            }
        )

        app._drain_supervisor_events()

        app._finish_shutdown.assert_not_called()
        self.assertTrue(app._shutdown_in_progress)


if __name__ == "__main__":
    unittest.main()

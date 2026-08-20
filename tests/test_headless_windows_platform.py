import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from headless_windows_platform import (  # noqa: E402
    BridgeLaunchDependencies,
    HeadlessWindowsPlatform,
)
from launcher_settings import LauncherSettings  # noqa: E402
from supervisor_runtime import BackendLifecycle  # noqa: E402
from windows_camera_runtime import WindowsCameraRuntime  # noqa: E402
from windows_physical_runtime import WindowsPhysicalRuntime  # noqa: E402


class FakeBackendProcess:
    def __init__(self, **kwargs):
        self.lifecycle = kwargs["lifecycle"]
        self.emit = kwargs["emit_event"]
        self.stop_keepalive = kwargs["stop_keepalive"]
        self.stop_camera = kwargs["stop_camera"]
        self.starts = []
        self.shutdowns = []

    def start(self, **kwargs):
        self.starts.append(kwargs)
        process = SimpleNamespace(poll=lambda: None)
        self.lifecycle.attach_process(process, "headless-session")

    def begin_shutdown(self, request):
        self.shutdowns.append(request)
        self.stop_keepalive()
        self.stop_camera()
        return "shutdown-worker"


class FakeBridgePipeline:
    def __init__(self, runtime, urls):
        self.runtime = runtime
        self.urls = urls
        self.calls = []

    def start(self, roles, **kwargs):
        self.calls.append((list(roles), kwargs))
        width, height, fps, quality = kwargs["profile"]
        self.runtime.set_profile(width, height, fps, quality)
        return dict(self.urls)


class HeadlessWindowsPlatformTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.logs = []
        self.events = []
        self.aborts = []
        self.configs = []
        self.stop_camera = Mock()
        self.release = Mock()
        self.lifecycle = BackendLifecycle()
        self.physical = WindowsPhysicalRuntime(
            root_dir=root,
            runtime_dir=root / "runtime",
            config_path=root / "config.yaml",
            runtime_settings_path=root / "runtime_settings.yaml",
            wsl_venv_path="/home/test/venv",
            log=self.logs.append,
            process_factory=Mock(),
            command_runner=Mock(
                return_value=SimpleNamespace(
                    stdout="1-2 camera\n", stderr="", returncode=0
                )
            ),
            sleep=Mock(),
            ensure_shared=Mock(),
            attach_device=Mock(return_value=(True, "attached")),
            find_serial_port=Mock(return_value="/dev/ttyACM5"),
            config_writer=lambda snapshot, path: self.configs.append((snapshot, path)),
            path_to_wsl=lambda _path: "/mnt/c/project",
        )
        self.camera = WindowsCameraRuntime(role_store_path=root / "roles.json")
        self.bridge = FakeBridgePipeline(
            self.camera, {"right_wrist": "http://127.0.0.1:8766/video.mjpg?token=x"}
        )
        bridge_deps = BridgeLaunchDependencies(
            bridge_script=root / "bridge.py",
            root_dir=root,
            profile=lambda _settings: (640, 480, 30, 50),
            saved_vidpid_for_role=lambda _role: "",
            source_ready=lambda _health, _fps: True,
            format_health=lambda _health, _fps: "ready",
            redact=str,
            process_factory=Mock(),
            urlopen=Mock(),
            token_factory=lambda _size: "x" * 32,
            token_path_factory=lambda port: root / f"token-{port}",
            wall_clock=lambda: 1.0,
            sleep=lambda _seconds: None,
            executable="python",
            creationflags=0,
            max_attempts=2,
            retry_delay_seconds=0.1,
        )
        self.platform = HeadlessWindowsPlatform(
            root_dir=root,
            runtime_dir=root / "runtime",
            wsl_venv_path="/home/test/venv",
            lifecycle=self.lifecycle,
            event_sink=self.events.append,
            log=self.logs.append,
            abort=self.aborts.append,
            physical_runtime=self.physical,
            camera_runtime=self.camera,
            bridge_dependencies=bridge_deps,
            backend_owner_factory=FakeBackendProcess,
            backend_owner_kwargs={},
            camera_buses=lambda _usb, _roles: ["1-2"],
            require_camera_index=lambda item: int(item["windows_index"]),
            release_cameras=self.release,
            stop_camera_bridges=self.stop_camera,
            validate_cameras=lambda cameras, _settings: bool(cameras),
            bridge_pipeline=self.bridge,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_fake_full_chain_projects_cameras_and_starts_shared_backend(self):
        self.lifecycle.begin()
        settings = LauncherSettings(dummy_mode=True)
        started = self.platform.launch_server(
            settings,
            threading.Event(),
            {},
            [{"role": "right_wrist", "windows_index": 2}],
        )

        self.assertTrue(started)
        self.release.assert_called_once_with(["1-2"])
        self.assertEqual(self.bridge.calls[0][0], [("right_wrist", 2)])
        self.assertEqual(self.platform.detected_cameras[0]["name"], "right_wrist")
        self.assertEqual(self.configs[0][0].detected_cameras[0]["name"], "right_wrist")
        self.assertEqual(
            self.platform.backend_process.starts[0]["detected_port"],
            "/dev/ttyACM0",
        )
        self.assertIs(self.platform.backend_process.lifecycle, self.lifecycle)
        self.assertEqual(self.lifecycle.snapshot()["status"], "starting")

    def test_pre_set_cancellation_fails_closed_before_usb_and_backend(self):
        self.lifecycle.begin()
        cancelled = threading.Event()
        cancelled.set()

        started = self.platform.launch_server(
            LauncherSettings(dummy_mode=True),
            cancelled,
            {},
            [{"role": "right_wrist", "windows_index": 0}],
        )

        self.assertFalse(started)
        self.assertEqual(self.platform.backend_process.starts, [])
        self.stop_camera.assert_called_once_with()
        self.assertIn("Server start cancelled", "".join(self.logs))

    def test_cancellation_cleans_pre_backend_resources_exactly_once(self):
        self.lifecycle.begin()
        cancelled = threading.Event()
        cancelled.set()
        cleanup = Mock(wraps=self.platform._cleanup_pre_backend)
        self.platform._cleanup_pre_backend = cleanup

        self.platform.launch_server(
            LauncherSettings(dummy_mode=True), cancelled, {}, []
        )

        cleanup.assert_called_once_with()

    def test_launch_snapshot_reports_live_user_facing_stage(self):
        self.platform._set_launch_stage("physical_cameras")
        self.assertEqual(
            self.platform.launch_snapshot(),
            {
                "status": "starting",
                "stage": "physical_cameras",
                "message": "Starting Windows cameras",
            },
        )

    def test_backend_must_attach_a_process_before_start_can_succeed(self):
        self.lifecycle.begin()
        self.platform.backend_process.start = Mock()

        started = self.platform.launch_server(
            LauncherSettings(dummy_mode=True, no_cameras_mode=True),
            threading.Event(),
            {},
            [],
        )

        self.assertFalse(started)
        self.assertFalse(self.lifecycle.snapshot()["process_attached"])
        self.stop_camera.assert_called_once_with()
        self.assertTrue(
            any("without attaching a process" in message for message in self.aborts)
        )

    def test_camera_failure_cleans_keepalive_and_never_starts_backend(self):
        self.lifecycle.begin()
        self.bridge.urls = {}
        keepalive = Mock()
        keepalive.poll.return_value = None
        self.physical.wsl_keepalive_process = keepalive

        started = self.platform.launch_server(
            LauncherSettings(dummy_mode=True),
            threading.Event(),
            {},
            [{"role": "right_wrist", "windows_index": 0}],
        )

        self.assertFalse(started)
        self.assertEqual(self.platform.backend_process.starts, [])
        self.assertIsNone(self.physical.wsl_keepalive_process)
        keepalive.terminate.assert_called_once_with()
        self.assertTrue(self.aborts)

    def test_shutdown_delegates_captured_request_and_cleans_platform_state(self):
        self.lifecycle.begin()
        process = SimpleNamespace(poll=lambda: None)
        identity = self.lifecycle.attach_process(process, "session")
        self.lifecycle.mark_ready(identity)
        request = self.lifecycle.request_shutdown()
        self.platform.detected_cameras = [{"name": "right_wrist"}]

        worker = self.platform.stop_server(request)

        self.assertEqual(worker, "shutdown-worker")
        self.assertIs(self.platform.backend_process.shutdowns[0], request)
        self.assertEqual(self.platform.detected_cameras, [])
        self.stop_camera.assert_called_once_with()

    def test_rejects_backend_lifecycle_override(self):
        with self.assertRaises(ValueError):
            HeadlessWindowsPlatform(
                root_dir=self.platform.root_dir,
                runtime_dir=self.platform.runtime_dir,
                wsl_venv_path="/venv",
                lifecycle=self.lifecycle,
                event_sink=self.events.append,
                log=self.logs.append,
                abort=self.aborts.append,
                physical_runtime=self.physical,
                camera_runtime=self.camera,
                bridge_dependencies=self.platform.bridge_dependencies,
                backend_owner_factory=FakeBackendProcess,
                backend_owner_kwargs={"lifecycle": BackendLifecycle()},
                camera_buses=lambda *_args: [],
                require_camera_index=lambda item: int(item["windows_index"]),
                release_cameras=self.release,
                stop_camera_bridges=self.stop_camera,
                validate_cameras=lambda *_args: True,
            )


if __name__ == "__main__":
    unittest.main()

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from launcher_settings import LauncherSettings  # noqa: E402
from linux_platform import HeadlessLinuxPlatform  # noqa: E402
from linux_settings_repository import LinuxLauncherSettingsRepository  # noqa: E402
from supervisor_runtime import BackendLifecycle  # noqa: E402


class FakeProcess:
    pid = 123

    def poll(self):
        return None


class FakeBackend:
    def __init__(self, **kwargs):
        self.lifecycle = kwargs["lifecycle"]
        self.emit_event = kwargs["emit_event"]
        self.starts = []
        self.shutdowns = []

    def start(self, **kwargs):
        self.starts.append(kwargs)
        self.lifecycle.attach_process(FakeProcess(), "linux-test")

    def begin_shutdown(self, request):
        self.shutdowns.append(request)
        self.emit_event(
            {
                "type": "shutdown_finished",
                "generation": request.generation,
                "errors": (),
                "had_process": True,
                "exit_code": 0,
            }
        )
        return "worker"


class LinuxPlatformTests(unittest.TestCase):
    def _platform(self, directory, events=None, logs=None, preflight=None):
        root = Path(directory)
        lifecycle = BackendLifecycle()
        repository = LinuxLauncherSettingsRepository(
            root / "config.yaml", root / "runtime" / "desired.yaml"
        )
        platform = HeadlessLinuxPlatform(
            root_dir=root,
            runtime_dir=root / "runtime",
            config_path=root / "config.yaml",
            python_executable="/opt/telerobot/bin/python",
            lifecycle=lifecycle,
            event_sink=(events if events is not None else []).append,
            log=(logs if logs is not None else []).append,
            settings_repository=repository,
            backend_owner_factory=FakeBackend,
            preflight=preflight,
        )
        return platform, lifecycle, repository

    def test_dummy_no_camera_launch_writes_config_and_attaches_backend(self):
        with tempfile.TemporaryDirectory() as directory:
            platform, lifecycle, repository = self._platform(directory)
            lifecycle.begin()
            result = platform.launch_server(
                LauncherSettings(
                    dummy_mode=True,
                    no_cameras_mode=True,
                    recording_enabled=False,
                ),
                threading.Event(),
                {},
                (),
            )

            self.assertTrue(result)
            self.assertTrue(repository.config_path.is_file())
            self.assertTrue(lifecycle.snapshot()["process_attached"])
            self.assertEqual(platform.launch_snapshot()["status"], "started")
            self.assertEqual(platform.backend_process.starts[0]["detected_port"], "dummy")

    def test_hardware_mode_fails_closed_without_writing_or_spawning(self):
        logs = []
        with tempfile.TemporaryDirectory() as directory:
            platform, lifecycle, repository = self._platform(directory, logs=logs)
            lifecycle.begin()
            result = platform.launch_server(
                LauncherSettings(no_cameras_mode=True, recording_enabled=False),
                threading.Event(),
                {},
                (),
            )

            self.assertFalse(result)
            self.assertFalse(repository.config_path.exists())
            self.assertEqual(platform.backend_process.starts, [])
            self.assertIn("not enabled", logs[-1])

    def test_prelaunch_cancellation_never_writes_or_spawns(self):
        with tempfile.TemporaryDirectory() as directory:
            platform, lifecycle, repository = self._platform(directory)
            lifecycle.begin()
            cancelled = threading.Event()
            cancelled.set()
            result = platform.launch_server(
                LauncherSettings(
                    dummy_mode=True,
                    no_cameras_mode=True,
                    recording_enabled=False,
                ),
                cancelled,
                {},
                (),
            )

            self.assertFalse(result)
            self.assertFalse(repository.config_path.exists())
            self.assertEqual(platform.backend_process.starts, [])

    def test_failed_preflight_reports_actionable_errors_without_spawning(self):
        logs = []
        with tempfile.TemporaryDirectory() as directory:
            report = SimpleNamespace(
                ready=False,
                errors=(SimpleNamespace(
                    message="Port unavailable.", remedy="Stop conflict."
                ),),
            )
            platform, lifecycle, repository = self._platform(
                directory, logs=logs, preflight=lambda _settings: report
            )
            lifecycle.begin()
            result = platform.launch_server(
                LauncherSettings(
                    dummy_mode=True,
                    no_cameras_mode=True,
                    recording_enabled=False,
                ),
                threading.Event(),
                {},
                (),
            )

            self.assertFalse(result)
            self.assertFalse(repository.config_path.exists())
            self.assertEqual(platform.backend_process.starts, [])
            self.assertIn("Port unavailable. Stop conflict.", logs[-1])

    def test_shutdown_event_returns_launch_status_to_idle(self):
        events = []
        with tempfile.TemporaryDirectory() as directory:
            platform, lifecycle, _repository = self._platform(directory, events=events)
            lifecycle.begin()
            lifecycle.attach_process(FakeProcess(), "linux-test")
            request = lifecycle.request_shutdown()
            self.assertEqual(platform.stop_server(request), "worker")

        self.assertEqual(platform.launch_snapshot()["status"], "idle")
        self.assertEqual(events[-1]["type"], "shutdown_finished")


if __name__ == "__main__":
    unittest.main()

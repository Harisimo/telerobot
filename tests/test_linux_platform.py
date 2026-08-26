import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.support import module_available, skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if module_available("yaml"):
    from launcher.launcher_settings import LauncherSettings  # noqa: E402
    from launcher.linux_device_roles import LinuxDeviceRoleStore  # noqa: E402
    from launcher.linux_devices import (  # noqa: E402
        LinuxCameraCandidate,
        LinuxSerialCandidate,
    )
    from launcher.linux_host_probe import LinuxDeviceInventory  # noqa: E402
    from launcher.linux_platform import HeadlessLinuxPlatform  # noqa: E402
    from launcher.linux_settings_repository import LinuxLauncherSettingsRepository  # noqa: E402
    from launcher.supervisor_runtime import BackendLifecycle  # noqa: E402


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


@unittest.skipUnless(
    os.name == "posix", "native Linux platform tests are unsupported on Windows"
)
@skip_unless_modules("yaml", purpose="native Linux platform YAML configuration tests")
class LinuxPlatformTests(unittest.TestCase):
    def _platform(
        self, directory, events=None, logs=None, preflight=None, inventory=None
    ):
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
            inventory_provider=(lambda: inventory) if inventory is not None else None,
            role_store=LinuxDeviceRoleStore(root / "runtime" / "roles.yaml"),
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

    def test_physical_no_camera_launch_resolves_the_only_serial_device(self):
        logs = []
        with tempfile.TemporaryDirectory() as directory:
            inventory = LinuxDeviceInventory(
                serial=(
                    LinuxSerialCandidate(
                        key="linux-serial:/dev/serial/by-id/arm",
                        path="/dev/serial/by-id/arm",
                        resolved_path="/dev/ttyACM0",
                        label="arm",
                        identity_source="by-id",
                    ),
                ),
                cameras=(),
            )
            platform, lifecycle, repository = self._platform(
                directory, logs=logs, inventory=inventory
            )
            lifecycle.begin()
            result = platform.launch_server(
                LauncherSettings(no_cameras_mode=True, recording_enabled=False),
                threading.Event(),
                {},
                (),
            )

            self.assertTrue(result)
            self.assertTrue(repository.config_path.exists())
            self.assertEqual(
                platform.backend_process.starts[0]["detected_port"],
                "/dev/serial/by-id/arm",
            )

    def test_camera_launch_resolves_role_to_stable_v4l2_path(self):
        with tempfile.TemporaryDirectory() as directory:
            candidate = LinuxCameraCandidate(
                key="linux-camera:/dev/v4l/by-id/wrist-video-index0",
                path="/dev/v4l/by-id/wrist-video-index0",
                resolved_path="/dev/video2",
                label="wrist",
                identity_source="by-id",
                video_index=2,
            )
            inventory = LinuxDeviceInventory(serial=(), cameras=(candidate,))
            platform, lifecycle, repository = self._platform(
                directory, inventory=inventory
            )
            lifecycle.begin()
            result = platform.launch_server(
                LauncherSettings(
                    dummy_mode=True,
                    no_cameras_mode=False,
                    recording_enabled=False,
                    camera_resolution="640x480",
                    camera_fps="30",
                ),
                threading.Event(),
                {},
                ({"key": candidate.key, "role": "right_wrist"},),
            )

            self.assertTrue(result)
            config = repository.config_path.read_text(encoding="utf-8")
            self.assertIn("/dev/v4l/by-id/wrist-video-index0", config)
            self.assertIn("right_wrist", config)

    def test_multiple_unselected_serial_devices_fail_without_spawning(self):
        with tempfile.TemporaryDirectory() as directory:
            serial = tuple(
                LinuxSerialCandidate(
                    key=f"linux-serial:/dev/ttyACM{index}",
                    path=f"/dev/ttyACM{index}",
                    resolved_path=f"/dev/ttyACM{index}",
                    label=f"ttyACM{index}",
                    identity_source="session",
                )
                for index in (0, 1)
            )
            platform, lifecycle, repository = self._platform(
                directory,
                inventory=LinuxDeviceInventory(serial=serial, cameras=()),
            )
            lifecycle.begin()

            self.assertFalse(
                platform.launch_server(
                    LauncherSettings(
                        no_cameras_mode=True, recording_enabled=False
                    ),
                    threading.Event(),
                    {},
                    (),
                )
            )
            self.assertFalse(repository.config_path.exists())
            self.assertEqual(platform.backend_process.starts, [])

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

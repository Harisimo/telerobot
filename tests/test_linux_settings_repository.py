import os
import tempfile
import unittest
from pathlib import Path

from tests.support import module_available, skip_unless_modules

if module_available("yaml"):
    import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.launcher_settings import LauncherSettings  # noqa: E402
if module_available("yaml"):
    from launcher.linux_settings_repository import LinuxLauncherSettingsRepository  # noqa: E402


@unittest.skipUnless(
    os.name == "posix", "native Linux settings tests are unsupported on Windows"
)
@skip_unless_modules("yaml", purpose="native Linux YAML settings tests")
class LinuxSettingsRepositoryTests(unittest.TestCase):
    def _repository(self, directory):
        root = Path(directory)
        return LinuxLauncherSettingsRepository(
            root / "config.yaml", root / "runtime" / "desired.yaml"
        )

    def test_first_run_defaults_are_hardware_free_and_recording_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = self._repository(directory).load()

        self.assertTrue(settings.dummy_mode)
        self.assertTrue(settings.no_cameras_mode)
        self.assertTrue(settings.recording_enabled)

    def test_desired_state_round_trip_does_not_rewrite_backend_config(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            repository.config_path.write_text("sentinel", encoding="utf-8")
            expected = LauncherSettings(
                dummy_mode=True,
                no_cameras_mode=True,
                recording_enabled=False,
                debug_logs=True,
            )
            repository.save(expected)

            self.assertEqual(repository.load(), expected)
            self.assertEqual(
                repository.config_path.read_text(encoding="utf-8"), "sentinel"
            )

    def test_invalid_sidecar_falls_back_to_existing_backend_config(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            repository.state_path.parent.mkdir(parents=True)
            repository.state_path.write_text(
                "version: 1\nsettings:\n  dummy_mode: wrong\n", encoding="utf-8"
            )
            repository.config_path.write_text(
                "robot:\n  fps: 30\ncameras: {}\narms:\n  right:\n    port: dummy\n",
                encoding="utf-8",
            )

            settings = repository.load()

        self.assertTrue(settings.dummy_mode)
        self.assertTrue(settings.no_cameras_mode)

    def test_debug_logs_true_loads_from_desired_state_yaml_and_derives_env(self):
        from dataclasses import asdict

        from launcher.linux_backend_process import LinuxBackendProcess
        from launcher.supervisor_runtime import BackendLifecycle

        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            repository.state_path.parent.mkdir(parents=True, exist_ok=True)
            stored = asdict(LauncherSettings(dummy_mode=True, no_cameras_mode=True))
            stored["debug_logs"] = True
            repository.state_path.write_text(
                yaml.safe_dump({"version": 1, "settings": stored}, sort_keys=False),
                encoding="utf-8",
            )
            settings = repository.load()
            self.assertTrue(settings.debug_logs)
            desired = {"launcher_toggles": {"debug_logs": settings.debug_logs}}
            self.assertTrue(desired["launcher_toggles"]["debug_logs"])
            backend = LinuxBackendProcess(
                root_dir=Path(directory),
                runtime_dir=Path(directory) / "runtime",
                config_path=repository.config_path,
                python_executable="/opt/telerobot-venv/bin/python",
                lifecycle=BackendLifecycle(),
                emit_event=lambda _event: None,
                base_environment={},
            )
            environment = backend.build_environment(
                settings,
                detected_port="dummy",
                inference_only=False,
                secret_path=Path(directory) / "secret.txt",
            )
            self.assertEqual(environment["TELEROBOT_D1B_DIAGNOSTICS"], "1")

    def test_backend_config_is_native_and_emitted_only_at_launch_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            settings = LauncherSettings(
                dummy_mode=True,
                no_cameras_mode=True,
                recording_enabled=False,
            )
            path = repository.write_backend_config(
                settings, detected_port="dummy", cameras=()
            )
            document = yaml.safe_load(path.read_text(encoding="utf-8"))

        self.assertEqual(document["arms"]["right"]["port"], "dummy")
        self.assertEqual(document["cameras"], {})
        self.assertNotIn("/mnt/", str(document))


if __name__ == "__main__":
    unittest.main()

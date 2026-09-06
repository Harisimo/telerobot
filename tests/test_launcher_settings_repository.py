import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import module_available, skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.launcher_settings import LauncherSettings  # noqa: E402
if module_available("yaml"):
    from launcher.launcher_settings_repository import LauncherSettingsRepository  # noqa: E402


@skip_unless_modules("yaml", purpose="launcher YAML settings tests")
class LauncherSettingsRepositoryTests(unittest.TestCase):
    def test_missing_and_bad_config_return_defaults(self):
        with tempfile.TemporaryDirectory() as parent:
            path = Path(parent) / "config.yaml"
            repository = LauncherSettingsRepository(path)
            self.assertEqual(repository.load(), LauncherSettings())
            path.write_text("teleop: [unterminated", encoding="utf-8")
            self.assertEqual(repository.load(), LauncherSettings())

    def test_round_trip_uses_existing_config_writer_format(self):
        settings = LauncherSettings().updated(
            workspace_scale="2:1 (Delicate)",
            motion_smoothing="Smooth",
            teleop_frequency=24,
            camera_resolution="960x720",
            camera_fps="20",
            recording_enabled=False,
            no_cameras_mode=False,
        )
        cameras = (
            {
                "name": "workspace",
                "index": 2,
                "width": 960,
                "height": 720,
                "fps": 20,
                "fourcc": "MJPG",
                "backend": "V4L2",
            },
        )
        with tempfile.TemporaryDirectory() as parent:
            path = Path(parent) / "config.yaml"
            repository = LauncherSettingsRepository(path)
            repository.save(settings, detected_cameras=cameras)
            loaded = repository.load()

        self.assertEqual(loaded.workspace_scale, LauncherSettings().workspace_scale)
        self.assertEqual(loaded.motion_smoothing, LauncherSettings().motion_smoothing)
        self.assertEqual(loaded.teleop_frequency, 24)
        self.assertEqual(loaded.camera_resolution, "960x720")
        self.assertEqual(loaded.camera_fps, "20")
        self.assertFalse(loaded.recording_enabled)

    def test_dataset_fields_and_invalid_values_are_loaded_conservatively(self):
        content = """cameras: {}
arms:
  right:
    port: dummy
teleop:
  workspace_scale: invalid
dataset:
  repo_id: owner/demo_run
  single_task: Pick up the cube
  push_to_hub: true
"""
        with tempfile.TemporaryDirectory() as parent:
            path = Path(parent) / "config.yaml"
            path.write_text(content, encoding="utf-8")
            loaded = LauncherSettingsRepository(path).load()

        self.assertEqual(loaded.workspace_scale, LauncherSettings().workspace_scale)
        self.assertTrue(loaded.dummy_mode)
        self.assertTrue(loaded.no_cameras_mode)
        self.assertTrue(loaded.recording_enabled)
        self.assertEqual(loaded.repository_id, "owner/demo_run")
        self.assertEqual(loaded.dataset_name, "demo_run")
        self.assertEqual(loaded.task, "Pick up the cube")
        self.assertTrue(loaded.push_to_hub)


if __name__ == "__main__":
    unittest.main()

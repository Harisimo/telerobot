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
            gripper_speed_mode="Fast",
            wrist_roll_speed_mode="Slow",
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
        # E1.1: speeds are durable, so they round-trip (workspace/smoothing
        # still reset to defaults).
        self.assertEqual(loaded.gripper_speed_mode, "Fast")
        self.assertEqual(loaded.wrist_roll_speed_mode, "Slow")
        self.assertEqual(loaded.teleop_frequency, 24)
        self.assertEqual(loaded.camera_resolution, "960x720")
        self.assertEqual(loaded.camera_fps, "20")
        self.assertFalse(loaded.recording_enabled)

    def test_speed_modes_load_conservatively(self):
        from launcher.launcher_settings_repository import (
            launcher_settings_from_document,
        )

        # Missing keys default to Normal; legacy Slow/Normal load exactly;
        # unknown/garbage spellings normalize to Normal.
        self.assertEqual(
            launcher_settings_from_document({"teleop": {}}).gripper_speed_mode,
            "Normal",
        )
        self.assertEqual(
            launcher_settings_from_document({"teleop": {}}).wrist_roll_speed_mode,
            "Normal",
        )
        for good in ("Slow", "Normal", "Fast"):
            with self.subTest(mode=good):
                loaded = launcher_settings_from_document(
                    {"teleop": {"gripper_speed_mode": good,
                                "wrist_roll_speed_mode": good}}
                )
                self.assertEqual(loaded.gripper_speed_mode, good)
                self.assertEqual(loaded.wrist_roll_speed_mode, good)
        for bad in ("slow", "TURBO", "", None, 42, True):
            with self.subTest(mode=bad):
                loaded = launcher_settings_from_document(
                    {"teleop": {"gripper_speed_mode": bad,
                                "wrist_roll_speed_mode": bad}}
                )
                self.assertEqual(loaded.gripper_speed_mode, "Normal")
                self.assertEqual(loaded.wrist_roll_speed_mode, "Normal")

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

    def test_legacy_pivot_key_in_config_is_ignored(self):
        from launcher.launcher_settings_repository import (
            launcher_settings_from_document,
        )

        # Old config.yaml files may still carry the abandoned pivot key
        # (any spelling): it loads to defaults and never becomes an
        # attribute, while the Natural Arc default stays Off.
        for stale in ("Off", "On", "Full", "Roll Only"):
            loaded = launcher_settings_from_document(
                {"teleop": {"wrist_pivot_compensation": stale}}
            )
            self.assertFalse(hasattr(loaded, "wrist_pivot_compensation"))
            self.assertEqual(loaded.natural_wrist_arc, "Off")
            self.assertEqual(loaded, LauncherSettings())

    def test_natural_wrist_arc_round_trips_through_repository(self):
        with tempfile.TemporaryDirectory() as parent:
            path = Path(parent) / "config.yaml"
            repository = LauncherSettingsRepository(path)
            repository.save(
                LauncherSettings().updated(natural_wrist_arc="On"),
                detected_port="dummy",
            )
            text = path.read_text(encoding="utf-8")
            self.assertIn('natural_wrist_arc: "On"', text)
            self.assertNotIn("wrist_pivot", text)
            self.assertEqual(repository.load().natural_wrist_arc, "On")

    def test_no_writer_emits_wrist_pivot_compensation(self):
        import yaml

        from launcher.config_writer import (
            config_snapshot_from_settings,
            save_launcher_config,
        )
        from launcher.linux_config_writer import build_linux_config_document

        settings = LauncherSettings().updated(natural_wrist_arc="On")
        with tempfile.TemporaryDirectory() as parent:
            direct_path = Path(parent) / "direct_config.yaml"
            save_launcher_config(
                config_snapshot_from_settings(settings, "dummy", ()),
                direct_path,
            )
            direct_text = direct_path.read_text(encoding="utf-8")
            self.assertIn('natural_wrist_arc: "On"', direct_text)
            self.assertNotIn("wrist_pivot", direct_text)

            repository_path = Path(parent) / "config.yaml"
            LauncherSettingsRepository(repository_path).save(
                settings, detected_port="dummy"
            )
            repository_text = repository_path.read_text(encoding="utf-8")
            self.assertNotIn("wrist_pivot", repository_text)

        linux_settings = LauncherSettings().updated(
            natural_wrist_arc="On", no_cameras_mode=True
        )
        linux_document = build_linux_config_document(
            linux_settings,
            config_path="/tmp/telerobot/config.yaml",
            detected_port="/dev/ttyACM0",
        )
        self.assertNotIn("wrist_pivot_compensation", yaml.safe_dump(linux_document))


if __name__ == "__main__":
    unittest.main()

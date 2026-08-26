import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.launcher_settings import LauncherSettings  # noqa: E402
from launcher.launcher_options import TELEOP_SETTING_OPTIONS  # noqa: E402


class LauncherSettingsTests(unittest.TestCase):
    def test_defaults_match_the_normal_launcher(self):
        settings = LauncherSettings()

        self.assertFalse(settings.dummy_mode)
        self.assertFalse(settings.no_cameras_mode)
        self.assertEqual(settings.camera_resolution, "640x480")
        self.assertEqual(settings.camera_fps, "30")
        self.assertTrue(settings.recording_enabled)
        self.assertTrue(settings.reset_after_recording)
        self.assertEqual(settings.teleop_frequency, 30)
        self.assertEqual(settings.dataset_name, "telerobot_data")
        for field, options in TELEOP_SETTING_OPTIONS.items():
            with self.subTest(field=field):
                self.assertIn(getattr(settings, field), options)

    def test_updates_do_not_mutate_an_in_flight_snapshot(self):
        original = LauncherSettings()
        changed = original.updated(no_cameras_mode=True, dataset_name="next_run")

        self.assertFalse(original.no_cameras_mode)
        self.assertEqual(original.dataset_name, "telerobot_data")
        self.assertTrue(changed.no_cameras_mode)
        self.assertEqual(changed.dataset_name, "next_run")

    def test_unknown_settings_fail_closed(self):
        with self.assertRaises(ValueError):
            LauncherSettings().updated(server_process="unsafe")


if __name__ == "__main__":
    unittest.main()

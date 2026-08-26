import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import module_available, skip_unless_modules

if module_available("yaml"):
    import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.launcher_settings import LauncherSettings  # noqa: E402
if module_available("yaml"):
    from launcher.linux_config_writer import (  # noqa: E402
        LinuxConfiguredCamera,
        build_linux_config_document,
        save_linux_config,
    )


@skip_unless_modules("yaml", purpose="native Linux YAML configuration tests")
class LinuxConfigWriterTests(unittest.TestCase):
    def test_dummy_no_camera_config_is_native_and_minimal(self):
        settings = LauncherSettings(
            dummy_mode=True,
            no_cameras_mode=True,
            recording_enabled=False,
        )
        document = build_linux_config_document(
            settings,
            config_path="/opt/telerobot/config.yaml",
            detected_port="unused",
        )

        self.assertEqual(document["arms"]["right"]["port"], "dummy")
        self.assertEqual(document["arms"]["right"]["cameras"], [])
        self.assertEqual(document["cameras"], {})
        self.assertNotIn("dataset", document)

    def test_real_config_uses_stable_native_device_and_dataset_paths(self):
        settings = LauncherSettings(
            repository_id="my_org/base",
            dataset_name="linux_run",
            recording_enabled=True,
        )
        document = build_linux_config_document(
            settings,
            config_path="/opt/telerobot/config.yaml",
            detected_port="/dev/serial/by-id/usb-FTDI_arm",
            cameras=(
                LinuxConfiguredCamera("workspace", "/dev/v4l/by-id/usb-laptop-video-index0"),
                LinuxConfiguredCamera("right_wrist", "/dev/v4l/by-path/pci-arm-video-index0"),
            ),
        )

        self.assertEqual(document["arms"]["right"]["port"], "/dev/serial/by-id/usb-FTDI_arm")
        self.assertEqual(document["cameras"]["right_wrist"]["backend"], "V4L2")
        self.assertEqual(document["dataset"]["repo_id"], "my_org/linux_run")
        self.assertEqual(
            document["dataset"]["root"],
            "/opt/telerobot/datasets/recorded/my_org__linux_run",
        )
        self.assertEqual(document["dataset"]["single_task"], settings.task)
        self.assertTrue(document["dataset"]["reset_after_recording"])
        self.assertNotIn("/mnt/", str(document))

    def test_invalid_or_ambiguous_configuration_fails_closed(self):
        settings = LauncherSettings(no_cameras_mode=False)
        with self.assertRaisesRegex(ValueError, "at least one camera"):
            build_linux_config_document(
                settings,
                config_path="/opt/telerobot/config.yaml",
                detected_port="/dev/ttyACM0",
            )
        with self.assertRaisesRegex(ValueError, "native and absolute"):
            build_linux_config_document(
                LauncherSettings(dummy_mode=True, no_cameras_mode=True),
                config_path="/mnt/c/project/config.yaml",
                detected_port="unused",
            )
        with self.assertRaisesRegex(ValueError, "roles must be unique"):
            build_linux_config_document(
                settings,
                config_path="/opt/telerobot/config.yaml",
                detected_port="/dev/ttyACM0",
                cameras=(
                    LinuxConfiguredCamera("workspace", "/dev/video0"),
                    LinuxConfiguredCamera("workspace", "/dev/video2"),
                ),
            )

    def test_atomic_save_round_trips_yaml_without_wsl_paths(self):
        document = build_linux_config_document(
            LauncherSettings(dummy_mode=True, no_cameras_mode=True, recording_enabled=False),
            config_path="/opt/telerobot/config.yaml",
            detected_port="unused",
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.yaml"
            saved = save_linux_config(document, path)
            text = saved.read_text(encoding="utf-8")

            self.assertIn("native Linux supervisor", text)
            self.assertEqual(yaml.safe_load(text), document)
            self.assertFalse(path.with_suffix(".yaml.tmp").exists())

    def test_task_instruction_round_trips_quotes_and_unicode(self):
        task = 'Pick: "the cube" — Павло\'s test'
        settings = LauncherSettings(
            dummy_mode=True,
            no_cameras_mode=True,
            recording_enabled=True,
            task=task,
        )
        document = build_linux_config_document(
            settings,
            config_path="/opt/telerobot/config.yaml",
            detected_port="unused",
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.yaml"
            save_linux_config(document, path)
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))

        self.assertEqual(loaded["dataset"]["single_task"], task)


if __name__ == "__main__":
    unittest.main()

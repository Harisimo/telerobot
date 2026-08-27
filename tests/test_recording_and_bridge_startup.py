import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher import config_writer
from launcher import usb
from launcher.launcher_settings import LauncherSettings


def recording_config(repo_id, dataset_name="telerobot_data", task="Test recording"):
    settings = LauncherSettings(
        workspace_scale="Normal",
        gripper_trigger_mode="Analog",
        motion_smoothing="Off",
        no_cameras_mode=True,
        dummy_mode=True,
        recording_enabled=True,
        repository_id=repo_id,
        dataset_name=dataset_name,
        task=task,
    )
    return config_writer.config_snapshot_from_settings(settings, "dummy", [])


class RecordingConfigTests(unittest.TestCase):
    def test_windows_task_scalar_escapes_quotes_and_unicode(self):
        task = 'Pick: "the cube" — Павло\'s test'
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as temp_dir:
            config_path = Path(temp_dir) / "config.yaml"
            config_writer.save_launcher_config(
                recording_config("my_org/telerobot_data", task=task), config_path
            )
            content = config_path.read_text(encoding="utf-8")

        self.assertIn(
            f"single_task: {config_writer.yaml_scalar(task)}", content
        )
        self.assertNotIn('single_task: "' + task, content)

    def test_camera_fps_does_not_change_robot_control_rate(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as temp_dir:
            config_path = Path(temp_dir) / "config.yaml"
            config_writer.save_launcher_config(
                recording_config("my_org/telerobot_data"), config_path
            )
            content = config_path.read_text(encoding="utf-8")

        self.assertIn("robot:\n  id: single_arm\n  fps: 30\n", content)
        self.assertNotIn("\n  speed:", content)
        self.assertNotIn("\n  smoothing:", content)

    def test_recording_uses_new_safe_child_below_recorded_category(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as temp_dir:
            config_path = Path(temp_dir) / "config.yaml"
            config_writer.save_launcher_config(
                recording_config("my_org/telerobot_data"), config_path
            )
            content = config_path.read_text(encoding="utf-8")

        expected = config_writer.windows_path_to_wsl(
            config_path.parent
            / "datasets"
            / "recorded"
            / "my_org__telerobot_data"
        )
        self.assertIn(f'root: "{expected}"', content)
        self.assertNotIn('root: "' + expected.rsplit("/", 1)[0] + '"', content)

    def test_recording_directory_name_cannot_escape_recorded_category(self):
        name = config_writer.recording_dataset_dirname("../../outside\\dataset")
        self.assertNotIn("/", name)
        self.assertNotIn("\\", name)
        self.assertNotIn("..", name)

    def test_camera_url_serialization_escapes_quotes_and_backslashes(self):
        camera = {"index": 'http://127.0.0.1/video?label="wrist"\\take'}

        value = config_writer.camera_config_value(camera)

        self.assertEqual(value, '"http://127.0.0.1/video?label=\\"wrist\\"\\\\take"')

    def test_dataset_name_selects_a_separate_local_root_and_identity(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as temp_dir:
            config_path = Path(temp_dir) / "config.yaml"
            config_writer.save_launcher_config(
                recording_config("my_org/telerobot_data", "red_cube_pick_v1"),
                config_path,
            )
            content = config_path.read_text(encoding="utf-8")

        expected = config_writer.windows_path_to_wsl(
            config_path.parent
            / "datasets"
            / "recorded"
            / "my_org__red_cube_pick_v1"
        )
        self.assertIn('repo_id: "my_org/red_cube_pick_v1"', content)
        self.assertIn(f'root: "{expected}"', content)

    def test_next_available_name_does_not_reuse_existing_dataset_folder(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as temp_dir:
            config_path = Path(temp_dir) / "config.yaml"
            existing = config_writer.recording_dataset_root(
                config_path, "my_org/telerobot_data", "demo"
            )
            existing.mkdir(parents=True)

            name = config_writer.next_available_recording_name(
                config_path, "my_org/telerobot_data", "demo"
            )

        self.assertEqual(name, "demo_2")


class CameraReleaseTests(unittest.TestCase):
    def test_selected_camera_buses_are_released_once(self):
        app = SimpleNamespace(log_to_terminal=Mock())
        result = SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(usb.subprocess, "run", return_value=result) as run:
            with patch.object(usb.time, "sleep") as sleep:
                released = usb.release_usbipd_devices_to_windows(
                    app, ["1-2", "1-2", "3-4"], settle_s=2.0
                )

        self.assertTrue(released)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [
                ["usbipd", "detach", "--busid", "1-2"],
                ["usbipd", "detach", "--busid", "3-4"],
            ],
        )
        sleep.assert_called_once_with(2.0)

    def test_detach_failure_is_reported_without_claiming_success(self):
        app = SimpleNamespace(log_to_terminal=Mock())
        result = SimpleNamespace(returncode=1, stdout="", stderr="device busy")

        with patch.object(usb.subprocess, "run", return_value=result):
            released = usb.release_usbipd_devices_to_windows(
                app, ["1-2"], settle_s=0
            )

        self.assertFalse(released)
        self.assertIn("device busy", app.log_to_terminal.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

import config_writer
import usb


class Var:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


def recording_app(repo_id):
    return SimpleNamespace(
        precision_var=Var("Normal"),
        gripper_trigger_mode_var=Var("Analog"),
        motion_smoothing_var=Var("Off"),
        gripper_speed_mode_var=Var("Normal"),
        no_cameras_var=Var(True),
        dummy_var=Var(True),
        detected_port="dummy",
        detected_cameras=[],
        enable_dataset_var=Var(True),
        repo_var=Var(repo_id),
        task_var=Var("Test recording"),
        push_hub_var=Var(False),
    )


class RecordingConfigTests(unittest.TestCase):
    def test_recording_uses_new_safe_child_below_recorded_category(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as temp_dir:
            config_path = Path(temp_dir) / "config.yaml"
            config_writer.save_launcher_config(
                recording_app("my_org/telerobot_data"), config_path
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

import sys
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher import usb  # noqa: E402


class _App:
    def __init__(self, runtime_dir):
        self.runtime_dir = Path(runtime_dir)
        self.logs = []

    def log_to_terminal(self, line):
        self.logs.append(line)


class USBTimeoutTests(unittest.TestCase):
    def test_bind_and_detach_commands_are_bounded(self):
        completed = SimpleNamespace(stdout="", stderr="", returncode=0)
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            usb.subprocess, "CREATE_NO_WINDOW", 0, create=True
        ), mock.patch("launcher.usb.subprocess.run", return_value=completed) as run, mock.patch(
            "launcher.usb.time.sleep"
        ):
            app = _App(directory)
            usb.ensure_usbipd_buses_shared(app, "2-4", "Arm")
            usb.attach_usbipd_device_to_wsl(app, "2-4", "Arm", attempts=1)

            ownership = json.loads(
                (Path(directory) / "usbipd_owned_buses.json").read_text(encoding="utf-8")
            )

        self.assertEqual(run.call_args_list[0].kwargs["timeout"], 15)
        self.assertEqual(run.call_args_list[1].kwargs["timeout"], 15)
        self.assertEqual(run.call_args_list[2].kwargs["timeout"], 15)
        self.assertEqual(ownership, {"buses": ["2-4"]})

    def test_serial_discovery_and_permission_change_are_bounded(self):
        results = [
            SimpleNamespace(stdout="/dev/ttyACM0\n", stderr="", returncode=0),
            SimpleNamespace(stdout="", stderr="", returncode=0),
        ]
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            usb.subprocess, "CREATE_NO_WINDOW", 0, create=True
        ), mock.patch("launcher.usb.subprocess.run", side_effect=results) as run:
            detected = usb.find_wsl_serial_port(_App(directory), attempts=1, delay_s=0)

        self.assertEqual(detected, "/dev/ttyACM0")
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [5, 5])


if __name__ == "__main__":
    unittest.main()

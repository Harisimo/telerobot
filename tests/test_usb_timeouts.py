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
    def __init__(self, runtime_dir, cancelled=False):
        self.runtime_dir = Path(runtime_dir)
        self.logs = []
        self.cancelled = cancelled

    def log_to_terminal(self, line):
        self.logs.append(line)

    def cancel_requested(self):
        return self.cancelled


class _BlockingProcess:
    pid = 12345
    returncode = None

    def __init__(self, app):
        self.app = app
        self.terminated = False
        self.communicate_calls = 0

    def communicate(self, timeout=None):
        self.communicate_calls += 1
        self.app.cancelled = True
        raise usb.subprocess.TimeoutExpired(["usbipd"], timeout)

    def terminate(self):
        self.terminated = True
        self.returncode = 143

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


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

    def test_cancelled_attach_does_not_start_usbipd(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "launcher.usb.subprocess.Popen"
        ) as popen:
            attached, detail = usb.attach_usbipd_device_to_wsl(
                _App(directory, cancelled=True), "2-4", "Arm", attempts=3
            )

        self.assertFalse(attached)
        self.assertEqual(detail, "cancelled")
        popen.assert_not_called()

    def test_cancelled_serial_discovery_stops_before_wsl_probe(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "launcher.usb.subprocess.Popen"
        ) as popen:
            detected = usb.find_wsl_serial_port(
                _App(directory, cancelled=True), attempts=12, delay_s=1
            )

        self.assertIsNone(detected)
        popen.assert_not_called()

    def test_cancellation_during_attach_terminates_owned_process_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            app = _App(directory)
            app.use_owned_usb_helpers = True
            process = _BlockingProcess(app)
            with mock.patch("launcher.usb.subprocess.Popen", return_value=process), mock.patch(
                "launcher.usb.subprocess.run",
                return_value=SimpleNamespace(stdout="", stderr="", returncode=0),
            ) as run:
                attached, detail = usb.attach_usbipd_device_to_wsl(
                    app, "2-4", "Arm", attempts=1
                )

        self.assertFalse(attached)
        self.assertEqual(detail, "cancelled")
        commands = [call.args[0] for call in run.call_args_list]
        self.assertGreaterEqual(len(commands), 2)
        self.assertEqual(commands[0][:3], ["taskkill", "/T", "/PID"])
        self.assertEqual(commands[1][:2], ["taskkill", "/F"])


if __name__ == "__main__":
    unittest.main()

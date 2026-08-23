import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.linux_devices import build_camera_candidates, build_serial_candidates  # noqa: E402
from launcher.linux_host_probe import (  # noqa: E402
    LinuxDeviceInventory,
    _distribution,
    collect_linux_preflight_facts,
)
from launcher.linux_preflight import LinuxPreflightRequirements  # noqa: E402


class LinuxHostProbeTests(unittest.TestCase):
    def test_distribution_parser_handles_quotes_comments_and_missing_file(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "os-release"
            path.write_text(
                '# comment\nID="ubuntu"\nVERSION_ID=\'24.04\'\n',
                encoding="utf-8",
            )
            self.assertEqual(_distribution(path), ("ubuntu", "24.04"))
            self.assertEqual(_distribution(path.with_name("missing")), ("", ""))

    def test_fact_collection_is_read_only_and_preserves_stable_candidates(self):
        serial = build_serial_candidates(
            {"/dev/serial/by-id/usb-arm": "../../ttyACM0"},
            ["/dev/ttyACM0"],
        )
        cameras = build_camera_candidates(
            {"/dev/v4l/by-id/usb-cam-video-index0": "../../video2"},
            {},
            ["/dev/video2"],
        )
        inventory = LinuxDeviceInventory(serial=serial, cameras=cameras)
        access_calls = []

        def access(path, mode):
            access_calls.append((path, mode))
            return True

        with (
            patch("launcher.linux_host_probe.platform.system", return_value="Linux"),
            patch("launcher.linux_host_probe._distribution", return_value=("ubuntu", "24.04")),
            patch("launcher.linux_host_probe.shutil.which", return_value="/usr/bin/tool"),
            patch("launcher.linux_host_probe.importlib.util.find_spec", return_value=object()),
            patch("launcher.linux_host_probe._port_available", return_value=True),
            patch("launcher.linux_host_probe._certificates_valid", return_value=True),
            patch("launcher.linux_host_probe.os.access", side_effect=access),
        ):
            facts = collect_linux_preflight_facts(
                LinuxPreflightRequirements(),
                cert_path="/project/server.crt",
                key_path="/project/server.key",
                selected_serial_key=serial[0].key,
                inventory=inventory,
            )

        self.assertEqual(facts.serial_candidates, serial)
        self.assertEqual(facts.camera_candidates, cameras)
        self.assertTrue(facts.serial_access)
        self.assertTrue(facts.camera_access)
        self.assertEqual(
            access_calls,
            [
                ("/dev/ttyACM0", os.R_OK | os.W_OK),
                ("/dev/video2", os.R_OK | os.W_OK),
            ],
        )

    def test_camera_access_checks_only_saved_enabled_cameras(self):
        cameras = build_camera_candidates(
            {
                "/dev/v4l/by-id/usb-selected-video-index0": "../../video2",
                "/dev/v4l/by-id/usb-unused-video-index0": "../../video4",
            },
            {},
            ["/dev/video2", "/dev/video4"],
        )
        selected = next(camera for camera in cameras if camera.resolved_path == "/dev/video2")
        inventory = LinuxDeviceInventory(serial=(), cameras=cameras)

        with (
            patch("launcher.linux_host_probe.platform.system", return_value="Linux"),
            patch("launcher.linux_host_probe._distribution", return_value=("ubuntu", "24.04")),
            patch("launcher.linux_host_probe.shutil.which", return_value="/usr/bin/tool"),
            patch("launcher.linux_host_probe.importlib.util.find_spec", return_value=object()),
            patch("launcher.linux_host_probe._port_available", return_value=True),
            patch("launcher.linux_host_probe._certificates_valid", return_value=True),
            patch(
                "launcher.linux_host_probe.os.access",
                side_effect=lambda path, _mode: path == "/dev/video2",
            ) as access,
        ):
            facts = collect_linux_preflight_facts(
                LinuxPreflightRequirements(dummy_mode=True),
                cert_path="/project/server.crt",
                key_path="/project/server.key",
                selected_camera_keys=(selected.key,),
                inventory=inventory,
            )

        self.assertTrue(facts.camera_access)
        access.assert_called_once_with("/dev/video2", os.R_OK | os.W_OK)


if __name__ == "__main__":
    unittest.main()

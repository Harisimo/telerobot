import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from linux_devices import (  # noqa: E402
    AmbiguousLinuxDeviceError,
    MissingLinuxDeviceError,
    build_camera_candidates,
    build_serial_candidates,
    select_camera_candidate,
    select_serial_candidate,
)


class LinuxSerialDeviceTests(unittest.TestCase):
    def test_by_id_identity_wins_and_suppresses_duplicate_fallback(self):
        candidates = build_serial_candidates(
            {
                "/dev/serial/by-id/usb-FTDI_arm": "../../ttyUSB2",
                "/dev/serial/by-id/stale": "../../ttyACM9",
            },
            ["/dev/ttyUSB2", "/dev/ttyACM0"],
        )

        self.assertEqual([item.path for item in candidates], [
            "/dev/serial/by-id/usb-FTDI_arm",
            "/dev/ttyACM0",
        ])
        self.assertTrue(candidates[0].persistent)
        self.assertEqual(candidates[0].resolved_path, "/dev/ttyUSB2")
        self.assertFalse(candidates[1].persistent)

    def test_fallbacks_are_naturally_sorted_and_ambiguity_fails_closed(self):
        candidates = build_serial_candidates(
            {}, ["/dev/ttyUSB10", "/dev/ttyACM2", "/dev/ttyUSB1"]
        )

        self.assertEqual(
            [item.path for item in candidates],
            ["/dev/ttyACM2", "/dev/ttyUSB1", "/dev/ttyUSB10"],
        )
        with self.assertRaisesRegex(AmbiguousLinuxDeviceError, "select one"):
            select_serial_candidate(candidates)

    def test_saved_serial_identity_survives_transient_node_change(self):
        saved = "linux-serial:/dev/serial/by-id/usb-FTDI_arm"
        before = build_serial_candidates(
            {"/dev/serial/by-id/usb-FTDI_arm": "../../ttyACM0"},
            ["/dev/ttyACM0"],
        )
        after = build_serial_candidates(
            {"/dev/serial/by-id/usb-FTDI_arm": "../../ttyACM4"},
            ["/dev/ttyACM4"],
        )

        self.assertEqual(select_serial_candidate(before, saved).resolved_path, "/dev/ttyACM0")
        self.assertEqual(select_serial_candidate(after, saved).resolved_path, "/dev/ttyACM4")

    def test_missing_and_stale_serial_selections_are_explicit(self):
        with self.assertRaisesRegex(MissingLinuxDeviceError, "No Linux serial"):
            select_serial_candidate(())
        candidates = build_serial_candidates({}, ["/dev/ttyACM0"])
        with self.assertRaisesRegex(MissingLinuxDeviceError, "no longer available"):
            select_serial_candidate(candidates, "linux-serial:/dev/ttyACM1")

    def test_malformed_serial_links_and_nodes_are_ignored(self):
        candidates = build_serial_candidates(
            {
                "/tmp/not-a-device-link": "/dev/ttyACM0",
                "/dev/serial/by-id/.hidden": "../../ttyUSB0",
                "/dev/serial/by-id/wrong-target": "../../video0",
            },
            ["/dev/ttyACM0", "/dev/ttyS0", 3],
        )

        self.assertEqual([item.path for item in candidates], ["/dev/ttyACM0"])


class LinuxCameraDeviceTests(unittest.TestCase):
    def test_by_id_wins_over_by_path_and_numeric_fallback(self):
        candidates = build_camera_candidates(
            {"/dev/v4l/by-id/usb-arm-video-index0": "../../video2"},
            {"/dev/v4l/by-path/pci-arm-video-index0": "../../video2"},
            ["/dev/video2"],
        )

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].identity_source, "by-id")
        self.assertEqual(candidates[0].path, "/dev/v4l/by-id/usb-arm-video-index0")
        self.assertEqual(candidates[0].video_index, 2)

    def test_by_path_is_persistent_fallback_when_by_id_is_unavailable(self):
        candidates = build_camera_candidates(
            {},
            {"/dev/v4l/by-path/pci-workspace-video-index0": "../../video4"},
            ["/dev/video4"],
        )

        self.assertEqual(candidates[0].identity_source, "by-path")
        self.assertTrue(candidates[0].persistent)

    def test_companion_metadata_node_never_returns_as_numeric_fallback(self):
        candidates = build_camera_candidates(
            {
                "/dev/v4l/by-id/usb-arm-video-index0": "../../video0",
                "/dev/v4l/by-id/usb-arm-video-index1": "../../video1",
            },
            {},
            ["/dev/video0", "/dev/video1"],
        )

        self.assertEqual([item.resolved_path for item in candidates], ["/dev/video0"])

    def test_stale_link_is_ignored_and_verified_node_remains_session_fallback(self):
        candidates = build_camera_candidates(
            {"/dev/v4l/by-id/usb-stale-video-index0": "../../video7"},
            {},
            ["/dev/video3"],
        )

        self.assertEqual([item.path for item in candidates], ["/dev/video3"])
        self.assertFalse(candidates[0].persistent)

    def test_camera_fallbacks_use_numeric_order_and_require_selection(self):
        candidates = build_camera_candidates(
            {}, {}, ["/dev/video10", "/dev/video2", "/dev/video1"]
        )

        self.assertEqual(
            [item.video_index for item in candidates], [1, 2, 10]
        )
        with self.assertRaisesRegex(AmbiguousLinuxDeviceError, "select one"):
            select_camera_candidate(candidates)

    def test_saved_camera_identity_survives_video_number_change(self):
        saved = "linux-camera:/dev/v4l/by-id/usb-arm-video-index0"
        candidates = build_camera_candidates(
            {"/dev/v4l/by-id/usb-arm-video-index0": "../../video5"},
            {},
            ["/dev/video5"],
        )

        selected = select_camera_candidate(candidates, saved)
        self.assertEqual(selected.path, "/dev/v4l/by-id/usb-arm-video-index0")
        self.assertEqual(selected.resolved_path, "/dev/video5")

    def test_duplicate_stable_aliases_are_deterministic(self):
        candidates = build_camera_candidates(
            {
                "/dev/v4l/by-id/usb-z-video-index0": "../../video0",
                "/dev/v4l/by-id/usb-a-video-index0": "../../video0",
            },
            {},
            ["/dev/video0"],
        )

        self.assertEqual(
            [item.path for item in candidates],
            ["/dev/v4l/by-id/usb-a-video-index0"],
        )

    def test_missing_saved_camera_does_not_fall_back_to_another_device(self):
        candidates = build_camera_candidates({}, {}, ["/dev/video0"])

        with self.assertRaisesRegex(MissingLinuxDeviceError, "no longer available"):
            select_camera_candidate(
                candidates,
                "linux-camera:/dev/v4l/by-id/usb-missing-video-index0",
            )

    def test_malformed_camera_links_and_nodes_are_ignored(self):
        candidates = build_camera_candidates(
            {
                "/dev/v4l/by-id/.hidden-video-index0": "../../video0",
                "/tmp/usb-arm-video-index0": "/dev/video0",
                "/dev/v4l/by-id/usb-arm-not-a-video-link": "../../video0",
            },
            {"/dev/v4l/by-path/pci-arm-video-index0": "../../ttyACM0"},
            ["/dev/video0", "/dev/not-video", 4],
        )

        self.assertEqual([item.path for item in candidates], ["/dev/video0"])


if __name__ == "__main__":
    unittest.main()

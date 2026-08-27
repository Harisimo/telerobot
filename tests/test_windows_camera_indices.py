import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher import windows_camera_indices


class WindowsCameraIndexTests(unittest.TestCase):
    def test_index_candidates_keep_explicit_opencv_index_not_usb_listing_order(self):
        candidates = windows_camera_indices.windows_index_candidates([4, 1, 4])

        self.assertEqual(
            candidates,
            [
                {
                    "name": "Windows Camera 4",
                    "windows_index": 4,
                    "camera_key": "windows-index:4",
                    "preview_id": windows_camera_indices.windows_camera_preview_id(4),
                },
                {
                    "name": "Windows Camera 1",
                    "windows_index": 1,
                    "camera_key": "windows-index:1",
                    "preview_id": windows_camera_indices.windows_camera_preview_id(1),
                },
            ],
        )
        self.assertEqual(
            windows_camera_indices.require_windows_index(candidates[0]), 4
        )

    def test_invalid_index_input_is_rejected_instead_of_falling_back_to_zero(self):
        with self.assertRaisesRegex(ValueError, "windows_index"):
            windows_camera_indices.require_windows_index({"windows_index": "0"})
        with self.assertRaisesRegex(ValueError, "non-negative"):
            windows_camera_indices.windows_index_candidates([0, -1])

    def test_saved_roles_restore_only_complete_valid_windows_assignments(self):
        assignments = windows_camera_indices.saved_windows_role_assignments(
            {
                "windows-index:4": "right_wrist",
                "windows-index:1": "overhead",
                "1234:5678|legacy camera|6-1": "workspace",
                "windows-index:2": "not-a-role",
                "windows-index:9": "side",
            },
            {"disabled", "right_wrist", "overhead", "side"},
        )

        self.assertEqual(
            assignments,
            [
                {"role": "overhead", "windows_index": 1},
                {"role": "right_wrist", "windows_index": 4},
            ],
        )

    def test_duplicate_saved_enabled_roles_require_a_rescan(self):
        assignments = windows_camera_indices.saved_windows_role_assignments(
            {
                "windows-index:1": "overhead",
                "windows-index:4": "overhead",
            },
            {"disabled", "overhead"},
        )

        self.assertEqual(assignments, [])

    def test_duplicate_saved_indexes_require_a_rescan(self):
        assignments = windows_camera_indices.saved_windows_role_assignments(
            {
                "windows-index:1": "overhead",
                "windows-index:01": "right_wrist",
            },
            {"disabled", "overhead", "right_wrist"},
        )

        self.assertEqual(assignments, [])

    def test_probe_output_keeps_only_valid_unique_indexes(self):
        available = windows_camera_indices.parse_available_windows_indices(
            "AVAILABLE\t4\nINVALID\t2\nAVAILABLE\t1\nAVAILABLE\t4\nAVAILABLE\t8\n"
        )

        self.assertEqual(available, [1, 4])

    def test_probe_output_rejects_invalid_limit(self):
        with self.assertRaisesRegex(ValueError, "positive"):
            windows_camera_indices.parse_available_windows_indices("AVAILABLE\t0", 0)


if __name__ == "__main__":
    unittest.main()

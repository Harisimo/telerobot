import json
import os
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from linux_calibration_service import LinuxCalibrationService  # noqa: E402


def valid_calibration():
    names = (
        "shoulder_pan", "shoulder_lift", "elbow_flex",
        "wrist_flex", "wrist_roll", "gripper",
    )
    return {
        name: {
            "id": index,
            "drive_mode": 0,
            "homing_offset": index,
            "range_min": 100,
            "range_max": 3900,
        }
        for index, name in enumerate(names, 1)
    }


class LinuxCalibrationServiceTests(unittest.TestCase):
    def test_import_export_and_delete_stay_inside_captured_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "calibration"
            service = LinuxCalibrationService(root)
            imported = service.import_document("arm.json", valid_calibration())

            self.assertEqual(imported.status, "succeeded")
            self.assertEqual(service.export()["filename"], "arm.json")
            self.assertEqual(os.stat(root / "arm.json").st_mode & 0o777, 0o600)
            (root / "keep.txt").write_text("keep", encoding="utf-8")
            deleted = service.delete()
            self.assertIn("Deleted 1", deleted.message)
            self.assertFalse((root / "arm.json").exists())
            self.assertTrue((root / "keep.txt").is_file())

    def test_invalid_names_and_documents_never_write(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "calibration"
            service = LinuxCalibrationService(root)
            with self.assertRaisesRegex(ValueError, "filename"):
                service.import_document("../escape.json", valid_calibration())
            with self.assertRaisesRegex(ValueError, "six SO-101 joints"):
                service.import_document("arm.json", {})
            self.assertFalse(root.exists())

    def test_export_skips_symlinks_malformed_and_oversized_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "calibration"
            root.mkdir()
            (root / "bad.json").write_text("not-json", encoding="utf-8")
            (root / "large.json").write_text("x" * 5000, encoding="utf-8")
            outside = Path(directory) / "outside.json"
            outside.write_text(json.dumps(valid_calibration()), encoding="utf-8")
            try:
                (root / "linked.json").symlink_to(outside)
            except OSError:
                pass
            service = LinuxCalibrationService(root)
            self.assertIsNone(service.export())


if __name__ == "__main__":
    unittest.main()

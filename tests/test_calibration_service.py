import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from calibration_service import (  # noqa: E402
    CALIBRATION_JOINT_ORDER,
    CalibrationService,
    validate_calibration_document,
)
from maintenance_guard import mutation_rejection  # noqa: E402


class _Result:
    def __init__(self, code=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = code, stdout, stderr


def _document():
    return {
        joint: {
            "id": index,
            "drive_mode": 0,
            "homing_offset": 0,
            "range_min": 100,
            "range_max": 3900,
        }
        for index, joint in enumerate(CALIBRATION_JOINT_ORDER, start=1)
    }


class CalibrationServiceTests(unittest.TestCase):
    def test_server_active_interlock_is_explicit_for_caller_owned_commands(self):
        self.assertEqual(mutation_rejection(True), "server_must_be_stopped")
        self.assertEqual(mutation_rejection(False, True), "server_must_be_stopped")
        self.assertIsNone(mutation_rejection(False))

    def test_schema_is_exact_and_rejects_boolean_values(self):
        document = _document()
        self.assertEqual(validate_calibration_document(document), document)
        document["gripper"]["id"] = True
        with self.assertRaisesRegex(ValueError, "integers"):
            validate_calibration_document(document)

    def test_export_rejects_path_outside_the_exact_so_follower_root(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return _Result(stdout="/home/p/.cache/huggingface/lerobot/calibration/robots/other/a.json\n")

        with tempfile.TemporaryDirectory() as directory:
            service = CalibrationService(
                runtime_dir=directory, wsl_home="/home/p", to_wsl_path=lambda value: value,
                run_command=runner,
            )
            self.assertIsNone(service.export())
        self.assertEqual(len(calls), 1)

    def test_import_validates_before_any_os_command_and_cleans_temp_file(self):
        calls, shutdowns = [], []

        def runner(argv, **kwargs):
            calls.append(argv)
            return _Result(stdout="CALIBRATION_IMPORTED\n")

        with tempfile.TemporaryDirectory() as directory:
            service = CalibrationService(
                runtime_dir=directory, wsl_home="/home/p", to_wsl_path=lambda value: "/mnt/c/temp.json",
                run_command=runner, shutdown_wsl=lambda: shutdowns.append(True),
            )
            result = service.import_document("right_arm.json", _document())
            self.assertTrue(result.status == "succeeded")
            self.assertEqual(list(Path(directory).glob("calibration_import_*.json")), [])
        self.assertIn("install -m 600", calls[0][-1])
        self.assertEqual(shutdowns, [True])

    def test_delete_is_limited_to_calibration_json_files(self):
        commands = []

        def runner(argv, **kwargs):
            commands.append(argv)
            return _Result(stdout="CALIBRATION_DELETED\n")

        with tempfile.TemporaryDirectory() as directory:
            service = CalibrationService(
                runtime_dir=directory, wsl_home="/home/p", to_wsl_path=lambda value: value,
                run_command=runner, shutdown_wsl=lambda: None,
            )
            service.delete()
        command = commands[0][-1]
        self.assertIn("-maxdepth 1", command)
        self.assertIn("-name '*.json' -delete", command)
        self.assertNotIn("rm -rf", command)

    def test_export_returns_only_normalized_document(self):
        document = _document()
        found = "/home/p/.cache/huggingface/lerobot/calibration/robots/so_follower/right.json\n"

        def runner(argv, **kwargs):
            return _Result(stdout=found) if argv[2] == "bash" else _Result(stdout=json.dumps(document))

        with tempfile.TemporaryDirectory() as directory:
            service = CalibrationService(
                runtime_dir=directory, wsl_home="/home/p", to_wsl_path=lambda value: value,
                run_command=runner,
            )
            exported = service.export()
        self.assertEqual(exported, {"filename": "right.json", "content": document})

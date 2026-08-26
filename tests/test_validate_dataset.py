import argparse
import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests.support import skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "validate_dataset",
    PROJECT_ROOT / "scripts" / "validate_dataset.py",
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ValidateDatasetTests(unittest.TestCase):
    def test_local_dataset_uses_native_lerobot_loader(self):
        sentinel = object()
        with tempfile.TemporaryDirectory() as dataset_root:
            dataset_path = Path(dataset_root)
            with mock.patch.object(
                MODULE, "LeRobotDataset", return_value=sentinel
            ) as loader:
                dataset, error = MODULE._load_dataset(
                    str(dataset_path), Path("/unused")
                )

        self.assertIs(dataset, sentinel)
        self.assertIsNone(error)
        loader.assert_called_once_with(
            repo_id=dataset_path.name,
            root=str(dataset_path.resolve()),
        )

    def test_native_load_failure_is_reported_without_retry_or_env_mutation(self):
        before = os.environ.get("HF_HUB_OFFLINE")
        with tempfile.TemporaryDirectory() as dataset_root:
            with mock.patch.object(
                MODULE,
                "LeRobotDataset",
                side_effect=RuntimeError("native loader failure"),
            ) as loader:
                dataset, error = MODULE._load_dataset(
                    dataset_root, Path("/unused")
                )

        self.assertIsNone(dataset)
        self.assertIn("native loader failure", error)
        self.assertEqual(loader.call_count, 1)
        self.assertEqual(os.environ.get("HF_HUB_OFFLINE"), before)

    def test_removed_legacy_video_options_are_not_accepted(self):
        parser = MODULE.build_arg_parser()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["dataset", "--video-samples", "5"])

    @skip_unless_modules("torch", purpose="tensor-backed dataset validation test")
    def test_multiple_camera_errors_count_as_one_failed_frame(self):
        import torch

        class FakeDataset:
            num_episodes = 1
            num_frames = 2
            features = {
                "action": {"shape": [2]},
                "observation.state": {"shape": [2]},
                "observation.images.overhead": {"shape": [3, 2, 2]},
                "observation.images.wrist": {"shape": [3, 2, 2]},
            }

            def __init__(self, root):
                self.root = root

            def __getitem__(self, index):
                frame = {
                    "action": torch.zeros(2),
                    "observation.state": torch.zeros(2),
                    "observation.images.overhead": torch.zeros(3, 2, 2),
                    "observation.images.wrist": torch.zeros(3, 2, 2),
                }
                if index == 1:
                    frame["observation.images.overhead"][0, 0, 0] = float("nan")
                    frame["observation.images.wrist"] = None
                return frame

        with tempfile.TemporaryDirectory() as root:
            dataset = FakeDataset(root)
            args = argparse.Namespace(
                dataset=root,
                root=None,
                expected_cameras=None,
                json=True,
            )
            with mock.patch.object(MODULE, "_load_dataset", return_value=(dataset, None)):
                with redirect_stdout(io.StringIO()):
                    report = MODULE.run_validation(args)

        self.assertEqual(report.lerobot_frames_ok, 1)
        self.assertEqual(report.lerobot_frames_fail, 1)
        self.assertTrue(report.action_finite_ok)
        self.assertTrue(report.state_finite_ok)
        frame_errors = [
            issue
            for issue in report.issues
            if issue.category == "video_read" and "frame 1" in issue.message
        ]
        self.assertEqual(len(frame_errors), 2)


if __name__ == "__main__":
    unittest.main()

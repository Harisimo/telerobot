import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock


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


if __name__ == "__main__":
    unittest.main()

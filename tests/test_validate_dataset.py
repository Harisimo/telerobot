import argparse
import importlib.util
import io
import os
import sys
import tempfile
import types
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
    def _cadence(self, camera_keys, rows, complete=True):
        tracker = MODULE.CameraCadenceTracker(camera_keys)
        for camera_key, episode, timestamp, identity in rows:
            tracker.update(
                camera_key,
                episode_index=episode,
                timestamp=timestamp,
                frame=None,
                frame_identity=identity,
            )
        return tracker.report(complete=complete)

    def test_camera_cadence_healthy_uses_recorded_timestamps_and_identity(self):
        report = self._cadence(
            ["observation.images.wrist"],
            [
                ("observation.images.wrist", 0, 0.0, b"a"),
                ("observation.images.wrist", 0, 0.1, b"b"),
                ("observation.images.wrist", 0, 0.2, b"c"),
                ("observation.images.wrist", 0, 0.3, b"d"),
            ],
        )
        camera = report["cameras"]["wrist"]
        self.assertEqual(camera["status"], "available")
        self.assertAlmostEqual(camera["decoded_distinct_fps"], 10.0)
        self.assertEqual(camera["exact_adjacent_duplicate_count"], 0)
        self.assertEqual(camera["exact_adjacent_duplicate_percentage"], 0.0)
        self.assertEqual(
            camera["decoded_distinct_fps_basis"],
            "post_encoding_decoded_visual_identity",
        )
        self.assertIn("source_freshness_unavailable_reason", camera)

    def test_camera_cadence_reports_exact_repeats_without_claiming_capture_drops(self):
        report = self._cadence(
            ["observation.images.wrist"],
            [
                ("observation.images.wrist", 0, 0.0, b"a"),
                ("observation.images.wrist", 0, 0.1, b"a"),
                ("observation.images.wrist", 0, 0.3, b"b"),
                ("observation.images.wrist", 0, 0.4, b"c"),
            ],
        )
        camera = report["cameras"]["wrist"]
        self.assertAlmostEqual(camera["exact_adjacent_duplicate_percentage"], 33.3333333)
        self.assertEqual(camera["exact_adjacent_duplicate_count"], 1)
        self.assertAlmostEqual(camera["decoded_distinct_fps"], 5.0)
        self.assertIn("source_freshness_unavailable_reason", report)

    def test_camera_cadence_excludes_episode_boundaries_and_handles_timestamp_resets(self):
        report = self._cadence(
            ["observation.images.wrist"],
            [
                ("observation.images.wrist", 0, 0.0, b"a"),
                ("observation.images.wrist", 0, 0.1, b"b"),
                ("observation.images.wrist", 1, 0.0, b"b"),
                ("observation.images.wrist", 1, 0.1, b"b"),
            ],
        )
        camera = report["cameras"]["wrist"]
        self.assertEqual(camera["exact_adjacent_duplicate_count"], 1)
        self.assertAlmostEqual(camera["exact_adjacent_duplicate_percentage"], 50.0)
        self.assertAlmostEqual(camera["decoded_distinct_fps"], 5.0)

    def test_camera_cadence_averages_available_cameras(self):
        rows = []
        for timestamp, identity in ((0.0, b"a"), (0.1, b"b"), (0.2, b"c")):
            rows.append(("observation.images.wrist", 0, timestamp, identity))
        for timestamp, identity in ((0.0, b"a"), (0.1, b"a"), (0.2, b"b")):
            rows.append(("observation.images.workspace", 0, timestamp, identity))
        report = self._cadence(
            ["observation.images.wrist", "observation.images.workspace"], rows
        )
        self.assertEqual(report["status"], "available")
        self.assertAlmostEqual(report["average_decoded_distinct_fps"], 7.5)
        self.assertAlmostEqual(report["average_exact_adjacent_duplicate_percentage"], 25.0)
        self.assertEqual(
            report["decoded_distinct_fps_basis"],
            "post_encoding_decoded_visual_identity",
        )
        self.assertEqual(report["cameras_in_average"], 2)

    def test_camera_cadence_is_explicitly_unavailable_without_timestamp_or_identity(self):
        report = self._cadence(
            ["observation.images.wrist"],
            [
                ("observation.images.wrist", 0, None, b"a"),
                ("observation.images.wrist", 0, 0.1, None),
            ],
        )
        camera = report["cameras"]["wrist"]
        self.assertEqual(camera["status"], "unavailable")
        self.assertIsNone(camera["decoded_distinct_fps"])
        self.assertIsNone(report["average_decoded_distinct_fps"])
        self.assertIn("timestamps", camera["unavailable_reason"])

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

    def test_repo_id_prefers_canonical_cache_and_keeps_legacy_fallback(self):
        sentinel = object()
        with tempfile.TemporaryDirectory() as cache_root:
            cache = Path(cache_root)
            canonical = cache / "my_org" / "recording"
            canonical.mkdir(parents=True)
            with mock.patch.object(
                MODULE, "LeRobotDataset", return_value=sentinel
            ) as loader:
                dataset, error = MODULE._load_dataset("my_org/recording", cache)

            self.assertIs(dataset, sentinel)
            self.assertIsNone(error)
            loader.assert_called_once_with(
                repo_id="my_org/recording", root=str(canonical)
            )

            canonical.rmdir()
            canonical.parent.rmdir()
            legacy = cache / "local" / "recording"
            legacy.mkdir(parents=True)
            with mock.patch.object(
                MODULE, "LeRobotDataset", return_value=sentinel
            ) as loader:
                dataset, error = MODULE._load_dataset("recording", cache)

            self.assertIs(dataset, sentinel)
            self.assertIsNone(error)
            loader.assert_called_once_with(repo_id="recording", root=str(legacy))

    def test_uncached_repo_id_does_not_treat_cache_directory_as_dataset_root(self):
        sentinel = object()
        with tempfile.TemporaryDirectory() as cache_root:
            with mock.patch.object(
                MODULE, "LeRobotDataset", return_value=sentinel
            ) as loader:
                dataset, error = MODULE._load_dataset(
                    "my_org/not_cached", Path(cache_root)
                )

        self.assertIs(dataset, sentinel)
        self.assertIsNone(error)
        loader.assert_called_once_with(repo_id="my_org/not_cached")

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

    def test_validator_forces_offline_before_any_lerobot_import(self):
        # B9: fusion publishes only on this validator's verdict, and it runs
        # as a separate subprocess, so the same Hub-offline enforcement the
        # fuse helper applies must be set before any LeRobot/huggingface
        # import could silently fetch non-local data.
        source = (PROJECT_ROOT / "scripts" / "validate_dataset.py").read_text(
            encoding="utf-8"
        )
        for variable in ("HF_HUB_OFFLINE", "HF_DATASETS_OFFLINE"):
            self.assertLess(
                source.index(f'os.environ["{variable}"]'),
                source.index("from lerobot"),
                f"{variable} must be enforced before the LeRobot import",
            )

    def test_fusion_structure_accepts_nested_vector_columns(self):
        """The footer's leaf names must not reject LeRobot list columns."""
        class ArrowSchema:
            names = ["action", "observation.state", "episode_index", "task_index"]

        class ParquetSchema:
            # Parquet exposes nested list leaves here, not the logical columns.
            names = [
                "element",
                "element",
                "episode_index",
                "task_index",
            ]

            @staticmethod
            def to_arrow_schema():
                return ArrowSchema()

        class Metadata:
            num_rows = 2
            schema = ParquetSchema()

        parquet = types.ModuleType("pyarrow.parquet")
        parquet.read_metadata = lambda path: Metadata()
        pyarrow = types.ModuleType("pyarrow")
        pyarrow.__path__ = []
        pyarrow.parquet = parquet
        with tempfile.TemporaryDirectory() as root:
            data_file = Path(root) / "data" / "chunk-000" / "file-000.parquet"
            data_file.parent.mkdir(parents=True)
            data_file.write_bytes(b"footer handled by fake metadata")
            dataset = types.SimpleNamespace(
                root=root,
                features={
                    "action": {"shape": [6]},
                    "observation.state": {"shape": [6]},
                },
            )
            report = MODULE.ValidationReport()
            report.dataset_info["info"] = {"total_frames": 2}
            with mock.patch.dict(
                sys.modules, {"pyarrow": pyarrow, "pyarrow.parquet": parquet}
            ):
                MODULE.validate_fusion_structure(dataset, report)

        self.assertFalse(report.has_errors)


if __name__ == "__main__":
    unittest.main()

import json
import os
import hashlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

from launcher.dataset_fusion import (
    DatasetFusionController,
    FusionRequest,
    summarize_fusion_source,
)
from launcher.policy_runtime import extract_dataset_task, extract_dataset_tasks


class _ImmediateThread:
    def __init__(self, *, target, args, daemon):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class _Process:
    def __init__(self, argv):
        self.argv = argv
        self.returncode = 0

    def communicate(self, timeout):
        if self.argv and self.argv[0] == "validate":
            return (
                "__VALIDATION_JSON_START__\n"
                + json.dumps({"passed": True, "dataset_info": {"num_frames": 1}, "lerobot_frames_ok": 1, "lerobot_frames_fail": 0})
                + "\n__VALIDATION_JSON_END__",
                None,
            )
        if "--output" in self.argv:
            output = Path(self.argv[self.argv.index("--output") + 1])
            (output / "meta").mkdir(parents=True)
            (output / "meta" / "info.json").write_text(
                json.dumps({"total_episodes": 2}), encoding="utf-8"
            )
            (output / "meta" / "telerobot_fusion.json").write_text(
                json.dumps({"type": "telerobot_dataset_fusion"}), encoding="utf-8"
            )
        return "__DATASET_FUSION_JSON_START__\n{}\n__DATASET_FUSION_JSON_END__", None

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9


class _FailingProcess(_Process):
    def communicate(self, timeout):
        return "schema mismatch from helper", None

    def __init__(self, argv):
        super().__init__(argv)
        self.returncode = 2


class DatasetFusionTests(unittest.TestCase):
    def _source(self, root, name, task="pick cube", episodes=2):
        path = Path(root) / "recorded" / name
        (path / "meta").mkdir(parents=True)
        (path / "data" / "chunk-000").mkdir(parents=True)
        (path / "meta" / "info.json").write_text(
            json.dumps({"total_episodes": episodes, "fps": 30, "robot_type": "arm"}),
            encoding="utf-8",
        )
        (path / "meta" / "tasks.jsonl").write_text(
            json.dumps({"task_index": 0, "task": task}) + "\n", encoding="utf-8"
        )
        return path

    def test_canonical_task_reader_distinguishes_multi_task(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._source(directory, "one")
            (path / "meta" / "tasks.jsonl").write_text(
                '\n'.join(json.dumps({"task_index": i, "task": task}) for i, task in enumerate(("pick", "place"))) + "\n",
                encoding="utf-8",
            )
            info = json.loads((path / "meta" / "info.json").read_text())
            self.assertEqual(extract_dataset_tasks(info, path), ("pick", "place"))
            self.assertIsNone(extract_dataset_task(info, path))

    def test_fusion_request_rejects_duplicate_and_external_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one = self._source(root, "one")
            request = FusionRequest((one, one), "combined")
            with self.assertRaises(ValueError):
                request.normalized()
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [],
                thread_factory=_ImmediateThread,
            )
            self.assertFalse(controller.start(request))

    def test_controller_publishes_only_after_both_helpers_succeed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            calls = []
            def command(request, output):
                calls.append(("fuse", output))
                return ["fusion", "--output", str(output)]
            def validate(output):
                calls.append(("validate", output))
                return ["validate"]
            events = []
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=command,
                validation_command=validate,
                process_factory=lambda argv, **_kwargs: _Process(argv),
                thread_factory=_ImmediateThread,
                event_sink=events.append,
            )
            self.assertTrue(controller.start(FusionRequest((one, two), "combined")))
            output = root / "recorded" / "combined"
            self.assertEqual(controller.snapshot().status, "succeeded")
            self.assertTrue((output / "meta" / "info.json").is_file())
            self.assertEqual([kind for kind, _ in calls], ["fuse", "validate"])
            self.assertEqual(events[-1]["type"], "dataset_fusion_finished")

    def test_source_summary_exposes_canonical_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._source(directory, "one", task="place cube", episodes=3)
            self.assertEqual(summarize_fusion_source(path)["tasks"], ["place cube"])

    def test_output_collision_and_external_source_report_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            (root / "recorded" / "combined").mkdir()
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
            )
            self.assertFalse(controller.start(FusionRequest((one, two), "combined")))
            self.assertIn("already exists", controller.snapshot().error)
            external = root / "external"
            external.mkdir()
            self.assertFalse(controller.start(FusionRequest((one, external), "new")))
            self.assertIn("local library", controller.snapshot().error)

    def test_start_rejects_insufficient_staging_space_before_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
            )
            with patch("launcher.dataset_fusion.shutil.disk_usage") as usage:
                usage.return_value.free = 1
                self.assertFalse(controller.start(FusionRequest((one, two), "space")))
            self.assertIn("insufficient disk space", controller.snapshot().error)

    def test_failed_helper_does_not_publish_or_leave_visible_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: ["fusion", "--output", str(output)],
                validation_command=lambda output: ["validate", str(output)],
                process_factory=lambda argv, **_kwargs: _FailingProcess(argv),
                thread_factory=_ImmediateThread,
            )
            self.assertTrue(controller.start(FusionRequest((one, two), "failed")))
            self.assertEqual(controller.snapshot().status, "failed")
            self.assertFalse((root / "recorded" / "failed").exists())
            self.assertIn("schema mismatch", controller.snapshot().error)

    def test_source_change_during_helper_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")

            def factory(argv, **_kwargs):
                process = _Process(argv)
                if "--output" in argv:
                    original = one / "meta" / "info.json"
                    def communicate(timeout):
                        original.write_text(original.read_text() + " ", encoding="utf-8")
                        return _Process.communicate(process, timeout)
                    process.communicate = communicate
                return process

            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: ["fusion", "--output", str(output)],
                validation_command=lambda output: ["validate", str(output)],
                process_factory=factory, thread_factory=_ImmediateThread,
            )
            self.assertTrue(controller.start(FusionRequest((one, two), "changed")))
            self.assertEqual(controller.snapshot().status, "failed")
            self.assertIn("changed during fusion", controller.snapshot().error)

    def test_real_helper_cancel_proves_no_late_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            code = (
                "import pathlib,time,sys; out=pathlib.Path(sys.argv[1]); time.sleep(2); "
                "(out/'meta').mkdir(parents=True); (out/'meta'/'info.json').write_text('{}'); "
                "(out/'meta'/'telerobot_fusion.json').write_text('{}')"
            )
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: [sys.executable, "-c", code, str(output)],
                validation_command=lambda output: [sys.executable, "-c", "pass"],
            )
            self.assertTrue(controller.start(FusionRequest((one, two), "cancelled")))
            time.sleep(0.15)
            self.assertTrue(controller.cancel())
            time.sleep(0.5)
            self.assertIn(controller.snapshot().status, {"cancelled", "failed"})
            self.assertFalse((root / "recorded" / "cancelled").exists())
            time.sleep(2.1)
            self.assertFalse((root / "recorded" / "cancelled").exists())

    @unittest.skipUnless(os.name == "posix", "Owned Linux helper uses POSIX process groups")
    def test_owned_wsl_wrapper_kills_child_group_before_acknowledging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker, late_file = root / "cancel", root / "late-output"
            child_code = (
                "import pathlib,time,sys; time.sleep(2); "
                "pathlib.Path(sys.argv[1]).write_text('late')"
            )
            wrapper = Path(__file__).parents[1] / "scripts" / "run_owned_subprocess.py"
            process = subprocess.Popen(
                [sys.executable, str(wrapper), "--cancel-file", str(marker), "--", sys.executable, "-c", child_code, str(late_file)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            time.sleep(0.2)
            marker.write_text("cancel\n", encoding="ascii")
            output, _ = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 143, output)
            self.assertIn("__OWNED_SUBPROCESS_EXITED__", output)
            time.sleep(2.1)
            self.assertFalse(late_file.exists())

    def test_real_lerobot_all_and_equalized_fusion_round_trip(self):
        try:
            import numpy as np
            from lerobot.datasets.lerobot_dataset import LeRobotDataset
            import pyarrow.parquet as pq
        except ImportError:
            self.skipTest("LeRobot/pyarrow runtime unavailable")
        from scripts.fuse_datasets import fuse

        features = {
            "action": {"dtype": "float32", "shape": [6], "names": [f"joint_{i}" for i in range(6)]},
            "observation.state": {"dtype": "float32", "shape": [6], "names": [f"joint_{i}" for i in range(6)]},
            "observation.images.workspace": {"dtype": "image", "shape": [3, 8, 8]},
            "observation.images.wrist": {"dtype": "image", "shape": [3, 8, 8]},
        }

        def make_dataset(root, name, task, episode_count):
            path = Path(root) / name
            dataset = LeRobotDataset.create(
                repo_id=name, root=path, fps=10, robot_type="test-arm",
                features=features, use_videos=False,
            )
            for episode in range(episode_count):
                for frame in range(2):
                    value = np.full((6,), episode + frame, dtype=np.float32)
                    image = np.full((3, 8, 8), episode + frame, dtype=np.uint8)
                    dataset.add_frame({
                        "action": value, "observation.state": value,
                        "observation.images.workspace": image,
                        "observation.images.wrist": image,
                        "task": task,
                    })
                dataset.save_episode()
            dataset.finalize()
            return path

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            one = make_dataset(base, "one", "pick cube", 2)
            two = make_dataset(base, "two", "place cube", 1)
            def digest(path):
                digest = hashlib.sha256()
                for item in sorted(path.rglob("*")):
                    if item.is_file():
                        digest.update(item.relative_to(path).as_posix().encode())
                        digest.update(item.read_bytes())
                return digest.digest()
            source_digests = (digest(one), digest(two))
            all_output = base / "all"
            all_manifest = fuse([one, two], all_output, "combined_all", "all", 0)
            equal_output = base / "equal"
            equal_manifest = fuse([one, two], equal_output, "combined_equal", "equalized", 0)
            self.assertEqual(all_manifest["total_episodes"], 3)
            self.assertEqual(equal_manifest["total_episodes"], 2)
            self.assertEqual(equal_manifest["tasks"], ["pick cube", "place cube"])
            self.assertEqual([item["included_episodes"] for item in equal_manifest["sources"]], [1, 1])
            for output, expected in ((all_output, 3), (equal_output, 2)):
                info = json.loads((output / "meta" / "info.json").read_text(encoding="utf-8"))
                self.assertEqual(info["total_episodes"], expected)
                rows = sum(
                    pq.read_table(path, columns=["task_index"]).num_rows
                    for path in output.joinpath("data").glob("chunk-*/file-*.parquet")
                )
                self.assertEqual(rows, info["total_frames"])
                LeRobotDataset(repo_id=output.name, root=output)
                validation = subprocess.run(
                    [sys.executable, "scripts/validate_dataset.py", str(output), "--json"],
                    check=False, capture_output=True, text=True,
                )
                self.assertEqual(validation.returncode, 0, validation.stdout + validation.stderr)
            self.assertEqual((digest(one), digest(two)), source_digests)


if __name__ == "__main__":
    unittest.main()

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.dataset_validation_controller import DatasetValidationController  # noqa: E402


class _ImmediateThread:
    def __init__(self, *, target, args, daemon):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class _Process:
    def __init__(self, payload, marker):
        self.returncode = 0
        self.payload = payload
        self.marker = marker
        self.killed = False

    def communicate(self, timeout):
        start, end = self.marker
        return f"{start}\n{json.dumps(self.payload)}\n{end}\n", None

    def poll(self):
        return None if not self.killed else -9

    def kill(self):
        self.killed = True


class DatasetValidationControllerTests(unittest.TestCase):
    def test_quick_summary_is_compact_and_details_keep_the_task(self):
        from launcher.dataset_validation import format_quick_dataset_summary
        base = {"episodes_total": 1, "total_frames": 2, "fps": 30, "action_dim": 6, "state_dim": 6, "data_folder": True, "passed": True, "cameras": [{"key": "workspace"}]}
        short = format_quick_dataset_summary({**base, "task_instruction": "  Pick   up the cube  "})
        self.assertIn("📦 Episodes: 1", short)
        self.assertIn("📷 Cameras: workspace", short)
        self.assertIn("✅ Status: PASS", short)
        self.assertNotIn("Task", short)
        long = format_quick_dataset_summary({**base, "task_instruction": "one two three four five six seven eight nine ten eleven"})
        self.assertEqual(short.count("\n"), 2)
        self.assertEqual(long.count("\n"), 2)

    def test_structured_details_keep_task_pose_and_camera_evidence(self):
        from launcher.dataset_validation import build_validation_details

        model = build_validation_details(
            {
                "passed": True,
                "episodes_total": 3,
                "total_frames": 90,
                "fps": 30,
                "action_dim": 6,
                "state_dim": 6,
                "cameras": [{"key": "workspace"}, {"key": "right_wrist"}],
                "tasks": ["Move the blue cube carefully into the basket on the right."],
                "inference_start_pose": {
                    "joint_names": ["shoulder_pan.pos", "wrist_roll.pos"],
                    "target": [1.25, -0.5],
                },
                "camera_cadence": {
                    "cameras": {
                        "workspace": {"decoded_distinct_fps": 29.8, "exact_adjacent_duplicate_percentage": 0.2},
                    },
                    "average_decoded_distinct_fps": 29.8,
                    "average_exact_adjacent_duplicate_percentage": 0.2,
                    "source_freshness_unavailable_reason": "not persisted",
                },
            }
        )
        self.assertEqual(model["tasks"], ["Move the blue cube carefully into the basket on the right."])
        self.assertEqual(model["starting_pose"], [
            {"label": "Shoulder Pan", "value": "1.25"},
            {"label": "Wrist Roll", "value": "-0.50"},
        ])
        self.assertEqual(model["camera_evidence"][0]["name"], "workspace")
        self.assertEqual(model["camera_summary"]["average_decoded_distinct_fps"], 29.8)

    def test_fused_details_keep_canonical_tasks_once_and_contributed_counts(self):
        from launcher.dataset_validation import build_validation_details

        model = build_validation_details({
            "passed": True,
            "tasks": ["Move the blue cube into the basket."],
            "fusion": {
                "type": "telerobot_dataset_fusion",
                "sources": [
                    {"name": "source-a", "source_episodes": 10, "included_episodes": 4, "tasks": ["Move the blue cube into the basket."]},
                    {"name": "source-b", "source_episodes": 15, "selected_episode_indices": [0, 1, 2], "tasks": ["Move the blue cube into the basket."]},
                ],
            },
        })
        self.assertEqual(model["tasks"], ["Move the blue cube into the basket."])
        self.assertEqual(model["fusion"]["sources"], [
            {"name": "source-a", "included_episodes": 4},
            {"name": "source-b", "included_episodes": 3},
        ])
        self.assertTrue(all("tasks" not in source for source in model["fusion"]["sources"]))
    def _dataset(self, root, task=None):
        path = Path(root) / "dataset"
        (path / "meta").mkdir(parents=True)
        (path / "data").mkdir()
        info = {
            "total_episodes": 2, "total_frames": 60, "fps": 30,
            "features": {
                "action": {"shape": [6]}, "observation.state": {"shape": [6]},
                "observation.images.workspace": {},
                "observation.images.right_wrist": {},
            },
        }
        if task is not None:
            info["single_task"] = task
        (path / "meta" / "info.json").write_text(json.dumps(info), encoding="utf-8")
        return path

    def test_visible_summary_truncates_task_and_keeps_it_last(self):
        from launcher.dataset_validation import summarize_dataset_validation

        summary = {
            "passed": True, "episodes_total": 2, "total_frames": 60, "fps": 30,
            "action_dim": 6, "state_dim": 6, "cameras": [{"key": "workspace"}],
            "task_instruction": "one\ttwo\nthree   four five six seven\teight nine ten eleven twelve",
        }
        audit = {
            "finite_failures": 0,
            "inference_start_pose": {
                "joint_names": ["a.pos", "b.pos", "c.pos", "d.pos", "e.pos", "f.pos"],
                "target": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
            },
        }
        lines = summarize_dataset_validation(summary, audit).splitlines()
        task_lines = [line for line in lines if line.startswith("📝 Task:")]
        self.assertEqual(task_lines, ["📝 Task: one two three four five six seven eight nine ten eleven twelve"])
        camera_index = next(i for i, line in enumerate(lines) if line.startswith("📷 Cameras:"))
        pose_index = next(i for i, line in enumerate(lines) if line.startswith("🎯"))
        task_index = next(i for i, line in enumerate(lines) if line.startswith("📝 Task:"))
        self.assertGreater(task_index, camera_index)
        self.assertGreater(task_index, pose_index)
        self.assertTrue(lines[-1].startswith("📝 Task:"))

    def test_visible_summary_reports_missing_task_as_not_found(self):
        from launcher.dataset_validation import summarize_dataset_validation

        base = {
            "passed": True, "episodes_total": 1, "total_frames": 2, "fps": 30,
            "action_dim": 6, "state_dim": 6, "cameras": [],
        }
        for summary in (base, {**base, "task_instruction": None}, {**base, "task_instruction": "   "}):
            with self.subTest(summary=summary):
                lines = summarize_dataset_validation(summary, {"finite_failures": 0}).splitlines()
                self.assertEqual(lines[-1], "📝 Task: not found")

    def test_snapshot_lines_show_truncated_task_while_stored_instruction_stays_full(self):
        task = "pick    up the red cube and place it gently on the shelf nearby"
        with tempfile.TemporaryDirectory() as directory:
            events = []
            process = _Process(
                {"finite_failures": 0},
                ("__MOTION_AUDIT_JSON_START__", "__MOTION_AUDIT_JSON_END__"),
            )
            controller = DatasetValidationController(
                event_sink=events.append, project_root=PROJECT_ROOT,
                wsl_venv_path="/venv", to_wsl_path=str,
                process_factory=lambda *_args, **_kwargs: process,
                thread_factory=_ImmediateThread,
            )
            self.assertTrue(controller.start_quick(self._dataset(directory, task=task)))
            self.assertEqual(events[0]["status"], "succeeded")
            self.assertTrue(controller.apply_event(events[0]))
            snapshot = controller.snapshot().as_dict()
            self.assertEqual(snapshot["status"], "succeeded")
            lines = snapshot["summary"]["lines"]
            self.assertEqual(lines, ["📦 Episodes: 2", "📷 Cameras: workspace, right_wrist", "✅ Status: PASS"])
            details = snapshot["summary"]["details_lines"]
            self.assertIn("📝 Task: pick up the red cube and place it gently on the shelf nearby", details)
            self.assertEqual(snapshot["summary"]["task_instruction"], task)

    def test_quick_validation_remains_running_until_motion_audit_event_is_applied(self):
        with tempfile.TemporaryDirectory() as directory:
            events = []
            process = _Process(
                {"finite_failures": 0},
                ("__MOTION_AUDIT_JSON_START__", "__MOTION_AUDIT_JSON_END__"),
            )
            controller = DatasetValidationController(
                event_sink=events.append, project_root=PROJECT_ROOT,
                wsl_venv_path="/venv", to_wsl_path=str,
                process_factory=lambda *_args, **_kwargs: process,
                thread_factory=_ImmediateThread,
            )
            self.assertTrue(controller.start_quick(self._dataset(directory)))
            self.assertEqual(controller.snapshot().status, "running")
            self.assertEqual(events[0]["status"], "succeeded")
            self.assertTrue(controller.apply_event(events[0]))
            self.assertEqual(controller.snapshot().status, "succeeded")
            self.assertIn("motion_audit", controller.snapshot().summary)

    def test_quick_metadata_failure_skips_motion_process(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._dataset(directory)
            (path / "data").rmdir()
            events = []
            controller = DatasetValidationController(
                event_sink=events.append, project_root=PROJECT_ROOT,
                wsl_venv_path="/venv", to_wsl_path=str,
                process_factory=lambda *_a, **_k: self.fail("audit must not start"),
                thread_factory=_ImmediateThread,
            )
            controller.start_quick(path)
            self.assertEqual(events[0]["status"], "failed")
            controller.apply_event(events[0])
            self.assertIn("data/ folder missing", controller.snapshot().summary["issues"])

    def test_stale_completion_cannot_replace_newer_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            events = []
            controller = DatasetValidationController(
                event_sink=events.append, project_root=PROJECT_ROOT,
                wsl_venv_path="/venv", to_wsl_path=str,
                process_factory=lambda *_a, **_k: _Process(
                    {"finite_failures": 0},
                    ("__MOTION_AUDIT_JSON_START__", "__MOTION_AUDIT_JSON_END__"),
                ), thread_factory=_ImmediateThread,
            )
            controller.start_quick(self._dataset(directory))
            stale = dict(events[0])
            controller.shutdown()
            self.assertFalse(controller.apply_event(stale))
            self.assertEqual(controller.snapshot().status, "idle")

    def test_native_command_builder_replaces_only_process_argv(self):
        with tempfile.TemporaryDirectory() as directory:
            events = []
            commands = []
            process = _Process(
                {"finite_failures": 0},
                ("__MOTION_AUDIT_JSON_START__", "__MOTION_AUDIT_JSON_END__"),
            )

            def process_factory(argv, **_kwargs):
                commands.append(argv)
                return process

            controller = DatasetValidationController(
                event_sink=events.append,
                project_root=PROJECT_ROOT,
                command_builder=lambda mode, path: ["native-python", mode, str(path)],
                process_factory=process_factory,
                thread_factory=_ImmediateThread,
            )
            dataset = self._dataset(directory)
            self.assertTrue(controller.start_quick(dataset))
            self.assertEqual(commands, [["native-python", "quick", str(dataset.resolve())]])
            self.assertEqual(events[0]["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()

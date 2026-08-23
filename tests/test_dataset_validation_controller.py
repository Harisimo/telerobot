import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from dataset_validation_controller import DatasetValidationController  # noqa: E402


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
    def _dataset(self, root):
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
        (path / "meta" / "info.json").write_text(json.dumps(info), encoding="utf-8")
        return path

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

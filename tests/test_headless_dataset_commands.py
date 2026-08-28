import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import module_available, skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if module_available("yaml"):
    from launcher.dataset_workspace import DatasetWorkspaceService  # noqa: E402
    from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor  # noqa: E402


class _Snapshot:
    def __init__(self, status="idle", path=""):
        self.status, self.path = status, path

    def as_dict(self):
        return {
            "status": self.status, "mode": "quick" if self.status != "idle" else "",
            "dataset_id": self.path, "progress": {}, "summary": {}, "error": None,
        }


class _Validation:
    def __init__(self):
        self.current = _Snapshot()
        self.quick = []
        self.deep = []

    @property
    def active(self):
        return self.current.status == "running"

    def snapshot(self):
        return self.current

    def start_quick(self, path):
        self.quick.append(Path(path))
        self.current = _Snapshot("running", str(path))
        return True

    def start_deep(self, path):
        self.deep.append(Path(path))
        self.current = _Snapshot("running", str(path))
        return True

    def cancel_deep(self):
        self.current = _Snapshot("cancelled", self.current.path)
        return True

    def apply_event(self, event):
        return True

    def shutdown(self):
        pass


class _Training:
    def __init__(self):
        self.cleared = 0

    def clear_checkpoint_selection(self):
        self.cleared += 1

    def trained_run_choices(self, _path):
        return {}

    def resume_available(self, _path):
        return False

    def snapshot(self):
        from launcher.training_checkpoint_controller import TrainingCheckpointSnapshot
        return TrainingCheckpointSnapshot()


@skip_unless_modules("yaml", purpose="headless dataset command settings tests")
class HeadlessDatasetCommandTests(unittest.TestCase):
    def _build(self, directory, training=None):
        workspace = DatasetWorkspaceService(Path(directory) / "datasets")
        validation = _Validation()
        supervisor = HeadlessBrowserSupervisor(
            config_path=Path(directory) / "config.yaml",
            launch_server=lambda *_args: True,
            stop_server=lambda _request: None,
            dataset_workspace=workspace,
            dataset_validation=validation,
            training=training,
        )
        return supervisor, workspace, validation

    def _apply(self, supervisor, command_type, payload):
        command_id = command_type + "-1"
        base = {
            "command_id": command_id, "type": command_type,
            "supervisor_instance_id": supervisor.host.state_store.instance_id,
            "payload": payload,
        }
        supervisor.host.submit_command(base)
        supervisor.run_once()
        return supervisor.host.submit_command(base)["result"]

    def test_select_publishes_library_and_starts_quick_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, workspace, validation = self._build(directory)
            selected = workspace.root / "recorded" / "demo"
            selected.mkdir(parents=True)
            result = self._apply(supervisor, "dataset.select", {"path": str(selected)})
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(validation.quick, [selected.resolve()])
            observation = supervisor._build_observation()
            self.assertEqual(observation["dataset"]["path"], str(selected.resolve()))
            self.assertEqual(observation["validation"]["status"], "running")
            self.assertEqual(
                observation["settings"]["desired"]["dataset_library"][0]["name"],
                "demo",
            )

    def test_dataset_selection_is_ai_log_only_and_clears_training_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            training = _Training()
            supervisor, workspace, _validation = self._build(directory, training)
            selected = workspace.root / "recorded" / "demo"
            selected.mkdir(parents=True)
            result = self._apply(supervisor, "dataset.select", {"path": str(selected)})
            self.assertEqual(result["status"], "succeeded")
            control = supervisor.host.log_buffer.read(after=0, limit=100)["entries"]
            ai = supervisor.host.ai_log_buffer.read(after=0, limit=100)["entries"]
            self.assertFalse(any("Selected dataset:" in item["line"] for item in control))
            self.assertTrue(any("Selected dataset:" in item["line"] for item in ai))
            self.assertEqual(training.cleared, 1)

    def test_invalid_selection_is_rejected_without_starting_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _workspace, validation = self._build(directory)
            result = self._apply(
                supervisor, "dataset.select", {"path": str(Path(directory) / "outside")}
            )
            self.assertEqual(result["reason_code"], "dataset_not_in_library")
            self.assertEqual(validation.quick, [])


if __name__ == "__main__":
    unittest.main()

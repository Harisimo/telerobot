import sys
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.training_checkpoint_controller import TrainingCheckpointController  # noqa: E402
from launcher.training_configuration import POLICY_BY_TYPE


class _Process:
    def __init__(self, lines=(), returncode=0):
        self.stdout = self
        self._lines = iter(lines)
        self.returncode = returncode
        self.killed = False

    def readline(self):
        return next(self._lines, "")

    def wait(self):
        return self.returncode

    def poll(self):
        return None if not self.killed else -9

    def kill(self):
        self.killed = True
        self.returncode = -9


class TrainingCheckpointControllerTests(unittest.TestCase):
    def make_controller(
        self, root, *, process=None, exists=None, read_json=None, resolver=None,
        command_builder=None,
    ):
        self.events = []
        return TrainingCheckpointController(
            event_sink=self.events.append, project_wsl="/project", venv_path="/venv",
            output_root="/outputs", to_wsl_path=lambda value: value.replace("C:", "/mnt/c"),
            registry_path=Path(root) / "links.json",
            process_factory=lambda *_args, **_kwargs: process or _Process(),
            checkpoint_file_exists=exists or (lambda _path: False),
            read_json=read_json, checkpoint_resolver=resolver,
            **({"training_command_builder": command_builder} if command_builder else {}),
        )

    @staticmethod
    def config():
        return {"policy": "ACT (Recommended)", "batch_size": "8", "preset": "Quick Test: 200 steps", "resume": False, "output_name": "demo"}

    def test_config_rejects_unsafe_values_and_locks_while_active(self):
        with tempfile.TemporaryDirectory() as root:
            controller = self.make_controller(root)
            invalid = dict(self.config(), output_name="bad name")
            self.assertEqual(controller.configure(invalid).reason_code, "invalid_training_config")
            self.assertTrue(controller.configure(self.config()).accepted)
            controller._snapshot = controller._snapshot.__class__(status="running")
            self.assertEqual(controller.configure(self.config()).reason_code, "training_active")

    def test_config_accepts_stable_policy_type_and_canonicalizes_legacy_label(self):
        with tempfile.TemporaryDirectory() as root:
            controller = self.make_controller(root)
            typed = dict(self.config(), policy="pi0")
            self.assertTrue(controller.configure(typed).accepted)
            self.assertEqual(controller.snapshot().policy_type, "pi0")
            self.assertTrue(controller.configure(self.config()).accepted)
            self.assertEqual(controller.snapshot().policy_type, "act")

    def test_policy_switch_atomically_uses_catalog_defaults_and_interval(self):
        with tempfile.TemporaryDirectory() as root:
            controller = self.make_controller(root)
            self.assertEqual(controller.snapshot().preset, POLICY_BY_TYPE["act"].default_preset)
            self.assertEqual(controller.snapshot().batch_size, str(POLICY_BY_TYPE["act"].default_batch_size))
            self.assertEqual(controller.snapshot().checkpoint_interval, 5_000)
            self.assertTrue(controller.configure(dict(self.config(), policy="diffusion", batch_size="8", preset="ACT Reference: 100,000 steps", checkpoint_interval=7_500)).accepted)
            self.assertEqual(controller.snapshot().preset, POLICY_BY_TYPE["diffusion"].default_preset)
            self.assertEqual(controller.snapshot().batch_size, str(POLICY_BY_TYPE["diffusion"].default_batch_size))
            self.assertTrue(controller.configure(dict(self.config(), policy="act", batch_size="2", preset="Diffusion Reference: 50,000 steps", checkpoint_interval=5_000)).accepted)
            self.assertEqual(controller.snapshot().preset, POLICY_BY_TYPE["act"].default_preset)
            self.assertEqual(controller.snapshot().batch_size, str(POLICY_BY_TYPE["act"].default_batch_size))

    def test_checkpoint_interval_validation(self):
        with tempfile.TemporaryDirectory() as root:
            controller = self.make_controller(root)
            for value in (0, -1, 10_000_001, "5000"):
                self.assertEqual(controller.configure(dict(self.config(), checkpoint_interval=value)).reason_code, "invalid_training_config")

    def test_checkpoint_selection_normalises_and_formats_details(self):
        checkpoint = "/runs/demo/checkpoints/000200"
        files = {f"{checkpoint}/pretrained_model/config.json", f"{checkpoint}/pretrained_model/model.safetensors"}
        def read_json(path):
            if path.endswith("training_step.json"):
                return {"step": 199}
            return {"type": "act", "input_features": {"observation.state": {"shape": [6]}, "observation.images.wrist": {}}, "output_features": {"action": {"shape": [6]}}}
        with tempfile.TemporaryDirectory() as root:
            controller = self.make_controller(root, exists=files.__contains__, read_json=read_json)
            result = controller.select_checkpoint_path(checkpoint + "/pretrained_model")
            self.assertTrue(result.accepted)
            snapshot = controller.snapshot()
            self.assertEqual(snapshot.checkpoint_path, checkpoint)
            self.assertIn("Step: 199", snapshot.checkpoint_details)
            self.assertIn("Cameras: wrist", snapshot.checkpoint_details)

    def test_resume_available_requires_valid_selected_checkpoint_for_dataset(self):
        checkpoint = "/runs/demo/checkpoints/000200"
        files = {f"{checkpoint}/pretrained_model/config.json", f"{checkpoint}/pretrained_model/model.safetensors"}
        def read_json(path):
            return {"type": "act", "input_features": {}, "output_features": {}} if path.endswith("config.json") else {"step": 200}
        with tempfile.TemporaryDirectory() as root:
            registry = Path(root) / "links.json"
            registry.write_text(json.dumps({checkpoint: {"dataset_path": "/datasets/demo"}}), encoding="utf-8")
            controller = self.make_controller(root, exists=files.__contains__, read_json=read_json)
            self.assertFalse(controller.resume_available("/datasets/demo"))
            self.assertTrue(controller.select_trained_run("demo / 000200", "/datasets/demo").accepted)
            self.assertTrue(controller.resume_available("/datasets/demo"))
            self.assertFalse(controller.resume_available("/datasets/other"))

    def test_resume_rejects_checkpoint_registered_to_another_dataset(self):
        checkpoint = "/runs/demo/checkpoints/000200"
        with tempfile.TemporaryDirectory() as root:
            registry = Path(root) / "links.json"
            registry.write_text(json.dumps({checkpoint: {"dataset_path": "/datasets/other"}}), encoding="utf-8")
            controller = self.make_controller(root)
            controller.configure(dict(self.config(), resume=True))
            controller._snapshot = controller.snapshot().__class__(resume=True, checkpoint_path=checkpoint, checkpoint_valid=True)
            result = controller.start(dataset_path="/datasets/demo", dataset_valid=True)
            self.assertEqual(result.reason_code, "resume_checkpoint_not_available_for_dataset")

    def test_vla_checkpoint_is_inspectable_but_rollout_is_marked_gated(self):
        checkpoint = "/runs/smol/checkpoints/000200"
        files = {
            f"{checkpoint}/pretrained_model/config.json",
            f"{checkpoint}/pretrained_model/model.safetensors",
        }

        def read_json(path):
            return {
                "type": "smolvla",
                "input_features": {
                    "observation.state": {"shape": [6]},
                    "observation.images.wrist": {"shape": [3, 512, 512]},
                },
                "output_features": {"action": {"shape": [6]}},
            }

        with tempfile.TemporaryDirectory() as root:
            controller = self.make_controller(
                root, exists=files.__contains__, read_json=read_json
            )
            result = controller.select_checkpoint_path(checkpoint)
            self.assertTrue(result.accepted)
            self.assertIn("Rollout: gated for this policy", controller.snapshot().checkpoint_details)

    def test_training_emits_events_and_completion_remembers_checkpoint(self):
        process = _Process(["step: 200 loss: 0.25 100%| 200/200 [00:00, 3.0step/s]\n"])
        checkpoint = "/outputs/train/demo/checkpoints/000200"
        with tempfile.TemporaryDirectory() as root:
            controller = self.make_controller(root, process=process, resolver=lambda _out, _step: checkpoint)
            self.assertTrue(controller.configure(self.config()).accepted)
            self.assertTrue(controller.start(dataset_path="/datasets/demo", dataset_valid=True).accepted)
            for _ in range(100):
                if any(event["type"] == "training_finished" for event in self.events):
                    break
                time.sleep(0.01)
            for event in self.events:
                controller.apply_event(event)
            snapshot = controller.snapshot()
            self.assertEqual(snapshot.status, "succeeded")
            self.assertEqual(snapshot.step, 200)
            self.assertEqual(snapshot.checkpoint_path, checkpoint)
            self.assertTrue(controller.trained_run_choices("/datasets/demo"))

    def test_catalog_environment_resolver_routes_optional_training_executable(self):
        process = _Process()
        commands = []
        def command_builder(project, train_bin, arguments, log_dir, log_path):
            commands.append((project, train_bin, arguments, log_dir, log_path))
            return [train_bin, *arguments]
        with tempfile.TemporaryDirectory() as root:
            controller = self.make_controller(
                root, process=process, command_builder=command_builder
            )
            controller._environment_resolver = lambda policy: {
                "available": True,
                "message": "installed",
                "python_environment": "/optional/smolvla",
            }
            payload = dict(self.config(), policy="SmolVLA (Pretrained)", batch_size="64", preset="Quick Test: 200 steps")
            self.assertTrue(controller.configure(payload).accepted)
            self.assertTrue(controller.start(
                dataset_path="/datasets/demo", dataset_valid=True,
                dataset_task="pick up the toy",
            ).accepted)
            self.assertEqual(commands[0][1], "/optional/smolvla/bin/lerobot-train")

    def test_stop_terminates_live_process(self):
        process = _Process()
        with tempfile.TemporaryDirectory() as root:
            controller = self.make_controller(root, process=process)
            controller.configure(self.config())
            controller._snapshot = controller._snapshot.__class__(status="running")
            controller._process = process
            self.assertTrue(controller.stop().accepted)
            self.assertTrue(process.killed)
            self.assertTrue(controller.snapshot().stop_requested)

    def test_concurrent_start_admits_only_one_training_run(self):
        barrier = threading.Barrier(2)

        def to_wsl_path(value):
            barrier.wait(timeout=2)
            return value

        with tempfile.TemporaryDirectory() as root:
            controller = TrainingCheckpointController(
                event_sink=lambda _event: None,
                project_wsl="/project", venv_path="/venv", output_root="/outputs",
                to_wsl_path=to_wsl_path, registry_path=Path(root) / "links.json",
                process_factory=lambda *_args, **_kwargs: _Process(),
            )
            self.assertTrue(controller.configure(self.config()).accepted)
            results = []
            threads = [threading.Thread(
                target=lambda: results.append(
                    controller.start(dataset_path="/datasets/demo", dataset_valid=True)
                )
            ) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual(sum(result.accepted for result in results), 1)
            self.assertEqual(
                sum(result.reason_code == "training_active" for result in results), 1
            )

    def test_injected_training_command_preserves_state_machine(self):
        captured = []

        def command_builder(project, train_bin, arguments, log_dir, log_path):
            captured.append((project, train_bin, arguments, log_dir, log_path))
            return ["native-train", *arguments]

        with tempfile.TemporaryDirectory() as root:
            controller = self.make_controller(root, command_builder=command_builder)
            self.assertTrue(controller.configure(self.config()).accepted)
            self.assertTrue(
                controller.start(dataset_path="/datasets/demo", dataset_valid=True).accepted
            )
            for _ in range(100):
                if captured:
                    break
                time.sleep(0.01)
            self.assertTrue(captured)
            self.assertEqual(captured[0][0:2], ("/project", "/venv/bin/lerobot-train"))


if __name__ == "__main__":
    unittest.main()

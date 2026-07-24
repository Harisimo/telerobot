import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "prepare_training_resume.py"
SPEC = importlib.util.spec_from_file_location("prepare_training_resume", SCRIPT_PATH)
resume_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(resume_module)


class TrainingResumeCheckpointTests(unittest.TestCase):
    def make_checkpoint(self, root):
        checkpoint = Path(root) / "checkpoints" / "050000"
        policy_dir = checkpoint / "pretrained_model"
        state_dir = checkpoint / "training_state"
        policy_dir.mkdir(parents=True)
        state_dir.mkdir()
        (policy_dir / "model.safetensors").write_bytes(b"model")
        config = {
            "policy": {"type": "act"},
            "dataset": {"root": "/data/example"},
            "batch_size": 8,
            "eval_freq": 0,
            "use_rabc": False,
        }
        (policy_dir / "train_config.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        for name in resume_module.REQUIRED_TRAINING_STATE_FILES:
            path = state_dir / name
            if name == "training_step.json":
                path.write_text('{"step": 50000}', encoding="utf-8")
            else:
                path.write_bytes(b"state")
        return checkpoint

    def test_inspects_complete_native_resume_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            report = resume_module.inspect_resume_checkpoint(
                self.make_checkpoint(temporary)
            )
        self.assertEqual(report["step"], 50_000)
        self.assertEqual(report["policy_type"], "act")
        self.assertEqual(report["batch_size"], 8)
        self.assertEqual(report["dataset_root"], "/data/example")

    def test_sidecar_migrates_legacy_fields_without_changing_original(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkpoint = self.make_checkpoint(temporary)
            report = resume_module.inspect_resume_checkpoint(checkpoint)
            original = json.loads(
                (checkpoint / "pretrained_model" / "train_config.json").read_text()
            )
            destination = resume_module.write_resume_config(report)
            migrated = json.loads(destination.read_text())
        self.assertIn("eval_freq", original)
        self.assertNotIn("eval_freq", migrated)
        self.assertNotIn("use_rabc", migrated)
        self.assertEqual(migrated["env_eval_freq"], 0)
        self.assertTrue(migrated["resume"])

    def test_rejects_checkpoint_without_optimizer_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkpoint = self.make_checkpoint(temporary)
            (
                checkpoint
                / "training_state"
                / "optimizer_state.safetensors"
            ).unlink()
            with self.assertRaisesRegex(ValueError, "missing native resume state"):
                resume_module.inspect_resume_checkpoint(checkpoint)


if __name__ == "__main__":
    unittest.main()

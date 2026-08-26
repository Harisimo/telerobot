import json
import tempfile
import unittest
from pathlib import Path

from launcher.policy_runtime import evaluate_offline_compatibility, extract_dataset_task
from launcher.training_configuration import (
    POLICY_REGISTRY,
    build_lerobot_training_arguments,
    policy_environment_status,
    resolve_training_configuration,
)


class TrainingConfigurationTests(unittest.TestCase):
    def test_registry_contains_exact_pretrained_vla_entries(self):
        entries = {spec.type: spec for spec in POLICY_REGISTRY}
        self.assertEqual(entries["smolvla"].pretrained_id, "lerobot/smolvla_base")
        self.assertEqual(entries["pi0"].pretrained_id, "lerobot/pi0_base")
        self.assertTrue(entries["smolvla"].requires_task)
        self.assertTrue(entries["pi0"].requires_task)
        self.assertFalse(entries["smolvla"].rollout_supported)
        self.assertFalse(entries["pi0"].rollout_supported)

    def test_pretrained_arguments_are_explicit_and_vla_requires_task(self):
        with self.assertRaisesRegex(ValueError, "vla_task_required"):
            build_lerobot_training_arguments(
                "smolvla", "/dataset", "/output", 64, 200,
            )
        smol = build_lerobot_training_arguments(
            "smolvla", "/dataset", "/output", 64, 200,
            task_instruction="pick up the plush toy",
        )
        pi = build_lerobot_training_arguments(
            "pi0", "/dataset", "/output", 32, 200,
            task_instruction="pick up the plush toy",
        )
        self.assertIn("--policy.path=lerobot/smolvla_base", smol)
        self.assertIn("--policy.pretrained_path=lerobot/pi0_base", pi)
        self.assertIn("--policy.dtype=bfloat16", pi)
        self.assertIn("--policy.compile_model=true", pi)

    def test_act_and_diffusion_arguments_remain_backward_compatible(self):
        act = build_lerobot_training_arguments(
            "act", "/dataset", "/output", 8, 100_000,
        )
        diffusion = build_lerobot_training_arguments(
            "diffusion", "/dataset", "/output", 2, 50_000,
        )
        self.assertIn("--policy.type=act", act)
        self.assertIn("--batch_size=8", act)
        self.assertIn("--steps=100000", act)
        self.assertIn("--policy.type=diffusion", diffusion)
        self.assertIn("--batch_size=2", diffusion)
        self.assertIn("--steps=50000", diffusion)
        self.assertFalse(any("pretrained" in arg or "policy.path" in arg for arg in act))
        self.assertFalse(any("pretrained" in arg or "policy.path" in arg for arg in diffusion))

    def test_environment_check_does_not_import_or_download_weights(self):
        status = policy_environment_status(
            "smolvla", module_checker=lambda name: name != "transformers", cuda_available=True
        )
        self.assertFalse(status["available"])
        self.assertIn("transformers", status["missing_dependencies"])
        cuda_status = policy_environment_status(
            "pi0", module_checker=lambda _name: True, cuda_available=False
        )
        self.assertFalse(cuda_status["available"])
        self.assertIn("CUDA", cuda_status["missing_dependencies"])

    def test_resolution_uses_policy_specific_defaults(self):
        self.assertEqual(
            resolve_training_configuration("SmolVLA (Pretrained)", "SmolVLA Reference: 20,000 steps"),
            ("smolvla", 20_000, 64),
        )
        self.assertEqual(
            resolve_training_configuration("Pi0 (Pretrained)", "Pi0 Reference: 3,000 steps"),
            ("pi0", 3_000, 32),
        )

    def test_task_extraction_supports_info_and_tasks_jsonl(self):
        self.assertEqual(extract_dataset_task({"single_task": "  pick plush  "}), "pick plush")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "meta").mkdir()
            (root / "meta" / "tasks.jsonl").write_text(
                json.dumps({"task": "place the cup"}) + "\n", encoding="utf-8"
            )
            self.assertEqual(extract_dataset_task({}, root), "place the cup")

    def test_vla_compatibility_requires_task_metadata(self):
        config = {
            "type": "pi0",
            "input_features": {"observation.images.wrist": {"shape": [3, 16, 16]}},
            "output_features": {"action": {"shape": [6]}},
        }
        dataset = {
            "features": {"observation.images.wrist": {"shape": [3, 16, 16]}, "action": {"shape": [6]}},
        }
        compatible, message, _mapping = evaluate_offline_compatibility(config, dataset)
        self.assertFalse(compatible)
        self.assertIn("Task instruction", message)


if __name__ == "__main__":
    unittest.main()

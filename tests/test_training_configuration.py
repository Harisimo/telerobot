import argparse
import json
import tempfile
import unittest
from pathlib import Path

from launcher.policy_runtime import evaluate_offline_compatibility, extract_dataset_task
from launcher.supervisor_state import SupervisorStateStore
from launcher.training_configuration import (
    GENERAL_TRAINING_PRESETS,
    POLICY_REGISTRY,
    TRAINING_PRESETS,
    PolicySpec,
    build_lerobot_training_arguments,
    policy_catalog,
    policy_environment_status,
    resolve_training_configuration,
    optional_policy_targets,
)


class TrainingConfigurationTests(unittest.TestCase):
    def test_multitask_dataset_uses_normal_arguments_for_all_policies(self):
        for policy in ("act", "diffusion", "smolvla", "pi0", "pi05", "molmoact2"):
            with self.subTest(policy=policy):
                args = build_lerobot_training_arguments(
                    policy, "/datasets/fused", "/outputs/run", 1, 2,
                    tasks_present=True,
                )
                self.assertIn("--dataset.root=/datasets/fused", args)
                self.assertFalse(any("single_task" in arg or "task_instruction" in arg for arg in args))

    def test_custom_steps_are_positive_and_policy_independent(self):
        self.assertEqual(
            resolve_training_configuration("act", "Custom", "8", 1234),
            ("act", 1234, 8),
        )
        with self.assertRaisesRegex(ValueError, "positive integer"):
            resolve_training_configuration("act", "Custom", "8", 0)
        with self.assertRaisesRegex(ValueError, "positive integer"):
            resolve_training_configuration("act", "Custom", "8", None)
    def test_optional_family_metadata_is_typed_and_reviewed(self):
        entries = {spec.type: spec for spec in POLICY_REGISTRY}
        self.assertIsNone(entries["act"].optional_environment)
        self.assertEqual(entries["smolvla"].optional_environment.family, "smolvla")
        self.assertEqual(entries["pi0"].optional_environment.family, "pi")
        self.assertEqual(entries["pi05"].optional_environment.family, "pi")
        self.assertIs(entries["pi0"].optional_environment, entries["pi05"].optional_environment)
        self.assertEqual(
            entries["pi05"].optional_environment.health_modules,
            (
                "transformers", "scipy",
                "lerobot.policies.pi0.modeling_pi0",
                "lerobot.policies.pi05.modeling_pi05",
            ),
        )
        self.assertEqual(entries["molmoact2"].optional_environment.family, "molmoact2")
        self.assertEqual(
            [target.family for target in optional_policy_targets()],
            ["smolvla", "pi", "molmoact2"],
        )
        self.assertEqual(policy_catalog()[2]["addon_family"], "smolvla")

    def test_base_policy_health_covers_training_and_policy_extras(self):
        entries = {spec.type: spec for spec in POLICY_REGISTRY}
        required_training = {
            "lerobot", "torch", "datasets", "pandas", "pyarrow", "av",
            "jsonlines", "wandb", "accelerate",
        }
        self.assertTrue(required_training.issubset(entries["act"].dependencies))
        self.assertTrue(required_training.issubset(entries["diffusion"].dependencies))
        self.assertIn("diffusers", entries["diffusion"].dependencies)

    def test_public_policy_metadata_survives_supervisor_secret_filtering(self):
        store = SupervisorStateStore(instance_id="policy-test")
        desired = {
            "training_config": {"policy_catalog": policy_catalog()},
            "policy_addons": {
                "smolvla": {
                    "family": "smolvla",
                    "status": "not_installed",
                    "message": "Available to install",
                    "progress": 0,
                }
            },
        }
        store.update_section("settings", {"desired": desired})
        self.assertEqual(store.snapshot()["settings"]["desired"], desired)

    def test_registry_contains_exact_pretrained_vla_entries(self):
        entries = {spec.type: spec for spec in POLICY_REGISTRY}
        self.assertEqual(entries["smolvla"].pretrained_id, "lerobot/smolvla_base")
        self.assertEqual(entries["pi0"].pretrained_id, "lerobot/pi0_base")
        self.assertEqual(entries["pi05"].pretrained_id, "lerobot/pi05_base")
        self.assertEqual(entries["molmoact2"].pretrained_id, "lerobot/MolmoAct2-SO100_101-LeRobot")
        self.assertTrue(entries["smolvla"].requires_task)
        self.assertTrue(entries["pi0"].requires_task)
        self.assertTrue(entries["pi05"].requires_task)
        self.assertTrue(entries["molmoact2"].requires_task)
        self.assertFalse(entries["smolvla"].rollout_supported)
        self.assertFalse(entries["pi0"].rollout_supported)
        self.assertFalse(entries["pi05"].rollout_supported)
        self.assertFalse(entries["molmoact2"].rollout_supported)
        self.assertEqual(
            entries["molmoact2"].optional_environment.health_modules,
            (
                "transformers", "scipy", "peft",
                "lerobot.policies.molmoact2.modeling_molmoact2",
            ),
        )

    def test_catalog_preserves_all_legacy_values_and_generates_reference_presets(self):
        entries = {spec.type: spec for spec in POLICY_REGISTRY}
        expected = {
            "act": ("ACT Reference: 100,000 steps", 100_000, 8, False, True),
            "diffusion": ("Diffusion Reference: 50,000 steps", 50_000, 2, False, True),
            "smolvla": ("SmolVLA Reference: 20,000 steps", 20_000, 64, True, False),
            "pi0": ("Pi0 Reference: 3,000 steps", 3_000, 32, True, False),
            "pi05": ("Pi0.5 Reference: 3,000 steps", 3_000, 32, True, False),
            "molmoact2": ("MolmoAct2 Reference: 10,000 steps", 10_000, 32, True, False),
        }
        for policy_type, (preset, steps, batch_size, requires_task, rollout) in expected.items():
            spec = entries[policy_type]
            self.assertEqual(spec.default_preset, preset)
            self.assertEqual(TRAINING_PRESETS[preset], steps)
            self.assertEqual(spec.default_batch_size, batch_size)
            self.assertEqual(spec.requires_task, requires_task)
            self.assertEqual(spec.rollout_supported, rollout)
        self.assertEqual([item["type"] for item in policy_catalog()], list(entries))
        self.assertEqual(
            set(policy_catalog()[0]),
            {
                "label", "type", "source", "pretrained_id", "default_batch_size",
                "reference_steps", "reference_preset", "default_preset", "dependency_group",
                "dependencies", "requires_task", "device", "dtype", "warning",
                "rollout_supported", "inference_smoothing_supported", "addon_family",
            },
        )

    def test_general_training_presets_are_exactly_the_four_static_entries(self):
        # The dashboard scopes its dropdown to GENERAL_TRAINING_PRESETS plus the
        # current policy's reference preset; this must stay exactly the four
        # policy-independent entries.
        self.assertEqual(
            list(GENERAL_TRAINING_PRESETS),
            [
                "Quick Test: 200 steps",
                "Short Run: 5,000 steps",
                "Full Training: 50,000 steps",
                "Extended Training: 100,000 steps",
            ],
        )
        # TRAINING_PRESETS still contains the general presets plus every policy
        # reference preset, so stored/legacy presets keep validating.
        self.assertTrue(set(GENERAL_TRAINING_PRESETS).issubset(TRAINING_PRESETS))
        expected = {
            "Quick Test: 200 steps": 200,
            "Short Run: 5,000 steps": 5_000,
            "Full Training: 50,000 steps": 50_000,
            "Extended Training: 100,000 steps": 100_000,
            "ACT Reference: 100,000 steps": 100_000,
            "Diffusion Reference: 50,000 steps": 50_000,
            "SmolVLA Reference: 20,000 steps": 20_000,
            "Pi0 Reference: 3,000 steps": 3_000,
            "Pi0.5 Reference: 3,000 steps": 3_000,
            "MolmoAct2 Reference: 10,000 steps": 10_000,
        }
        self.assertEqual(TRAINING_PRESETS, expected)

    def test_training_override_serialization_supports_catalog_types(self):
        spec = PolicySpec(
            label="Test", type="test", source="type", pretrained_id=None,
            default_batch_size=1, reference_steps=1, reference_preset="Test Reference",
            dependency_group="test", dependencies=(), requires_task=False,
            device="cpu", dtype="float32", warning="", rollout_supported=True,
            training_overrides=(
                ("policy.device", "cpu"), ("policy.dtype", "float32"),
                ("policy.compile_model", True), ("policy.gradient_checkpointing", False),
                ("policy.freeze_vision_encoder", True), ("policy.train_expert_only", False),
            ),
        )
        arguments = build_lerobot_training_arguments(spec, "/dataset", "/output", 1, 1)
        self.assertEqual(
            arguments[4:10], [
                "--policy.device=cpu", "--policy.dtype=float32", "--policy.compile_model=true",
                "--policy.gradient_checkpointing=false", "--policy.freeze_vision_encoder=true",
                "--policy.train_expert_only=false",
            ],
        )

    def test_training_override_validation_rejects_unknown_keys_and_values(self):
        base = dict(
            label="Test", type="test", source="type", pretrained_id=None,
            default_batch_size=1, reference_steps=1, reference_preset="Test Reference",
            dependency_group="test", dependencies=(), requires_task=False,
            device="cpu", dtype="float32", warning="", rollout_supported=True,
        )
        with self.assertRaisesRegex(ValueError, "Unsupported training override key"):
            PolicySpec(**base, training_overrides=(("policy.unknown", "x"),))
        with self.assertRaisesRegex(ValueError, "Unsupported training override value"):
            PolicySpec(**base, training_overrides=(("policy.compile_model", "true"),))
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            PolicySpec(**base, training_overrides=(("policy.dtype", ""),))
        with self.assertRaisesRegex(ValueError, "Duplicate training override key"):
            PolicySpec(**base, training_overrides=(("policy.device", "cpu"), ("policy.device", "cuda")))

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
        pi05 = build_lerobot_training_arguments(
            "pi05", "/dataset", "/output", 32, 200,
            task_instruction="pick up the plush toy",
        )
        molmo = build_lerobot_training_arguments(
            "molmoact2", "/dataset", "/output", 32, 200,
            task_instruction="pick up the plush toy",
        )
        self.assertIn("--policy.path=lerobot/smolvla_base", smol)
        self.assertIn("--policy.path=lerobot/pi0_base", pi)
        self.assertNotIn("--policy.type=smolvla", smol)
        self.assertNotIn("--policy.type=pi0", pi)
        self.assertNotIn("--policy.pretrained_path=", pi)
        self.assertIn("--policy.dtype=bfloat16", pi)
        self.assertIn("--policy.compile_model=true", pi)
        self.assertIn("--policy.path=lerobot/pi05_base", pi05)
        self.assertIn("--policy.path=lerobot/MolmoAct2-SO100_101-LeRobot", molmo)
        self.assertNotIn("--policy.type=pi05", pi05)
        self.assertNotIn("--policy.type=molmoact2", molmo)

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

    def test_checkpoint_interval_controls_save_frequency(self):
        self.assertIn("--save_freq=5000", build_lerobot_training_arguments("act", "/dataset", "/output", 8, 100_000, checkpoint_interval=5_000))
        self.assertIn("--save_freq=200", build_lerobot_training_arguments("act", "/dataset", "/output", 8, 200, checkpoint_interval=5_000))
        with self.assertRaisesRegex(ValueError, "checkpoint_interval_invalid"):
            build_lerobot_training_arguments("act", "/dataset", "/output", 8, 200, checkpoint_interval=0)

    def test_vla_arguments_match_the_v06_path_parser_shape(self):
        parser = argparse.ArgumentParser()
        parser.add_argument("--policy.type", dest="policy_type")
        parser.add_argument("--policy.path", dest="policy_path")
        parser.add_argument("--policy.pretrained_path", dest="legacy_path")
        parser.add_argument("--policy.push_to_hub", dest="push_to_hub")
        parser.add_argument("--policy.device", dest="device")
        parser.add_argument("--policy.dtype", dest="dtype")
        parser.add_argument("--policy.compile_model", dest="compile_model")
        parser.add_argument("--policy.gradient_checkpointing", dest="gradient_checkpointing")
        parser.add_argument("--policy.freeze_vision_encoder", dest="freeze_vision_encoder")
        parser.add_argument("--policy.train_expert_only", dest="train_expert_only")
        parser.add_argument("--dataset.root", dest="dataset_root")
        parser.add_argument("--dataset.repo_id", dest="dataset_repo_id")
        parser.add_argument("--output_dir", dest="output_dir")
        parser.add_argument("--wandb.enable", dest="wandb_enable")
        parser.add_argument("--batch_size", dest="batch_size")
        parser.add_argument("--steps", dest="steps")
        parser.add_argument("--save_freq", dest="save_freq")
        parser.add_argument("--log_freq", dest="log_freq")
        parser.add_argument("--env_eval_freq", dest="env_eval_freq")
        for policy, expected_path in (
            ("smolvla", "lerobot/smolvla_base"),
            ("pi0", "lerobot/pi0_base"),
            ("pi05", "lerobot/pi05_base"),
            ("molmoact2", "lerobot/MolmoAct2-SO100_101-LeRobot"),
        ):
            arguments = build_lerobot_training_arguments(
                policy, "/dataset", "/output", 2, 200,
                task_instruction="pick up the plush toy",
            )
            parsed, unknown = parser.parse_known_args(arguments)
            self.assertEqual(unknown, [])
            self.assertIsNone(parsed.policy_type)
            self.assertEqual(parsed.policy_path, expected_path)
            self.assertIsNone(parsed.legacy_path)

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
        molmo_status = policy_environment_status(
            "molmoact2", module_checker=lambda name: name != "peft", cuda_available=True
        )
        self.assertFalse(molmo_status["available"])
        self.assertIn("peft", molmo_status["missing_dependencies"])

    def test_resolution_uses_policy_specific_defaults(self):
        self.assertEqual(
            resolve_training_configuration("SmolVLA (Pretrained)", "SmolVLA Reference: 20,000 steps"),
            ("smolvla", 20_000, 64),
        )
        self.assertEqual(
            resolve_training_configuration("Pi0 (Pretrained)", "Pi0 Reference: 3,000 steps"),
            ("pi0", 3_000, 32),
        )
        self.assertEqual(
            resolve_training_configuration("Pi0.5 (Pretrained)", "Pi0.5 Reference: 3,000 steps"),
            ("pi05", 3_000, 32),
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

    def test_task_extraction_rejects_multiple_canonical_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "meta").mkdir()
            (root / "meta" / "tasks.jsonl").write_text(
                json.dumps({"task_index": 0, "task": "pick"}) + "\n"
                + json.dumps({"task_index": 1, "task": "place"}) + "\n",
                encoding="utf-8",
            )
            self.assertIsNone(extract_dataset_task({}, root))
        self.assertIsNone(extract_dataset_task({"tasks": ["pick", "place"]}))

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
        dataset["tasks"] = ["pick cube", "place cube"]
        compatible, message, _mapping = evaluate_offline_compatibility(config, dataset)
        self.assertTrue(compatible, message)


if __name__ == "__main__":
    unittest.main()

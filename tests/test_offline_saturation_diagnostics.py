import importlib.util
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "run_offline_inference",
    PROJECT_ROOT / "scripts" / "run_offline_inference.py",
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class OfflineSaturationDiagnosticsTests(unittest.TestCase):
    def test_percentile_interpolates_small_series(self):
        self.assertEqual(MODULE.percentile([0, 10], 0.5), 5)

    def test_min_max_boundary_predictions_block_saturation_gate(self):
        report = MODULE.build_saturation_diagnostics(
            ["joint_a.pos", "joint_b.pos"],
            raw_predictions=[[-100.0, 10.0], [0.0, 50.0]],
            normalized_predictions=[[-1.0, 0.0], [0.0, 1.1]],
            recorded_actions=[[-100.0, 10.0], [0.0, 25.0]],
            observed_states=[[-90.0, 8.0], [-5.0, 20.0]],
            action_stats={"min": [-100.0, 0.0], "max": [100.0, 50.0]},
            locations=[{"dataset_index": 0}, {"dataset_index": 1}],
            normalization_mode="MIN_MAX",
        )

        self.assertFalse(report["saturation_gate_passed"])
        self.assertEqual(report["arm_hard_saturation_hits"], 2)
        self.assertEqual(report["joints"][0]["boundary"]["hard_sample_count"], 1)
        self.assertEqual(report["joints"][1]["boundary"]["hard_sample_count"], 1)
        self.assertEqual(len(report["events"]), 2)

    def test_report_retains_more_than_ten_events_per_joint(self):
        sample_count = 12
        report = MODULE.build_saturation_diagnostics(
            ["joint_a.pos"],
            raw_predictions=[[11.0] for _ in range(sample_count)],
            normalized_predictions=[[0.0] for _ in range(sample_count)],
            recorded_actions=[[5.0] for _ in range(sample_count)],
            observed_states=[[5.0] for _ in range(sample_count)],
            action_stats={"min": [0.0], "max": [10.0]},
            locations=[{"dataset_index": index} for index in range(sample_count)],
            normalization_mode="MEAN_STD",
        )

        self.assertEqual(len(report["events"]), sample_count)

    def test_candidate_envelope_contains_small_overshoot_offline(self):
        report = MODULE.build_safety_envelope_simulation(
            ["joint_a.pos"],
            raw_predictions=[[11.0]],
            recorded_actions=[[10.0]],
            observed_states=[[9.0]],
            action_stats={"min": [0.0], "max": [10.0]},
            locations=[{"dataset_index": 0}],
        )

        self.assertTrue(report["candidate_gate_passed"])
        self.assertEqual(report["corrected_arm_coordinate_count"], 1)
        self.assertEqual(report["rejected_arm_coordinate_count"], 0)
        self.assertFalse(report["execution_authorized"])
        self.assertEqual(report["events"][0]["corrected_target"], 10.0)

    def test_candidate_envelope_rejects_excessive_correction(self):
        report = MODULE.build_safety_envelope_simulation(
            ["joint_a.pos"],
            raw_predictions=[[20.0]],
            recorded_actions=[[10.0]],
            observed_states=[[9.0]],
            action_stats={"min": [0.0], "max": [10.0]},
            locations=[{"dataset_index": 0}],
        )

        self.assertFalse(report["candidate_gate_passed"])
        self.assertEqual(report["rejected_arm_coordinate_count"], 1)
        self.assertTrue(report["events"][0]["rejected"])

    def test_saved_envelope_bounds_one_live_prediction(self):
        config = MODULE.build_safety_envelope_simulation(
            ["joint_a.pos"],
            raw_predictions=[[11.0]],
            recorded_actions=[[10.0]],
            observed_states=[[9.0]],
            action_stats={"min": [0.0], "max": [10.0]},
            locations=[{"dataset_index": 0}],
        )

        result = MODULE.apply_saved_safety_envelope(
            ["joint_a.pos"], [11.0], [9.0], config
        )

        self.assertTrue(result["passed"])
        self.assertEqual(result["bounded_action"], [10.0])
        self.assertEqual(result["corrected_coordinate_count"], 1)
        self.assertFalse(result["execution_authorized"])

    def test_supervised_single_step_is_six_joint_capped_and_unapproved(self):
        raw_targets = [3.0, -3.0, 0.5, -0.5, 0.0, 5.0]
        envelope = {
            "passed": True,
            "joints": [
                {
                    "joint": name,
                    "observed_state": 0.0,
                    "prediction_raw": raw,
                    "bounded_target": raw,
                    "allowed_min": -10.0,
                    "allowed_max": 10.0,
                }
                for name, raw in zip(MODULE.DEFAULT_JOINT_NAMES, raw_targets)
            ],
        }

        result = MODULE.prepare_supervised_single_step(envelope)

        self.assertTrue(result["ready"])
        self.assertTrue(result["preparation_only"])
        self.assertFalse(result["execution_authorized"])
        self.assertEqual(list(result["command"]), MODULE.DEFAULT_JOINT_NAMES)
        self.assertTrue(all(key.endswith(".pos") for key in result["command"]))
        self.assertEqual(
            list(result["command"].values()), [1.0, -1.0, 0.5, -0.5, 0.0, 2.0]
        )

    def test_supervised_single_step_blocks_target_outside_envelope(self):
        envelope = {
            "passed": True,
            "joints": [
                {
                    "joint": name,
                    "observed_state": -5.0 if index == 0 else 0.0,
                    "prediction_raw": 0.0,
                    "bounded_target": 0.0,
                    "allowed_min": 0.0 if index == 0 else -10.0,
                    "allowed_max": 10.0,
                }
                for index, name in enumerate(MODULE.DEFAULT_JOINT_NAMES)
            ],
        }

        result = MODULE.prepare_supervised_single_step(envelope)

        self.assertFalse(result["ready"])
        self.assertIsNone(result["command"])
        self.assertFalse(result["execution_authorized"])
        self.assertIn("outside envelope", " ".join(result["issues"]))


if __name__ == "__main__":
    unittest.main()

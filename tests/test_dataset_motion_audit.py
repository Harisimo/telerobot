import importlib.util
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "audit_dataset_motion",
    PROJECT_ROOT / "scripts" / "audit_dataset_motion.py",
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class DatasetMotionAuditTests(unittest.TestCase):
    def test_percentile_interpolates(self):
        self.assertEqual(MODULE.percentile([0.0, 10.0], 0.5), 5.0)

    def test_quality_flags_are_episode_specific(self):
        info = {
            "fps": 30,
            "features": {"action": {"names": ["arm.pos", "gripper.pos"]}},
        }
        rows = []
        for episode, arm_values in ((0, [0.0, 1.0, 2.0]), (1, [0.0, 20.0, 20.0])):
            for frame, arm in enumerate(arm_values):
                rows.append(
                    {
                        "action": [arm, 0.0],
                        "observation.state": [0.0, 0.0],
                        "timestamp": frame / 30,
                        "frame_index": frame,
                        "episode_index": episode,
                        "index": len(rows),
                    }
                )
        report = MODULE.build_motion_audit(info, rows)
        self.assertNotIn("abrupt_arm_action", report["episodes"][0]["flags"])
        self.assertIn("abrupt_arm_action", report["episodes"][1]["flags"])
        self.assertFalse(report["automatic_episode_deletion_recommended"])
        self.assertEqual(
            report["inference_start_pose"]["target"],
            [0.0, 0.0],
        )

    def test_gripper_step_is_informational_not_arm_failure(self):
        info = {
            "fps": 30,
            "features": {"action": {"names": ["arm.pos", "gripper.pos"]}},
        }
        rows = [
            {
                "action": [0.0, gripper],
                "observation.state": [0.0, 0.0],
                "timestamp": frame / 30,
                "frame_index": frame,
                "episode_index": 0,
                "index": frame,
            }
            for frame, gripper in enumerate([0.0, 30.0, 30.0])
        ]
        report = MODULE.build_motion_audit(info, rows)
        self.assertNotIn("abrupt_arm_action", report["episodes"][0]["flags"])
        self.assertIn("large_gripper_steps", report["episodes"][0]["informational_flags"])
        self.assertEqual(report["episodes_requiring_review"], [])

    def test_start_target_is_an_actual_recorded_first_state(self):
        info = {
            "fps": 30,
            "features": {"action": {"names": ["arm.pos", "gripper.pos"]}},
        }
        starts = ([0.0, 10.0], [10.0, 0.0])
        rows = [
            {
                "action": list(start),
                "observation.state": list(start),
                "timestamp": 0.0,
                "frame_index": 0,
                "episode_index": episode,
                "index": episode,
            }
            for episode, start in enumerate(starts)
        ]

        pose = MODULE.build_motion_audit(info, rows)["inference_start_pose"]

        self.assertEqual(pose["component_median"], [5.0, 5.0])
        self.assertIn(pose["target"], [list(start) for start in starts])


if __name__ == "__main__":
    unittest.main()

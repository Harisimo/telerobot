import importlib.util
import math
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "audit_dataset_motion",
    PROJECT_ROOT / "scripts" / "audit_dataset_motion.py",
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def row(episode, frame, state, action=None):
    return {
        "action": list(state if action is None else action),
        "observation.state": list(state),
        "frame_index": frame,
        "episode_index": episode,
    }


class DatasetMotionAuditTests(unittest.TestCase):
    def setUp(self):
        self.info = {
            "fps": 30,
            "features": {"action": {"names": ["arm.pos", "gripper.pos"]}},
        }

    def test_percentile_interpolates(self):
        self.assertEqual(MODULE.percentile([0.0, 10.0], 0.5), 5.0)

    def test_start_target_is_an_actual_recorded_first_state(self):
        starts = ([0.0, 10.0], [10.0, 0.0])
        rows = [row(episode, 0, start) for episode, start in enumerate(starts)]

        pose = MODULE.build_motion_audit(self.info, rows)["inference_start_pose"]

        self.assertEqual(pose["component_median"], [5.0, 5.0])
        self.assertIn(pose["target"], [list(start) for start in starts])

    def test_nonfinite_rows_fail_without_becoming_a_start_target(self):
        rows = [
            row(0, 0, [math.nan, 0.0]),
            row(1, 0, [2.0, 3.0]),
            row(1, 1, [2.1, 3.1], action=[math.inf, 3.1]),
        ]

        report = MODULE.build_motion_audit(self.info, rows)

        self.assertEqual(report["finite_failures"], 2)
        self.assertEqual(report["inference_start_pose"]["target"], [2.0, 3.0])
        self.assertEqual(report["inference_start_pose"]["source_episode"], 1)

    def test_empty_or_wrong_dimension_data_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "no recorded frames"):
            MODULE.build_motion_audit(self.info, [])
        with self.assertRaisesRegex(RuntimeError, "Action dimensions"):
            MODULE.build_motion_audit(self.info, [row(0, 0, [1.0, 2.0], [1.0])])
        with self.assertRaisesRegex(RuntimeError, "State dimensions"):
            MODULE.build_motion_audit(
                self.info,
                [
                    {
                        "action": [1.0, 2.0],
                        "observation.state": [1.0],
                        "frame_index": 0,
                        "episode_index": 0,
                    }
                ],
            )

    def test_report_explicitly_remains_read_only(self):
        report = MODULE.build_motion_audit(self.info, [row(0, 0, [1.0, 2.0])])
        self.assertTrue(report["read_only"])
        self.assertFalse(report["hardware_accessed"])


if __name__ == "__main__":
    unittest.main()

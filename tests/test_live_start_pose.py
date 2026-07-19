import importlib.util
import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location(
    "run_live_inference",
    PROJECT_ROOT / "scripts" / "run_live_inference.py",
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class LiveStartPoseTests(unittest.TestCase):
    def setUp(self):
        self.pose = {
            "method": "median_first_observation_state",
            "episode_count": 50,
            "joint_names": [f"joint_{index}.pos" for index in range(6)],
            "target": [0.0, -100.0, 94.0, 67.0, 0.0, 0.5],
            "q05": [-0.5, -101.0, 93.0, 66.0, -0.5, 0.0],
            "q95": [0.5, -99.0, 95.0, 68.0, 0.5, 1.0],
        }

    def test_accepts_pose_inside_recorded_region(self):
        result = MODULE.evaluate_start_pose(
            [0.0, -100.8, 93.8, 66.5, -1.0, 0.4], self.pose
        )
        self.assertTrue(result["passed"])

    def test_blocks_arm_outside_recorded_region(self):
        result = MODULE.evaluate_start_pose(
            [0.0, -110.0, 93.8, 66.5, 0.0, 0.4], self.pose
        )
        self.assertFalse(result["passed"])
        self.assertFalse(result["joints"][1]["matched"])


if __name__ == "__main__":
    unittest.main()

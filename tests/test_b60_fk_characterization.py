"""Focused regression checks for the offline B6.0 FK characterization."""

from __future__ import annotations

import importlib.util
import math
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


HELPER_PATH = Path(__file__).parents[1] / "scripts" / "research" / "b6_fk_characterization.py"
SPEC = importlib.util.spec_from_file_location("b6_fk_characterization", HELPER_PATH)
assert SPEC and SPEC.loader
b60 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(b60)


class _FakeState:
    def __init__(self):
        self.q = [0.0] * 13


class _FakeRobot:
    """Minimal FK stand-in used only to catch absolute-vs-relative regressions."""

    def __init__(self):
        self.state = _FakeState()

    def update_kinematics(self):
        pass

    def get_T_world_frame(self, frame_name):
        self.last_frame_name = frame_name
        angle = self.state.q[10]  # free flyer (7) + wrist_flex (index 3)
        transform = [[1.0, 0.0, 0.0, angle], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 0.0, 1.0]]
        return transform


class B60FkCharacterizationTests(unittest.TestCase):
    def test_sweep_is_delta_from_baseline(self):
        robot = _FakeRobot()
        base = (0.0, 0.0, 0.0, -0.35, 0.0)
        limits = dict(b60.URDF_JOINT_LIMITS)
        result = b60.characterize(robot, base, b60.WRIST_FLEX, (-30, 0, 30), limits)
        records = {record["joint_delta_deg"]: record for record in result["records"]}
        self.assertAlmostEqual(records[0]["joint_rad"], -0.35)
        self.assertAlmostEqual(records[30]["joint_rad"], -0.35 + math.radians(30))
        self.assertAlmostEqual(records[-30]["joint_rad"], -0.35 - math.radians(30))
        self.assertEqual(result["summary_excludes_zero_delta"], True)

    def test_exact_urdf_and_tcp_contract(self):
        urdf = HELPER_PATH.parents[2] / "src" / "telerobot" / "simulation" / "SO101" / "so101_new_calib.urdf"
        self.assertTrue(urdf.exists())
        root = ET.parse(urdf).getroot()
        wrist_roll = root.find("joint[@name='wrist_roll']")
        self.assertIsNotNone(wrist_roll)
        limit = wrist_roll.find("limit")
        self.assertEqual(
            (float(limit.attrib["lower"]), float(limit.attrib["upper"])),
            b60.load_joint_limits(urdf)["wrist_roll"],
        )
        self.assertEqual(b60.load_joint_limits(urdf)["wrist_roll"], (-2.74385, 2.84121))
        self.assertIsNotNone(root.find("link[@name='gripper_frame_link']"))
        self.assertEqual(b60.TCP_FRAME, "gripper_frame_link")

    def test_out_of_limit_relative_delta_is_rejected(self):
        with self.assertRaises(ValueError):
            b60.characterize(
                _FakeRobot(),
                (0.0, 0.0, 0.0, 1.60, 0.0),
                b60.WRIST_FLEX,
                (30,),
                dict(b60.URDF_JOINT_LIMITS),
            )


if __name__ == "__main__":
    unittest.main()

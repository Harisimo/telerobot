"""Behavioral checks for the reproducible shelved B6.3 offline characterization.

Experimental only. Do not import this package from production code.
"""

from __future__ import annotations

import importlib.util
import math
import unittest
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = ROOT / "experimental" / "reduced_wrist_orientation" / "b63_orientation_characterization.py"
SPEC = importlib.util.spec_from_file_location("b63_orientation_characterization", HELPER_PATH)
assert SPEC and SPEC.loader
b63 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(b63)
try:
    from telerobot.controller.kinematics import SORobotKinematics as _ProductionKinematics
except Exception:
    _ProductionKinematics = None


class _FakeKinematics:
    """Deterministic FK stand-in with three orientation and two position DOFs."""

    def __init__(self):
        pass
    def forward_kinematics(self, q_degrees):
        q = np.radians(np.asarray(q_degrees, dtype=float))
        # wx is coupled into the positional rows, while wy/wz remain in the
        # position-preserving nullspace, matching the characterized policy.
        rotation = b63._rotvec_to_matrix((q[0], q[2], q[4]))
        transform = np.eye(4)
        transform[:3, :3] = rotation
        transform[:3, 3] = (0.35 + 0.01 * q[0], -0.10 + 0.01 * q[1], 0.22 + 0.01 * q[3])
        return transform

    def inverse_kinematics(self, current_joint_pos, desired_ee_pose, *, position_weight, orientation_weight):
        assert position_weight == 1.0
        assert orientation_weight == 0.01
        target = np.asarray(desired_ee_pose, dtype=float)
        rotvec = b63._matrix_to_rotvec(target[:3, :3])
        q = np.array(
            (rotvec[0],
             (target[1, 3] + 0.10) / 0.01,
             rotvec[1],
             (target[2, 3] - 0.22) / 0.01,
             rotvec[2]),
            dtype=float,
        )
        return np.degrees(q)


class B63CharacterizationTests(unittest.TestCase):
    def test_artifact_uses_exact_urdf_and_five_representative_configurations(self):
        urdf = ROOT / "src" / "telerobot" / "simulation" / "SO101" / "so101_new_calib.urdf"
        self.assertTrue(urdf.exists())
        limits = b63.load_joint_limits(urdf)
        self.assertEqual(set(limits), set(b63.JOINTS))
        self.assertEqual(b63.TCP_FRAME, "gripper_frame_link")
        self.assertEqual(set(b63.REPRESENTATIVE_CONFIGS), {"neutral", "forward", "left", "right", "folded"})

    def test_each_representative_configuration_reports_axis_policy_and_bounded_ik(self):
        robot = _FakeKinematics()
        limits = {name: (-2.5, 2.5) for name in b63.JOINTS}
        for name, q in b63.REPRESENTATIVE_CONFIGS.items():
            with self.subTest(configuration=name):
                report = b63.characterize_configuration(robot, name, q, limits)
                self.assertGreaterEqual(report["orientation_nullspace_rank"], 2)
                self.assertEqual(set(report["axes"]), set(b63.BACKEND_AXES))
                for axis in b63.RETAINED_BACKEND_AXES:
                    self.assertEqual(report["axes"][axis]["policy"], "retained")
                for axis in b63.SUPPRESSED_BACKEND_AXES:
                    self.assertEqual(report["axes"][axis]["policy"], "suppressed")
                for axis_report in report["axes"].values():
                    ik = axis_report["ik"]
                    self.assertLess(ik["orientation_residual_deg"], 0.1)
                    self.assertTrue(math.isfinite(ik["proximal_motion_deg"]))
                    self.assertLess(ik["proximal_motion_deg"], 20.0)
                for axis in b63.RETAINED_BACKEND_AXES:
                    self.assertLess(report["axes"][axis]["ik"]["position_residual_mm"], 1.0)
                self.assertLess(report["axes"]["wx"]["ik"]["position_residual_mm"], 5.0)
                for axis_report in report["axes"].values():
                    self.assertTrue(math.isfinite(axis_report["nullspace_orientation_gain"]))
                    self.assertGreaterEqual(axis_report["nullspace_orientation_gain"], 0.0)

    def test_fk_jacobian_has_position_and_orientation_blocks(self):
        position, rotation, jacobian = b63.fk_and_jacobian(
            _FakeKinematics(), b63.REPRESENTATIVE_CONFIGS["neutral"]
        )
        self.assertEqual(position.shape, (3,))
        self.assertEqual(rotation.shape, (3, 3))
        self.assertEqual(jacobian.shape, (6, 5))
        np.testing.assert_allclose(
            jacobian[3:, :3],
            ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, 0.0, 0.0)),
            atol=1e-5,
        )
        self.assertTrue(np.all(np.isfinite(jacobian)))

    @unittest.skipUnless(
        _ProductionKinematics is not None and importlib.util.find_spec("placo") is not None,
        "production SORobotKinematics/placo stack is unavailable",
    )
    def test_actual_production_kinematics_report_accepts_characterized_policy(self):
        urdf = ROOT / "src" / "telerobot" / "simulation" / "SO101" / "so101_new_calib.urdf"
        report = b63.characterize(urdf)
        self.assertEqual(report["ik_stack"]["solver"], "SORobotKinematics.inverse_kinematics")
        self.assertEqual(report["ik_stack"]["position_weight"], 1.0)
        self.assertEqual(report["ik_stack"]["orientation_weight"], 0.01)
        self.assertTrue(report["policy_acceptance"]["accepted"], report["policy_acceptance"])
        maxima = report["policy_acceptance"]["maxima"]
        self.assertGreater(maxima["retained_gain_min"], 0.99)
        self.assertLess(maxima["suppressed_gain_max"], 0.10)
        self.assertLess(maxima["retained_position_residual_mm_max"], 7.0)
        self.assertLess(maxima["retained_orientation_residual_deg_max"], 6.0)
        self.assertLess(maxima["retained_proximal_motion_deg_max"], 8.0)
        position_improvements = 0
        proximal_improvements = 0
        for configuration in report["configurations"]:
            full = configuration["combined_target"]["full"]
            reduced = configuration["combined_target"]["reduced"]
            position_improvements += reduced["position_residual_mm"] < full["position_residual_mm"]
            proximal_improvements += reduced["proximal_motion_deg"] < full["proximal_motion_deg"]
        self.assertEqual(position_improvements, 5)
        self.assertGreaterEqual(proximal_improvements, 4)


if __name__ == "__main__":
    unittest.main()

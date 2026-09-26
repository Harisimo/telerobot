"""No-hardware coverage for cadence-normalized gripper limits."""

from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from telerobot.config import load_config, load_robot
from telerobot.controller.controller import Controller


class _ClampProbe(Controller):
    def _build_processors(self):
        pass

    def capture_initial_observations(self):
        pass

    def get_arm_observations(self):
        pass

    def process_vr_observation(self, *_args, **_kwargs):
        pass

    def reset(self):
        pass


class CadenceGripperLimitTests(unittest.TestCase):
    def _config_path(self, *, fps=30):
        payload = {
            "robot": {
                "id": "test_robot",
                "fps": fps,
                "joint_movement_clamp": "High",
                "end_effector_movement_clamp": "High",
            },
            "arms": {"leader": {"type": "so101", "port": "test", "gripper_speed_factor": 20}},
        }
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "config.yaml"
        path.write_text(yaml.safe_dump(payload), encoding="utf-8")
        return path

    def test_config_preserves_30_hz_and_scales_60_hz_gripper_factor(self):
        cfg30 = load_config(self._config_path(fps=30))
        cfg60 = load_config(self._config_path(fps=60))
        self.assertEqual(cfg30.fps, 30)
        self.assertEqual(cfg30.arms["leader"].gripper_speed_factor, 20)
        self.assertIs(type(cfg30.arms["leader"].gripper_speed_factor), int)
        self.assertEqual(cfg60.fps, 60)
        self.assertEqual(cfg60.arms["leader"].gripper_speed_factor, 10.0)
        self.assertAlmostEqual(cfg30.resolved_max_ee_step_m * 30, cfg60.resolved_max_ee_step_m * 60)

    def test_lerobot_gripper_joint_cap_is_100_at_30_and_50_at_60(self):
        for fps, expected in ((30, 100.0), (60, 50.0)):
            with patch("telerobot.config.SOFollower", side_effect=lambda config: SimpleNamespace(config=config)):
                _robot, cfg = load_robot(self._config_path(fps=fps))
            self.assertEqual(cfg.max_relative_target["gripper"], expected)
            expected_arm_cap = 20.0 * 30.0 / fps
            self.assertEqual(cfg.max_relative_target["shoulder_pan"], expected_arm_cap)

    def test_runtime_clamp_update_uses_same_frequency_scaled_gripper_cap(self):
        for fps, expected in ((30, 100.0), (60, 50.0)):
            controller = _ClampProbe.__new__(_ClampProbe)
            arm_cfg = SimpleNamespace(use_degrees=True, max_ee_step_m=0.02)
            robot_config = SimpleNamespace(max_relative_target=None)
            controller.cfg = SimpleNamespace(
                fps=fps,
                arms={"leader": arm_cfg},
                joint_movement_clamp="High",
                joint_movement_clamp_custom_deg=10.0,
                end_effector_movement_clamp="High",
                end_effector_movement_clamp_custom_cm=10.0,
                max_relative_target=None,
                resolved_max_ee_step_m=0.02,
            )
            controller.robot = SimpleNamespace(config=robot_config)
            controller.update_runtime_clamps()
            self.assertEqual(robot_config.max_relative_target["gripper"], expected)


if __name__ == "__main__":
    unittest.main()


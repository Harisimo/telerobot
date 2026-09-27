"""Focused no-hardware coverage for Phase 2 capture action observability."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
HAS_LEROBOT = importlib.util.find_spec("lerobot") is not None

if HAS_LEROBOT:
    from telerobot.controller.controller import SingleController
    from telerobot.quest_motion_capture import (
        _validate_sample,
        action_clamp_summary,
        joint_clamp_delta,
    )


@unittest.skipUnless(HAS_LEROBOT, "Phase 2 capture tests require the LeRobot runtime")
class CaptureActionTests(unittest.TestCase):
    def test_off_actions_are_approximately_equal(self):
        requested = {"shoulder_pan.pos": 1.0, "gripper.pos": 2.0}
        sent = {"shoulder_pan.pos": 1.0 + 5e-7, "gripper.pos": 2.0}
        self.assertEqual(action_clamp_summary(requested, sent), (False, []))

    def test_clamped_action_differs_and_identifies_joint(self):
        requested = {"shoulder_pan.pos": 20.0, "wrist_roll.pos": 3.0}
        sent = {"shoulder_pan.pos": 10.0, "wrist_roll.pos": 3.0}
        self.assertEqual(
            action_clamp_summary(requested, sent),
            (True, ["shoulder_pan.pos"]),
        )

    def test_joint_clamp_delta_numeric_intersection(self):
        requested = {"a.pos": 20.0, "b.pos": 3.0, "c.pos": 1.0}
        sent = {"a.pos": 10.0, "b.pos": 3.0}
        self.assertEqual(
            joint_clamp_delta(requested, sent),
            {"a.pos": -10.0, "b.pos": 0.0},
        )

    def test_joint_clamp_delta_null_safe(self):
        self.assertIsNone(joint_clamp_delta(None, None))
        self.assertIsNone(joint_clamp_delta(None, {"a.pos": 1.0}))
        self.assertIsNone(joint_clamp_delta({"a.pos": 1.0}, None))
        self.assertIsNone(joint_clamp_delta({"a.pos": 1.0}, "not-an-action"))
        self.assertIsNone(joint_clamp_delta(["a.pos"], {"a.pos": 1.0}))

    def test_joint_clamp_delta_filters_non_finite(self):
        requested = {
            "a.pos": 1.0,
            "b.pos": float("inf"),
            "c.pos": "bogus",
            "d.pos": None,
            "e.pos": {"nested": 1.0},
            "f.pos": float("nan"),
        }
        sent = {
            "a.pos": 2.0,
            "b.pos": 1.0,
            "c.pos": 1.0,
            "d.pos": 1.0,
            "e.pos": 1.0,
            "f.pos": 1.0,
        }
        self.assertEqual(joint_clamp_delta(requested, sent), {"a.pos": 1.0})

    def test_joint_clamp_delta_empty_intersection_is_empty_dict(self):
        self.assertEqual(joint_clamp_delta({"a.pos": 1.0}, {"b.pos": 1.0}), {})
        self.assertEqual(joint_clamp_delta({}, {}), {})

    def test_missing_or_nonmapping_sent_action_is_not_reported_unchanged(self):
        requested = {"shoulder_pan.pos": 20.0, "gripper.pos": 3.0}
        self.assertEqual(
            action_clamp_summary(requested, None),
            (True, ["gripper.pos", "shoulder_pan.pos"]),
        )
        self.assertEqual(
            action_clamp_summary(requested, "not-an-action"),
            (True, ["gripper.pos", "shoulder_pan.pos"]),
        )

    def test_controller_retains_exact_send_return_without_extra_io(self):
        robot = Mock()
        robot.get_observation.return_value = {"joint": 0.0}
        robot.send_action.return_value = {"joint": 0.75}
        processor = Mock(return_value={"joint": 1.0})
        controller = SingleController.__new__(SingleController)
        controller.robot = robot
        controller.arm_name = "left"
        controller.processor = processor
        controller._last_teleop_timing_ns = None
        controller._last_sent_action = None

        packet = {
            "enabled": False,
            "pos": [0.0, 0.0, 0.0],
            "rot": [0.0, 0.0, 0.0, 1.0],
            "joystickX": 0.0,
            "trigger": 0.5,
        }
        result = controller.process_vr_observation({"left": packet})
        self.assertEqual(result, ({"joint": 0.0}, {"joint": 1.0}))
        self.assertEqual(controller.last_sent_action(), {"joint": 0.75})
        robot.get_observation.assert_called_once_with()
        robot.send_action.assert_called_once_with({"joint": 1.0})

    def test_legacy_bi_merges_exact_arm_returns_without_extra_sends(self):
        from telerobot.controller.controller import BiController

        controller = BiController.__new__(BiController)
        controller.has_initial_position = True
        left_arm = Mock()
        right_arm = Mock()
        left_arm.get_observation.return_value = {"left_joint": 0.0}
        right_arm.get_observation.return_value = {"right_joint": 0.0}
        left_arm.send_action.return_value = {"shoulder_pan.pos": 0.25}
        right_arm.send_action.return_value = {"shoulder_pan.pos": 0.75}
        controller.robot = SimpleNamespace(left_arm=left_arm, right_arm=right_arm)
        controller.processors = {
            "left": Mock(return_value={"left_shoulder_pan.pos": 1.0}),
            "right": Mock(return_value={"right_shoulder_pan.pos": 2.0}),
        }
        packet = {
            "enabled": False,
            "pos": [0.0, 0.0, 0.0],
            "rot": [0.0, 0.0, 0.0, 1.0],
            "joystickX": 0.0,
            "trigger": 0.5,
        }
        result = controller.process_vr_observation({"left": packet, "right": packet})
        self.assertEqual(result[1], {"right_shoulder_pan.pos": 2.0, "left_shoulder_pan.pos": 1.0})
        self.assertEqual(
            controller.last_sent_action(),
            {"right_shoulder_pan.pos": 0.75, "left_shoulder_pan.pos": 0.25},
        )
        left_arm.send_action.assert_called_once_with({"left_shoulder_pan.pos": 1.0})
        right_arm.send_action.assert_called_once_with({"right_shoulder_pan.pos": 2.0})

        left_arm.send_action.return_value = None
        right_arm.send_action.return_value = None
        second = controller.process_vr_observation({"left": packet, "right": packet})
        self.assertEqual(controller.last_sent_action(), {})
        self.assertEqual(
            action_clamp_summary(second[1], controller.last_sent_action()),
            (True, ["left_shoulder_pan.pos", "right_shoulder_pan.pos"]),
        )
        self.assertEqual(left_arm.send_action.call_count, 2)
        self.assertEqual(right_arm.send_action.call_count, 2)

    def test_old_result_sample_without_phase2_fields_remains_valid(self):
        packet = {
            "enabled": False,
            "pos": [0.0, 0.0, 0.0],
            "rot": [0.0, 0.0, 0.0, 1.0],
            "joystickX": 0.0,
            "trigger": 0.5,
        }
        sample = {
            "schema_version": 1,
            "kind": "result",
            "sample_id": 1,
            "sequence": 1,
            "replay_time_s": 1.0,
            "side": "left",
            "controller_observation": packet,
            "robot_observation": {"joint": 0.0},
            "live_action": {"joint": 0.2},
            "timing_s": {},
        }
        self.assertEqual(_validate_sample(sample, 0), sample)

    def test_phase2_fields_are_capture_serializable(self):
        packet = {
            "enabled": False,
            "pos": [0.0, 0.0, 0.0],
            "rot": [0.0, 0.0, 0.0, 1.0],
            "joystickX": 0.0,
            "trigger": 0.5,
        }
        sample = {
            "schema_version": 1,
            "kind": "result",
            "sample_id": 1,
            "sequence": 1,
            "replay_time_s": 1.0,
            "side": "left",
            "controller_observation": packet,
            "robot_observation": {"joint": 0.0},
            "live_action": {"joint": 0.2},
            "sent_action": {"joint": 0.1},
            "clamped": True,
            "clamped_joints": ["joint"],
            "joint_clamp_delta": {"joint": -0.1},
            "joint_clamp_limit_tick": {"joint": 10.0},
            "configured_fps": 30.0,
            "tick_perf_ns": 123456789,
            "present_pos_reuse": {
                "present_pos_reused": True,
                "reuse_age_ms": 5.0,
                "reuse_fallback_reason": None,
            },
            "timing_s": {},
        }
        self.assertEqual(_validate_sample(sample, 0), sample)
        self.assertEqual(json.loads(json.dumps(sample)), sample)

        sample["sent_action"] = None
        sample["joint_clamp_delta"] = None
        sample["joint_clamp_limit_tick"] = None
        sample["present_pos_reuse"] = None
        self.assertEqual(_validate_sample(sample, 0), sample)
        self.assertEqual(json.loads(json.dumps(sample)), sample)

    def test_capture_disabled_does_not_write_phase2_data(self):
        from telerobot.quest_motion_capture import QuestMotionCapture

        with tempfile.TemporaryDirectory() as directory:
            capture = QuestMotionCapture(directory)
            self.assertFalse(
                capture.record(
                    {
                        "kind": "result",
                        "live_action": {"joint": 1.0},
                        "sent_action": {"joint": 0.5},
                        "clamped": True,
                        "clamped_joints": ["joint"],
                    }
                )
            )
            self.assertEqual(list(Path(directory).iterdir()), [])


if __name__ == "__main__":
    unittest.main()

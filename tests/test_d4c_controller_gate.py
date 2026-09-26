"""D4C controller gate tests (stdlib Mock only, no vendor behavior).

Exercises ``SingleController._d4c_single_send`` and
``BiController._d4c_bi_send`` directly with fake robots: the 1.5 ms
freshness gate, missing/invalid extraction reasons, the unsupported path,
per-side Bi telemetry, result-flag mapping, and no cross-tick reuse. No
positions may be stored between ticks.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))


def _available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


try:
    from telerobot.controller.controller import BiController, SingleController
    from telerobot.lerobot_present_pos_reuse import PRESENT_POS_REUSE_MAX_AGE_MS

    _IMPORTS_OK = True
except Exception:
    _IMPORTS_OK = False

MOTORS = (
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
    "gripper",
)


def _obs(values):
    return {f"{name}.pos": values.get(name, 1.0) for name in MOTORS}


def _action(values):
    return {f"{name}.pos": values.get(name, 2.0) for name in MOTORS}


def _single_controller(robot, clamp=None):
    controller = SingleController.__new__(SingleController)
    controller.robot = robot
    controller.cfg = SimpleNamespace(
        max_relative_target=(
            {name: 10.0 for name in MOTORS} if clamp is None else clamp
        )
    )
    return controller


def _bi_controller(robot, clamp=None):
    controller = BiController.__new__(BiController)
    controller.robot = robot
    controller.cfg = SimpleNamespace(
        max_relative_target=(
            {name: 10.0 for name in MOTORS} if clamp is None else clamp
        )
    )
    return controller


def _supported_robot(sent=None):
    robot = Mock()
    robot._d4c_present_pos_supported = True
    robot._d4c_last_reuse_result = "reused"
    robot.send_action = Mock(return_value=dict(sent) if sent is not None else {"ok.pos": 1.0})
    return robot


class PlainRobot:
    """No D4C capability flag at all (like an unwrapped vendor instance)."""

    def __init__(self, sent=None):
        self.calls = []
        self._sent = dict(sent) if sent is not None else {"ok.pos": 1.0}

    def send_action(self, action):
        self.calls.append({"args": (action,), "kwargs": {}})
        return dict(self._sent)


@unittest.skipUnless(_IMPORTS_OK and _available("lerobot"), "needs controller imports")
class SingleGateTests(unittest.TestCase):
    def test_fresh_tick_supplies_positions(self):
        action = _action({})
        obs = _obs({})
        robot = _supported_robot(sent={"done.pos": 1.0})
        controller = _single_controller(robot)
        sent, reuse = controller._d4c_single_send(action, obs, 0, 1_000_000)
        self.assertEqual(sent, {"done.pos": 1.0})
        robot.send_action.assert_called_once()
        _, kwargs = robot.send_action.call_args
        self.assertEqual(
            kwargs["present_pos"], {name: 1.0 for name in MOTORS}
        )
        self.assertEqual(
            reuse, {"reused": True, "age_ms": 1.0, "fallback_reason": None}
        )

    def test_boundary_exactly_1p5ms_reuses(self):
        robot = _supported_robot()
        controller = _single_controller(robot)
        _, reuse = controller._d4c_single_send(_action({}), _obs({}), 0, 1_500_000)
        self.assertTrue(reuse["reused"])
        self.assertEqual(reuse["age_ms"], 1.5)
        _, kwargs = robot.send_action.call_args
        self.assertIn("present_pos", kwargs)

    def test_just_over_1p5ms_is_too_old(self):
        robot = _supported_robot()
        controller = _single_controller(robot)
        action = _action({})
        _, reuse = controller._d4c_single_send(action, _obs({}), 0, 1_500_001)
        self.assertEqual(
            reuse,
            {"reused": False, "age_ms": 1.500001, "fallback_reason": "too_old"},
        )
        robot.send_action.assert_called_once_with(action)

    def test_100ms_processor_delay_falls_back(self):
        robot = _supported_robot()
        controller = _single_controller(robot)
        action = _action({})
        _, reuse = controller._d4c_single_send(action, _obs({}), 0, 100_000_000)
        self.assertFalse(reuse["reused"])
        self.assertEqual(reuse["fallback_reason"], "too_old")
        self.assertEqual(reuse["age_ms"], 100.0)
        robot.send_action.assert_called_once_with(action)

    def test_missing_key_reason(self):
        robot = _supported_robot()
        controller = _single_controller(robot)
        action = _action({})
        obs = {key: value for key, value in _obs({}).items() if not key.startswith("gripper")}
        _, reuse = controller._d4c_single_send(action, obs, 0, 500_000)
        self.assertEqual(reuse["fallback_reason"], "missing")
        self.assertFalse(reuse["reused"])
        robot.send_action.assert_called_once_with(action)

    def test_nan_reason_invalid(self):
        robot = _supported_robot()
        controller = _single_controller(robot)
        action = _action({})
        bad = {name: (float("nan") if name == "elbow_flex" else 1.0) for name in MOTORS}
        _, reuse = controller._d4c_single_send(action, _obs(bad), 0, 500_000)
        self.assertEqual(reuse["fallback_reason"], "invalid")
        robot.send_action.assert_called_once_with(action)

    def test_no_capability_flag_unsupported(self):
        robot = PlainRobot()
        controller = _single_controller(robot)
        action = _action({})
        sent, reuse = controller._d4c_single_send(action, _obs({}), 0, 500_000)
        self.assertEqual(sent, {"ok.pos": 1.0})
        self.assertEqual(
            reuse, {"reused": False, "age_ms": None, "fallback_reason": "unsupported"}
        )
        self.assertEqual(len(robot.calls), 1)
        self.assertEqual(robot.calls[0]["kwargs"], {})

    def test_clamp_off_unsupported(self):
        robot = _supported_robot()
        controller = _single_controller(robot)
        controller.cfg = SimpleNamespace(max_relative_target=None)
        action = _action({})
        _, reuse = controller._d4c_single_send(action, _obs({}), 0, 500_000)
        self.assertEqual(reuse["fallback_reason"], "unsupported")
        self.assertIsNone(reuse["age_ms"])
        robot.send_action.assert_called_once_with(action)

    def test_wrapper_internal_fallback_maps_reason_without_resend(self):
        robot = _supported_robot()
        robot._d4c_last_reuse_result = "fallback_invalid"
        controller = _single_controller(robot)
        _, reuse = controller._d4c_single_send(_action({}), _obs({}), 0, 500_000)
        self.assertEqual(
            reuse,
            {"reused": False, "age_ms": 0.5, "fallback_reason": "fallback_invalid"},
        )
        self.assertEqual(robot.send_action.call_count, 1)

    def test_type_error_falls_back_to_plain(self):
        robot = _supported_robot()
        robot.send_action = Mock(
            side_effect=[TypeError("unexpected kwarg"), {"plain.pos": 1.0}]
        )
        controller = _single_controller(robot)
        sent, reuse = controller._d4c_single_send(_action({}), _obs({}), 0, 500_000)
        self.assertEqual(sent, {"plain.pos": 1.0})
        self.assertEqual(reuse["fallback_reason"], "unsupported")
        self.assertEqual(robot.send_action.call_count, 2)

    def test_no_cross_tick_reuse(self):
        robot = _supported_robot()
        controller = _single_controller(robot)
        action = _action({})
        stale_obs = _obs({})
        controller._d4c_single_send(action, stale_obs, 0, 500_000)
        first_kwargs = robot.send_action.call_args[1]
        self.assertIn("present_pos", first_kwargs)
        # Second tick reuses the STALE dict object but reports a 50 ms age:
        # it must take the plain path with no positions attached.
        _, reuse = controller._d4c_single_send(action, stale_obs, 0, 50_000_000)
        self.assertEqual(reuse["fallback_reason"], "too_old")
        second_args, second_kwargs = robot.send_action.call_args
        self.assertEqual(second_kwargs, {})
        self.assertEqual(second_args, (action,))
        # Nothing cached on the controller besides the last outcome record.
        for key, value in vars(controller).items():
            if key == "_last_present_pos_reuse":
                continue
            if isinstance(value, dict) and any(
                name in value for name in MOTORS
            ):
                self.fail(f"controller cached positions in {key!r}")

    def test_reader_returns_copy(self):
        robot = _supported_robot()
        controller = _single_controller(robot)
        controller._last_present_pos_reuse = {
            "reused": True,
            "age_ms": 1.0,
            "fallback_reason": None,
        }
        snapshot = controller.last_present_pos_reuse()
        snapshot["reused"] = False
        self.assertTrue(controller.last_present_pos_reuse()["reused"])

    def test_max_age_constant(self):
        self.assertEqual(PRESENT_POS_REUSE_MAX_AGE_MS, 1.5)


@unittest.skipUnless(_IMPORTS_OK and _available("lerobot"), "needs controller imports")
class BiGateTests(unittest.TestCase):
    """Bi boundary is fail-closed: always the plain vendor path.

    ``BiController._d4c_bi_send`` must call plain
    ``send_action(combined_action)`` with NO ``present_pos`` kwarg and
    report per-side ``{"reused": False, "age_ms": None,
    "fallback_reason": "unsupported"}`` -- even with a fresh full
    observation and even under a long camera delay. No Bi present_pos
    fan-out may originate from the controller.
    """

    def _bi_robot(self, sent=None):
        robot = Mock()
        robot.is_connected = True
        robot._d4c_present_pos_supported = True
        robot.send_action = Mock(return_value=dict(sent) if sent is not None else {"ok.pos": 1.0})
        for side in ("left", "right"):
            arm = getattr(robot, f"{side}_arm")
            arm._d4c_last_reuse_result = "reused"
        return robot

    def _combined(self, left=1.0, right=3.0):
        obs, action = {}, {}
        for side, base in (("left", left), ("right", right)):
            for name in MOTORS:
                obs[f"{side}_{name}.pos"] = base
                action[f"{side}_{name}.pos"] = base + 1.0
        return obs, action

    def _assert_fail_closed(self, robot, combined, reuse):
        robot.send_action.assert_called_once_with(combined)
        _, kwargs = robot.send_action.call_args
        self.assertNotIn("present_pos", kwargs)
        self.assertEqual(
            reuse,
            {
                "left": {"reused": False, "age_ms": None, "fallback_reason": "unsupported"},
                "right": {"reused": False, "age_ms": None, "fallback_reason": "unsupported"},
            },
        )
        for side in ("left", "right"):
            self.assertFalse(reuse[side]["reused"])
            self.assertIsNone(reuse[side]["age_ms"])
            self.assertNotIsInstance(reuse[side]["age_ms"], (int, float))
            self.assertEqual(reuse[side]["fallback_reason"], "unsupported")

    def test_bi_fresh_full_obs_takes_plain_vendor_path(self):
        full_obs, combined = self._combined()
        robot = self._bi_robot()
        controller = _bi_controller(robot)
        _, reuse = controller._d4c_bi_send(combined, full_obs, 0, 1_000_000)
        self._assert_fail_closed(robot, combined, reuse)

    def test_bi_long_camera_delay_still_plain_no_reuse(self):
        # Fresh full observation but a 250 ms camera delay before send:
        # the Bi boundary must still take the plain vendor path (no reuse).
        full_obs, combined = self._combined()
        robot = self._bi_robot()
        controller = _bi_controller(robot)
        _, reuse = controller._d4c_bi_send(combined, full_obs, 0, 250_000_000)
        self._assert_fail_closed(robot, combined, reuse)

    def test_bi_unsupported_without_flag(self):
        robot = PlainRobot()
        robot.is_connected = True
        robot.left_arm = PlainRobot()
        robot.right_arm = PlainRobot()
        full_obs, combined = self._combined()
        controller = _bi_controller(robot)
        _, reuse = controller._d4c_bi_send(combined, full_obs, 0, 1_000_000)
        self.assertEqual(len(robot.calls), 1)
        self.assertEqual(robot.calls[0]["args"], (combined,))
        self.assertEqual(robot.calls[0]["kwargs"], {})
        self.assertEqual(
            reuse,
            {
                "left": {"reused": False, "age_ms": None, "fallback_reason": "unsupported"},
                "right": {"reused": False, "age_ms": None, "fallback_reason": "unsupported"},
            },
        )

    def test_bi_missing_side_key_still_plain(self):
        full_obs, combined = self._combined()
        del full_obs["right_gripper.pos"]
        robot = self._bi_robot()
        controller = _bi_controller(robot)
        _, reuse = controller._d4c_bi_send(combined, full_obs, 0, 1_000_000)
        self._assert_fail_closed(robot, combined, reuse)

    def test_bi_invalid_side_still_plain(self):
        full_obs, combined = self._combined()
        full_obs["left_elbow_flex.pos"] = float("nan")
        robot = self._bi_robot()
        controller = _bi_controller(robot)
        _, reuse = controller._d4c_bi_send(combined, full_obs, 0, 1_000_000)
        self._assert_fail_closed(robot, combined, reuse)


if __name__ == "__main__":
    unittest.main()

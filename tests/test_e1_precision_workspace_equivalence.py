"""E1.4 Precision-vs-Workspace equivalence tests (no hardware).

Proves the shared scaling semantics made explicit by the E1.4
factorization in ``MapVRActionToRobotAction.action``: translation and
rotation compose Precision through the SAME scale path as Workspace Scale, so

  Config A: Normal workspace (position/rotation scale 1.0) + Precision ON
  Config B: Workspace 2:1 (position/rotation scale 0.5) + Precision OFF

are equivalent on translation/rotation (mapper-level bit-exact; full EE
pipeline incl. Natural Arc identical), while wrist roll and gripper are
INTENTIONALLY halved by Precision by design (Workspace Scale never touches
them). Toggle-path continuity, clamp-final equivalence, and Precision-OFF
identity to the pre-refactor path are pinned alongside.
"""

import math
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

try:
    import telerobot.controller.vr_processor as vr_processor_module
    from telerobot.controller.vr_processor import (
        PRECISION_MULTIPLIER,
        EEBoundsAndSafety,
        EEReferenceAndDelta,
        EEReferenceRotation,
        MapVRActionToRobotAction,
    )
except Exception:  # pragma: no cover - exercised by minimal hosts
    vr_processor_module = None
    PRECISION_MULTIPLIER = None
    EEBoundsAndSafety = None
    EEReferenceAndDelta = None
    EEReferenceRotation = None
    MapVRActionToRobotAction = None

try:
    import numpy as np
except Exception:  # pragma: no cover - exercised by minimal hosts
    np = None


def _action(*, enabled=True, pos=(0.0, 0.0, 0.0),
            rot=(0.0, 0.0, 0.0, 1.0), joystick_x=0.0,
            trigger=0.5, precision=False):
    return {
        "enabled": enabled,
        "pos": list(pos),
        "rot": list(rot),
        "joystickX": joystick_x,
        "trigger": trigger,
        "precision": precision,
    }


def _quat_y(theta):
    return [0.0, math.sin(theta / 2.0), 0.0, math.cos(theta / 2.0)]


def _quat_z(theta):
    return [0.0, 0.0, math.sin(theta / 2.0), math.cos(theta / 2.0)]


def _targets(out):
    return tuple(out[key] for key in (
        "target_x", "target_y", "target_z",
        "target_wx", "target_wy", "target_wz",
    ))


def _make_pair(smoothing):
    """Config A (Normal + Precision ON path) and Config B (2:1 + OFF).

    Both mappers carry a stub identity EE reference: isolated mappers
    without pipeline wiring hold orientation, so rotation equivalence
    needs the latched reference the EE stage would publish.
    """
    holder_a = EEReferenceRotation()
    holder_a.rotation = np.eye(3)
    holder_b = EEReferenceRotation()
    holder_b.rotation = np.eye(3)
    mapper_a = MapVRActionToRobotAction(
        motion_smoothing=smoothing, ee_reference=holder_a
    )
    mapper_b = MapVRActionToRobotAction(
        motion_smoothing=smoothing, position_scale=0.5, rotation_scale=0.5,
        ee_reference=holder_b,
    )
    return mapper_a, mapper_b


def _run_frames(mapper, frames):
    times = [10.0 + 0.1 * index for index in range(len(frames))]
    with patch.object(
        vr_processor_module.time, "time", side_effect=list(times)
    ):
        return [mapper.action(dict(frame)) for frame in frames]


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class PrecisionWorkspaceEquivalenceTests(unittest.TestCase):
    def test_multiplier_still_half(self):
        self.assertEqual(PRECISION_MULTIPLIER, 0.5)

    def _assert_pair_targets_equal(self, poses, smoothing, rots=None,
                                   joystick_x=0.0, trigger=0.5):
        mapper_a, mapper_b = _make_pair(smoothing)
        frames_a, frames_b = [], []
        for index, pos in enumerate(poses):
            rot = rots[index] if rots is not None else (0.0, 0.0, 0.0, 1.0)
            frames_a.append(_action(pos=pos, rot=rot, joystick_x=joystick_x,
                                    trigger=trigger, precision=True))
            frames_b.append(_action(pos=pos, rot=rot, joystick_x=joystick_x,
                                    trigger=trigger, precision=False))
        outs_a = _run_frames(mapper_a, frames_a)
        outs_b = _run_frames(mapper_b, frames_b)
        for out_a, out_b in zip(outs_a, outs_b):
            self.assertEqual(_targets(out_a), _targets(out_b))
        return outs_a, outs_b

    def test_translation_identical_off_and_balanced(self):
        poses = [(0.0, 0.0, 0.0), (0.01, -0.02, 0.03), (-0.015, 0.005, 0.012)]
        for smoothing in ("Off", "Balanced"):
            with self.subTest(smoothing=smoothing):
                outs_a, outs_b = self._assert_pair_targets_equal(poses, smoothing)
                self.assertNotEqual(_targets(outs_a[1])[:3], (0.0, 0.0, 0.0))

    def test_rotation_identical(self):
        poses = [(0.0, 0.0, 0.0)] * 3
        rots = [(0.0, 0.0, 0.0, 1.0), _quat_y(0.2), _quat_z(-0.1)]
        for smoothing in ("Off", "Balanced"):
            with self.subTest(smoothing=smoothing):
                outs_a, outs_b = self._assert_pair_targets_equal(
                    poses, smoothing, rots=rots)
                self.assertNotEqual(_targets(outs_a[1])[3:], (0.0, 0.0, 0.0))

    def test_combined_pose_identical(self):
        poses = [(0.0, 0.0, 0.0), (0.02, 0.01, -0.04)]
        rots = [(0.0, 0.0, 0.0, 1.0), _quat_y(0.15)]
        for smoothing in ("Off", "Balanced"):
            with self.subTest(smoothing=smoothing):
                self._assert_pair_targets_equal(
                    poses, smoothing, rots=rots, trigger=0.8)

    def test_zero_motion_and_reengage_identical(self):
        mapper_a, mapper_b = _make_pair("Off")
        rest = (0.0, 0.0, 0.0)
        seq_a = [
            _action(pos=rest, precision=True),
            _action(pos=rest, precision=True),
            _action(pos=rest, enabled=False, precision=True),
            _action(pos=(0.05, 0.0, 0.0), precision=True),
            _action(pos=(0.05, 0.0, 0.0), precision=True),
            _action(pos=(0.08, 0.0, 0.0), precision=True),
        ]
        seq_b = [
            _action(pos=rest, precision=False),
            _action(pos=rest, precision=False),
            _action(pos=rest, enabled=False, precision=False),
            _action(pos=(0.05, 0.0, 0.0), precision=False),
            _action(pos=(0.05, 0.0, 0.0), precision=False),
            _action(pos=(0.08, 0.0, 0.0), precision=False),
        ]
        outs_a = _run_frames(mapper_a, seq_a)
        outs_b = _run_frames(mapper_b, seq_b)
        for out_a, out_b in zip(outs_a, outs_b):
            self.assertEqual(_targets(out_a), _targets(out_b))
        self.assertEqual(_targets(outs_a[1]), (0.0,) * 6)
        # Index 3 is the fresh re-latch frame itself (always zero), index 4
        # repeats the latch pose (still zero); motion resumes on index 5.
        self.assertEqual(_targets(outs_a[3]), (0.0,) * 6)
        self.assertEqual(_targets(outs_a[4]), (0.0,) * 6)
        self.assertNotEqual(_targets(outs_a[5])[:3], (0.0, 0.0, 0.0))

    def test_precision_off_matches_pre_refactor_expected_values(self):
        # OFF with unit workspace scale is the raw mapped delta exactly
        # (mapped pos is a signed permutation of the input pos; x1.0 exact).
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        outs = _run_frames(mapper, [
            _action(pos=(0.0, 0.0, 0.0)),
            _action(pos=(0.01, -0.02, 0.03)),
        ])
        self.assertEqual(_targets(outs[0]), (0.0,) * 6)
        self.assertEqual(_targets(outs[1])[:3], (-0.03, -0.01, -0.02))


@unittest.skipUnless(
    MapVRActionToRobotAction is not None and np is not None,
    "LeRobot processor runtime unavailable",
)
class EquivalenceArcPipelineTests(unittest.TestCase):
    class _Robot:
        @staticmethod
        def get_T_world_frame(name):
            if name == "wrist_link":
                return np.eye(4)
            if name == "gripper_link":
                frame = np.eye(4)
                frame[:3, 3] = (0.1, 0.0, 0.0)
                return frame
            raise KeyError(name)

    class _Kinematics:
        def forward_kinematics(self, _q):
            transform = np.eye(4)
            transform[:3, 3] = (0.14, 0.0, 0.0)
            return transform

    def _arc_step(self, arc_on):
        step = EEReferenceAndDelta(
            kinematics=self._Kinematics(),
            end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
            motor_names=["shoulder_pan"],
            natural_wrist_arc=arc_on,
        )
        step.kinematics.robot = self._Robot()
        return step

    @staticmethod
    def _arc_action(targets):
        tx, ty, tz, wx, wy, wz = targets
        return {
            "enabled": True,
            "target_x": tx, "target_y": ty, "target_z": tz,
            "target_wx": wx, "target_wy": wy, "target_wz": wz,
            "gripper_vel": 0.0,
        }

    def _run_arc(self, arc_on, mapper_targets):
        step = self._arc_step(arc_on)
        step({"action": self._arc_action((0.0,) * 6),
              "observation": {"shoulder_pan.pos": 0.0}})
        out = step({"action": self._arc_action(mapper_targets),
                    "observation": {"shoulder_pan.pos": 0.0}})["action"]
        return (out["ee.x"], out["ee.y"], out["ee.z"])

    def _mapper_pair_targets(self, poses, rots):
        mapper_a, mapper_b = _make_pair("Off")
        frames_a = [_action(pos=pos, rot=rot, precision=True)
                    for pos, rot in zip(poses, rots)]
        frames_b = [_action(pos=pos, rot=rot, precision=False)
                    for pos, rot in zip(poses, rots)]
        outs_a = _run_frames(mapper_a, frames_a)
        outs_b = _run_frames(mapper_b, frames_b)
        return _targets(outs_a[-1]), _targets(outs_b[-1])

    def test_arc_off_pipeline_identical(self):
        poses = [(0.0, 0.0, 0.0), (0.02, -0.01, 0.03)]
        rots = [(0.0, 0.0, 0.0, 1.0), _quat_y(0.1)]
        targets_a, targets_b = self._mapper_pair_targets(poses, rots)
        ee_a = self._run_arc(False, targets_a)
        ee_b = self._run_arc(False, targets_b)
        for value_a, value_b in zip(ee_a, ee_b):
            self.assertAlmostEqual(value_a, value_b, places=12)

    def test_arc_on_pipeline_identical(self):
        poses = [(0.0, 0.0, 0.0), (0.02, -0.01, 0.03)]
        rots = [(0.0, 0.0, 0.0, 1.0), _quat_y(0.1)]
        targets_a, targets_b = self._mapper_pair_targets(poses, rots)
        ee_a = self._run_arc(True, targets_a)
        ee_b = self._run_arc(True, targets_b)
        for value_a, value_b in zip(ee_a, ee_b):
            self.assertAlmostEqual(value_a, value_b, places=12)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class TogglePathEquivalenceTests(unittest.TestCase):
    def test_toggle_frame_continuous_and_deltas_match_config_b(self):
        # The rebase retains the pre-toggle absolute anchor (the felt
        # difference vs a fresh latch), so post-toggle INCREMENTAL deltas —
        # not absolute targets — equal the fresh Config B deltas.
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        p0 = (0.0, 0.0, 0.0)
        p1 = (0.02, 0.0, -0.04)
        p2 = (0.05, 0.01, -0.06)
        times = iter([10.0, 10.1, 10.2, 10.3])
        with patch.object(
            vr_processor_module.time, "time", side_effect=lambda: next(times)
        ):
            mapper.action(_action(pos=p0))
            before = _targets(mapper.action(_action(pos=p1)))
            # Same pose, precision flips ON: no jump at the toggle frame.
            toggled = mapper.action(_action(pos=p1, precision=True))
            for earlier, later in zip(before, _targets(toggled)):
                self.assertAlmostEqual(later, earlier, places=12)
            advanced = mapper.action(_action(pos=p2, precision=True))
        # Fresh Config B: latch p0, move p1, move p2 (all OFF, 2:1).
        mapper_b = MapVRActionToRobotAction(
            motion_smoothing="Off", position_scale=0.5, rotation_scale=0.5
        )
        outs_b = _run_frames(mapper_b, [
            _action(pos=p0), _action(pos=p1), _action(pos=p2),
        ])
        # Anchor retention pin: the post-toggle absolute target keeps the
        # pre-toggle anchor (2x the fresh-B absolute here), NOT the fresh-B
        # value — while incremental deltas below match exactly.
        self.assertAlmostEqual(
            _targets(toggled)[0], 2.0 * _targets(outs_b[1])[0], places=12)
        for index in range(6):
            delta_a = _targets(advanced)[index] - _targets(toggled)[index]
            delta_b = _targets(outs_b[2])[index] - _targets(outs_b[1])[index]
            self.assertAlmostEqual(delta_a, delta_b, places=12)

    def test_balanced_toggle_no_jump_then_converges(self):
        mapper = MapVRActionToRobotAction(motion_smoothing="Balanced")
        p0 = (0.0, 0.0, 0.0)
        p1 = (0.02, 0.0, -0.04)
        times = [10.0 + 0.1 * index for index in range(30)]
        with patch.object(
            vr_processor_module.time, "time", side_effect=list(times)
        ):
            mapper.action(_action(pos=p0))
            mapper.action(_action(pos=p1))
            toggled = mapper.action(_action(pos=p1, precision=True))
            steady = None
            for _ in range(27):
                steady = _targets(mapper.action(
                    _action(pos=p1, precision=True)))
        # Control: identical frames WITHOUT the toggle. The rebase makes the
        # raw toggle-frame target identical, so the smoothed outputs agree
        # bit-exactly (no smoother jump possible).
        control = MapVRActionToRobotAction(motion_smoothing="Balanced")
        control_outs = _run_frames(control, [
            _action(pos=p0), _action(pos=p1), _action(pos=p1),
        ])
        self.assertEqual(_targets(toggled), _targets(control_outs[2]))
        # Convergence: Config B latched at q = 2*p0 - p1 shares A's retained
        # steady raw target, so both smoothers converge to the same value.
        q = (2 * p0[0] - p1[0], 2 * p0[1] - p1[1], 2 * p0[2] - p1[2])
        mapper_b = MapVRActionToRobotAction(
            motion_smoothing="Balanced", position_scale=0.5, rotation_scale=0.5
        )
        outs_b = _run_frames(mapper_b, [_action(pos=q)] + [
            _action(pos=p1) for _ in range(29)
        ])
        for steady_value, b_value in zip(steady, _targets(outs_b[-1])):
            self.assertAlmostEqual(steady_value, b_value, places=6)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class IntentionalNonEquivalenceTests(unittest.TestCase):
    def _roll_pair(self, *, joystick_x, mapper):
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0, 10.1]
        ):
            mapper.action(_action(joystick_x=joystick_x))
            return mapper.action(_action(joystick_x=joystick_x))["target_wz"]

    def test_wrist_roll_halved_by_precision_not_workspace(self):
        mapper_a = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper_b = MapVRActionToRobotAction(
            motion_smoothing="Off", position_scale=0.5, rotation_scale=0.5
        )
        mapper_c = MapVRActionToRobotAction(motion_smoothing="Off")
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0, 10.1]
        ):
            mapper_a.action(_action(joystick_x=1.0, precision=True))
            roll_a = mapper_a.action(
                _action(joystick_x=1.0, precision=True))["target_wz"]
        roll_b = self._roll_pair(joystick_x=1.0, mapper=mapper_b)
        roll_c = self._roll_pair(joystick_x=1.0, mapper=mapper_c)
        self.assertAlmostEqual(roll_a, 0.5 * roll_b, places=12)
        # Workspace Scale leaves wrist roll untouched: 2:1 == Normal here.
        self.assertEqual(roll_b, roll_c)

    def test_gripper_halved_by_precision_not_workspace(self):
        mapper_a = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper_b = MapVRActionToRobotAction(
            motion_smoothing="Off", position_scale=0.5, rotation_scale=0.5
        )
        mapper_c = MapVRActionToRobotAction(motion_smoothing="Off")
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0]
        ):
            vel_a = mapper_a.action(
                _action(trigger=1.0, precision=True))["gripper_vel"]
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0]
        ):
            vel_b = mapper_b.action(_action(trigger=1.0))["gripper_vel"]
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0]
        ):
            vel_c = mapper_c.action(_action(trigger=1.0))["gripper_vel"]
        self.assertAlmostEqual(vel_a, 0.5 * vel_b, places=12)
        # Workspace Scale leaves the gripper untouched: 2:1 == Normal here.
        self.assertEqual(vel_b, vel_c)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class ClampFinalEquivalenceTests(unittest.TestCase):
    def test_ee_clamp_identical_for_both_configs(self):
        bounds = {"min": [-0.05, -0.05, -0.05], "max": [0.05, 0.05, 0.05]}
        mapper_a, mapper_b = _make_pair("Off")
        frames_a = [_action(pos=(0.0, 0.0, 0.0), precision=True),
                    _action(pos=(0.0, 0.0, -0.5), precision=True)]
        frames_b = [_action(pos=(0.0, 0.0, 0.0), precision=False),
                    _action(pos=(0.0, 0.0, -0.5), precision=False)]
        outs_a = _run_frames(mapper_a, frames_a)
        outs_b = _run_frames(mapper_b, frames_b)

        def clamped(demand):
            return EEBoundsAndSafety(
                end_effector_bounds=bounds, max_ee_step_m=float("inf"),
                raise_on_jump=False,
            ).action({
                "ee.x": demand, "ee.y": 0.0, "ee.z": 0.0,
                "ee.wx": 0.0, "ee.wy": 0.0, "ee.wz": 0.0,
            })["ee.x"]

        demand_a = _targets(outs_a[1])[0]
        demand_b = _targets(outs_b[1])[0]
        self.assertAlmostEqual(demand_a, demand_b, places=12)
        # The demand (0.25 m) exceeds the bound: both clamp to +0.05.
        self.assertGreater(abs(demand_a), 0.05)
        self.assertEqual(clamped(demand_a), clamped(demand_b))
        self.assertAlmostEqual(clamped(demand_a), 0.05, places=12)


if __name__ == "__main__":
    unittest.main()

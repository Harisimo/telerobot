"""E1 Temporary Precision Mode tests (no hardware).

Covers the session-global precision toggle end to end at the Python level:

* ``PRECISION_MULTIPLIER`` is defined once in the mapper module (0.5).
* Precision OFF is numerically identical to the D baseline for
  translation / rotation / wrist-roll accumulation / gripper velocity.
* Precision ON scales each path by exactly 0.5, composed after the
  configured speed scales (speed -> precision order).
* Mid-latch toggles rebase position/rotation references so the commanded
  target is continuous at the toggle frame; later motion is halved and
  toggling back restores full rate.
* A missing ``precision`` wire flag means OFF; ``reset_input_state()``
  (the release/rearm path) resets the backend to OFF.
* Safety clamp limits and clamped outputs are numerically unchanged by
  precision (precision scales demand before the unchanged clamp).
* Natural Arc user movement is ~0.5x under precision ON.
* The Python resolver mirror implements the edge/rearm/session-global
  semantics shared with the browser resolver.
"""

import inspect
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

try:
    from tests.integration.teleop.resolver import (
        BrowserResolverMirror,
        is_precision_active,
        reset_precision_for_tests,
    )
except Exception:  # pragma: no cover - exercised by minimal hosts
    BrowserResolverMirror = None
    is_precision_active = None
    reset_precision_for_tests = None


def _action(*, enabled=True, pos=(0.0, 0.0, 0.0),
            rot=(0.0, 0.0, 0.0, 1.0), joystick_x=0.0,
            trigger=0.5, precision=False, include_precision=True):
    packet = {
        "enabled": enabled,
        "pos": list(pos),
        "rot": list(rot),
        "joystickX": joystick_x,
        "trigger": trigger,
    }
    if include_precision:
        packet["precision"] = precision
    return packet


def _quat_y(theta):
    return [0.0, math.sin(theta / 2.0), 0.0, math.cos(theta / 2.0)]


def _quat_x(theta):
    return [math.sin(theta / 2.0), 0.0, 0.0, math.cos(theta / 2.0)]


def _quat_z(theta):
    return [0.0, 0.0, math.sin(theta / 2.0), math.cos(theta / 2.0)]


def _targets(out):
    return tuple(out[key] for key in (
        "target_x", "target_y", "target_z",
        "target_wx", "target_wy", "target_wz",
    ))


def _wired_mapper(**kwargs):
    """Mapper with a stub identity EE reference (F5 spatial-world wiring).

    Isolated mappers without pipeline wiring hold orientation (zero bulk
    rotation); rotation assertions must provide the latched reference the
    EE stage would publish. Identity is set up front: the latch frame
    emits a zero delta regardless of the reference.
    """
    holder = EEReferenceRotation()
    holder.rotation = np.eye(3)
    return MapVRActionToRobotAction(ee_reference=holder, **kwargs)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class PrecisionMultiplierTests(unittest.TestCase):
    def test_multiplier_is_half_and_defined_once(self):
        self.assertEqual(PRECISION_MULTIPLIER, 0.5)
        source = inspect.getsource(vr_processor_module)
        self.assertEqual(source.count("PRECISION_MULTIPLIER ="), 1)
        # The module applies the constant; no other literal may implement
        # precision scaling in action().
        self.assertIn("precision_scale", source)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class PrecisionOffIdenticalTests(unittest.TestCase):
    def test_absent_and_false_flags_agree_exactly(self):
        frames = [
            _action(pos=(0.0, 0.0, 0.0), include_precision=False),
            _action(pos=(0.01, 0.0, -0.02), rot=_quat_y(0.1),
                    joystick_x=0.6, trigger=0.8, include_precision=False),
            _action(pos=(-0.015, 0.005, 0.012), rot=_quat_y(-0.05),
                    joystick_x=-0.4, trigger=0.2, include_precision=False),
        ]
        implicit = MapVRActionToRobotAction(motion_smoothing="Off")
        explicit = MapVRActionToRobotAction(motion_smoothing="Off")
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0, 10.1, 10.2]
        ):
            implicit_out = [implicit.action(dict(frame)) for frame in frames]
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0, 10.1, 10.2]
        ):
            explicit_out = [
                explicit.action(dict(frame, precision=False)) for frame in frames
            ]
        for off_implicit, off_explicit in zip(implicit_out, explicit_out):
            self.assertEqual(_targets(off_implicit), _targets(off_explicit))
            self.assertEqual(
                off_implicit["gripper_vel"], off_explicit["gripper_vel"]
            )
            self.assertFalse(explicit._precision_active)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class PrecisionScalingTests(unittest.TestCase):
    def _run_pair(self, frames_off, frames_on):
        assert len(frames_off) == len(frames_on)
        mapper_off = _wired_mapper(motion_smoothing="Off")
        mapper_on = _wired_mapper(motion_smoothing="Off")
        times = [10.0 + 0.1 * index for index in range(len(frames_off))]
        with patch.object(vr_processor_module.time, "time", side_effect=list(times)):
            outs_off = [mapper_off.action(dict(frame)) for frame in frames_off]
        with patch.object(vr_processor_module.time, "time", side_effect=list(times)):
            outs_on = [mapper_on.action(dict(frame)) for frame in frames_on]
        return outs_off, outs_on

    def test_translation_is_halved(self):
        p0 = (0.0, 0.0, 0.0)
        p1 = (0.01, -0.02, 0.03)
        off, on = self._run_pair(
            [_action(pos=p0), _action(pos=p1)],
            [_action(pos=p0, precision=True), _action(pos=p1, precision=True)],
        )
        self.assertEqual(_targets(off[0]), (0.0,) * 6)
        self.assertEqual(_targets(on[0]), (0.0,) * 6)
        for off_value, on_value in zip(_targets(off[1])[:3], _targets(on[1])[:3]):
            self.assertAlmostEqual(on_value, 0.5 * off_value, places=12)

    def test_rotation_is_halved(self):
        # Source z maps to robot -x under the spatial-world path (at identity
        # EE reference), keeping the wx non-zero/halving assertion meaningful.
        off, on = self._run_pair(
            [_action(), _action(rot=_quat_z(0.2))],
            [_action(precision=True), _action(rot=_quat_z(0.2), precision=True)],
        )
        self.assertNotEqual(_targets(off[1])[3], 0.0)
        for off_value, on_value in zip(_targets(off[1])[3:], _targets(on[1])[3:]):
            self.assertAlmostEqual(on_value, 0.5 * off_value, places=12)

    def test_wrist_roll_accumulation_is_halved(self):
        off, on = self._run_pair(
            [_action(joystick_x=1.0), _action(joystick_x=1.0)],
            [_action(joystick_x=1.0, precision=True),
             _action(joystick_x=1.0, precision=True)],
        )
        # First frame latches with dt == 0; the second accumulates.
        self.assertEqual(off[0]["target_wz"], 0.0)
        self.assertEqual(on[0]["target_wz"], 0.0)
        self.assertAlmostEqual(off[1]["target_wz"], 0.7 * 0.1, places=12)
        self.assertAlmostEqual(on[1]["target_wz"], 0.5 * off[1]["target_wz"], places=12)

    def test_gripper_velocity_is_halved_after_speed_scale(self):
        # Composition order is speed -> precision: with a 2x speed scale,
        # OFF gives 2.0 and ON gives 1.0 for a full-scale trigger demand.
        mapper_off = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper_off.update_runtime_settings(gripper_speed_scale=2.0)
        mapper_on = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper_on.update_runtime_settings(gripper_speed_scale=2.0)
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0]):
            vel_off = mapper_off.action(_action(trigger=1.0))["gripper_vel"]
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0]):
            vel_on = mapper_on.action(
                _action(trigger=1.0, precision=True))["gripper_vel"]
        self.assertAlmostEqual(vel_off, 2.0, places=12)
        self.assertAlmostEqual(vel_on, 0.5 * vel_off, places=12)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class PrecisionRebaseTests(unittest.TestCase):
    def test_mid_latch_toggle_is_continuous_then_halved(self):
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        times = iter([10.0, 10.1, 10.2, 10.3, 10.4, 10.5])
        with patch.object(
            vr_processor_module.time, "time", side_effect=lambda: next(times)
        ):
            latched = mapper.action(_action(pos=(0.0, 0.0, 0.0)))
            self.assertEqual(_targets(latched), (0.0,) * 6)
            moved = mapper.action(_action(pos=(0.02, 0.0, -0.04)))
            pre_toggle = _targets(moved)
            self.assertNotEqual(pre_toggle[:3], (0.0, 0.0, 0.0))
            # Same pose, precision flips ON: the commanded target must not
            # jump at the toggle frame.
            toggled = mapper.action(
                _action(pos=(0.02, 0.0, -0.04), precision=True))
            for before, after in zip(pre_toggle, _targets(toggled)):
                self.assertAlmostEqual(after, before, places=9)
            self.assertTrue(mapper._precision_active)
            # Further motion is halved relative to the toggle-frame target.
            advanced = mapper.action(
                _action(pos=(0.04, 0.0, -0.08), precision=True))
            after = _targets(advanced)
            # Mapped delta is (-dz, -dx, dy): pos z -0.04 -> -0.08 moves
            # mapped x by +0.04; pos x 0.02 -> 0.04 moves mapped y by -0.02.
            self.assertAlmostEqual(after[0], pre_toggle[0] + 0.5 * 0.04, places=9)
            self.assertAlmostEqual(after[1], pre_toggle[1] + 0.5 * -0.02, places=9)
            # Toggling back at the same pose is continuous and restores
            # full rate afterwards.
            restored = mapper.action(_action(pos=(0.04, 0.0, -0.08)))
            for before, after_value in zip(after, _targets(restored)):
                self.assertAlmostEqual(after_value, before, places=9)
            self.assertFalse(mapper._precision_active)
            full_rate = mapper.action(_action(pos=(0.06, 0.0, -0.12)))
            final = _targets(full_rate)
            self.assertAlmostEqual(final[0], after[0] + 0.04, places=9)

    def test_toggle_on_fresh_latch_needs_no_rebase(self):
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0, 10.1]):
            first = mapper.action(_action(pos=(1.0, 2.0, 3.0), precision=True))
            self.assertEqual(_targets(first), (0.0,) * 6)
            self.assertTrue(mapper._precision_active)
            second = mapper.action(
                _action(pos=(1.02, 2.0, 3.0), precision=True))
            # Mapped x moves with -z here (z unchanged): mapped y moves
            # with -x by -0.02, halved.
            self.assertAlmostEqual(second["target_y"], 0.5 * -0.02, places=12)

    def test_disengaged_toggle_tracks_without_rebase(self):
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        with patch.object(vr_processor_module.time, "time",
                          side_effect=[10.0, 10.1, 10.2]):
            mapper.action(_action(enabled=True, pos=(0.0, 0.0, 0.0)))
            idle = mapper.action(
                _action(enabled=False, pos=(5.0, 5.0, 5.0), precision=True))
            self.assertEqual(_targets(idle), (0.0,) * 6)
            self.assertTrue(mapper._precision_active)
            # Re-engaging re-anchors: no jump from the disengaged motion.
            relatch = mapper.action(
                _action(enabled=True, pos=(5.0, 5.0, 5.0), precision=True))
            self.assertEqual(_targets(relatch), (0.0,) * 6)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class PrecisionResetTests(unittest.TestCase):
    def test_reset_returns_backend_to_off(self):
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        with patch.object(vr_processor_module.time, "time",
                          side_effect=[10.0, 10.1, 10.2, 10.3]):
            mapper.action(_action(pos=(0.0, 0.0, 0.0), precision=True))
            self.assertTrue(mapper._precision_active)
            mapper.reset_input_state()
            self.assertFalse(mapper._precision_active)
            # After a release the next latch runs at full rate again.
            mapper.action(_action(pos=(0.0, 0.0, 0.0)))
            moved = mapper.action(_action(pos=(0.0, 0.0, -0.04)))
            self.assertAlmostEqual(moved["target_x"], 0.04, places=12)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class PrecisionSafetyTests(unittest.TestCase):
    def test_clamp_limits_unchanged_and_clamp_is_final(self):
        bounds = {"min": [-0.05, -0.05, -0.05], "max": [0.05, 0.05, 0.05]}
        safety = EEBoundsAndSafety(
            end_effector_bounds=bounds, max_ee_step_m=0.020,
            raise_on_jump=False,
        )
        # Clamp configuration is independent of precision state.
        self.assertEqual(safety.max_ee_step_m, 0.020)
        self.assertEqual(
            safety.end_effector_bounds,
            {"min": [-0.05, -0.05, -0.05], "max": [0.05, 0.05, 0.05]},
        )

        def run(demand):
            return EEBoundsAndSafety(
                end_effector_bounds=bounds, max_ee_step_m=float("inf"),
                raise_on_jump=False,
            ).action({
                "ee.x": demand, "ee.y": 0.0, "ee.z": 0.0,
                "ee.wx": 0.0, "ee.wy": 0.0, "ee.wz": 0.0,
            })["ee.x"]

        # An OFF demand of 0.08 clips to the bound; the same motion under
        # precision (0.04) passes the unchanged clamp untouched.
        self.assertAlmostEqual(run(0.08), 0.05, places=12)
        self.assertAlmostEqual(run(0.5 * 0.08), 0.04, places=12)
        # The clamped ON result equals the clamp applied to the scaled
        # demand, never a raised limit.
        mapper_off = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper_on = MapVRActionToRobotAction(motion_smoothing="Off")
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0, 10.1]):
            mapper_off.action(_action(pos=(0.0, 0.0, 0.0)))
            off = mapper_off.action(_action(pos=(0.0, 0.0, -0.08)))
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0, 10.1]):
            mapper_on.action(_action(pos=(0.0, 0.0, 0.0), precision=True))
            on = mapper_on.action(_action(pos=(0.0, 0.0, -0.08), precision=True))
        self.assertAlmostEqual(on["target_x"], 0.5 * off["target_x"], places=12)
        self.assertAlmostEqual(run(on["target_x"]), on["target_x"], places=12)
        self.assertAlmostEqual(run(off["target_x"]), 0.05, places=12)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None and np is not None,
    "LeRobot processor runtime unavailable",
)
class PrecisionNaturalArcTests(unittest.TestCase):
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

    def _arc_step(self):
        step = EEReferenceAndDelta(
            kinematics=self._Kinematics(),
            end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
            motor_names=["shoulder_pan"],
            natural_wrist_arc=True,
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

    def _run_arc(self, mapper_targets):
        step = self._arc_step()
        step({"action": self._arc_action((0.0,) * 6),
              "observation": {"shoulder_pan.pos": 0.0}})
        out = step({"action": self._arc_action(mapper_targets),
                    "observation": {"shoulder_pan.pos": 0.0}})["action"]
        return np.array([out["ee.x"], out["ee.y"], out["ee.z"]])

    def test_translation_arc_output_is_halved(self):
        mapper_off = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper_on = MapVRActionToRobotAction(motion_smoothing="Off")
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0, 10.1]):
            mapper_off.action(_action(pos=(0.0, 0.0, 0.0)))
            off = mapper_off.action(_action(pos=(0.0, 0.0, -0.02)))
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0, 10.1]):
            mapper_on.action(_action(pos=(0.0, 0.0, 0.0), precision=True))
            on = mapper_on.action(
                _action(pos=(0.0, 0.0, -0.02), precision=True))
        # The arc stage emits absolute EE positions: compare displacements
        # from the latched reference, which halve exactly.
        reference = np.array([0.14, 0.0, 0.0])
        arc_off = self._run_arc(_targets(off)) - reference
        arc_on = self._run_arc(_targets(on)) - reference
        np.testing.assert_allclose(arc_on, 0.5 * arc_off, atol=1e-9)

    def test_small_rotation_arc_output_is_approximately_halved(self):
        # Rotation about source x maps to robot -y under the permanent
        # spatial-world path (at identity EE reference), which swings the
        # pivot offset (which lies along x), so the arc produces genuine
        # rotation-induced translation.
        mapper_off = _wired_mapper(motion_smoothing="Off")
        mapper_on = _wired_mapper(motion_smoothing="Off")
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0, 10.1]):
            mapper_off.action(_action())
            off = mapper_off.action(_action(rot=_quat_x(0.1)))
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0, 10.1]):
            mapper_on.action(_action(precision=True))
            on = mapper_on.action(
                _action(rot=_quat_x(0.1), precision=True))
        reference = np.array([0.14, 0.0, 0.0])
        arc_off = self._run_arc(_targets(off)) - reference
        arc_on = self._run_arc(_targets(on)) - reference
        self.assertGreater(float(np.linalg.norm(arc_off)), 1e-6)
        ratio = float(np.linalg.norm(arc_on) / np.linalg.norm(arc_off))
        self.assertGreater(ratio, 0.48)
        self.assertLess(ratio, 0.52)


@unittest.skipUnless(
    BrowserResolverMirror is not None, "Python resolver mirror unavailable"
)
class MirrorPrecisionSemanticsTests(unittest.TestCase):
    def setUp(self):
        reset_precision_for_tests()

    def tearDown(self):
        reset_precision_for_tests()

    @staticmethod
    def _neutral():
        return {"grip": False, "gripAnalog": 0.0, "trigger": 0.0,
                "buttonA": False, "buttonB": False,
                "joystickX": 0.0, "joystickY": 0.0}

    def test_default_off_and_digital_edge(self):
        mirror = BrowserResolverMirror("Standard", None)
        out = mirror.sample(self._neutral())
        self.assertFalse(out["precision"])
        self.assertFalse(out["precisionToggled"])
        self.assertFalse(is_precision_active())

    def test_digital_first_edge_on_hold_no_retrigger_second_edge_off(self):
        # A fresh resolver starts un-rearmed (stale-hold safety, mirroring
        # the engage fresh latch): neutral frames flow first in practice.
        mirror = BrowserResolverMirror("Standard", None)
        mirror.sample(self._neutral())
        pressed = dict(self._neutral(), buttonA=True)
        first = mirror.sample(pressed)
        self.assertTrue(first["precisionToggled"])
        self.assertTrue(first["precision"])
        held = mirror.sample(pressed)
        self.assertFalse(held["precisionToggled"])
        self.assertTrue(held["precision"])
        released = mirror.sample(self._neutral())
        self.assertFalse(released["precisionToggled"])
        self.assertTrue(released["precision"])
        second = mirror.sample(pressed)
        self.assertTrue(second["precisionToggled"])
        self.assertFalse(second["precision"])
        mirror.sample(self._neutral())

    def test_trigger_analog_crosses_once_with_hysteresis(self):
        bindings = {"grip": "engage", "trigger": "precision_toggle",
                    "face_primary": "none", "face_secondary": "none",
                    "thumbstick_y": "none", "thumbstick_x": "none"}
        mirror = BrowserResolverMirror("Custom", bindings)
        mirror.sample(self._neutral())
        self.assertTrue(mirror.sample(
            dict(self._neutral(), trigger=0.7))["precisionToggled"])
        # Held above threshold: no retrigger. Mid-band: latch holds, still
        # no toggle. Below release: re-arms without toggling.
        self.assertFalse(mirror.sample(
            dict(self._neutral(), trigger=0.7))["precisionToggled"])
        self.assertFalse(mirror.sample(
            dict(self._neutral(), trigger=0.5))["precisionToggled"])
        self.assertTrue(is_precision_active())
        self.assertFalse(mirror.sample(
            dict(self._neutral(), trigger=0.3))["precisionToggled"])
        self.assertTrue(mirror.sample(
            dict(self._neutral(), trigger=0.7))["precisionToggled"])
        self.assertFalse(is_precision_active())

    def test_stick_magnitude_cross_is_direction_agnostic(self):
        bindings = {"grip": "engage", "trigger": "none",
                    "face_primary": "none", "face_secondary": "none",
                    "thumbstick_y": "none", "thumbstick_x": "precision_toggle"}
        mirror = BrowserResolverMirror("Custom", bindings)
        mirror.sample(self._neutral())
        self.assertTrue(mirror.sample(
            dict(self._neutral(), joystickX=0.7))["precisionToggled"])
        mirror.sample(self._neutral())
        self.assertTrue(mirror.sample(
            dict(self._neutral(), joystickX=-0.7))["precisionToggled"])
        self.assertFalse(is_precision_active())

    def test_no_synthetic_toggle_on_mapping_change_state_preserved(self):
        mirror = BrowserResolverMirror("Standard", None)
        mirror.sample(self._neutral())
        mirror.sample(dict(self._neutral(), buttonA=True))
        self.assertTrue(is_precision_active())
        # Switch to Alternative (Alternative binds trigger to Precision Mode;
        # the held face-primary no longer toggles it) while held: no toggle,
        # state preserved.
        outcome = mirror.set_config("Alternative", None)
        self.assertTrue(outcome["changed"])
        held = mirror.sample(dict(self._neutral(), buttonA=True))
        self.assertFalse(held["precisionToggled"])
        self.assertTrue(held["precision"])
        # Back to Standard with A still held: still no toggle until a
        # neutral sample re-arms the input.
        mirror.set_config("Standard", None)
        again = mirror.sample(dict(self._neutral(), buttonA=True))
        self.assertFalse(again["precisionToggled"])
        self.assertTrue(again["precision"])
        mirror.sample(self._neutral())
        toggled = mirror.sample(dict(self._neutral(), buttonA=True))
        self.assertTrue(toggled["precisionToggled"])
        self.assertFalse(toggled["precision"])

    def test_session_global_shared_between_mirrors(self):
        left = BrowserResolverMirror("Standard", None)
        right = BrowserResolverMirror("Standard", None)
        left.sample(self._neutral())
        right.sample(self._neutral())
        left.sample(dict(self._neutral(), buttonA=True))
        self.assertTrue(is_precision_active())
        observed = right.sample(self._neutral())
        self.assertTrue(observed["precision"])
        self.assertFalse(observed["precisionToggled"])

    def test_x_side_face_primary_toggles_same_global_mode(self):
        # The resolver abstraction does not distinguish hands: right A and
        # left X both arrive as the shared face_primary input.  A toggle
        # from the left (X) side drives the SAME session-global mode the
        # right (A) side observes.  Accepted limitation: simultaneous A+X
        # edges toggle twice and net no state change (pinned separately).
        right_hand = BrowserResolverMirror("Standard", None)
        left_hand = BrowserResolverMirror("Standard", None)
        right_hand.sample(self._neutral())
        left_hand.sample(self._neutral())
        x_edge = left_hand.sample(dict(self._neutral(), buttonA=True))
        self.assertTrue(x_edge["precisionToggled"])
        self.assertTrue(is_precision_active())
        a_side = right_hand.sample(self._neutral())
        self.assertTrue(a_side["precision"])
        self.assertFalse(a_side["precisionToggled"])

    def test_force_release_lifecycle_resets_editor_preserves(self):
        mirror = BrowserResolverMirror("Standard", None)
        mirror.sample(self._neutral())
        mirror.sample(dict(self._neutral(), buttonA=True))
        self.assertTrue(is_precision_active())
        mirror.force_release("mapping-editor-open")
        self.assertTrue(is_precision_active())
        mirror.force_release("ui-button-interaction")
        self.assertTrue(is_precision_active())
        mirror.force_release("connection:closed")
        self.assertFalse(is_precision_active())

    def test_suspension_inhibit_blocks_toggle_until_neutral_rearm(self):
        # E1.3: while inhibited, crossings toggle nothing and change no
        # state; an input held through the suspension cannot toggle until
        # it reads neutral once after resume; the next crossing toggles once.
        mirror = BrowserResolverMirror("Alternative", None)
        mirror.sample(self._neutral())
        mirror.set_precision_inhibited(True)
        crossed = mirror.sample(dict(self._neutral(), trigger=0.7))
        self.assertFalse(crossed["precisionToggled"])
        self.assertFalse(crossed["precision"])
        held = mirror.sample(dict(self._neutral(), trigger=0.7))
        self.assertFalse(held["precisionToggled"])
        mirror.sample(self._neutral())
        recross = mirror.sample(dict(self._neutral(), trigger=0.7))
        self.assertFalse(recross["precisionToggled"])
        self.assertFalse(is_precision_active())
        mirror.set_precision_inhibited(False)
        still_held = mirror.sample(dict(self._neutral(), trigger=0.7))
        self.assertFalse(still_held["precisionToggled"])
        self.assertFalse(still_held["precision"])
        mirror.sample(self._neutral())
        retoggle = mirror.sample(dict(self._neutral(), trigger=0.7))
        self.assertTrue(retoggle["precisionToggled"])
        self.assertTrue(retoggle["precision"])

    def test_missing_object3d_preserves_precision_and_requires_neutral(self):        # E1.3: missing-object3d is a pose/engage suspension, not a
        # lifecycle boundary: Precision stays ON, the held input cannot
        # toggle until neutral, and the next edge toggles exactly once.
        mirror = BrowserResolverMirror("Standard", None)
        mirror.sample(self._neutral())
        mirror.sample(dict(self._neutral(), buttonA=True))
        self.assertTrue(is_precision_active())
        mirror.force_release("missing-object3d")
        self.assertTrue(is_precision_active())
        held = mirror.sample(dict(self._neutral(), buttonA=True))
        self.assertFalse(held["precisionToggled"])
        self.assertTrue(held["precision"])
        mirror.sample(self._neutral())
        retoggle = mirror.sample(dict(self._neutral(), buttonA=True))
        self.assertTrue(retoggle["precisionToggled"])
        self.assertFalse(retoggle["precision"])

    def test_consumed_trigger_is_released_for_precision_only(self):
        # E1.5: a UI-consumed trigger press never toggles and never changes
        # state; the other precision-bound input still toggles while the
        # trigger is consumed; the held trigger cannot edge after the consume
        # ends until neutral; the next deliberate press toggles exactly once.
        bindings = {"grip": "engage", "trigger": "precision_toggle",
                    "face_primary": "precision_toggle",
                    "face_secondary": "none",
                    "thumbstick_y": "none", "thumbstick_x": "none"}
        mirror = BrowserResolverMirror("Custom", bindings)
        mirror.sample(self._neutral())
        consumed = mirror.sample(dict(
            self._neutral(), trigger=0.7, triggerUiConsumed=True))
        self.assertFalse(consumed["precisionToggled"])
        self.assertFalse(consumed["precision"])
        consumed_held = mirror.sample(dict(
            self._neutral(), trigger=0.7, triggerUiConsumed=True))
        self.assertFalse(consumed_held["precisionToggled"])
        self.assertFalse(is_precision_active())
        face_edge = mirror.sample(dict(
            self._neutral(), buttonA=True, trigger=0.7,
            triggerUiConsumed=True))
        self.assertTrue(face_edge["precisionToggled"])
        self.assertTrue(face_edge["precision"])
        held_after = mirror.sample(dict(self._neutral(), trigger=0.7))
        self.assertFalse(held_after["precisionToggled"])
        self.assertTrue(held_after["precision"])
        mirror.sample(self._neutral())
        fresh = mirror.sample(dict(self._neutral(), trigger=0.7))
        self.assertTrue(fresh["precisionToggled"])
        self.assertFalse(fresh["precision"])

    def test_non_true_consume_flag_acts_unconsumed(self):
        # Only triggerUiConsumed === True consumes; absent and non-true
        # values sample the trigger normally.
        mirror = BrowserResolverMirror("Alternative", None)
        mirror.sample(self._neutral())
        loose = mirror.sample(dict(self._neutral(), trigger=0.7,
                                   triggerUiConsumed=1))
        self.assertTrue(loose["precisionToggled"])
        self.assertTrue(loose["precision"])

    def test_simultaneous_two_hand_edges_toggle_twice_net_off(self):
        # Documented behavior: the resolvers share no frame clock, so each
        # hand's own false->true edge toggles unconditionally (last sample
        # wins). Edges from both hands in the same frame therefore toggle
        # twice and net OFF; operators press on one hand. Deliberately NOT
        # frame-timing logic: there is no shared frame concept at the
        # resolver layer.
        left = BrowserResolverMirror("Standard", None)
        right = BrowserResolverMirror("Standard", None)
        left.sample(self._neutral())
        right.sample(self._neutral())
        first = left.sample(dict(self._neutral(), buttonA=True))
        self.assertTrue(first["precisionToggled"])
        self.assertTrue(first["precision"])
        second = right.sample(dict(self._neutral(), buttonA=True))
        self.assertTrue(second["precisionToggled"])
        self.assertFalse(second["precision"])
        self.assertFalse(is_precision_active())
        # A later single-hand edge (after release + re-press) toggles ON.
        left.sample(self._neutral())
        right.sample(self._neutral())
        third = right.sample(dict(self._neutral(), buttonA=True))
        self.assertTrue(third["precisionToggled"])
        self.assertTrue(third["precision"])

    def test_malformed_precision_inputs_fail_neutral_cannot_toggle(self):
        # Trigger-bound precision with NaN / out-of-range stick values must
        # fail neutral (no press, latch cleared) and must never toggle.
        trigger_map = {"grip": "engage", "trigger": "precision_toggle",
                       "face_primary": "none", "face_secondary": "none",
                       "thumbstick_y": "none", "thumbstick_x": "none"}
        mirror = BrowserResolverMirror("Custom", trigger_map)
        mirror.sample(self._neutral())
        nan_out = mirror.sample(dict(self._neutral(), trigger=float("nan")))
        self.assertFalse(nan_out["precisionToggled"])
        self.assertFalse(nan_out["precision"])
        self.assertFalse(is_precision_active())
        # A malformed frame leaves no armed latch behind: a later valid
        # cross still toggles exactly once from a clean edge.
        self.assertTrue(mirror.sample(
            dict(self._neutral(), trigger=0.7))["precisionToggled"])
        self.assertTrue(is_precision_active())
        stick_map = {"grip": "engage", "trigger": "none",
                     "face_primary": "none", "face_secondary": "none",
                     "thumbstick_y": "none", "thumbstick_x": "precision_toggle"}
        stick = BrowserResolverMirror("Custom", stick_map)
        stick.sample(self._neutral())
        for bad_axis in (float("nan"), 2.0, -2.0, 100.0, float("inf")):
            with self.subTest(axis=bad_axis):
                bad = stick.sample(dict(self._neutral(), joystickX=bad_axis))
                self.assertFalse(bad["precisionToggled"])
        # The session is still ON from the trigger toggle above (shared
        # global); a valid stick cross toggles it back OFF exactly once.
        stick.sample(self._neutral())
        off = stick.sample(dict(self._neutral(), joystickX=0.7))
        self.assertTrue(off["precisionToggled"])
        self.assertFalse(off["precision"])


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class MidLatchSpeedChangeTests(unittest.TestCase):
    """Speed-scale changes apply live without touching latch references.

    Only precision toggles trigger the rebase path; gripper/wrist speed
    changes must neither move references nor cause a target jump.
    """

    def test_speed_changes_keep_references_and_target_continuous(self):
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        times = iter([10.0, 10.1, 10.2, 10.3])
        with patch.object(
            vr_processor_module.time, "time", side_effect=lambda: next(times)
        ):
            mapper.action(_action(pos=(0.0, 0.0, 0.0), trigger=1.0))
            before = mapper.action(_action(pos=(0.02, 0.0, -0.04), trigger=1.0))
            ref_before = (mapper._pos_reference, mapper._quat_reference)
            changed = mapper.update_runtime_settings(
                gripper_speed_scale=0.25, wrist_roll_speed_scale=1.5
            )
            self.assertTrue(changed)
            self.assertEqual(mapper._pos_reference, ref_before[0])
            self.assertEqual(mapper._quat_reference, ref_before[1])
            after = mapper.action(_action(pos=(0.02, 0.0, -0.04), trigger=1.0))
            # Translation/rotation targets are bit-identical at the same
            # pose: speeds only affect gripper velocity and future roll
            # accumulation, never latched references.
            self.assertEqual(_targets(after)[:6], _targets(before)[:6])
            self.assertNotEqual(
                after["gripper_vel"], before["gripper_vel"])
            self.assertAlmostEqual(
                after["gripper_vel"], 0.25 * before["gripper_vel"], places=12)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class ControllerPacketValidationTests(unittest.TestCase):
    def test_precision_wire_flag_contract(self):
        from telerobot.controller.controller import Controller

        base = {"enabled": False, "pos": [0.0, 0.0, 0.0],
                "rot": [0.0, 0.0, 0.0, 1.0], "joystickX": 0.0, "trigger": 0.5}
        self.assertTrue(Controller._valid_controller_observation(dict(base)))
        self.assertTrue(Controller._valid_controller_observation(
            dict(base, precision=False)))
        self.assertTrue(Controller._valid_controller_observation(
            dict(base, precision=True)))
        for bad in ("true", 1, 0, None, [], {}):
            self.assertFalse(
                Controller._valid_controller_observation(
                    dict(base, precision=bad)),
                msg=f"precision={bad!r}",
            )


if __name__ == "__main__":
    unittest.main()

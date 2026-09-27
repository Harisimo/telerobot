"""E1 universal Gripper Speed + Wrist Roll Speed tests (no hardware).

* Canonical tables: gripper Slow=0.625 / Normal=1.25 / Fast=1.875 and wrist
  roll Slow=1.125 / Normal=1.5 / Fast=1.875 over the 0.7 rad/s base
  (0.7875 / 1.05 / 1.3125 rad/s effective) — linear symmetric spacing
  around Normal (0.625 gripper step, 0.2625 rad/s wrist step); unknown modes
  normalize to Normal; the launcher mirror agrees with the backend tables.
* Gripper: linear spacing is exact before the (unchanged, final) safety
  clamp; digital open/close at full selected rate; analog proportional;
  precision halves the demand.
* Wrist roll: default mapper scale 1.0 keeps the historical 0.7 rad/s rate
  for direct construction while the runtime Normal resolves to 1.5; digital
  left/right at full selected rate; analog proportional; no direction
  inversion; translation and non-roll orientation unaffected; precision
  halves accumulation.
* Alternative path: A -> roll right, B -> roll left, thumbstick Y up ->
  open / down -> close, thumbstick X free, clutch unchanged.
* Custom: precision_toggle selectable on digital and analog inputs with
  universal speed behavior.
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

import launcher.launcher_options as launcher_options
from telerobot.config import (
    GRIPPER_SPEED_SCALES,
    WRIST_ROLL_BASE_RATE_RAD_S,
    WRIST_ROLL_SPEED_SCALES,
    gripper_speed_scale_for_mode,
    normalize_gripper_speed_mode,
    normalize_wrist_roll_speed_mode,
    wrist_roll_rate_for_mode,
    wrist_roll_speed_scale_for_mode,
)

try:
    import telerobot.controller.vr_processor as vr_processor_module
    from telerobot.controller.vr_processor import MapVRActionToRobotAction
except Exception:  # pragma: no cover - exercised by minimal hosts
    vr_processor_module = None
    MapVRActionToRobotAction = None

try:
    from tests.integration.teleop.resolver import (
        BrowserResolverMirror,
        reset_precision_for_tests,
    )
except Exception:  # pragma: no cover - exercised by minimal hosts
    BrowserResolverMirror = None
    reset_precision_for_tests = None

try:
    from telerobot.cli import apply_runtime_settings_to_controller
except Exception:  # pragma: no cover - exercised by minimal hosts
    apply_runtime_settings_to_controller = None


class CanonicalSpeedTableTests(unittest.TestCase):
    def test_gripper_scales_linear_symmetric_around_normal(self):
        self.assertEqual(GRIPPER_SPEED_SCALES["Slow"], 0.625)
        self.assertEqual(GRIPPER_SPEED_SCALES["Normal"], 1.25)
        self.assertEqual(GRIPPER_SPEED_SCALES["Fast"], 1.875)
        self.assertEqual(
            GRIPPER_SPEED_SCALES["Normal"] - GRIPPER_SPEED_SCALES["Slow"], 0.625)
        self.assertEqual(
            GRIPPER_SPEED_SCALES["Fast"] - GRIPPER_SPEED_SCALES["Normal"], 0.625)
        self.assertEqual(gripper_speed_scale_for_mode("Slow"), 0.625)
        self.assertEqual(gripper_speed_scale_for_mode("Normal"), 1.25)
        self.assertEqual(gripper_speed_scale_for_mode("Fast"), 1.875)

    def test_wrist_roll_scales_and_effective_rates(self):
        self.assertEqual(WRIST_ROLL_BASE_RATE_RAD_S, 0.7)
        self.assertEqual(WRIST_ROLL_SPEED_SCALES["Slow"], 1.125)
        self.assertEqual(WRIST_ROLL_SPEED_SCALES["Normal"], 1.5)
        self.assertEqual(WRIST_ROLL_SPEED_SCALES["Fast"], 1.875)
        self.assertAlmostEqual(wrist_roll_rate_for_mode("Slow"), 0.7875, places=12)
        self.assertAlmostEqual(wrist_roll_rate_for_mode("Normal"), 1.05, places=12)
        self.assertAlmostEqual(wrist_roll_rate_for_mode("Fast"), 1.3125, places=12)
        self.assertAlmostEqual(
            wrist_roll_rate_for_mode("Normal")
            - wrist_roll_rate_for_mode("Slow"), 0.2625, places=12)
        self.assertAlmostEqual(
            wrist_roll_rate_for_mode("Fast")
            - wrist_roll_rate_for_mode("Normal"), 0.2625, places=12)
        # Scale/rate consistency through the shared base (binary float
        # division is inexact: 1.05/0.7 reads 1.4999999999999998).
        self.assertAlmostEqual(
            wrist_roll_speed_scale_for_mode("Normal"),
            wrist_roll_rate_for_mode("Normal") / WRIST_ROLL_BASE_RATE_RAD_S,
            places=12,
        )

    def test_unknown_modes_normalize_to_normal(self):
        for bad in (None, True, 42, "", "slow", "TURBO", "Off", "Medium"):
            with self.subTest(mode=bad):
                self.assertEqual(normalize_gripper_speed_mode(bad), "Normal")
                self.assertEqual(normalize_wrist_roll_speed_mode(bad), "Normal")
                self.assertEqual(gripper_speed_scale_for_mode(bad), 1.25)
                self.assertEqual(wrist_roll_speed_scale_for_mode(bad), 1.5)

    def test_launcher_mirror_agrees_with_backend(self):
        self.assertEqual(
            dict(launcher_options.GRIPPER_SPEED_SCALES), dict(GRIPPER_SPEED_SCALES)
        )
        self.assertEqual(
            dict(launcher_options.WRIST_ROLL_SPEED_SCALES),
            dict(WRIST_ROLL_SPEED_SCALES),
        )
        self.assertEqual(
            launcher_options.WRIST_ROLL_BASE_RATE_RAD_S, WRIST_ROLL_BASE_RATE_RAD_S
        )
        for mode in ("Slow", "Normal", "Fast"):
            self.assertEqual(
                launcher_options.gripper_speed_scale_for_mode(mode),
                gripper_speed_scale_for_mode(mode),
            )
            self.assertEqual(
                launcher_options.wrist_roll_speed_scale_for_mode(mode),
                wrist_roll_speed_scale_for_mode(mode),
            )
            self.assertEqual(
                launcher_options.wrist_roll_rate_for_mode(mode),
                wrist_roll_rate_for_mode(mode),
            )
        self.assertIn("wrist_roll_speed_mode", launcher_options.TELEOP_SETTING_OPTIONS)
        self.assertEqual(
            launcher_options.TELEOP_SETTING_DEFAULTS["wrist_roll_speed_mode"],
            "Normal",
        )


def _mapper_action(*, trigger=0.5, joystick_x=0.0, precision=False):
    return {
        "enabled": True,
        "pos": [0.0, 0.0, 0.0],
        "rot": [0.0, 0.0, 0.0, 1.0],
        "joystickX": joystick_x,
        "trigger": trigger,
        "precision": precision,
    }


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class GripperSpeedMapperTests(unittest.TestCase):
    def _velocity(self, *, trigger, speed_scale, precision=False):
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper.update_runtime_settings(gripper_speed_scale=speed_scale)
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0]):
            return mapper.action(
                _mapper_action(trigger=trigger, precision=precision)
            )["gripper_vel"]

    def test_linear_spacing_exact_at_canonical_scales(self):
        # "Press Trigger to Open": trigger 1.0 -> +1.0 base demand.
        self.assertAlmostEqual(
            self._velocity(trigger=1.0, speed_scale=0.625), 0.625, places=12
        )
        self.assertAlmostEqual(
            self._velocity(trigger=1.0, speed_scale=1.25), 1.25, places=12
        )
        self.assertAlmostEqual(
            self._velocity(trigger=1.0, speed_scale=1.875), 1.875, places=12
        )

    def test_digital_open_close_full_selected_rate_both_modes(self):
        # Open direction (trigger 1.0) and close direction (trigger 0.0).
        self.assertAlmostEqual(
            self._velocity(trigger=1.0, speed_scale=0.625), 0.625, places=12
        )
        self.assertAlmostEqual(
            self._velocity(trigger=0.0, speed_scale=0.625), -0.625, places=12
        )
        self.assertAlmostEqual(
            self._velocity(trigger=1.0, speed_scale=1.875), 1.875, places=12
        )
        self.assertAlmostEqual(
            self._velocity(trigger=0.0, speed_scale=1.875), -1.875, places=12
        )

    def test_analog_proportional_at_all_speeds(self):
        # trigger 0.75 -> +50% demand; 0.25 -> -50%; 0.5 -> neutral.
        for scale, expected in ((0.625, 0.3125), (1.25, 0.625), (1.875, 0.9375)):
            with self.subTest(scale=scale):
                self.assertAlmostEqual(
                    self._velocity(trigger=0.75, speed_scale=scale),
                    expected, places=12,
                )
                self.assertAlmostEqual(
                    self._velocity(trigger=0.25, speed_scale=scale),
                    -expected, places=12,
                )
                self.assertAlmostEqual(
                    self._velocity(trigger=0.5, speed_scale=scale), 0.0, places=12
                )

    def test_precision_halves_demand_at_every_speed(self):
        for scale in (0.625, 1.25, 1.875):
            with self.subTest(scale=scale):
                plain = self._velocity(trigger=1.0, speed_scale=scale)
                precise = self._velocity(
                    trigger=1.0, speed_scale=scale, precision=True)
                self.assertAlmostEqual(precise, 0.5 * plain, places=12)
        # Pinned absolute composition: Fast x 0.5 = 0.9375, Normal x 0.5 = 0.625.
        self.assertAlmostEqual(
            self._velocity(trigger=1.0, speed_scale=1.875, precision=True),
            0.9375, places=12)
        self.assertAlmostEqual(
            self._velocity(trigger=1.0, speed_scale=1.25, precision=True),
            0.625, places=12)

    def test_close_trigger_mode_direction_preserved(self):
        mapper = MapVRActionToRobotAction(
            motion_smoothing="Off", gripper_trigger_mode="Press Trigger to Close"
        )
        mapper.update_runtime_settings(gripper_speed_scale=1.875)
        with patch.object(vr_processor_module.time, "time", side_effect=[10.0]):
            vel = mapper.action(_mapper_action(trigger=1.0))["gripper_vel"]
        # Close mode inverts the direction; speed still applies.
        self.assertAlmostEqual(vel, -1.875, places=12)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class WristRollSpeedMapperTests(unittest.TestCase):
    def _roll_pair(self, *, joystick_x, wrist_scale):
        """Run OFF/ON mapper pairs; return (off, on) target_wz values."""
        mapper_off = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper_off.update_runtime_settings(wrist_roll_speed_scale=wrist_scale)
        mapper_on = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper_on.update_runtime_settings(wrist_roll_speed_scale=wrist_scale)
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0, 10.1]
        ):
            mapper_off.action(_mapper_action(joystick_x=joystick_x))
            off = mapper_off.action(_mapper_action(joystick_x=joystick_x))
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0, 10.1]
        ):
            mapper_on.action(
                _mapper_action(joystick_x=joystick_x, precision=True))
            on = mapper_on.action(
                _mapper_action(joystick_x=joystick_x, precision=True))
        return off["target_wz"], on["target_wz"]

    def test_direct_mapper_default_scale_and_rate_unchanged(self):
        # Direct construction without runtime settings keeps the historical
        # neutral defaults (scale 1.0, 0.7 rad/s); it is intentionally not a
        # canonical mode (below Slow), only the runtime layer resolves modes.
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        self.assertEqual(mapper.wrist_roll_speed_scale, 1.0)
        self.assertEqual(mapper.wrist_roll_rate, 0.7)
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0, 10.1]
        ):
            mapper.action(_mapper_action(joystick_x=1.0))
            out = mapper.action(_mapper_action(joystick_x=1.0))
        self.assertAlmostEqual(out["target_wz"], 0.7 * 0.1, places=12)

    def test_runtime_normal_resolves_to_canonical_rate(self):
        off, _ = self._roll_pair(joystick_x=1.0, wrist_scale=1.5)
        self.assertAlmostEqual(off, 1.05 * 0.1, places=12)

    def test_full_selected_rates(self):
        cases = ((1.125, 0.07875), (1.5, 0.105), (1.875, 0.13125))
        for scale, expected in cases:
            with self.subTest(scale=scale):
                off, _ = self._roll_pair(joystick_x=1.0, wrist_scale=scale)
                self.assertAlmostEqual(off, expected, places=12)
                neg, _ = self._roll_pair(joystick_x=-1.0, wrist_scale=scale)
                self.assertAlmostEqual(neg, -expected, places=12)

    def test_analog_proportional_and_no_inversion(self):
        off_half, _ = self._roll_pair(joystick_x=0.5, wrist_scale=1.5)
        off_full, _ = self._roll_pair(joystick_x=1.0, wrist_scale=1.5)
        self.assertAlmostEqual(off_half, 0.5 * off_full, places=12)
        self.assertGreater(off_full, 0.0)
        off_neg, _ = self._roll_pair(joystick_x=-0.5, wrist_scale=1.5)
        self.assertAlmostEqual(off_neg, -off_half, places=12)

    def test_deadzone_still_neutral(self):
        off, _ = self._roll_pair(joystick_x=0.1, wrist_scale=1.875)
        self.assertEqual(off, 0.0)

    def test_precision_halves_accumulation(self):
        for scale in (1.125, 1.5, 1.875):
            with self.subTest(scale=scale):
                off, on = self._roll_pair(joystick_x=1.0, wrist_scale=scale)
                self.assertAlmostEqual(on, 0.5 * off, places=12)
        # Pinned absolute composition: Fast rate 1.3125 x 0.5 = 0.65625 rad/s.
        _, on_fast = self._roll_pair(joystick_x=1.0, wrist_scale=1.875)
        self.assertAlmostEqual(on_fast, 0.65625 * 0.1, places=12)

    def test_unrelated_axes_unaffected_by_roll_input(self):
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        with patch.object(
            vr_processor_module.time, "time", side_effect=[10.0, 10.1, 10.2, 10.3]
        ):
            mapper.action(_mapper_action())
            still = mapper.action(_mapper_action())
            mapper.action(_mapper_action(joystick_x=1.0))
            rolled = mapper.action(_mapper_action(joystick_x=1.0))
        for key in ("target_x", "target_y", "target_z", "target_wx", "target_wy"):
            self.assertEqual(still[key], 0.0)
            self.assertEqual(rolled[key], 0.0)
        self.assertNotEqual(rolled["target_wz"], 0.0)


@unittest.skipUnless(
    BrowserResolverMirror is not None, "Python resolver mirror unavailable"
)
class AlternativePathTests(unittest.TestCase):
    def setUp(self):
        reset_precision_for_tests()

    def tearDown(self):
        reset_precision_for_tests()

    @staticmethod
    def _physical(**overrides):
        physical = {"grip": False, "gripAnalog": 0.0, "trigger": 0.0,
                    "buttonA": False, "buttonB": False,
                    "joystickX": 0.0, "joystickY": 0.0}
        physical.update(overrides)
        return physical

    def test_alternative_preset_bindings(self):
        from telerobot.control_bindings import alternative_control_bindings

        self.assertEqual(
            alternative_control_bindings(),
            {"grip": "engage", "trigger": "precision_toggle",
             "face_primary": "wrist_roll_right",
             "face_secondary": "wrist_roll_left",
             "thumbstick_y": "gripper_analog", "thumbstick_x": "none"},
        )

    def test_face_buttons_roll_opposite_directions(self):
        mirror = BrowserResolverMirror("Alternative", None)
        mirror.sample(self._physical())
        right = mirror.sample(self._physical(buttonA=True))
        self.assertEqual(right["joystickX"], 1.0)
        mirror.sample(self._physical())
        left = mirror.sample(self._physical(buttonB=True))
        self.assertEqual(left["joystickX"], -1.0)
        both = mirror.sample(self._physical(buttonA=True, buttonB=True))
        self.assertEqual(both["joystickX"], 0.0)

    def test_thumbstick_y_drives_gripper_up_open_down_close(self):
        mirror = BrowserResolverMirror("Alternative", None)
        mirror.sample(self._physical())
        # Up is raw axis -1 -> upNormalized +1 -> wire 1.0 (open).
        up = mirror.sample(self._physical(joystickY=-1.0))
        self.assertAlmostEqual(up["trigger"], 1.0, places=12)
        down = mirror.sample(self._physical(joystickY=1.0))
        self.assertAlmostEqual(down["trigger"], 0.0, places=12)

    def test_thumbstick_x_is_free_and_clutch_unchanged(self):
        mirror = BrowserResolverMirror("Alternative", None)
        mirror.sample(self._physical())
        # Full X deflection contributes nothing (no roll holder, no engage).
        moved = mirror.sample(self._physical(joystickX=1.0))
        self.assertEqual(moved["joystickX"], 0.0)
        self.assertFalse(moved["enabled"])
        # Grip still engages; release still disengages.
        mirror2 = BrowserResolverMirror("Alternative", None)
        mirror2.sample(self._physical())
        engaged = mirror2.sample(self._physical(grip=True))
        self.assertTrue(engaged["enabled"])
        released = mirror2.sample(self._physical())
        self.assertFalse(released["enabled"])

    def test_precision_bound_to_trigger_in_alternative(self):
        # E1.1: the trigger now carries the precision toggle (edge/rearm);
        # faces stay on roll and the stick axes are unchanged.
        from telerobot.control_bindings import alternative_control_bindings

        bindings = alternative_control_bindings()
        self.assertEqual(bindings["trigger"], "precision_toggle")
        self.assertEqual(bindings["grip"], "engage")

    def test_alternative_trigger_toggles_precision_with_hysteresis(self):
        mirror = BrowserResolverMirror("Alternative", None)
        mirror.sample(self._physical())
        on = mirror.sample(self._physical(trigger=0.7))
        self.assertTrue(on["precisionToggled"])
        self.assertTrue(on["precision"])
        # Held trigger never retriggers; the clutch never engages from it.
        held = mirror.sample(self._physical(trigger=0.7))
        self.assertFalse(held["precisionToggled"])
        self.assertTrue(held["precision"])
        self.assertFalse(held["enabled"])
        # The trigger contributes nothing to the gripper output while it
        # carries the toggle action.
        self.assertAlmostEqual(held["trigger"], 0.5, places=12)
        mirror.sample(self._physical())
        off = mirror.sample(self._physical(trigger=0.7))
        self.assertTrue(off["precisionToggled"])
        self.assertFalse(off["precision"])

    def test_alternative_trigger_release_rearms(self):
        mirror = BrowserResolverMirror("Alternative", None)
        mirror.sample(self._physical())
        mirror.sample(self._physical(trigger=0.7))
        # Mid-band holds the latch without toggling; below rearm releases it.
        self.assertFalse(mirror.sample(
            self._physical(trigger=0.5))["precisionToggled"])
        released = mirror.sample(self._physical(trigger=0.3))
        self.assertFalse(released["precisionToggled"])
        self.assertTrue(mirror.sample(
            self._physical(trigger=0.7))["precisionToggled"])


@unittest.skipUnless(
    BrowserResolverMirror is not None, "Python resolver mirror unavailable"
)
class CustomPrecisionSelectableTests(unittest.TestCase):
    def setUp(self):
        reset_precision_for_tests()

    def tearDown(self):
        reset_precision_for_tests()

    def test_precision_toggle_valid_on_every_input(self):
        from telerobot.control_bindings import (
            CONTROL_INPUT_IDS,
            is_compatible_control_action,
            validate_control_bindings,
        )

        for input_id in CONTROL_INPUT_IDS:
            with self.subTest(input=input_id):
                self.assertTrue(
                    is_compatible_control_action(input_id, "precision_toggle"))
        # Each input can carry the toggle in a valid Custom map.
        base = {"grip": "engage", "trigger": "none",
                "face_primary": "none", "face_secondary": "none",
                "thumbstick_y": "none", "thumbstick_x": "none"}
        digital_targets = {"grip": "precision_toggle",
                           "face_primary": "precision_toggle",
                           "face_secondary": "precision_toggle"}
        for input_id, action in digital_targets.items():
            candidate = dict(base, **{input_id: action})
            if input_id == "grip":
                candidate["trigger"] = "engage"
            valid, errors = validate_control_bindings(candidate)
            self.assertTrue(valid, f"{input_id}: {errors}")
        for axis in ("thumbstick_x", "thumbstick_y"):
            candidate = dict(base, **{axis: "precision_toggle"})
            valid, errors = validate_control_bindings(candidate)
            self.assertTrue(valid, f"{axis}: {errors}")
        trigger_map = dict(base, trigger="precision_toggle")
        valid, errors = validate_control_bindings(trigger_map)
        self.assertTrue(valid, errors)

    def test_custom_speed_rules_universal_with_precision(self):
        bindings = {"grip": "engage", "trigger": "none",
                    "face_primary": "precision_toggle",
                    "face_secondary": "gripper_open",
                    "thumbstick_y": "gripper_analog",
                    "thumbstick_x": "wrist_roll_analog"}
        mirror = BrowserResolverMirror("Custom", bindings)
        neutral = {"grip": False, "gripAnalog": 0.0, "trigger": 0.0,
                   "buttonA": False, "buttonB": False,
                   "joystickX": 0.0, "joystickY": 0.0}
        mirror.sample(neutral)
        toggled = mirror.sample(dict(neutral, buttonA=True))
        self.assertTrue(toggled["precisionToggled"])
        self.assertTrue(toggled["precision"])
        # Digital gripper + analog paths still synthesize beside precision.
        opened = mirror.sample(dict(neutral, buttonA=True, buttonB=True))
        self.assertEqual(opened["trigger"], 1.0)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None
    and apply_runtime_settings_to_controller is not None,
    "LeRobot processor runtime or cli unavailable",
)
class RuntimeApplySpeedTests(unittest.TestCase):
    def test_cli_apply_resolves_modes_canonically(self):

        seen = {}

        class _FakeController:
            def update_runtime_settings(self, **kwargs):
                seen.update(kwargs)
                return True

        apply_runtime_settings_to_controller(
            _FakeController(),
            {"gripper_speed_mode": "Fast", "wrist_roll_speed_mode": "Slow"},
        )
        self.assertEqual(seen["gripper_speed_scale"], 1.875)
        self.assertEqual(seen["gripper_speed_mode"], "Fast")
        self.assertEqual(seen["wrist_roll_speed_scale"], 1.125)
        self.assertEqual(seen["wrist_roll_speed_mode"], "Slow")

        seen.clear()
        apply_runtime_settings_to_controller(_FakeController(), {})
        self.assertEqual(seen["gripper_speed_scale"], 1.25)
        self.assertEqual(seen["gripper_speed_mode"], "Normal")
        self.assertEqual(seen["wrist_roll_speed_scale"], 1.5)
        self.assertEqual(seen["wrist_roll_speed_mode"], "Normal")


if __name__ == "__main__":
    unittest.main()

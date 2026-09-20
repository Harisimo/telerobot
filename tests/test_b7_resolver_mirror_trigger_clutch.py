"""B7 mirror unit test: trigger clutch + digital gripper parity (no hardware).

Focused regression for the over-broad trigger-engage pin: the Python
``BrowserResolverMirror`` (``tests/integration/teleop/resolver.py``) must
agree with the real ``bindings.js`` resolver sample-for-sample on the
trigger-clutch + face-digital-gripper combo. The vectors below mirror the
``Trigger clutch + digital gripper on other inputs`` block in
``tests/test_b7_bindings.js`` one-for-one, so the two suites prove
cross-stack parity by construction; axis-analog cases prove X/Y parity
(X gripper left->0/right->1, Y gripper down->0/up->1, Y roll up->positive);
a final case freezes Standard raw pass-through.
"""

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tests.integration.teleop.resolver import BrowserResolverMirror

COMBO = {
    "grip": "none",
    "trigger": "engage",
    "face_primary": "gripper_close",
    "face_secondary": "gripper_open",
    "thumbstick_y": "none",
    "thumbstick_x": "none",
}

AXIS_GRIPPER_X = {
    "grip": "engage",
    "trigger": "none",
    "face_primary": "none",
    "face_secondary": "none",
    "thumbstick_y": "none",
    "thumbstick_x": "gripper_analog",
}

AXIS_GRIPPER_Y = {
    "grip": "engage",
    "trigger": "none",
    "face_primary": "none",
    "face_secondary": "none",
    "thumbstick_y": "gripper_analog",
    "thumbstick_x": "wrist_roll_analog",
}

AXIS_ROLL_Y = {
    "grip": "engage",
    "trigger": "none",
    "face_primary": "none",
    "face_secondary": "none",
    "thumbstick_y": "wrist_roll_analog",
    "thumbstick_x": "none",
}

GRIP_ANALOG = {
    "grip": "gripper_analog",
    "trigger": "engage",
    "face_primary": "none",
    "face_secondary": "none",
    "thumbstick_y": "none",
    "thumbstick_x": "none",
}

TRIGGER_ANALOG_ONLY = {
    "grip": "engage",
    "trigger": "gripper_analog",
    "face_primary": "none",
    "face_secondary": "none",
    "thumbstick_y": "none",
    "thumbstick_x": "none",
}


def phys(**overrides):
    base = {"grip": False, "gripAnalog": 0.0, "trigger": 0.0,
            "buttonA": False, "buttonB": False, "joystickX": 0.0,
            "joystickY": 0.0}
    base.update(overrides)
    return base


class MirrorTriggerClutchTest(unittest.TestCase):
    def test_face_digitals_command_gripper_under_trigger_clutch(self):
        mirror = BrowserResolverMirror("Custom", dict(COMBO))
        out = mirror.sample(phys(trigger=0.0))
        self.assertIs(out["enabled"], False)
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=1.0))
        self.assertIs(out["enabled"], True)
        self.assertIs(out["engageRising"], True)
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=1.0, buttonB=True))
        self.assertIs(out["enabled"], True)
        self.assertEqual(out["trigger"], 1.0)
        out = mirror.sample(phys(trigger=1.0, buttonA=True))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(trigger=1.0, buttonA=True, buttonB=True))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=0.0))
        self.assertIs(out["enabled"], False)
        self.assertIs(out["engageFalling"], True)
        self.assertEqual(out["trigger"], 0.5)

    def test_axis_x_gripper_analog_signs(self):
        # Parity with bindings.js axis synthesis: X maps left->0/right->1,
        # malformed X neutralizes to 0.5.
        mirror = BrowserResolverMirror("Custom", dict(AXIS_GRIPPER_X))
        out = mirror.sample(phys(joystickX=-1.0))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(joystickX=1.0))
        self.assertEqual(out["trigger"], 1.0)
        out = mirror.sample(phys(joystickX=0.0))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(joystickX="bogus"))
        self.assertEqual(out["trigger"], 0.5)

    def test_axis_y_gripper_analog_signs(self):
        # Parity with bindings.js axis synthesis under the production Y-up
        # sign convention (upNormalized = rawY * -1): up->1, down->0,
        # malformed Y neutralizes to 0.5.
        mirror = BrowserResolverMirror("Custom", dict(AXIS_GRIPPER_Y))
        out = mirror.sample(phys(joystickY=-1.0))
        self.assertEqual(out["trigger"], 1.0)
        out = mirror.sample(phys(joystickY=1.0))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(joystickY=0.0))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(joystickY="bogus"))
        self.assertEqual(out["trigger"], 0.5)

    def test_axis_y_roll_analog_signs(self):
        # Y-axis roll maps up->positive via the Y-up sign; malformed Y
        # neutralizes to 0.
        mirror = BrowserResolverMirror("Custom", dict(AXIS_ROLL_Y))
        out = mirror.sample(phys(joystickY=-1.0))
        self.assertEqual(out["joystickX"], 1.0)
        out = mirror.sample(phys(joystickY=1.0))
        self.assertEqual(out["joystickX"], -1.0)
        out = mirror.sample(phys(joystickY=0.0))
        self.assertEqual(out["joystickX"], 0.0)
        out = mirror.sample(phys(joystickY="bogus"))
        self.assertEqual(out["joystickX"], 0.0)

    def test_standard_raw_passthrough_frozen(self):
        mirror = BrowserResolverMirror("Standard", None)
        mirror.sample(phys())
        out = mirror.sample(phys(grip=True, trigger=0.7, joystickX=0.3))
        self.assertIs(out["enabled"], True)
        self.assertEqual(out["trigger"], 0.7)
        self.assertEqual(out["joystickX"], 0.3)


class MirrorGripAnalogTest(unittest.TestCase):
    """Grip-analog holder parity: the Python mirror must agree with the real
    ``bindings.js`` resolver sample-for-sample (vectors mirror the
    grip-analog block in ``tests/test_b7_bindings.js`` one-for-one)."""

    def test_grip_holder_matches_trigger_holder_sweep(self):
        # Dual-resolver lockstep in BOTH gripper_trigger_mode values: the
        # analog wire bypasses the open/close flip, so wire parity is
        # mode-independent (raw 0.0 is a full-scale direction command on
        # both holders; half-press 0.5 is hold-neutral).
        for mode in ("Press Trigger to Open", "Press Trigger to Close"):
            with self.subTest(mode=mode):
                grip_mirror = BrowserResolverMirror(
                    "Custom", dict(GRIP_ANALOG), mode)
                trig_mirror = BrowserResolverMirror(
                    "Custom", dict(TRIGGER_ANALOG_ONLY), mode)
                for value in (0.0, 0.25, 0.5, 0.75, 1.0):
                    with self.subTest(value=value):
                        grip_out = grip_mirror.sample(
                            phys(grip=False, gripAnalog=value, trigger=0.0))
                        trig_out = trig_mirror.sample(
                            phys(grip=False, gripAnalog=0.0, trigger=value))
                        self.assertEqual(grip_out["trigger"], value)
                        self.assertEqual(trig_out["trigger"], value)
                        self.assertEqual(grip_out["trigger"], trig_out["trigger"])

    def test_analog_wire_is_mode_independent(self):
        # The same holder value wires byte-identical under Open and Close.
        for value in (0.0, 0.25, 0.5, 0.75, 1.0):
            with self.subTest(value=value):
                grip_open = BrowserResolverMirror(
                    "Custom", dict(GRIP_ANALOG), "Press Trigger to Open")
                grip_close = BrowserResolverMirror(
                    "Custom", dict(GRIP_ANALOG), "Press Trigger to Close")
                trig_open = BrowserResolverMirror(
                    "Custom", dict(TRIGGER_ANALOG_ONLY), "Press Trigger to Open")
                trig_close = BrowserResolverMirror(
                    "Custom", dict(TRIGGER_ANALOG_ONLY), "Press Trigger to Close")
                go_out = grip_open.sample(
                    phys(grip=False, gripAnalog=value, trigger=0.0))
                gc_out = grip_close.sample(
                    phys(grip=False, gripAnalog=value, trigger=0.0))
                to_out = trig_open.sample(
                    phys(grip=False, gripAnalog=0.0, trigger=value))
                tc_out = trig_close.sample(
                    phys(grip=False, gripAnalog=0.0, trigger=value))
                self.assertEqual(go_out["trigger"], gc_out["trigger"])
                self.assertEqual(to_out["trigger"], tc_out["trigger"])
                self.assertEqual(go_out["trigger"], to_out["trigger"])

    def test_malformed_lockstep_both_holders_both_modes(self):
        # Malformed vectors neutralize to exactly 0.5 on both holders in
        # both modes (never a motion command).
        for mode in ("Press Trigger to Open", "Press Trigger to Close"):
            with self.subTest(mode=mode):
                grip_mirror = BrowserResolverMirror(
                    "Custom", dict(GRIP_ANALOG), mode)
                trig_mirror = BrowserResolverMirror(
                    "Custom", dict(TRIGGER_ANALOG_ONLY), mode)
                for bad in (float("nan"), "bogus", 2.5, -0.5, 1.0 + 2e-6):
                    with self.subTest(bad=bad):
                        grip_out = grip_mirror.sample(
                            phys(grip=False, gripAnalog=bad, trigger=0.0))
                        trig_out = trig_mirror.sample(
                            phys(grip=False, gripAnalog=0.0, trigger=bad))
                        self.assertEqual(grip_out["trigger"], 0.5)
                        self.assertEqual(trig_out["trigger"], 0.5)
                        self.assertEqual(
                            grip_out["trigger"], trig_out["trigger"])

    def test_trigger_continuity_hold_mirrors_grip(self):
        # Symmetric continuity-hold: mapping-apply-then-move pins and
        # releases identically for the trigger holder as for the grip
        # holder (mirrors the (e) continuity block in test_b7_bindings.js).
        trig_face_clutch = {
            "grip": "none",
            "trigger": "gripper_analog",
            "face_primary": "engage",
            "face_secondary": "none",
            "thumbstick_y": "none",
            "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Standard", None)
        out = mirror.sample(phys(grip=False, gripAnalog=0.0, trigger=0.7))
        self.assertEqual(out["trigger"], 0.7)
        mirror.set_config("Custom", dict(trig_face_clutch))
        out = mirror.sample(phys(grip=False, gripAnalog=0.0, trigger=0.7))
        self.assertEqual(out["trigger"], 0.7)
        out = mirror.sample(phys(grip=False, gripAnalog=0.0, trigger=0.2))
        self.assertEqual(out["trigger"], 0.2)
        out = mirror.sample(phys(grip=False, gripAnalog=0.0, trigger=0.0))
        self.assertEqual(out["trigger"], 0.0)

    def test_clutch_grip_never_leaks_analog(self):
        mirror = BrowserResolverMirror("Standard", None)
        for value in (0.0, 0.25, 0.5, 0.75, 1.0):
            with self.subTest(value=value):
                out = mirror.sample(
                    phys(grip=False, gripAnalog=value, trigger=0.3))
                self.assertEqual(out["trigger"], 0.3)
                self.assertIs(out["enabled"], False)
        mirror.sample(phys())
        out = mirror.sample(phys(grip=True, gripAnalog=0.9, trigger=0.3))
        self.assertIs(out["enabled"], True)
        self.assertEqual(out["trigger"], 0.3)

    def test_grip_not_holder_has_no_effect(self):
        mirror = BrowserResolverMirror("Custom", dict(AXIS_GRIPPER_Y))
        for value in (0.0, 0.5, 1.0):
            with self.subTest(value=value):
                out = mirror.sample(
                    phys(gripAnalog=value, joystickY=0.0))
                self.assertEqual(out["trigger"], 0.5)

    def test_malformed_grip_analog_neutralizes(self):
        mirror = BrowserResolverMirror("Custom", dict(GRIP_ANALOG))
        # NOTE: numeric strings (e.g. "0.9") are NOT in this list: the Python
        # mirror coerces them via float(), exactly as it does for the trigger
        # holder (pre-existing mirror boundary; the browser resolver is
        # strict typeof===number for both). Same function => same handling.
        for bad in (float("nan"), float("inf"), float("-inf"), None,
                    "bogus", "", [0.5], {"v": 1}, {}, 2.5, -0.5):
            with self.subTest(bad=bad):
                out = mirror.sample(
                    phys(grip=False, gripAnalog=bad, trigger=0.0))
                self.assertIs(out["enabled"], False)
                self.assertEqual(out["trigger"], 0.5)

    def test_duplicate_gripper_holders_are_valid(self):
        from telerobot.control_bindings import validate_control_bindings
        dupe_trigger = dict(GRIP_ANALOG, trigger="gripper_analog")
        dupe_trigger["face_primary"] = "engage"
        valid, errors = validate_control_bindings(dupe_trigger)
        self.assertTrue(valid, errors)
        self.assertEqual(errors, [])
        dupe_axis = dict(GRIP_ANALOG, thumbstick_x="gripper_analog")
        dupe_axis["trigger"] = "none"
        dupe_axis["face_primary"] = "engage"
        valid, errors = validate_control_bindings(dupe_axis)
        self.assertTrue(valid, errors)
        self.assertEqual(errors, [])


class MirrorEpsilonBandTest(unittest.TestCase):
    """1e-6 float-rounding band parity with production ``bindings.js``.

    Vectors mirror the epsilon block in ``tests/test_b7_bindings.js``
    one-for-one: just inside the band clamps into range
    (``1+5e-7 -> 1``, ``-5e-7 -> 0``), just outside (``1+2e-6``) is
    malformed (trigger/gripper neutral 0.5, roll neutral 0).
    """

    def test_trigger_epsilon_band(self):
        mirror = BrowserResolverMirror("Custom", dict(TRIGGER_ANALOG_ONLY))
        out = mirror.sample(phys(grip=True, trigger=1.0 + 5e-7))
        self.assertEqual(out["trigger"], 1.0)
        out = mirror.sample(phys(grip=True, trigger=-5e-7))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(grip=True, trigger=1.0 + 2e-6))
        self.assertEqual(out["trigger"], 0.5)

    def test_grip_analog_epsilon_band(self):
        mirror = BrowserResolverMirror("Custom", dict(GRIP_ANALOG))
        out = mirror.sample(phys(trigger=0.0, gripAnalog=1.0 + 5e-7))
        self.assertEqual(out["trigger"], 1.0)
        out = mirror.sample(phys(trigger=0.0, gripAnalog=-5e-7))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(trigger=0.0, gripAnalog=1.0 + 2e-6))
        self.assertEqual(out["trigger"], 0.5)

    def test_axis_epsilon_band(self):
        mirror = BrowserResolverMirror("Custom", dict(AXIS_GRIPPER_X))
        out = mirror.sample(phys(joystickX=1.0 + 5e-7))
        self.assertEqual(out["trigger"], 1.0)
        out = mirror.sample(phys(joystickX=-1.0 - 5e-7))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(joystickX=1.0 + 2e-6))
        self.assertEqual(out["trigger"], 0.5)
        roll = BrowserResolverMirror("Custom", dict(AXIS_GRIPPER_Y))
        out = roll.sample(phys(joystickX=1.0 + 5e-7))
        self.assertEqual(out["joystickX"], 1.0)
        out = roll.sample(phys(joystickX=-1.0 - 5e-7))
        self.assertEqual(out["joystickX"], -1.0)
        out = roll.sample(phys(joystickX=1.0 + 2e-6))
        self.assertEqual(out["joystickX"], 0.0)

    def test_numeric_strings_coerce_identically_for_trigger_and_grip(self):
        # Pre-existing mirror boundary, frozen as-is: the Python mirror
        # coerces via float(), so numeric strings (e.g. "0.9") are accepted
        # -- identically for the trigger and grip holders (both go through
        # the same _sanitize_trigger function). Production bindings.js is
        # strict typeof===number for both and rejects them; the divergence
        # is documented here, not fixed.
        trig = BrowserResolverMirror("Custom", dict(TRIGGER_ANALOG_ONLY))
        grip = BrowserResolverMirror("Custom", dict(GRIP_ANALOG))
        out_trig = trig.sample(phys(grip=True, gripAnalog=0.0, trigger="0.9"))
        out_grip = grip.sample(phys(grip=False, gripAnalog="0.9", trigger=0.0))
        self.assertEqual(out_trig["trigger"], 0.9)
        self.assertEqual(out_grip["trigger"], 0.9)
        self.assertEqual(out_trig["trigger"], out_grip["trigger"])


DUPE_GRIPPER = {
    "grip": "gripper_analog",
    "trigger": "gripper_analog",
    "face_primary": "engage",
    "face_secondary": "none",
    "thumbstick_y": "none",
    "thumbstick_x": "none",
}

DUPE_ROLL = {
    "grip": "engage",
    "trigger": "none",
    "face_primary": "none",
    "face_secondary": "none",
    "thumbstick_y": "wrist_roll_analog",
    "thumbstick_x": "wrist_roll_analog",
}


def _run_triggers(mirror, seq):
    return [mirror.sample(phys(**p))["trigger"] for p in seq]


def _run_rolls(mirror, seq):
    return [mirror.sample(phys(**p))["joystickX"] for p in seq]


class MirrorArbitrationTest(unittest.TestCase):
    """Deterministic per-action arbitration vectors (mirror of the JS block).

    Vectors (1)-(6) mirror ``tests/test_b7_bindings.js`` one-for-one so the
    two suites prove production<->mirror parity by construction.
    """

    def test_gripper_first_mover_claims_and_second_steals(self):
        mirror = BrowserResolverMirror("Custom", dict(DUPE_GRIPPER))
        # (1) first-mover claims, second static ignored.
        out = _run_triggers(mirror, [
            {"gripAnalog": 0.5, "trigger": 0.5},
            {"gripAnalog": 0.8, "trigger": 0.5},
            {"gripAnalog": 0.8, "trigger": 0.5},
        ])
        self.assertEqual(out, [0.5, 0.8, 0.8])
        # (2) second meaningful move steals and stays owner.
        out = _run_triggers(mirror, [
            {"gripAnalog": 0.8, "trigger": 0.2},
            {"gripAnalog": 0.8, "trigger": 0.25},
            {"gripAnalog": 0.8, "trigger": 0.25},
        ])
        self.assertEqual(out, [0.2, 0.25, 0.25])

    def test_gripper_sub_epsilon_never_steals(self):
        mirror = BrowserResolverMirror("Custom", dict(DUPE_GRIPPER))
        _run_triggers(mirror, [
            {"gripAnalog": 0.5, "trigger": 0.5},
            {"gripAnalog": 0.8, "trigger": 0.5},
        ])
        # Steal to trigger so grip is the challenger.
        _run_triggers(mirror, [{"gripAnalog": 0.8, "trigger": 0.2}])
        out = _run_triggers(mirror, [
            {"gripAnalog": 0.805, "trigger": 0.2},
            {"gripAnalog": 0.809, "trigger": 0.2},
            {"gripAnalog": 0.809, "trigger": 0.201},
        ])
        self.assertEqual(out, [0.2, 0.2, 0.201])

    def test_gripper_malformed_owner_neutral_then_next_mover_claims(self):
        mirror = BrowserResolverMirror("Custom", dict(DUPE_GRIPPER))
        _run_triggers(mirror, [
            {"gripAnalog": 0.5, "trigger": 0.5},
            {"gripAnalog": 0.8, "trigger": 0.5},
            {"gripAnalog": 0.8, "trigger": 0.2},
        ])
        out = _run_triggers(mirror, [
            {"gripAnalog": 0.8, "trigger": "bogus"},
            {"gripAnalog": 0.8, "trigger": 0.2},
            {"gripAnalog": 0.3, "trigger": 0.2},
        ])
        self.assertEqual(out, [0.5, 0.5, 0.3])

    def test_tie_break_later_input_ids_holder_wins(self):
        # Both mapped sources move meaningfully on the SAME tick: the later
        # holder in INPUT_IDS order wins, pinned explicitly (trigger beats
        # grip; thumbstick_x beats thumbstick_y). Mirrors (5b) in
        # tests/test_b7_bindings.js one-for-one.
        mirror = BrowserResolverMirror("Custom", dict(DUPE_GRIPPER))
        out = _run_triggers(mirror, [
            {"gripAnalog": 0.5, "trigger": 0.5},
            {"gripAnalog": 0.8, "trigger": 0.2},
        ])
        self.assertEqual(out, [0.5, 0.2])
        roll = BrowserResolverMirror("Custom", dict(DUPE_ROLL))
        out = _run_rolls(roll, [
            {"joystickX": 0.0, "joystickY": 0.0},
            {"joystickX": 0.6, "joystickY": -0.5},
        ])
        self.assertEqual(out, [0.0, 0.6])

    def test_same_tick_malformed_owner_claims_nothing(self):
        # Owner malformed on the EXACT tick a healthy source also moves:
        # output exactly neutral, ownership cleared, no claim that tick;
        # holding still stays neutral; the next meaningful move claims.
        # Mirrors (5c) in tests/test_b7_bindings.js one-for-one.
        mirror = BrowserResolverMirror("Custom", dict(DUPE_GRIPPER))
        out = _run_triggers(mirror, [
            {"gripAnalog": 0.5, "trigger": 0.5},
            {"gripAnalog": 0.8, "trigger": 0.5},
            {"gripAnalog": "bogus", "trigger": 0.2},
            {"gripAnalog": 0.8, "trigger": 0.2},
            {"gripAnalog": 0.8, "trigger": 0.4},
        ])
        self.assertEqual(out, [0.5, 0.8, 0.5, 0.5, 0.4])
        roll = BrowserResolverMirror("Custom", dict(DUPE_ROLL))
        out = _run_rolls(roll, [
            {"joystickX": 0.0, "joystickY": 0.0},
            {"joystickX": 0.6, "joystickY": 0.0},
            {"joystickX": "bogus", "joystickY": -0.5},
            {"joystickX": 0.6, "joystickY": -0.5},
            {"joystickX": 0.6, "joystickY": -0.8},
        ])
        self.assertEqual(out, [0.0, 0.6, 0.0, 0.0, 0.8])

    def test_single_source_streams_byte_identical(self):
        mirror = BrowserResolverMirror("Custom", dict(TRIGGER_ANALOG_ONLY))
        for value in (0.0, 0.25, 0.5, 0.75, 1.0):
            with self.subTest(value=value):
                out = mirror.sample(phys(trigger=value))
                self.assertEqual(out["trigger"], value)

    def test_roll_arbitration_vectors(self):
        mirror = BrowserResolverMirror("Custom", dict(DUPE_ROLL))
        out = _run_rolls(mirror, [
            {"joystickX": 0.0, "joystickY": 0.0},
            {"joystickX": 0.6, "joystickY": 0.0},
            {"joystickX": 0.6, "joystickY": 0.0},
        ])
        self.assertEqual(out, [0.0, 0.6, 0.6])
        out = _run_rolls(mirror, [
            {"joystickX": 0.6, "joystickY": -0.5},
            {"joystickX": 0.6, "joystickY": -0.5},
        ])
        self.assertEqual(out, [0.5, 0.5])
        out = _run_rolls(mirror, [{"joystickX": 0.605, "joystickY": -0.5}])
        self.assertEqual(out, [0.5])
        out = _run_rolls(mirror, [
            {"joystickX": 0.605, "joystickY": "bogus"},
            {"joystickX": 0.605, "joystickY": -0.5},
            {"joystickX": 0.1, "joystickY": -0.5},
        ])
        self.assertEqual(out, [0.0, 0.0, 0.1])

    def test_digital_precedence_unchanged(self):
        dig_roll = {
            "grip": "engage", "trigger": "none",
            "face_primary": "wrist_roll_left", "face_secondary": "none",
            "thumbstick_y": "none", "thumbstick_x": "wrist_roll_analog",
        }
        mirror = BrowserResolverMirror("Custom", dict(dig_roll))
        out = mirror.sample(phys(buttonA=True, joystickX=0.9))
        self.assertEqual(out["joystickX"], -1.0)
        out = mirror.sample(phys(buttonA=False, joystickX=0.9))
        self.assertEqual(out["joystickX"], 0.9)
        ana_dig = {
            "grip": "engage", "trigger": "gripper_analog",
            "face_primary": "gripper_close", "face_secondary": "none",
            "thumbstick_y": "none", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(ana_dig))
        out = mirror.sample(phys(trigger=0.7, buttonA=True))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(trigger=0.7))
        self.assertEqual(out["trigger"], 0.5)
        both_dig = dict(ana_dig, face_secondary="gripper_open")
        mirror = BrowserResolverMirror("Custom", dict(both_dig))
        out = mirror.sample(phys(trigger=0.7, buttonA=True, buttonB=True))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=0.7, buttonB=True))
        self.assertEqual(out["trigger"], 1.0)

    def test_grip_analog_cold_start_transmits_immediately(self):
        mirror = BrowserResolverMirror("Custom", dict(GRIP_ANALOG))
        out = mirror.sample(phys(gripAnalog=0.0))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(gripAnalog=0.9))
        self.assertEqual(out["trigger"], 0.9)

    def test_post_set_config_squeeze_releases_hold_and_transmits(self):
        mirror = BrowserResolverMirror("Standard", None)
        out = mirror.sample(phys(grip=False, gripAnalog=0.0, trigger=0.0))
        self.assertEqual(out["trigger"], 0.0)
        mirror.set_config("Custom", dict(GRIP_ANALOG))
        out = mirror.sample(phys(gripAnalog=0.0))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(gripAnalog=0.65))
        self.assertEqual(out["trigger"], 0.65)

    def test_digital_override_combos_neutral_then_reacquire(self):
        trig_dig = {
            "grip": "engage", "trigger": "gripper_analog",
            "face_primary": "gripper_open", "face_secondary": "gripper_close",
            "thumbstick_y": "none", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(trig_dig))
        out = mirror.sample(phys(trigger=0.8))
        self.assertEqual(out["trigger"], 0.8)
        out = mirror.sample(phys(trigger=0.8, buttonA=True))
        self.assertEqual(out["trigger"], 1.0)
        out = mirror.sample(phys(trigger=0.8))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=0.8))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=0.805))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=0.9))
        self.assertEqual(out["trigger"], 0.9)
        out = mirror.sample(phys(trigger=0.9, buttonB=True))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(trigger=0.9))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=0.7))
        self.assertEqual(out["trigger"], 0.7)
        stick_dig = {
            "grip": "engage", "trigger": "none",
            "face_primary": "none", "face_secondary": "gripper_close",
            "thumbstick_y": "gripper_analog", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(stick_dig))
        out = mirror.sample(phys(joystickY=0.5))
        self.assertEqual(out["trigger"], 0.25)
        out = mirror.sample(phys(joystickY=0.5, buttonB=True))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(joystickY=0.5))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(joystickY=0.5))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(joystickY=-0.5))
        self.assertEqual(out["trigger"], 0.75)
        grip_dig = {
            "grip": "gripper_analog", "trigger": "engage",
            "face_primary": "gripper_close", "face_secondary": "none",
            "thumbstick_y": "none", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(grip_dig))
        out = mirror.sample(phys(gripAnalog=0.3, trigger=0.0))
        self.assertEqual(out["trigger"], 0.3)
        out = mirror.sample(phys(gripAnalog=0.3, trigger=0.0, buttonA=True))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(gripAnalog=0.3, trigger=0.0))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(gripAnalog=0.3, trigger=0.0))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(gripAnalog=0.45, trigger=0.0))
        self.assertEqual(out["trigger"], 0.45)
        close_mode = {
            "grip": "engage", "trigger": "gripper_analog",
            "face_primary": "gripper_open", "face_secondary": "none",
            "thumbstick_y": "none", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(close_mode),
                                       "Press Trigger to Close")
        out = mirror.sample(phys(trigger=0.8, buttonA=True))
        self.assertEqual(out["trigger"], 0.0)
        out = mirror.sample(phys(trigger=0.8))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=0.8))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=0.6))
        self.assertEqual(out["trigger"], 0.6)

    def test_digital_press_interrupts_analog_ownership(self):
        dupe_dig = {
            "grip": "gripper_analog", "trigger": "gripper_analog",
            "face_primary": "engage", "face_secondary": "gripper_close",
            "thumbstick_y": "none", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(dupe_dig))
        out = mirror.sample(phys(gripAnalog=0.5, trigger=0.5))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(gripAnalog=0.8, trigger=0.5))
        self.assertEqual(out["trigger"], 0.8)
        self.assertEqual(mirror.gripper_arb["owner"], "grip")
        self.assertFalse(mirror.gripper_arb["digitalActive"])
        out = mirror.sample(phys(gripAnalog=0.8, trigger=0.5, buttonB=True))
        self.assertEqual(out["trigger"], 0.0)
        # Rising edge clears the owner and latches the digital flag; the
        # baselines keep tracking the live analog values without claiming.
        self.assertIsNone(mirror.gripper_arb["owner"])
        self.assertTrue(mirror.gripper_arb["digitalActive"])
        self.assertEqual(mirror.gripper_arb["last"], {"grip": 0.8, "trigger": 0.5})
        out = mirror.sample(phys(gripAnalog=0.8, trigger=0.5))
        self.assertEqual(out["trigger"], 0.5)
        self.assertIsNone(mirror.gripper_arb["owner"])
        self.assertFalse(mirror.gripper_arb["digitalActive"])
        out = mirror.sample(phys(gripAnalog=0.8, trigger=0.5))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(gripAnalog=0.8, trigger=0.2))
        self.assertEqual(out["trigger"], 0.2)
        self.assertEqual(mirror.gripper_arb["owner"], "trigger")

    def test_digital_interrupt_regressions_a_to_f(self):
        # A. Trigger owns (multi-holder) -> digital Open wins -> release ->
        # 0.5 -> steady Trigger stays 0.5 -> deliberate move reacquires.
        multi_open = {
            "grip": "engage", "trigger": "gripper_analog",
            "face_primary": "gripper_open", "face_secondary": "gripper_close",
            "thumbstick_y": "gripper_analog", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(multi_open))
        seq = [
            phys(trigger=0.5, joystickY=0.0),
            phys(trigger=0.8, joystickY=0.0),
            phys(trigger=0.8, joystickY=0.0, buttonA=True),
            phys(trigger=0.8, joystickY=0.0),
            phys(trigger=0.8, joystickY=0.0),
            phys(trigger=0.95, joystickY=0.0),
        ]
        self.assertEqual([mirror.sample(p)["trigger"] for p in seq],
                         [0.5, 0.8, 1.0, 0.5, 0.5, 0.95])
        self.assertEqual(mirror.gripper_arb["owner"], "trigger")
        # B. Thumbstick owns (multi-holder) -> digital Close wins -> release
        # -> neutral -> stick must move again to reacquire.
        multi_close = {
            "grip": "engage", "trigger": "gripper_analog",
            "face_primary": "none", "face_secondary": "gripper_close",
            "thumbstick_y": "gripper_analog", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(multi_close))
        seq = [
            phys(trigger=0.5, joystickY=0.0),
            phys(trigger=0.5, joystickY=-0.5),
            phys(trigger=0.5, joystickY=-0.5, buttonB=True),
            phys(trigger=0.5, joystickY=-0.5),
            phys(trigger=0.5, joystickY=-0.5),
            phys(trigger=0.5, joystickY=0.5),
        ]
        self.assertEqual([mirror.sample(p)["trigger"] for p in seq],
                         [0.5, 0.75, 0.0, 0.5, 0.5, 0.25])
        self.assertEqual(mirror.gripper_arb["owner"], "thumbstick_y")
        # C. Grip owns (single-holder) -> digital Open, then digital Close:
        # each release is neutral and Grip must move again each time.
        grip_both = {
            "grip": "gripper_analog", "trigger": "engage",
            "face_primary": "gripper_open", "face_secondary": "gripper_close",
            "thumbstick_y": "none", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(grip_both))
        seq = [
            phys(gripAnalog=0.3, trigger=0.0),
            phys(gripAnalog=0.3, trigger=0.0, buttonA=True),
            phys(gripAnalog=0.3, trigger=0.0),
            phys(gripAnalog=0.3, trigger=0.0),
            phys(gripAnalog=0.6, trigger=0.0),
            phys(gripAnalog=0.6, trigger=0.0, buttonB=True),
            phys(gripAnalog=0.6, trigger=0.0),
            phys(gripAnalog=0.6, trigger=0.0),
            phys(gripAnalog=0.2, trigger=0.0),
        ]
        self.assertEqual([mirror.sample(p)["trigger"] for p in seq],
                         [0.3, 1.0, 0.5, 0.5, 0.6, 0.0, 0.5, 0.5, 0.2])
        # Gate disarmed by the final re-move: the direct path is stateless again.
        self.assertNotIn("grip", mirror.gripper_arb["last"])
        # D. Two analog holders: trigger owns -> digital held WHILE the
        # thumbstick moves -> release is neutral and the in-hold stick motion
        # never claims; only a post-release deliberate move acquires.
        multi_dual = {
            "grip": "engage", "trigger": "gripper_analog",
            "face_primary": "gripper_open", "face_secondary": "none",
            "thumbstick_y": "gripper_analog", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(multi_dual))
        out = mirror.sample(phys(trigger=0.5, joystickY=0.0))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(trigger=0.8, joystickY=0.0))
        self.assertEqual(out["trigger"], 0.8)
        self.assertEqual(mirror.gripper_arb["owner"], "trigger")
        out = mirror.sample(phys(trigger=0.8, joystickY=0.0, buttonA=True))
        self.assertEqual(out["trigger"], 1.0)
        self.assertIsNone(mirror.gripper_arb["owner"])
        out = mirror.sample(phys(trigger=0.8, joystickY=-0.5, buttonA=True))
        self.assertEqual(out["trigger"], 1.0)
        self.assertIsNone(mirror.gripper_arb["owner"])
        out = mirror.sample(phys(trigger=0.8, joystickY=-0.5))
        self.assertEqual(out["trigger"], 0.5)
        self.assertIsNone(mirror.gripper_arb["owner"])
        out = mirror.sample(phys(trigger=0.8, joystickY=-0.5))
        self.assertEqual(out["trigger"], 0.5)
        self.assertIsNone(mirror.gripper_arb["owner"])
        out = mirror.sample(phys(trigger=0.8, joystickY=0.5))
        self.assertEqual(out["trigger"], 0.25)
        self.assertEqual(mirror.gripper_arb["owner"], "thumbstick_y")
        # E. Both digital Open+Close held -> neutral with ownership cancelled
        # -> release both -> still neutral.
        mirror = BrowserResolverMirror("Custom", dict(grip_both))
        out = mirror.sample(phys(gripAnalog=0.3, trigger=0.0))
        self.assertEqual(out["trigger"], 0.3)
        out = mirror.sample(phys(gripAnalog=0.3, trigger=0.0, buttonA=True, buttonB=True))
        self.assertEqual(out["trigger"], 0.5)
        self.assertIsNone(mirror.gripper_arb["owner"])
        out = mirror.sample(phys(gripAnalog=0.3, trigger=0.0))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(gripAnalog=0.3, trigger=0.0))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(gripAnalog=0.55, trigger=0.0))
        self.assertEqual(out["trigger"], 0.55)
        # F. Digital-only mapping (no analog holders): exactly as before, and
        # no arbitration bookkeeping is recorded.
        dig_only = {
            "grip": "engage", "trigger": "none",
            "face_primary": "gripper_open", "face_secondary": "gripper_close",
            "thumbstick_y": "none", "thumbstick_x": "none",
        }
        mirror = BrowserResolverMirror("Custom", dict(dig_only))
        seq = [
            phys(buttonA=True),
            phys(buttonB=True),
            phys(buttonA=True, buttonB=True),
            phys(),
        ]
        self.assertEqual([mirror.sample(p)["trigger"] for p in seq],
                         [1.0, 0.0, 0.5, 0.5])
        self.assertIsNone(mirror.gripper_arb["owner"])
        self.assertEqual(mirror.gripper_arb["last"], {})
        self.assertFalse(mirror.gripper_arb["digitalActive"])

    def test_config_change_clears_arbitration(self):
        mirror = BrowserResolverMirror("Custom", dict(DUPE_GRIPPER))
        _run_triggers(mirror, [
            {"gripAnalog": 0.5, "trigger": 0.5},
            {"gripAnalog": 0.8, "trigger": 0.5},
        ])
        mirror.set_config("Standard", None)
        mirror.set_config("Custom", dict(DUPE_GRIPPER))
        out = mirror.sample(phys(gripAnalog=0.9, trigger=0.1))
        self.assertEqual(out["trigger"], 0.5)
        out = mirror.sample(phys(gripAnalog=0.9, trigger=0.4))
        self.assertEqual(out["trigger"], 0.4)


class MirrorParitySequenceTest(unittest.TestCase):
    """Parity sequence runner: fixed physical sequence, frozen expectations.

    The same logical sequence is asserted in ``tests/test_b7_bindings.js``
    (JS resolver); these expectations are the parity contract. Any
    production<->mirror divergence fails here.
    """

    def test_parity_sequence_gripper_and_roll(self):
        gripper = BrowserResolverMirror("Custom", dict(DUPE_GRIPPER))
        triggers = _run_triggers(gripper, [
            {"gripAnalog": 0.5, "trigger": 0.5},
            {"gripAnalog": 0.8, "trigger": 0.5},
            {"gripAnalog": 0.8, "trigger": 0.2},
            {"gripAnalog": 0.805, "trigger": 0.2},
            {"gripAnalog": 0.805, "trigger": "bogus"},
            {"gripAnalog": 0.3, "trigger": 0.2},
        ])
        self.assertEqual(triggers, [0.5, 0.8, 0.2, 0.2, 0.5, 0.3])
        roll = BrowserResolverMirror("Custom", dict(DUPE_ROLL))
        rolls = _run_rolls(roll, [
            {"joystickX": 0.0, "joystickY": 0.0},
            {"joystickX": 0.6, "joystickY": 0.0},
            {"joystickX": 0.6, "joystickY": -0.5},
            {"joystickX": 0.605, "joystickY": -0.5},
            {"joystickX": 0.605, "joystickY": "bogus"},
            {"joystickX": 0.1, "joystickY": -0.5},
        ])
        # Note: the malformed tick clears ownership; the return-to-same Y
        # re-baselines without claiming (neutral), then X claims.
        self.assertEqual(rolls, [0.0, 0.6, 0.5, 0.5, 0.0, 0.1])


if __name__ == "__main__":
    unittest.main()

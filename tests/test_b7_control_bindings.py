"""B7 unit tests for the canonical Python control-bindings rules (no hardware).

Covers ``launcher.control_bindings`` (canonical) and its intentional mirror
``telerobot.control_bindings``: presets, compatibility, every validation
rule, effective fallback (unknown scheme, invalid Custom, missing/extra
keys), once-per-signature logging, and the normalize helpers.  A final
class asserts both Python modules agree on a fixture matrix so the
duplication cannot drift silently (browser parity lives in
tests/test_b7_bindings_parity.py).
"""

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

import launcher.control_bindings as canonical
import telerobot.control_bindings as mirror


def _valid_custom():
    return {
        "grip": "engage",
        "trigger": "none",
        "face_primary": "gripper_close",
        "face_secondary": "gripper_open",
        "thumbstick_x": "none",
        "thumbstick_left": "wrist_roll_left",
        "thumbstick_right": "wrist_roll_right",
        "thumbstick_up": "none",
        "thumbstick_down": "none",
    }


def _trigger_engage():
    return {
        "grip": "none",
        "trigger": "engage",
        "face_primary": "none",
        "face_secondary": "none",
        "thumbstick_x": "none",
        "thumbstick_left": "none",
        "thumbstick_right": "none",
        "thumbstick_up": "none",
        "thumbstick_down": "none",
    }


EXPECTED_STANDARD = {
    "grip": "engage",
    "trigger": "gripper_analog",
    "face_primary": "none",
    "face_secondary": "none",
    "thumbstick_x": "wrist_roll_analog",
    "thumbstick_left": "none",
    "thumbstick_right": "none",
    "thumbstick_up": "none",
    "thumbstick_down": "none",
}

EXPECTED_ALTERNATIVE = {
    "grip": "engage",
    "trigger": "none",
    "face_primary": "gripper_close",
    "face_secondary": "gripper_open",
    "thumbstick_x": "wrist_roll_analog",
    "thumbstick_left": "none",
    "thumbstick_right": "none",
    "thumbstick_up": "none",
    "thumbstick_down": "none",
}


class PresetTests(unittest.TestCase):
    def test_standard_preset_matches_browser_contract(self):
        self.assertEqual(canonical.standard_control_bindings(), EXPECTED_STANDARD)

    def test_alternative_preset_matches_browser_contract(self):
        self.assertEqual(canonical.alternative_control_bindings(), EXPECTED_ALTERNATIVE)

    def test_default_bindings_are_standard(self):
        self.assertEqual(canonical.DEFAULT_CONTROL_BINDINGS, EXPECTED_STANDARD)

    def test_default_scheme_is_standard(self):
        self.assertEqual(canonical.DEFAULT_CONTROL_SCHEME, "Standard")
        self.assertEqual(list(canonical.CONTROL_SCHEMES), ["Standard", "Alternative", "Custom"])

    def test_input_and_action_ids(self):
        self.assertEqual(
            list(canonical.CONTROL_INPUT_IDS),
            ["grip", "trigger", "face_primary", "face_secondary",
             "thumbstick_x", "thumbstick_left", "thumbstick_right",
             "thumbstick_up", "thumbstick_down"],
        )
        self.assertEqual(
            list(canonical.CONTROL_ACTION_IDS),
            ["none", "engage", "gripper_analog", "gripper_open", "gripper_close",
             "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right"],
        )

    def test_presets_return_fresh_dicts(self):
        first = canonical.standard_control_bindings()
        first["grip"] = "mutated"
        self.assertEqual(canonical.standard_control_bindings()["grip"], "engage")


class CompatibilityTests(unittest.TestCase):
    def test_grip_cannot_be_analog(self):
        self.assertNotIn("gripper_analog", canonical.CONTROL_BINDING_COMPATIBILITY["grip"])
        self.assertNotIn("wrist_roll_analog", canonical.CONTROL_BINDING_COMPATIBILITY["grip"])

    def test_trigger_allows_only_none_engage_analog(self):
        self.assertEqual(
            set(canonical.CONTROL_BINDING_COMPATIBILITY["trigger"]),
            {"none", "engage", "gripper_analog"},
        )

    def test_faces_reject_analog(self):
        for face in ("face_primary", "face_secondary"):
            allowed = canonical.CONTROL_BINDING_COMPATIBILITY[face]
            self.assertNotIn("gripper_analog", allowed)
            self.assertNotIn("wrist_roll_analog", allowed)
            for action in ("none", "engage", "gripper_open", "gripper_close",
                           "wrist_roll_left", "wrist_roll_right"):
                self.assertIn(action, allowed)

    def test_thumbstick_x_allows_only_none_and_analog_roll(self):
        self.assertEqual(
            set(canonical.CONTROL_BINDING_COMPATIBILITY["thumbstick_x"]),
            {"none", "wrist_roll_analog"},
        )

    def test_thumbstick_directions_share_face_style_actions(self):
        for direction in ("thumbstick_left", "thumbstick_right", "thumbstick_up", "thumbstick_down"):
            self.assertEqual(
                set(canonical.CONTROL_BINDING_COMPATIBILITY[direction]),
                {"none", "engage", "gripper_open", "gripper_close",
                 "wrist_roll_left", "wrist_roll_right"},
            )

    def test_is_compatible_helper(self):
        self.assertTrue(canonical.is_compatible_control_action("trigger", "gripper_analog"))
        self.assertTrue(canonical.is_compatible_control_action("thumbstick_x", "wrist_roll_analog"))
        self.assertFalse(canonical.is_compatible_control_action("face_primary", "gripper_analog"))
        self.assertFalse(canonical.is_compatible_control_action("grip", "wrist_roll_analog"))
        self.assertFalse(canonical.is_compatible_control_action("bogus", "engage"))
        self.assertFalse(canonical.is_compatible_control_action("grip", "bogus"))


class ValidationTests(unittest.TestCase):
    def test_presets_and_valid_custom_maps_are_valid(self):
        for bindings in (
            EXPECTED_STANDARD,
            EXPECTED_ALTERNATIVE,
            _valid_custom(),
            _trigger_engage(),
        ):
            with self.subTest(bindings=bindings):
                valid, errors = canonical.validate_control_bindings(bindings)
                self.assertTrue(valid, errors)
                self.assertEqual(errors, [])

    def test_non_mappings_are_invalid(self):
        for bad in (None, True, False, 42, "engage", ["engage"], [("grip", "engage")]):
            with self.subTest(bad=bad):
                valid, errors = canonical.validate_control_bindings(bad)
                self.assertFalse(valid)
                self.assertTrue(errors)

    def test_unknown_input_is_invalid(self):
        bindings = dict(_valid_custom(), jetpack="engage")
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertFalse(valid)
        self.assertTrue(any("jetpack" in error["message"] for error in errors))

    def test_extra_key_is_invalid(self):
        bindings = dict(_valid_custom(), extra="none")
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertFalse(valid)
        self.assertTrue(errors)

    def test_unknown_action_is_invalid(self):
        bindings = dict(_valid_custom(), grip="fly")
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertFalse(valid)
        self.assertTrue(any("fly" in error["message"] for error in errors))

    def test_missing_key_is_invalid(self):
        bindings = _valid_custom()
        del bindings["grip"]
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertFalse(valid)
        self.assertTrue(any(error["input"] == "grip" for error in errors))

    def test_zero_engages_is_invalid(self):
        bindings = dict(_valid_custom(), grip="none")
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertFalse(valid)
        self.assertTrue(any("engage" in error["message"] for error in errors))

    def test_two_engages_is_invalid(self):
        bindings = dict(_valid_custom(), trigger="engage")
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertFalse(valid)
        self.assertTrue(any("engage" in error["message"] for error in errors))

    def test_incompatible_pair_is_invalid(self):
        bindings = dict(_valid_custom(), trigger="gripper_open")
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertFalse(valid)
        self.assertTrue(any(error["input"] == "trigger" for error in errors))

    def test_thumbstick_engage_with_analog_axis_is_invalid(self):
        bindings = dict(
            _valid_custom(),
            grip="none",
            thumbstick_left="engage",
            thumbstick_x="wrist_roll_analog",
        )
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertFalse(valid)
        self.assertTrue(any(error["input"] == "thumbstick_x" for error in errors))

    def test_thumbstick_engage_with_none_axis_is_valid(self):
        bindings = {
            "grip": "none", "trigger": "none",
            "face_primary": "wrist_roll_left", "face_secondary": "wrist_roll_right",
            "thumbstick_x": "none", "thumbstick_left": "none",
            "thumbstick_right": "engage", "thumbstick_up": "none",
            "thumbstick_down": "none",
        }
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertTrue(valid, errors)

    def test_lone_directional_engage_is_valid_for_any_direction(self):
        # A lone directional engage (whole stick otherwise none) stays valid
        # for every direction, not just left/right.
        for direction in ("thumbstick_left", "thumbstick_right",
                          "thumbstick_up", "thumbstick_down"):
            with self.subTest(direction=direction):
                bindings = dict(_valid_custom(), grip="none",
                                thumbstick_left="none", thumbstick_right="none",
                                thumbstick_up="none", thumbstick_down="none",
                                thumbstick_x="none")
                bindings[direction] = "engage"
                valid, errors = canonical.validate_control_bindings(bindings)
                self.assertTrue(valid, errors)

    def test_stick_reserve_rejects_any_other_non_none_stick_input(self):
        # Stick-reserve rule: with a directional engage, every other stick
        # input (thumbstick_x AND the other three directions) must be none.
        # Each of these maps was valid before the rule (only left/right +
        # analog was covered) and is now rejected on thumbstick_x.
        cases = {
            "analog_axis": dict(
                _valid_custom(), grip="none", thumbstick_left="engage",
                thumbstick_x="wrist_roll_analog"),
            "other_direction_action": dict(
                _valid_custom(), grip="none", thumbstick_left="engage",
                thumbstick_x="none", thumbstick_right="wrist_roll_right"),
            "up_engage_with_down_action": dict(
                _valid_custom(), grip="none", thumbstick_up="engage",
                thumbstick_x="none", thumbstick_left="none",
                thumbstick_right="none", thumbstick_down="gripper_open"),
            "down_engage_with_axis_and_action": dict(
                _valid_custom(), grip="none", thumbstick_down="engage",
                thumbstick_x="none", thumbstick_left="none",
                thumbstick_right="none", thumbstick_up="wrist_roll_left"),
        }
        for name, bindings in cases.items():
            with self.subTest(case=name):
                valid, errors = canonical.validate_control_bindings(bindings)
                self.assertFalse(valid)
                self.assertTrue(
                    any(error["input"] == "thumbstick_x" for error in errors),
                    errors,
                )
                self.assertIn(
                    "thumbstick_x and other thumbstick directions must be none "
                    "when a thumbstick direction is the engage input",
                    [error["message"] for error in errors],
                )


class EffectiveConfigTests(unittest.TestCase):
    def setUp(self):
        canonical.clear_fallback_log_for_tests()

    def tearDown(self):
        canonical.clear_fallback_log_for_tests()

    def test_standard_ignores_bindings(self):
        scheme, bindings, fallback, errors = canonical.effective_control_config(
            "Standard", {"nonsense": True}
        )
        self.assertEqual(scheme, "Standard")
        self.assertEqual(bindings, EXPECTED_STANDARD)
        self.assertFalse(fallback)
        self.assertEqual(errors, [])

    def test_alternative_resolves_to_preset(self):
        scheme, bindings, fallback, errors = canonical.effective_control_config(
            "Alternative", None
        )
        self.assertEqual(scheme, "Alternative")
        self.assertEqual(bindings, EXPECTED_ALTERNATIVE)
        self.assertFalse(fallback)
        self.assertEqual(errors, [])

    def test_valid_custom_resolves_as_is(self):
        scheme, bindings, fallback, errors = canonical.effective_control_config(
            "Custom", _valid_custom()
        )
        self.assertEqual(scheme, "Custom")
        self.assertEqual(bindings, _valid_custom())
        self.assertFalse(fallback)
        self.assertEqual(errors, [])

    def test_invalid_custom_falls_back_to_entire_standard_preset(self):
        cases = {
            "unknown_input": dict(_valid_custom(), jetpack="engage"),
            "unknown_action": dict(_valid_custom(), grip="fly"),
            "missing_key": {k: v for k, v in _valid_custom().items() if k != "grip"},
            "extra_key": dict(_valid_custom(), extra="none"),
            "no_engage": dict(_valid_custom(), grip="none"),
            "two_engages": dict(_valid_custom(), trigger="engage"),
            "incompatible": dict(_valid_custom(), trigger="gripper_open"),
            "stick_engage_with_analog": dict(
                _valid_custom(), grip="none", thumbstick_left="engage",
                thumbstick_x="wrist_roll_analog",
            ),
            "stick_engage_with_other_direction": dict(
                _valid_custom(), grip="none", thumbstick_left="engage",
                thumbstick_x="none", thumbstick_right="wrist_roll_right",
            ),
            "stick_up_engage_with_down_action": dict(
                _valid_custom(), grip="none", thumbstick_up="engage",
                thumbstick_x="none", thumbstick_left="none",
                thumbstick_right="none", thumbstick_down="gripper_open",
            ),
            "null": None,
            "array": [],
        }
        for name, bindings in cases.items():
            with self.subTest(case=name):
                scheme, resolved, fallback, errors = canonical.effective_control_config(
                    "Custom", bindings
                )
                self.assertTrue(fallback, name)
                self.assertEqual(scheme, "Standard", name)
                self.assertEqual(resolved, EXPECTED_STANDARD, name)
                self.assertTrue(errors, name)

    def test_unknown_scheme_falls_back_to_standard(self):
        for scheme in ("Bogus", "", "standard", "STANDARD", None, 42, True):
            with self.subTest(scheme=scheme):
                eff_scheme, bindings, fallback, errors = canonical.effective_control_config(
                    scheme, _valid_custom()
                )
                self.assertEqual(eff_scheme, "Standard")
                self.assertEqual(bindings, EXPECTED_STANDARD)
                self.assertTrue(fallback)
                self.assertEqual(errors, [])

    def test_effective_bindings_are_copies(self):
        _scheme, bindings, _fallback, _errors = canonical.effective_control_config(
            "Custom", _valid_custom()
        )
        bindings["grip"] = "mutated"
        _scheme, fresh, _fallback, _errors = canonical.effective_control_config(
            "Custom", _valid_custom()
        )
        self.assertEqual(fresh["grip"], "engage")


class FallbackLoggingTests(unittest.TestCase):
    def setUp(self):
        canonical.clear_fallback_log_for_tests()

    def tearDown(self):
        canonical.clear_fallback_log_for_tests()

    def test_same_invalid_signature_logs_once(self):
        bad = dict(_valid_custom(), grip="none")
        with self.assertLogs(canonical.logger, level="WARNING") as first:
            for _ in range(5):
                canonical.effective_control_config("Custom", bad)
        self.assertEqual(len(first.records), 1)
        # Further identical resolutions stay silent (no new records).
        with self.assertNoLogs(canonical.logger, level="WARNING"):
            for _ in range(5):
                canonical.effective_control_config("Custom", bad)

    def test_distinct_invalid_signatures_log_again(self):
        bad = dict(_valid_custom(), grip="none")
        other = dict(_valid_custom(), grip="none", trigger="gripper_open")
        with self.assertLogs(canonical.logger, level="WARNING") as captured:
            canonical.effective_control_config("Custom", bad)
            canonical.effective_control_config("Custom", bad)
            canonical.effective_control_config("Custom", other)
        self.assertEqual(len(captured.records), 2)

    def test_valid_configs_never_log(self):
        with self.assertNoLogs(canonical.logger, level="WARNING"):
            canonical.effective_control_config("Standard", None)
            canonical.effective_control_config("Alternative", None)
            canonical.effective_control_config("Custom", _valid_custom())


class NormalizeHelperTests(unittest.TestCase):
    def test_normalize_scheme_is_conservative(self):
        for good in ("Standard", "Alternative", "Custom"):
            self.assertEqual(canonical.normalize_control_scheme(good), good)
        for bad in ("Bogus", "", "standard", "STANDARD", None, 42, True, ["Custom"]):
            self.assertEqual(canonical.normalize_control_scheme(bad), "Standard")

    def test_normalize_bindings_keeps_known_keys_and_strings(self):
        normalized = canonical.normalize_control_bindings(_valid_custom())
        self.assertEqual(normalized, _valid_custom())

    def test_normalize_bindings_drops_unknown_keys_and_non_strings(self):
        normalized = canonical.normalize_control_bindings(
            {"grip": "engage", "jetpack": "engage", "trigger": 5, "face_primary": None}
        )
        self.assertEqual(normalized, {"grip": "engage"})

    def test_normalize_bindings_returns_none_when_unusable(self):
        for bad in (None, True, 42, "engage", ["engage"], {}, {"jetpack": "engage"}, {"grip": 5}):
            with self.subTest(bad=bad):
                self.assertIsNone(canonical.normalize_control_bindings(bad))

    def test_option_and_label_tables_cover_every_id(self):
        self.assertEqual(canonical.CONTROL_SCHEME_OPTIONS, ["Standard", "Alternative", "Custom"])
        for input_id in canonical.CONTROL_INPUT_IDS:
            self.assertIn(input_id, canonical.CONTROL_INPUT_LABELS)
            self.assertIn(input_id, canonical.CONTROL_BINDING_COMPATIBILITY)
        for action_id in canonical.CONTROL_ACTION_IDS:
            self.assertIn(action_id, canonical.CONTROL_ACTION_LABELS)
        for scheme in canonical.CONTROL_SCHEME_OPTIONS:
            self.assertIn(scheme, canonical.CONTROL_SCHEME_LABELS)


class MirrorAgreementTests(unittest.TestCase):
    """The telerobot mirror must behave identically to the canonical module."""

    def test_constants_match(self):
        for name in (
            "CONTROL_SCHEMES", "DEFAULT_CONTROL_SCHEME", "CONTROL_INPUT_IDS",
            "CONTROL_ACTION_IDS", "CONTROL_BINDING_COMPATIBILITY",
            "CONTROL_SCHEME_OPTIONS", "CONTROL_SCHEME_LABELS",
            "CONTROL_INPUT_LABELS", "CONTROL_ACTION_LABELS",
        ):
            with self.subTest(constant=name):
                self.assertEqual(getattr(mirror, name), getattr(canonical, name))
        self.assertEqual(mirror.standard_control_bindings(), canonical.standard_control_bindings())
        self.assertEqual(mirror.alternative_control_bindings(), canonical.alternative_control_bindings())
        self.assertEqual(mirror.DEFAULT_CONTROL_BINDINGS, canonical.DEFAULT_CONTROL_BINDINGS)

    def test_matrix_agreement(self):
        mirror.clear_fallback_log_for_tests()
        canonical.clear_fallback_log_for_tests()
        try:
            matrix = [
                ("Standard", None),
                ("Standard", {"nonsense": True}),
                ("Alternative", None),
                ("Custom", _valid_custom()),
                ("Custom", _trigger_engage()),
                ("Custom", EXPECTED_STANDARD),
                ("Custom", EXPECTED_ALTERNATIVE),
                ("Custom", dict(_valid_custom(), jetpack="engage")),
                ("Custom", dict(_valid_custom(), grip="fly")),
                ("Custom", {k: v for k, v in _valid_custom().items() if k != "grip"}),
                ("Custom", dict(_valid_custom(), extra="none")),
                ("Custom", dict(_valid_custom(), grip="none")),
                ("Custom", dict(_valid_custom(), trigger="engage")),
                ("Custom", dict(_valid_custom(), trigger="gripper_open")),
                ("Custom", dict(_valid_custom(), grip="none", thumbstick_left="engage",
                                 thumbstick_x="wrist_roll_analog")),
                ("Custom", dict(_valid_custom(), grip="none", thumbstick_left="engage",
                                 thumbstick_x="none", thumbstick_right="wrist_roll_right")),
                ("Custom", dict(_valid_custom(), grip="none", thumbstick_up="engage",
                                 thumbstick_x="none", thumbstick_left="none",
                                 thumbstick_right="none", thumbstick_down="gripper_open")),
                ("Custom", dict(_valid_custom(), grip="none", thumbstick_up="engage",
                                 thumbstick_x="none", thumbstick_left="none",
                                 thumbstick_right="none", thumbstick_down="none")),
                ("Custom", None),
                ("Custom", []),
                ("Custom", {}),
                ("Bogus", _valid_custom()),
                ("", None),
                (None, None),
                ("standard", _valid_custom()),
            ]
            for scheme, bindings in matrix:
                with self.subTest(scheme=scheme, bindings=bindings):
                    self.assertEqual(
                        mirror.validate_control_bindings(bindings),
                        canonical.validate_control_bindings(bindings),
                    )
                    self.assertEqual(
                        mirror.effective_control_config(scheme, bindings),
                        canonical.effective_control_config(scheme, bindings),
                    )
                    self.assertEqual(
                        mirror.normalize_control_bindings(bindings),
                        canonical.normalize_control_bindings(bindings),
                    )
                    self.assertEqual(
                        mirror.normalize_control_scheme(scheme),
                        canonical.normalize_control_scheme(scheme),
                    )
        finally:
            mirror.clear_fallback_log_for_tests()
            canonical.clear_fallback_log_for_tests()


if __name__ == "__main__":
    unittest.main()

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
        "thumbstick_y": "none",
        "thumbstick_x": "wrist_roll_analog",
    }


def _trigger_engage():
    return {
        "grip": "none",
        "trigger": "engage",
        "face_primary": "none",
        "face_secondary": "none",
        "thumbstick_y": "none",
        "thumbstick_x": "none",
    }


def _axis_gripper_custom():
    """Valid Custom map with the Y axis driving the analog gripper."""
    return {
        "grip": "engage",
        "trigger": "none",
        "face_primary": "none",
        "face_secondary": "none",
        "thumbstick_y": "gripper_analog",
        "thumbstick_x": "wrist_roll_analog",
    }


def _grip_analog_custom():
    """Valid Custom map with the Grip squeeze driving the analog gripper.

    Meta Quest Grip/squeeze is confirmed analog 0.0-1.0; the clutch lives
    on the trigger here so exactly one engage holder remains.
    """
    return {
        "grip": "gripper_analog",
        "trigger": "engage",
        "face_primary": "none",
        "face_secondary": "none",
        "thumbstick_y": "none",
        "thumbstick_x": "none",
    }


EXPECTED_STANDARD = {
    "grip": "engage",
    "trigger": "gripper_analog",
    "face_primary": "precision_toggle",
    "face_secondary": "none",
    "thumbstick_y": "none",
    "thumbstick_x": "wrist_roll_analog",
}

EXPECTED_ALTERNATIVE = {
    "grip": "engage",
    "trigger": "precision_toggle",
    "face_primary": "wrist_roll_right",
    "face_secondary": "wrist_roll_left",
    "thumbstick_y": "gripper_analog",
    "thumbstick_x": "none",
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
             "thumbstick_y", "thumbstick_x"],
        )
        self.assertEqual(
            list(canonical.CONTROL_ACTION_IDS),
            ["none", "engage", "gripper_analog", "gripper_open", "gripper_close",
             "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right",
             "precision_toggle"],
        )

    def test_presets_return_fresh_dicts(self):
        first = canonical.standard_control_bindings()
        first["grip"] = "mutated"
        self.assertEqual(canonical.standard_control_bindings()["grip"], "engage")


class CompatibilityTests(unittest.TestCase):
    def test_grip_offers_analog_not_digitals(self):
        # Meta Quest Grip/squeeze is confirmed analog 0.0-1.0: grip carries
        # gripper_analog, while gripper_open/gripper_close live on the faces.
        # E1: precision_toggle is additionally offered on grip.
        self.assertEqual(
            set(canonical.CONTROL_BINDING_COMPATIBILITY["grip"]),
            {"none", "engage", "gripper_analog", "precision_toggle"},
        )
        self.assertNotIn("gripper_open", canonical.CONTROL_BINDING_COMPATIBILITY["grip"])
        self.assertNotIn("gripper_close", canonical.CONTROL_BINDING_COMPATIBILITY["grip"])
        self.assertNotIn("wrist_roll_analog", canonical.CONTROL_BINDING_COMPATIBILITY["grip"])

    def test_trigger_allows_only_none_engage_analog(self):
        self.assertEqual(
            set(canonical.CONTROL_BINDING_COMPATIBILITY["trigger"]),
            {"none", "engage", "gripper_analog", "precision_toggle"},
        )

    def test_faces_reject_analog(self):
        for face in ("face_primary", "face_secondary"):
            allowed = canonical.CONTROL_BINDING_COMPATIBILITY[face]
            self.assertNotIn("gripper_analog", allowed)
            self.assertNotIn("wrist_roll_analog", allowed)
            for action in ("none", "engage", "gripper_open", "gripper_close",
                           "wrist_roll_left", "wrist_roll_right",
                           "precision_toggle"):
                self.assertIn(action, allowed)

    def test_thumbstick_axes_offer_analogs_plus_precision_without_engage(self):
        # E1: precision_toggle joins the two analog actions on both axes.
        for axis in ("thumbstick_y", "thumbstick_x"):
            with self.subTest(axis=axis):
                self.assertEqual(
                    set(canonical.CONTROL_BINDING_COMPATIBILITY[axis]),
                    {"none", "gripper_analog", "wrist_roll_analog",
                     "precision_toggle"},
                )
                self.assertNotIn("engage", canonical.CONTROL_BINDING_COMPATIBILITY[axis])
                self.assertNotIn("gripper_open", canonical.CONTROL_BINDING_COMPATIBILITY[axis])
                self.assertNotIn("gripper_close", canonical.CONTROL_BINDING_COMPATIBILITY[axis])
                self.assertNotIn("wrist_roll_left", canonical.CONTROL_BINDING_COMPATIBILITY[axis])
                self.assertNotIn("wrist_roll_right", canonical.CONTROL_BINDING_COMPATIBILITY[axis])

    def test_is_compatible_helper(self):
        self.assertTrue(canonical.is_compatible_control_action("trigger", "gripper_analog"))
        self.assertTrue(canonical.is_compatible_control_action("thumbstick_x", "wrist_roll_analog"))
        self.assertTrue(canonical.is_compatible_control_action("thumbstick_y", "gripper_analog"))
        self.assertTrue(canonical.is_compatible_control_action("thumbstick_x", "gripper_analog"))
        self.assertFalse(canonical.is_compatible_control_action("face_primary", "gripper_analog"))
        self.assertFalse(canonical.is_compatible_control_action("grip", "wrist_roll_analog"))
        self.assertTrue(canonical.is_compatible_control_action("grip", "gripper_analog"))
        self.assertFalse(canonical.is_compatible_control_action("grip", "gripper_open"))
        self.assertFalse(canonical.is_compatible_control_action("grip", "gripper_close"))
        self.assertFalse(canonical.is_compatible_control_action("thumbstick_x", "engage"))
        self.assertFalse(canonical.is_compatible_control_action("thumbstick_y", "engage"))
        self.assertFalse(canonical.is_compatible_control_action("thumbstick_x", "gripper_open"))
        self.assertFalse(canonical.is_compatible_control_action("bogus", "engage"))
        self.assertFalse(canonical.is_compatible_control_action("grip", "bogus"))


class ValidationTests(unittest.TestCase):
    def test_valid_custom_maps_are_valid(self):
        for bindings in (
            _valid_custom(),
            _trigger_engage(),
            _axis_gripper_custom(),
            _grip_analog_custom(),
        ):
            with self.subTest(bindings=bindings):
                valid, errors = canonical.validate_control_bindings(bindings)
                self.assertTrue(valid, errors)
                self.assertEqual(errors, [])

    def test_six_key_shape_is_exact(self):
        self.assertEqual(len(canonical.CONTROL_INPUT_IDS), 6)
        self.assertEqual(len(_valid_custom()), 6)
        self.assertEqual(len(EXPECTED_STANDARD), 6)
        self.assertEqual(len(EXPECTED_ALTERNATIVE), 6)

    def test_presets_are_valid_custom_maps_and_resolve_without_fallback(self):
        # The Standard/Alternative presets satisfy Custom validation as well
        # (single engage, single holder per analog action); via their schemes
        # they resolve to the identical presets without fallback.
        for scheme, preset in (
            ("Standard", EXPECTED_STANDARD),
            ("Alternative", EXPECTED_ALTERNATIVE),
        ):
            with self.subTest(scheme=scheme):
                valid, errors = canonical.validate_control_bindings(preset)
                self.assertTrue(valid, errors)
                self.assertEqual(errors, [])
                eff_scheme, resolved, fallback, eff_errors = (
                    canonical.effective_control_config(scheme, preset)
                )
                self.assertEqual(eff_scheme, scheme)
                self.assertEqual(resolved, preset)
                self.assertFalse(fallback)
                self.assertEqual(eff_errors, [])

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

    def test_axis_engage_is_never_valid(self):
        # Neither thumbstick axis can carry engage: axis-engage is an
        # incompatibility error on the axis input itself.
        for axis in ("thumbstick_y", "thumbstick_x"):
            with self.subTest(axis=axis):
                bindings = dict(_valid_custom(), grip="none")
                bindings[axis] = "engage"
                valid, errors = canonical.validate_control_bindings(bindings)
                self.assertFalse(valid)
                self.assertTrue(
                    any(error["input"] == axis for error in errors),
                    errors,
                )

    def test_axis_digital_actions_are_never_valid(self):
        for axis in ("thumbstick_y", "thumbstick_x"):
            for action in ("gripper_open", "gripper_close",
                           "wrist_roll_left", "wrist_roll_right"):
                with self.subTest(axis=axis, action=action):
                    bindings = dict(_valid_custom())
                    bindings[axis] = action
                    valid, errors = canonical.validate_control_bindings(bindings)
                    self.assertFalse(valid)
                    self.assertTrue(
                        any(error["input"] == axis for error in errors),
                        errors,
                    )

    def test_grip_analog_is_valid_with_engage_elsewhere(self):
        # Grip -> Gripper Analog is enabled (Quest squeeze confirmed analog);
        # it validates exactly like the trigger holder (engage on trigger).
        valid, errors = canonical.validate_control_bindings(_grip_analog_custom())
        self.assertTrue(valid, errors)
        self.assertEqual(errors, [])

    def test_grip_digitals_are_never_valid(self):
        # gripper_open/gripper_close were removed from grip: both are now
        # incompatibility errors on the grip input itself.
        for action in ("gripper_open", "gripper_close"):
            with self.subTest(action=action):
                bindings = dict(_valid_custom(), grip=action)
                valid, errors = canonical.validate_control_bindings(bindings)
                self.assertFalse(valid)
                self.assertTrue(
                    any(error["input"] == "grip" for error in errors),
                    errors,
                )

    def test_old_direction_keys_are_unknown_inputs(self):
        # Hard cutover: the removed direction ids are unknown, never coerced.
        bindings = dict(
            _valid_custom(),
            thumbstick_left="none",
            thumbstick_right="none",
        )
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertFalse(valid)
        self.assertTrue(
            any(error["input"] == "thumbstick_left" for error in errors),
            errors,
        )
        self.assertTrue(
            any(error["input"] == "thumbstick_right" for error in errors),
            errors,
        )

    def test_duplicate_roll_analog_is_valid_arbitrated_at_runtime(self):
        # Duplicate analog holders are LEGAL: runtime arbitration picks the
        # last-moved source (see resolver arbitration vectors).
        bindings = dict(
            _valid_custom(),
            thumbstick_y="wrist_roll_analog",
        )
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertTrue(valid, errors)
        self.assertEqual(errors, [])

    def test_duplicate_gripper_analog_is_valid_arbitrated_at_runtime(self):
        bindings = dict(
            _trigger_engage(),
            thumbstick_y="gripper_analog",
            thumbstick_x="gripper_analog",
        )
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertTrue(valid, errors)
        self.assertEqual(errors, [])

    def test_trigger_plus_axis_gripper_analog_is_valid(self):
        bindings = dict(_axis_gripper_custom(), trigger="gripper_analog")
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertTrue(valid, errors)
        self.assertEqual(errors, [])

    def test_grip_plus_trigger_gripper_analog_is_valid(self):
        # Grip + trigger sharing gripper_analog is legal (arbitrated).
        bindings = dict(_grip_analog_custom(), trigger="gripper_analog")
        # NOTE: _grip_analog_custom already holds trigger=engage; assigning
        # gripper_analog replaces it, so re-pin engage on a face to keep
        # exactly-one-engage satisfied.
        bindings["face_primary"] = "engage"
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertTrue(valid, errors)
        self.assertEqual(errors, [])

    def test_grip_plus_axis_gripper_analog_is_valid(self):
        bindings = dict(_grip_analog_custom(), thumbstick_x="gripper_analog")
        bindings["trigger"] = "none"
        bindings["face_primary"] = "engage"
        valid, errors = canonical.validate_control_bindings(bindings)
        self.assertTrue(valid, errors)
        self.assertEqual(errors, [])

    def test_single_axis_holders_stay_valid(self):
        # One holder per analog action (possibly on different axes) is valid.
        for bindings in (
            _valid_custom(),
            _axis_gripper_custom(),
            _grip_analog_custom(),
            dict(_trigger_engage(), thumbstick_x="gripper_analog"),
            dict(_trigger_engage(), thumbstick_y="wrist_roll_analog"),
        ):
            with self.subTest(bindings=bindings):
                valid, errors = canonical.validate_control_bindings(bindings)
                self.assertTrue(valid, errors)
                self.assertEqual(errors, [])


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

    def test_duplicate_analog_resolves_as_valid_custom(self):
        # Duplicate analog holders no longer fall back: they resolve as-is
        # and arbitrate at runtime.
        dupes = [
            dict(_valid_custom(), thumbstick_y="wrist_roll_analog"),
            dict(_trigger_engage(), thumbstick_y="gripper_analog",
                 thumbstick_x="gripper_analog"),
            dict(_axis_gripper_custom(), trigger="gripper_analog"),
            dict(_grip_analog_custom(), trigger="gripper_analog",
                 face_primary="engage"),
        ]
        for bindings in dupes:
            with self.subTest(bindings=bindings):
                valid, errors = canonical.validate_control_bindings(bindings)
                self.assertTrue(valid, errors)
                scheme, resolved, fallback, eff_errors = (
                    canonical.effective_control_config("Custom", bindings)
                )
                self.assertEqual(scheme, "Custom")
                self.assertEqual(resolved, bindings)
                self.assertFalse(fallback)
                self.assertEqual(eff_errors, [])

    def test_invalid_custom_falls_back_to_entire_standard_preset(self):
        cases = {
            "unknown_input": dict(_valid_custom(), jetpack="engage"),
            "unknown_action": dict(_valid_custom(), grip="fly"),
            "missing_key": {k: v for k, v in _valid_custom().items() if k != "grip"},
            "missing_axis_key": {k: v for k, v in _valid_custom().items() if k != "thumbstick_y"},
            "extra_key": dict(_valid_custom(), extra="none"),
            "old_direction_key": dict(_valid_custom(), thumbstick_left="none"),
            "no_engage": dict(_valid_custom(), grip="none"),
            "two_engages": dict(_valid_custom(), trigger="engage"),
            "incompatible": dict(_valid_custom(), trigger="gripper_open"),
            "axis_engage": dict(_valid_custom(), grip="none", thumbstick_y="engage"),
            "axis_digital": dict(_valid_custom(), thumbstick_x="gripper_open"),
            "grip_open_incompatible": dict(_valid_custom(), grip="gripper_open"),
            "grip_close_incompatible": dict(_valid_custom(), grip="gripper_close"),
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


class _FakeClock:
    """Deterministic injectable clock for fallback rate-limit tests."""

    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


def _distinct_invalid_custom(index):
    """A distinct malformed Custom draft per index (unknown grip action)."""
    bindings = _valid_custom()
    bindings["grip"] = f"fly-{index}"
    return bindings


class FallbackWarningContentTests(unittest.TestCase):
    """Concise one-line warnings, bounded rate limit, window reset, parity."""

    def setUp(self):
        self.clock = _FakeClock()
        self.mirror_clock = _FakeClock()
        canonical.clear_fallback_log_for_tests()
        mirror.clear_fallback_log_for_tests()
        canonical.set_fallback_warn_clock_for_tests(self.clock)
        mirror.set_fallback_warn_clock_for_tests(self.mirror_clock)

    def tearDown(self):
        canonical.clear_fallback_log_for_tests()
        mirror.clear_fallback_log_for_tests()

    def test_individual_warning_carries_first_reason_and_fallback(self):
        bad = dict(_valid_custom(), grip="fly")
        with self.assertLogs(canonical.logger, level="WARNING") as captured:
            canonical.effective_control_config("Custom", bad)
        self.assertEqual(len(captured.records), 1)
        message = captured.records[0].getMessage()
        self.assertIn("invalid control bindings", message)
        self.assertIn("unknown action: fly", message)
        self.assertIn("using Standard preset", message)
        self.assertNotIn("\n", message)
        self.assertNotIn("\r", message)

    def test_individual_warning_counts_extra_errors(self):
        bad = dict(_valid_custom(), grip="fly")
        _valid, errors = canonical.validate_control_bindings(bad)
        self.assertGreater(len(errors), 1)
        with self.assertLogs(canonical.logger, level="WARNING") as captured:
            canonical.effective_control_config("Custom", bad)
        message = captured.records[0].getMessage()
        self.assertIn(f"(+{len(errors) - 1} more errors)", message)

    def test_unknown_scheme_and_invalid_custom_both_carry_reasons(self):
        with self.assertLogs(canonical.logger, level="WARNING") as captured:
            canonical.effective_control_config("Bogus", _valid_custom())
        scheme_message = captured.records[0].getMessage()
        self.assertIn("unknown scheme", scheme_message)
        self.assertIn("Bogus", scheme_message)
        self.assertIn("using Standard preset", scheme_message)
        self.assertNotIn("\n", scheme_message)
        canonical.clear_fallback_log_for_tests()
        canonical.set_fallback_warn_clock_for_tests(self.clock)
        with self.assertLogs(canonical.logger, level="WARNING") as captured:
            canonical.effective_control_config(
                "Custom", dict(_valid_custom(), grip="fly")
            )
        custom_message = captured.records[0].getMessage()
        self.assertIn("unknown action: fly", custom_message)
        self.assertIn("using Standard preset", custom_message)

    def test_burst_of_distinct_invalid_is_capped_with_single_summary(self):
        with self.assertLogs(canonical.logger, level="WARNING") as captured:
            for index in range(10):
                canonical.effective_control_config(
                    "Custom", _distinct_invalid_custom(index)
                )
        messages = [record.getMessage() for record in captured.records]
        individuals = [
            message
            for message in messages
            if message.startswith("invalid control bindings (")
        ]
        summaries = [message for message in messages if "suppressed" in message]
        self.assertEqual(len(individuals), canonical._FALLBACK_WARN_MAX_PER_WINDOW)
        self.assertEqual(len(summaries), 1)
        self.assertEqual(len(messages), len(individuals) + len(summaries))
        summary = summaries[0]
        self.assertIn("1 further warning", summary)
        self.assertIn("suppressed", summary)
        self.assertIn("last 60s", summary)
        self.assertIn("last reason:", summary)
        self.assertIn("unknown action: fly-5", summary)
        self.assertIn("using Standard preset", summary)
        for message in individuals:
            self.assertIn("using Standard preset", message)
            self.assertIn("unknown action: fly-", message)
            self.assertNotIn("\n", message)
        # Repeats of every suppressed signature stay silent (dedupe holds).
        with self.assertNoLogs(canonical.logger, level="WARNING"):
            for index in range(10):
                canonical.effective_control_config(
                    "Custom", _distinct_invalid_custom(index)
                )

    def test_valid_config_after_invalid_burst_emits_no_warning(self):
        with self.assertLogs(canonical.logger, level="WARNING"):
            canonical.effective_control_config(
                "Custom", _distinct_invalid_custom(0)
            )
        with self.assertNoLogs(canonical.logger, level="WARNING"):
            canonical.effective_control_config("Custom", _valid_custom())
            canonical.effective_control_config("Standard", None)
            canonical.effective_control_config("Alternative", None)

    def test_window_elapse_resumes_individual_warnings(self):
        with self.assertLogs(canonical.logger, level="WARNING") as captured:
            for index in range(6):
                canonical.effective_control_config(
                    "Custom", _distinct_invalid_custom(index)
                )
        self.assertEqual(
            len(captured.records),
            canonical._FALLBACK_WARN_MAX_PER_WINDOW + 1,
        )
        self.clock.advance(canonical._FALLBACK_WARN_WINDOW_SECONDS + 1.0)
        with self.assertLogs(canonical.logger, level="WARNING") as captured:
            canonical.effective_control_config(
                "Custom", _distinct_invalid_custom(100)
            )
        self.assertEqual(len(captured.records), 1)
        message = captured.records[0].getMessage()
        self.assertTrue(message.startswith("invalid control bindings ("))
        self.assertIn("unknown action: fly-100", message)
        self.assertIn("using Standard preset", message)

    def test_mirror_warning_behavior_matches_canonical(self):
        sequence = [
            ("Custom", _distinct_invalid_custom(0)),
            ("Custom", _distinct_invalid_custom(0)),
            ("Bogus", _valid_custom()),
            ("Custom", _distinct_invalid_custom(1)),
            ("Custom", _distinct_invalid_custom(2)),
            ("Custom", _distinct_invalid_custom(3)),
            ("Custom", _distinct_invalid_custom(4)),
            ("Custom", _distinct_invalid_custom(5)),
            ("Custom", _distinct_invalid_custom(6)),
            ("Custom", _valid_custom()),
            ("Standard", None),
        ]
        with self.assertLogs(canonical.logger, level="WARNING") as canonical_logs:
            for scheme, bindings in sequence:
                canonical.effective_control_config(scheme, bindings)
        with self.assertLogs(mirror.logger, level="WARNING") as mirror_logs:
            for scheme, bindings in sequence:
                mirror.effective_control_config(scheme, bindings)
        canonical_messages = [
            record.getMessage() for record in canonical_logs.records
        ]
        mirror_messages = [record.getMessage() for record in mirror_logs.records]
        self.assertEqual(mirror_messages, canonical_messages)
        self.assertEqual(
            len(canonical_messages),
            canonical._FALLBACK_WARN_MAX_PER_WINDOW + 1,
        )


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

    def test_engage_action_label_is_clutch(self):
        self.assertEqual(canonical.CONTROL_ACTION_LABELS["engage"], "Clutch")
        for action_id, label in canonical.CONTROL_ACTION_LABELS.items():
            with self.subTest(action=action_id):
                self.assertNotIn("Engage/Clutch", label)
                self.assertNotIn("Clutch/Engage", label)

    def test_engage_and_preset_metadata_agree_with_compatibility(self):
        expected = tuple(
            input_id
            for input_id in canonical.CONTROL_INPUT_IDS
            if "engage" in canonical.CONTROL_BINDING_COMPATIBILITY[input_id]
        )
        self.assertEqual(tuple(canonical.CONTROL_ENGAGE_CAPABLE_INPUTS), expected)
        self.assertEqual(
            list(canonical.CONTROL_ENGAGE_CAPABLE_INPUTS),
            ["grip", "trigger", "face_primary", "face_secondary"],
        )
        self.assertNotIn("thumbstick_y", canonical.CONTROL_ENGAGE_CAPABLE_INPUTS)
        self.assertNotIn("thumbstick_x", canonical.CONTROL_ENGAGE_CAPABLE_INPUTS)
        self.assertEqual(len(canonical.CONTROL_ENGAGE_CAPABLE_INPUTS), 4)
        # No global clutch selector concept remains in the model.
        self.assertFalse(hasattr(canonical, "CONTROL_CLUTCH_CHOICE_LABELS"))
        self.assertEqual(
            canonical.CONTROL_SCHEME_PRESETS["Standard"],
            canonical.standard_control_bindings(),
        )
        self.assertEqual(
            canonical.CONTROL_SCHEME_PRESETS["Alternative"],
            canonical.alternative_control_bindings(),
        )

    def test_analog_action_metadata_covers_both_analogs(self):
        self.assertEqual(
            tuple(canonical.CONTROL_ANALOG_ACTIONS),
            ("gripper_analog", "wrist_roll_analog"),
        )


class MirrorAgreementTests(unittest.TestCase):
    """The telerobot mirror must behave identically to the canonical module."""

    def test_constants_match(self):
        for name in (
            "CONTROL_SCHEMES", "DEFAULT_CONTROL_SCHEME", "CONTROL_INPUT_IDS",
            "CONTROL_ACTION_IDS", "CONTROL_BINDING_COMPATIBILITY",
            "CONTROL_ANALOG_ACTIONS",
            "CONTROL_SCHEME_OPTIONS", "CONTROL_SCHEME_LABELS",
            "CONTROL_INPUT_LABELS", "CONTROL_ACTION_LABELS",
            "CONTROL_ENGAGE_CAPABLE_INPUTS",
            "CONTROL_SCHEME_PRESETS",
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
                ("Custom", _axis_gripper_custom()),
                ("Custom", EXPECTED_STANDARD),
                ("Custom", EXPECTED_ALTERNATIVE),
                ("Custom", dict(_valid_custom(), jetpack="engage")),
                ("Custom", dict(_valid_custom(), grip="fly")),
                ("Custom", dict(_valid_custom(), grip="gripper_open")),
                ("Custom", dict(_valid_custom(), grip="gripper_close")),
                ("Custom", _grip_analog_custom()),
                ("Custom", {k: v for k, v in _valid_custom().items() if k != "grip"}),
                ("Custom", {k: v for k, v in _valid_custom().items() if k != "thumbstick_y"}),
                ("Custom", dict(_valid_custom(), extra="none")),
                ("Custom", dict(_valid_custom(), thumbstick_left="none")),
                ("Custom", dict(_valid_custom(), grip="none")),
                ("Custom", dict(_valid_custom(), trigger="engage")),
                ("Custom", dict(_valid_custom(), trigger="gripper_open")),
                ("Custom", dict(_valid_custom(), grip="none", thumbstick_y="engage")),
                ("Custom", dict(_valid_custom(), thumbstick_x="gripper_open")),
                ("Custom", dict(_valid_custom(), thumbstick_y="wrist_roll_analog")),
                ("Custom", dict(_trigger_engage(), thumbstick_y="gripper_analog",
                                 thumbstick_x="gripper_analog")),
                ("Custom", dict(_axis_gripper_custom(), trigger="gripper_analog")),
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

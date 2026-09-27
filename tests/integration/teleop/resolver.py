"""Python mirror of the browser binding resolver (``bindings.js``).

This module is a *mirror*, not the implementation: parity between the real
browser ``src/telerobot/web_ui/js/bindings.js`` resolver and the Python
canonical rules is separately tested by ``tests/test_b7_bindings_parity.py``.
Anything browser-only (haptics, UI state) is out of scope here; the
synthesized (``enabled`` / ``trigger`` / ``joystickX``) packet fields are the
exact backend boundary (FramePacket contract). The stick Y axis
(``joystickY``) is in scope as a physical input: production ``bindings.js``
supports ``thumbstick_y`` as an analog gripper/roll source via
``joystickY``, so the mirror tracks it for analog synthesis and the
gripper-continuity signature exactly as production does.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

try:
    from telerobot.control_bindings import (  # noqa: E402
        CONTROL_INPUT_IDS,
        effective_control_config,
        normalize_control_bindings,
        normalize_control_scheme,
        standard_control_bindings,
    )
except Exception:  # pragma: no cover - import-time fallback for skip gating
    CONTROL_INPUT_IDS = (
        "grip",
        "trigger",
        "face_primary",
        "face_secondary",
        "thumbstick_y",
        "thumbstick_x",
    )
    effective_control_config = None
    normalize_control_bindings = None
    normalize_control_scheme = None
    standard_control_bindings = None

ENGAGE_ON = 0.6
ENGAGE_OFF = 0.4

# E1 session-global Precision Mode: ONE toggle shared by both hand mirrors
# in the harness session, mirroring the module-shared browser state in
# ``bindings.js``. Reset via :func:`reset_precision_for_tests`.
_PRECISION_ACTIVE = False


def is_precision_active() -> bool:
    """Return the session-global precision level shared by both mirrors."""
    return _PRECISION_ACTIVE is True


def reset_precision_for_tests() -> None:
    """Reset the session-global precision mode to OFF (tests only)."""
    global _PRECISION_ACTIVE
    _PRECISION_ACTIVE = False

# Float-rounding epsilon band, mirroring production ``bindings.js``
# ``ANALOG_EPSILON``: just-outside-range values clamp into range
# (1+5e-7 -> 1, -5e-7 -> 0); just outside the band (1+2e-6) is malformed.
ANALOG_EPSILON = 1e-6

# Thumbstick Y sign convention, mirroring production ``bindings.js``
# ``THUMBSTICK_Y_UP_SIGN`` (WebXR raw gamepad convention: axis[1] negative
# = up; ``upNormalized = rawY * THUMBSTICK_Y_UP_SIGN``). If physical testing
# ever shows up/down inverted, flip this one constant in both files.
THUMBSTICK_Y_UP_SIGN = -1

# Per-source meaningful-change threshold for duplicate-analog arbitration
# (output units: gripper wire [0,1] / roll wire [-1,1]).
# Chosen value: 0.01 (1% of range). It sits 10x above the 0.001
# gripper-continuity hold epsilons (sub-epsilon wiggle must never steal
# ownership) and 10000x above the 1e-6 float-sanitizer band (which only
# absorbs float-rounding at the range edges), while staying far below any
# intentional motion. Deliberately NOT the hold epsilons or sanitizer band.
ANALOG_SOURCE_EPSILON = 0.01


class BrowserResolverMirror:
    """Mirror of the browser resolver's backend-visible behavior.

    Consumes physical inputs (``grip`` bool, ``gripAnalog`` 0..1 (Meta Quest
    Grip/squeeze analog; read only when grip holds ``gripper_analog``),
    ``trigger`` 0..1, ``buttonA`` / ``buttonB`` bools, ``joystickX`` /
    ``joystickY`` -1..1) plus an effective (scheme, bindings,
    gripper_trigger_mode) config and emits the synthesized (``enabled`` /
    ``trigger`` / ``joystickX``) packet fields.
    """

    def __init__(self, scheme="Standard", bindings=None, gripper_trigger_mode="Press Trigger to Open"):
        self.gripper_trigger_mode = gripper_trigger_mode
        self.engaged = False
        self.require_fresh_engage = True
        self.last_trigger_out = 0.5
        self.last_gripper_sig = None
        self.gripper_hold = None
        self.gripper_arb = {"owner": None, "last": {}, "digitalActive": False}
        self.roll_arb = {"owner": None, "last": {}}
        # E1 precision-toggle edge state (per mirror; the ACTIVE level is
        # the module-shared session-global above). Starts un-rearmed.
        self.precision_prev_level = False
        self.precision_needs_neutral = True
        self.precision_latch = {"trigger_held": False, "stick_held": False}
        # E1.5 UI-consumed trigger rearm (mirrors bindings.js): armed while
        # a UI-consumed press is held, cleared by a valid neutral read.
        self.precision_trigger_ui_rearm = False
        # E1.3 suspension inhibit (UI interaction / mapping-editor open):
        # while set, levels/latches track normally but the session-global
        # never toggles and no edge is emitted.
        self.precision_inhibited = False
        self.set_config(scheme, bindings, gripper_trigger_mode, _initial=True)

    def _refresh_effective(self):
        self.effective = effective_control_config(self.scheme, self.bindings)

    def set_config(self, scheme, bindings, gripper_trigger_mode=None, _initial=False):
        requested_scheme = normalize_control_scheme(scheme)
        requested_bindings = normalize_control_bindings(bindings)
        if requested_bindings is None:
            requested_bindings = standard_control_bindings()
        else:
            requested_bindings = dict(requested_bindings)
        if gripper_trigger_mode is not None:
            if gripper_trigger_mode not in ("Press Trigger to Close", "Press Trigger to Open"):
                gripper_trigger_mode = "Press Trigger to Open"
            next_mode = gripper_trigger_mode
        else:
            next_mode = self.gripper_trigger_mode
        next_effective = effective_control_config(requested_scheme, requested_bindings)
        if _initial:
            self.scheme = requested_scheme
            self.bindings = requested_bindings
            self.effective = next_effective
            self.gripper_trigger_mode = next_mode
            return {"changed": False, "forced_release": False}
        mapping_changed = (
            (next_effective[0], next_effective[1])
            != (self.effective[0], self.effective[1])
        )
        forced_release = False
        if mapping_changed:
            if self.last_gripper_sig is not None and next_effective[1].get("trigger") != "engage":
                self.gripper_hold = {
                    "value": self.last_trigger_out,
                    "sig": dict(self.last_gripper_sig),
                }
            else:
                self.gripper_hold = None
            self.require_fresh_engage = True
            if self.engaged:
                self.engaged = False
                forced_release = True
            # Mapping change clears per-action arbitration (owner/last) for
            # both analog actions; the next sample re-establishes baselines.
            self.gripper_arb = {"owner": None, "last": {}, "digitalActive": False}
            self.roll_arb = {"owner": None, "last": {}}
            # E1: a mapping/preset change never toggles precision and never
            # resets the session-global active state; the (possibly rebound)
            # precision input must read neutral once before toggling again.
            self.precision_needs_neutral = True
        self.scheme = requested_scheme
        self.bindings = requested_bindings
        self.effective = next_effective
        self.gripper_trigger_mode = next_mode
        return {"changed": mapping_changed, "forced_release": forced_release}

    @staticmethod
    def _sanitize_trigger(value):
        try:
            if isinstance(value, bool):
                return None
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        if 0.0 <= number <= 1.0:
            return number
        if -ANALOG_EPSILON < number < 0.0:
            return 0.0
        if 1.0 < number < 1.0 + ANALOG_EPSILON:
            return 1.0
        return None

    @staticmethod
    def _sanitize_axis(value):
        try:
            if isinstance(value, bool):
                return None
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        if -1.0 <= number <= 1.0:
            return number
        if -1.0 - ANALOG_EPSILON < number < -1.0:
            return -1.0
        if 1.0 < number < 1.0 + ANALOG_EPSILON:
            return 1.0
        return None

    @staticmethod
    def _strict_pressed(value):
        return value is True

    def _engage_value(self, engage_input, physical):
        # Only grip/trigger/face inputs can carry engage under the current
        # compatibility table; the thumbstick axes never validate as the
        # engage input, so there are no axis arms here.
        if engage_input == "grip":
            return 1.0 if self._strict_pressed(physical.get("grip")) else 0.0
        if engage_input == "trigger":
            sanitized = self._sanitize_trigger(physical.get("trigger"))
            return 0.0 if sanitized is None else sanitized
        if engage_input == "face_primary":
            return 1.0 if self._strict_pressed(physical.get("buttonA")) else 0.0
        if engage_input == "face_secondary":
            return 1.0 if self._strict_pressed(physical.get("buttonB")) else 0.0
        return 0.0

    def _digital_active(self, input_id, physical):
        # Mirror of bindings.js _digitalActive: grip and the face buttons use
        # their pressed boolean. The thumbstick axes carry analog actions
        # only, so there are no axis arms here.
        if input_id == "grip":
            return self._strict_pressed(physical.get("grip"))
        if input_id == "face_primary":
            return self._strict_pressed(physical.get("buttonA"))
        if input_id == "face_secondary":
            return self._strict_pressed(physical.get("buttonB"))
        return False

    def _precision_level(self, physical, bound_inputs):
        """Mirror of the bindings.js precision combined level + hysteresis."""
        level = False
        stick_mag = None
        trigger_bound = False
        stick_bound = False
        for entry in bound_inputs:
            if entry in ("grip", "face_primary", "face_secondary"):
                if self._digital_active(entry, physical):
                    level = True
            elif entry == "trigger":
                trigger_bound = True
                trig = self._sanitize_trigger(physical.get("trigger"))
                trigger_consumed = physical.get("triggerUiConsumed") is True
                if trig is None:
                    self.precision_latch["trigger_held"] = False
                elif trig <= ENGAGE_OFF:
                    self.precision_latch["trigger_held"] = False
                    self.precision_trigger_ui_rearm = False
                elif trigger_consumed:
                    # E1.5: a UI-consumed press counts as released for
                    # precision (never an edge) and arms the trigger-only
                    # rearm gate, cleared by a later valid neutral read.
                    self.precision_latch["trigger_held"] = False
                    self.precision_trigger_ui_rearm = True
                elif self.precision_trigger_ui_rearm:
                    # Held through a UI-consumed press: still re-arming.
                    self.precision_latch["trigger_held"] = False
                elif trig >= ENGAGE_ON:
                    self.precision_latch["trigger_held"] = True
            elif entry in ("thumbstick_x", "thumbstick_y"):
                stick_bound = True
                axis = self._sanitize_axis(
                    physical.get("joystickX" if entry == "thumbstick_x" else "joystickY")
                )
                if axis is not None:
                    mag = abs(axis)
                    stick_mag = mag if stick_mag is None else max(stick_mag, mag)
        if not trigger_bound:
            self.precision_latch["trigger_held"] = False
            self.precision_trigger_ui_rearm = False
        elif self.precision_latch["trigger_held"]:
            level = True
        if not stick_bound:
            self.precision_latch["stick_held"] = False
        else:
            if stick_mag is None:
                self.precision_latch["stick_held"] = False
            elif stick_mag >= ENGAGE_ON:
                self.precision_latch["stick_held"] = True
            elif stick_mag <= ENGAGE_OFF:
                self.precision_latch["stick_held"] = False
            if self.precision_latch["stick_held"]:
                level = True
        return level

    @staticmethod
    def _clamp_unit(value):
        if value < 0.0:
            return 0.0
        if value > 1.0:
            return 1.0
        return value

    def _analog_holder(self, action):
        # First holder in CONTROL_INPUT_IDS order; kept for single-holder
        # fast paths and metadata. Multi-holder maps use arbitration below.
        for input_id in CONTROL_INPUT_IDS:
            if self.effective[1].get(input_id) == action:
                return input_id
        return None

    def _holders_for_action(self, action):
        ordered = [i for i in CONTROL_INPUT_IDS if self.effective[1].get(i) == action]
        for key, value in self.effective[1].items():
            if value == action and key not in ordered:
                ordered.append(key)
        return ordered

    def _gripper_source_value(self, holder, physical):
        if holder == "grip":
            sanitized = self._sanitize_trigger(physical.get("gripAnalog"))
            return None if sanitized is None else sanitized
        if holder == "trigger":
            sanitized = self._sanitize_trigger(physical.get("trigger"))
            return None if sanitized is None else sanitized
        if holder == "thumbstick_x":
            sanitized = self._sanitize_axis(physical.get("joystickX"))
            return None if sanitized is None else self._clamp_unit((sanitized + 1.0) / 2.0)
        if holder == "thumbstick_y":
            sanitized = self._sanitize_axis(physical.get("joystickY"))
            return None if sanitized is None else self._clamp_unit(
                (sanitized * THUMBSTICK_Y_UP_SIGN + 1.0) / 2.0)
        return None

    def _roll_source_value(self, holder, physical):
        if holder == "thumbstick_x":
            sanitized = self._sanitize_axis(physical.get("joystickX"))
            return None if sanitized is None else sanitized
        if holder == "thumbstick_y":
            sanitized = self._sanitize_axis(physical.get("joystickY"))
            return None if sanitized is None else sanitized * THUMBSTICK_Y_UP_SIGN
        return None

    def _arbitrate_analog(self, state, holders, cur, neutral):
        # Baseline tick: record first observations, claim nothing.
        if not any(h in state["last"] for h in holders):
            for h in holders:
                state["last"][h] = cur.get(h)
            state["owner"] = None
            return neutral
        owner = state["owner"]
        if owner is not None and cur.get(owner) is None:
            for h in holders:
                if cur.get(h) is not None:
                    state["last"][h] = cur.get(h)
            state["owner"] = None
            return neutral
        movers = []
        for h in holders:
            prev = state["last"].get(h)
            now = cur.get(h)
            if prev is None:
                continue
            if now is None:
                continue
            if abs(now - prev) > ANALOG_SOURCE_EPSILON:
                movers.append(h)
        if movers:
            state["owner"] = movers[-1]
        for h in holders:
            if cur.get(h) is not None:
                state["last"][h] = cur.get(h)
            elif h not in state["last"]:
                state["last"][h] = None
        if state["owner"] is None:
            return neutral
        owned = cur.get(state["owner"])
        if owned is None:
            state["owner"] = None
            return neutral
        return owned

    def _inputs_for_action(self, action):
        return [key for key, value in self.effective[1].items() if value == action]

    def _find_engage_input(self):
        for key, value in self.effective[1].items():
            if value == "engage":
                return key
        return None

    def _gripper_signature(self, physical):
        sanitized_trigger = self._sanitize_trigger(physical.get("trigger"))
        sanitized_grip = self._sanitize_trigger(physical.get("gripAnalog"))
        sanitized_x = self._sanitize_axis(physical.get("joystickX"))
        sanitized_y = self._sanitize_axis(physical.get("joystickY"))
        return {
            "trigger": 0.5 if sanitized_trigger is None else sanitized_trigger,
            "gripAnalog": 0.5 if sanitized_grip is None else sanitized_grip,
            "buttonA": self._strict_pressed(physical.get("buttonA")),
            "buttonB": self._strict_pressed(physical.get("buttonB")),
            "grip": self._strict_pressed(physical.get("grip")),
            "joystickX": 0.0 if sanitized_x is None else sanitized_x,
            "joystickY": 0.0 if sanitized_y is None else sanitized_y,
        }

    def release_physical(self):
        """Physical inputs guaranteed to read the bound engage input released."""
        physical = {"grip": False, "gripAnalog": 0.5, "trigger": 0.5,
                    "buttonA": False, "buttonB": False, "joystickX": 0.0,
                    "joystickY": 0.0}
        if self._find_engage_input() == "trigger":
            physical["trigger"] = 0.0
        return physical

    def sample(self, physical):
        physical = dict(physical or {})
        engage_input = self._find_engage_input()
        value = self._engage_value(engage_input, physical) if engage_input else 0.0

        # Mirror of bindings.js sample(): no trigger-as-engage special case.
        # One input carries exactly one action, so an engage-bound trigger
        # can never appear in the gripper sets below; the trigger itself
        # contributes nothing either way, while digital open/close actions
        # on other inputs keep working under a trigger clutch.
        #
        # Digital gripper inputs win over analog holders (same order as the
        # wrist-roll synthesis below: digitals first, analog only when no
        # digital is active). With no analog holder mapped (digital-only)
        # the digital branch is stateless. With analog holder(s) mapped, a
        # digital press INTERRUPTS analog ownership: the rising edge clears
        # gripper_arb["owner"]; while held the digital output wins and the
        # per-source baselines keep tracking live analog values without
        # claiming; the release tick emits exactly 0.5 with no owner and the
        # previous analog command never resumes (single-holder: re-acquire
        # gate; multi-holder: arbitration from the release baselines).
        open_active = any(self._digital_active(entry, physical) for entry in self._inputs_for_action("gripper_open"))
        close_active = any(self._digital_active(entry, physical) for entry in self._inputs_for_action("gripper_close"))
        gripper_holders = self._holders_for_action("gripper_analog")
        digital_now = open_active or close_active
        if not gripper_holders:
            if open_active and close_active:
                trigger_out = 0.5
            elif open_active:
                trigger_out = 1.0 if self.gripper_trigger_mode == "Press Trigger to Open" else 0.0
            elif close_active:
                trigger_out = 0.0 if self.gripper_trigger_mode == "Press Trigger to Open" else 1.0
            else:
                trigger_out = 0.5
        elif digital_now:
            if not self.gripper_arb["digitalActive"]:
                self.gripper_arb["owner"] = None
            for h in gripper_holders:
                self.gripper_arb["last"][h] = self._gripper_source_value(h, physical)
            self.gripper_arb["digitalActive"] = True
            if open_active and close_active:
                trigger_out = 0.5
            elif open_active:
                trigger_out = 1.0 if self.gripper_trigger_mode == "Press Trigger to Open" else 0.0
            else:
                trigger_out = 0.0 if self.gripper_trigger_mode == "Press Trigger to Open" else 1.0
        elif self.gripper_arb["digitalActive"]:
            # Release tick: exactly neutral, no owner; baselines track the
            # release-point values so movement during the hold never claims.
            for h in gripper_holders:
                self.gripper_arb["last"][h] = self._gripper_source_value(h, physical)
            self.gripper_arb["digitalActive"] = False
            self.gripper_arb["owner"] = None
            trigger_out = 0.5
        elif len(gripper_holders) == 1:
            # Single holder: direct control, byte-identical to the
            # pre-arbitration path — except after a digital interrupt, when
            # the release tick leaves a baseline that arms this re-acquire
            # gate (analog-only maps never populate "last", so they stay on
            # the stateless direct path exactly as before). While armed the
            # output holds 0.5 until a deliberate move beyond
            # ANALOG_SOURCE_EPSILON disarms back to direct control.
            # Parity is exact for real gamepad inputs (numbers); this mirror additionally coerces numeric strings via float() while the browser resolver treats non-numbers as malformed → neutral (pre-existing, unreachable from hardware; pinned by tests on both sides).
            single_holder = gripper_holders[0]
            if single_holder in self.gripper_arb["last"]:
                gate_now = self._gripper_source_value(single_holder, physical)
                gate_prev = self.gripper_arb["last"][single_holder]
                if gate_now is None or gate_prev is None:
                    self.gripper_arb["last"][single_holder] = gate_now
                    trigger_out = 0.5
                elif abs(gate_now - gate_prev) > ANALOG_SOURCE_EPSILON:
                    del self.gripper_arb["last"][single_holder]
                    trigger_out = gate_now
                else:
                    self.gripper_arb["last"][single_holder] = gate_now
                    trigger_out = 0.5
            else:
                single = self._gripper_source_value(single_holder, physical)
                trigger_out = 0.5 if single is None else single
        else:
            # Multi-holder: deterministic arbitration (last mover wins; no
            # owner => neutral 0.5). No averaging.
            # Parity is exact for real gamepad inputs (numbers); this mirror additionally coerces numeric strings via float() while the browser resolver treats non-numbers as malformed → neutral (pre-existing, unreachable from hardware; pinned by tests on both sides).
            cur = {h: self._gripper_source_value(h, physical) for h in gripper_holders}
            trigger_out = self._arbitrate_analog(self.gripper_arb, gripper_holders, cur, 0.5)

        gripper_sig = self._gripper_signature(physical)
        if self.gripper_hold is not None:
            hold = self.gripper_hold
            same = (
                abs(gripper_sig["trigger"] - hold["sig"]["trigger"]) <= 0.001
                and abs(gripper_sig["gripAnalog"] - hold["sig"]["gripAnalog"]) <= 0.001
                and gripper_sig["buttonA"] == hold["sig"]["buttonA"]
                and gripper_sig["buttonB"] == hold["sig"]["buttonB"]
                and gripper_sig["grip"] == hold["sig"]["grip"]
                and abs(gripper_sig["joystickX"] - hold["sig"]["joystickX"]) <= 0.001
                and abs(gripper_sig["joystickY"] - hold["sig"]["joystickY"]) <= 0.001
            )
            if same:
                trigger_out = hold["value"]
            else:
                self.gripper_hold = None

        left_active = any(self._digital_active(entry, physical) for entry in self._inputs_for_action("wrist_roll_left"))
        right_active = any(self._digital_active(entry, physical) for entry in self._inputs_for_action("wrist_roll_right"))
        if left_active and right_active:
            roll_out = 0.0
        elif left_active:
            roll_out = -1.0
        elif right_active:
            roll_out = 1.0
        elif self._analog_holder("wrist_roll_analog") is not None:
            # Digital precedence unchanged (this branch runs only when no
            # digital is active). Single holder: direct control,
            # byte-identical. Multi-holder: deterministic arbitration
            # (last mover wins; no owner => neutral 0). No averaging.
            # Parity is exact for real gamepad inputs (numbers); this mirror additionally coerces numeric strings via float() while the browser resolver treats non-numbers as malformed → neutral (pre-existing, unreachable from hardware; pinned by tests on both sides).
            roll_holders = self._holders_for_action("wrist_roll_analog")
            if len(roll_holders) == 1:
                single_roll = self._roll_source_value(roll_holders[0], physical)
                roll_out = 0.0 if single_roll is None else single_roll
            else:
                cur_roll = {h: self._roll_source_value(h, physical) for h in roll_holders}
                roll_out = self._arbitrate_analog(self.roll_arb, roll_holders, cur_roll, 0.0)
        else:
            roll_out = 0.0

        engage_rising = False
        engage_falling = False
        if self.engaged:
            if value <= ENGAGE_OFF:
                self.engaged = False
                engage_falling = True
        elif self.require_fresh_engage:
            if value <= ENGAGE_OFF:
                self.require_fresh_engage = False
        elif value >= ENGAGE_ON:
            self.engaged = True
            engage_rising = True

        # E1 precision toggle synthesis (edge-triggered, session-global).
        global _PRECISION_ACTIVE
        precision_toggled = False
        precision_level_now = self._precision_level(
            physical, self._inputs_for_action("precision_toggle")
        )
        if self.precision_inhibited:
            # E1.3 suspension inhibit: track level/latches, never toggle,
            # never emit; force neutral-rearm so a held input cannot toggle
            # until it reads neutral once after resume. No edge is queued.
            self.precision_needs_neutral = True
            self.precision_prev_level = precision_level_now
        elif self.precision_needs_neutral:
            if not precision_level_now:
                self.precision_needs_neutral = False
            self.precision_prev_level = precision_level_now
        elif precision_level_now and not self.precision_prev_level:
            _PRECISION_ACTIVE = not _PRECISION_ACTIVE
            precision_toggled = True
            self.precision_prev_level = precision_level_now
        else:
            self.precision_prev_level = precision_level_now

        self.last_trigger_out = trigger_out
        self.last_gripper_sig = gripper_sig
        return {
            "enabled": self.engaged,
            "trigger": trigger_out,
            "joystickX": roll_out,
            "engageRising": engage_rising,
            "engageFalling": engage_falling,
            "precision": _PRECISION_ACTIVE is True,
            "precisionToggled": precision_toggled,
        }

    def set_precision_inhibited(self, inhibited):
        """Set the E1.3 suspension inhibit (see bindings.js)."""
        self.precision_inhibited = inhibited is True

    def force_release(self, reason=None):
        fell = self.engaged is True
        self.engaged = False
        self.require_fresh_engage = True
        # E1: lifecycle boundaries reset the session-global mode to OFF;
        # mapping-editor, UI-interaction, and missing-object3d suspensions
        # only re-arm (missing-object3d is a pose/engage suspension, not a
        # lifecycle boundary).
        global _PRECISION_ACTIVE
        keep_precision = reason in ("mapping-editor-open", "ui-button-interaction",
                                    "missing-object3d")
        if not keep_precision:
            _PRECISION_ACTIVE = False
        self.precision_needs_neutral = True
        return fell


def valid_trigger_clutch_bindings():
    """Custom draft pinning the trigger as the engage clutch."""
    return {
        "grip": "none",
        "trigger": "engage",
        "face_primary": "none",
        "face_secondary": "none",
        "thumbstick_y": "none",
        "thumbstick_x": "none",
    }


def invalid_custom_bindings():
    """Storable but semantically invalid draft (no engage binding)."""
    bindings = valid_trigger_clutch_bindings()
    bindings["trigger"] = "none"
    return bindings


def unknown_id_bindings():
    """Transport-valid shape (known keys, string values) that is invalid."""
    bindings = valid_trigger_clutch_bindings()
    bindings["face_primary"] = "fly"
    return bindings

"""Python mirror of the browser binding resolver (``bindings.js``).

This module is a *mirror*, not the implementation: parity between the real
browser ``src/telerobot/web_ui/js/bindings.js`` resolver and the Python
canonical rules is separately tested by ``tests/test_b7_bindings_parity.py``.
Anything browser-only (stick Y, haptics, UI state) is out of scope here; the
synthesized (``enabled`` / ``trigger`` / ``joystickX``) packet fields are the
exact backend boundary (FramePacket contract).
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
        effective_control_config,
        normalize_control_bindings,
        normalize_control_scheme,
        standard_control_bindings,
    )
except Exception:  # pragma: no cover - import-time fallback for skip gating
    effective_control_config = None
    normalize_control_bindings = None
    normalize_control_scheme = None
    standard_control_bindings = None

ENGAGE_ON = 0.6
ENGAGE_OFF = 0.4


class BrowserResolverMirror:
    """Mirror of the browser resolver's backend-visible behavior.

    Consumes physical inputs (``grip`` bool, ``trigger`` 0..1, ``buttonA`` /
    ``buttonB`` bools, ``joystickX`` -1..1) plus an effective
    (scheme, bindings, gripper_trigger_mode) config and emits the synthesized
    (``enabled``, ``trigger``, ``joystickX``) packet fields.
    """

    def __init__(self, scheme="Standard", bindings=None, gripper_trigger_mode="Press Trigger to Open"):
        self.gripper_trigger_mode = gripper_trigger_mode
        self.engaged = False
        self.require_fresh_engage = True
        self.last_trigger_out = 0.5
        self.last_gripper_sig = None
        self.gripper_hold = None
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
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            return None
        return number

    @staticmethod
    def _sanitize_axis(value):
        try:
            if isinstance(value, bool):
                return None
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number) or not -1.0 <= number <= 1.0:
            return None
        return number

    @staticmethod
    def _strict_pressed(value):
        return value is True

    def _engage_value(self, engage_input, physical):
        if engage_input == "grip":
            return 1.0 if self._strict_pressed(physical.get("grip")) else 0.0
        if engage_input == "trigger":
            sanitized = self._sanitize_trigger(physical.get("trigger"))
            return 0.0 if sanitized is None else sanitized
        if engage_input == "face_primary":
            return 1.0 if self._strict_pressed(physical.get("buttonA")) else 0.0
        if engage_input == "face_secondary":
            return 1.0 if self._strict_pressed(physical.get("buttonB")) else 0.0
        if engage_input == "thumbstick_left":
            sanitized = self._sanitize_axis(physical.get("joystickX"))
            x = 0.0 if sanitized is None else sanitized
            return max(0.0, -x)
        if engage_input == "thumbstick_right":
            sanitized = self._sanitize_axis(physical.get("joystickX"))
            x = 0.0 if sanitized is None else sanitized
            return max(0.0, x)
        return 0.0

    def _digital_active(self, input_id, physical):
        if input_id == "grip":
            return self._strict_pressed(physical.get("grip"))
        if input_id == "face_primary":
            return self._strict_pressed(physical.get("buttonA"))
        if input_id == "face_secondary":
            return self._strict_pressed(physical.get("buttonB"))
        sanitized = self._sanitize_axis(physical.get("joystickX"))
        x = 0.0 if sanitized is None else sanitized
        if input_id == "thumbstick_left":
            return max(0.0, -x) >= 0.5
        if input_id == "thumbstick_right":
            return max(0.0, x) >= 0.5
        return False

    def _inputs_for_action(self, action):
        return [key for key, value in self.effective[1].items() if value == action]

    def _find_engage_input(self):
        for key, value in self.effective[1].items():
            if value == "engage":
                return key
        return None

    def _gripper_signature(self, physical):
        sanitized_trigger = self._sanitize_trigger(physical.get("trigger"))
        sanitized_x = self._sanitize_axis(physical.get("joystickX"))
        return {
            "trigger": 0.5 if sanitized_trigger is None else sanitized_trigger,
            "buttonA": self._strict_pressed(physical.get("buttonA")),
            "buttonB": self._strict_pressed(physical.get("buttonB")),
            "grip": self._strict_pressed(physical.get("grip")),
            "joystickX": 0.0 if sanitized_x is None else sanitized_x,
        }

    def release_physical(self):
        """Physical inputs guaranteed to read the bound engage input released."""
        physical = {"grip": False, "trigger": 0.5, "buttonA": False,
                    "buttonB": False, "joystickX": 0.0}
        if self._find_engage_input() == "trigger":
            physical["trigger"] = 0.0
        return physical

    def sample(self, physical):
        physical = dict(physical or {})
        engage_input = self._find_engage_input()
        value = self._engage_value(engage_input, physical) if engage_input else 0.0

        bindings = self.effective[1]
        if bindings.get("trigger") == "engage":
            trigger_out = 0.5
        elif self._inputs_for_action("gripper_analog"):
            sanitized = self._sanitize_trigger(physical.get("trigger"))
            trigger_out = 0.5 if sanitized is None else sanitized
        else:
            open_active = any(self._digital_active(entry, physical) for entry in self._inputs_for_action("gripper_open"))
            close_active = any(self._digital_active(entry, physical) for entry in self._inputs_for_action("gripper_close"))
            if open_active and close_active:
                trigger_out = 0.5
            elif open_active:
                trigger_out = 1.0 if self.gripper_trigger_mode == "Press Trigger to Open" else 0.0
            elif close_active:
                trigger_out = 0.0 if self.gripper_trigger_mode == "Press Trigger to Open" else 1.0
            else:
                trigger_out = 0.5

        gripper_sig = self._gripper_signature(physical)
        if self.gripper_hold is not None:
            hold = self.gripper_hold
            same = (
                abs(gripper_sig["trigger"] - hold["sig"]["trigger"]) <= 0.001
                and gripper_sig["buttonA"] == hold["sig"]["buttonA"]
                and gripper_sig["buttonB"] == hold["sig"]["buttonB"]
                and gripper_sig["grip"] == hold["sig"]["grip"]
                and abs(gripper_sig["joystickX"] - hold["sig"]["joystickX"]) <= 0.001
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
        elif bindings.get("thumbstick_x") == "wrist_roll_analog":
            sanitized = self._sanitize_axis(physical.get("joystickX"))
            roll_out = 0.0 if sanitized is None else sanitized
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

        self.last_trigger_out = trigger_out
        self.last_gripper_sig = gripper_sig
        return {
            "enabled": self.engaged,
            "trigger": trigger_out,
            "joystickX": roll_out,
            "engageRising": engage_rising,
            "engageFalling": engage_falling,
        }

    def force_release(self):
        if not self.engaged:
            self.require_fresh_engage = True
            return False
        self.engaged = False
        self.require_fresh_engage = True
        return True


def valid_trigger_clutch_bindings():
    """Custom draft pinning the trigger as the engage clutch."""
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

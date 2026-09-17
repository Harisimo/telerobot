"""Canonical Python rules for the B7 configurable controller mapping.

This module is the single durable-side source of truth for ``control_scheme``
(``"Standard"`` | ``"Alternative"`` | ``"Custom"``) and ``control_bindings``
(a mapping of the 9 input ids to action id strings).  It mirrors the
browser resolver (``src/telerobot/web_ui/js/bindings.js``) exactly: the same
input/action ids, compatibility table, presets, validation rules, and
whole-preset fallback semantics.

Dependency rule: stdlib only (plus ``logging``).  Nothing in this module may
import ``launcher.*`` siblings or ``telerobot.*`` so both the Windows
supervisor and the WSL backend can use these rules without circular imports
or heavy dependencies.  The backend runtime consumes the same rules through
``src/telerobot/control_bindings.py``, which is an intentionally identical
mirror (same pattern as the long-standing ``canonicalize_wrist_modes``
triplication); ``tests/test_b7_bindings_parity.py`` guards both mirrors
against the browser implementation.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping

logger = logging.getLogger(__name__)

# Canonical scheme names.  Unknown scheme strings are treated conservatively
# (-> "Standard") at every load/runtime edge, never coerced or guessed.
CONTROL_SCHEMES = ("Standard", "Alternative", "Custom")
DEFAULT_CONTROL_SCHEME = "Standard"

# Canonical input ids (9 total).
CONTROL_INPUT_IDS = (
    "grip",
    "trigger",
    "face_primary",
    "face_secondary",
    "thumbstick_x",
    "thumbstick_left",
    "thumbstick_right",
    "thumbstick_up",
    "thumbstick_down",
)

# Canonical action ids.
CONTROL_ACTION_IDS = (
    "none",
    "engage",
    "gripper_analog",
    "gripper_open",
    "gripper_close",
    "wrist_roll_analog",
    "wrist_roll_left",
    "wrist_roll_right",
)

# Compatibility: input -> allowed actions.  One action per input is inherent
# to the bindings shape, so "trigger cannot be both clutch and analog" needs
# no extra rule beyond this table plus the exactly-one-engage check.
CONTROL_BINDING_COMPATIBILITY = {
    "grip": ("none", "engage", "gripper_open", "gripper_close"),
    "trigger": ("none", "engage", "gripper_analog"),
    "face_primary": (
        "none",
        "engage",
        "gripper_open",
        "gripper_close",
        "wrist_roll_left",
        "wrist_roll_right",
    ),
    "face_secondary": (
        "none",
        "engage",
        "gripper_open",
        "gripper_close",
        "wrist_roll_left",
        "wrist_roll_right",
    ),
    "thumbstick_x": ("none", "wrist_roll_analog"),
    "thumbstick_left": (
        "none",
        "engage",
        "gripper_open",
        "gripper_close",
        "wrist_roll_left",
        "wrist_roll_right",
    ),
    "thumbstick_right": (
        "none",
        "engage",
        "gripper_open",
        "gripper_close",
        "wrist_roll_left",
        "wrist_roll_right",
    ),
    "thumbstick_up": (
        "none",
        "engage",
        "gripper_open",
        "gripper_close",
        "wrist_roll_left",
        "wrist_roll_right",
    ),
    "thumbstick_down": (
        "none",
        "engage",
        "gripper_open",
        "gripper_close",
        "wrist_roll_left",
        "wrist_roll_right",
    ),
}


def standard_control_bindings() -> dict[str, str]:
    """Return the Standard preset (also the default bindings value)."""
    return {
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


def alternative_control_bindings() -> dict[str, str]:
    """Return the Alternative preset (digital gripper on the face buttons)."""
    return {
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


DEFAULT_CONTROL_BINDINGS = standard_control_bindings()

# Option/label tables for UIs (dashboard, snapshots, future panels).
CONTROL_SCHEME_OPTIONS = list(CONTROL_SCHEMES)
CONTROL_SCHEME_LABELS = {
    "Standard": "Standard (grip clutch, analog trigger/roll)",
    "Alternative": "Alternative (grip clutch, face-button gripper)",
    "Custom": "Custom (user-defined bindings)",
}
CONTROL_INPUT_LABELS = {
    "grip": "Grip button",
    "trigger": "Trigger",
    "face_primary": "Face button A (primary)",
    "face_secondary": "Face button B (secondary)",
    "thumbstick_x": "Thumbstick X axis (analog roll)",
    "thumbstick_left": "Thumbstick left direction",
    "thumbstick_right": "Thumbstick right direction",
    "thumbstick_up": "Thumbstick up direction",
    "thumbstick_down": "Thumbstick down direction",
}
CONTROL_ACTION_LABELS = {
    "none": "None (no action)",
    "engage": "Engage/disengage teleoperation",
    "gripper_analog": "Gripper (analog)",
    "gripper_open": "Gripper open (digital)",
    "gripper_close": "Gripper close (digital)",
    "wrist_roll_analog": "Wrist roll (analog)",
    "wrist_roll_left": "Wrist roll left (digital)",
    "wrist_roll_right": "Wrist roll right (digital)",
}


def normalize_control_scheme(value: object) -> str:
    """Return the canonical scheme token, conservatively defaulting.

    Anything that is not exactly ``"Standard"`` | ``"Alternative"`` |
    ``"Custom"`` (including ``None``, non-strings, and unknown strings)
    becomes ``"Standard"``.  There is no case-folding or aliasing: an
    unknown scheme must never enable a different mapping.
    """
    if isinstance(value, str) and value in CONTROL_SCHEMES:
        return value
    return DEFAULT_CONTROL_SCHEME


def normalize_control_bindings(value: object) -> dict[str, str] | None:
    """Conservatively normalize a stored/transported bindings value.

    Returns a dict with known input keys only and string values (a draft:
    semantic validity is NOT required here).  Returns ``None`` when there is
    nothing usable (``None``, non-mappings, or no known keys with string
    values) so the caller can fall back to the Standard preset.  Unknown
    input keys and non-string values are dropped, never coerced.
    """
    if value is None or isinstance(value, bool) or not isinstance(value, Mapping):
        return None
    try:
        items = list(value.items())
    except (AttributeError, TypeError, ValueError):
        return None
    normalized: dict[str, str] = {}
    for key, action in items:
        if key in CONTROL_INPUT_IDS and isinstance(action, str):
            normalized[str(key)] = action
    if not normalized:
        return None
    return normalized


def is_compatible_control_action(input_id: object, action_id: object) -> bool:
    """Return whether *action_id* is allowed on *input_id*."""
    allowed = CONTROL_BINDING_COMPATIBILITY.get(input_id)  # type: ignore[arg-type]
    if allowed is None:
        return False
    return action_id in allowed


def validate_control_bindings(
    bindings: object,
) -> tuple[bool, list[dict[str, str]]]:
    """Validate a bindings mapping; mirrors ``validateBindings`` in JS.

    Rules: all 9 input keys present exactly (missing/unknown keys invalid),
    every action a known id, every pair compatible, exactly one ``engage``
    binding, and the thumbstick stick-reserve rule (any thumbstick direction
    as engage requires ``thumbstick_x`` and the other three directions to be
    ``none``).  Errors mirror the JS ``{input, message}`` shape.
    """
    errors: list[dict[str, str]] = []
    if bindings is None or isinstance(bindings, bool) or not isinstance(bindings, Mapping):
        return False, [{"input": "", "message": "bindings must be a plain object"}]
    try:
        keys = list(bindings.keys())
    except (AttributeError, TypeError):
        return False, [{"input": "", "message": "bindings must be a plain object"}]
    for input_id in CONTROL_INPUT_IDS:
        if input_id not in bindings:
            errors.append({"input": input_id, "message": f"missing input: {input_id}"})
    for key in keys:
        if key not in CONTROL_INPUT_IDS:
            errors.append({"input": str(key), "message": f"unknown input: {key}"})
    for input_id in CONTROL_INPUT_IDS:
        if input_id not in bindings:
            continue
        try:
            action = bindings[input_id]
        except (KeyError, TypeError):
            continue
        if action not in CONTROL_ACTION_IDS:
            # Message mirrors the browser resolver ("unknown action: fly").
            errors.append(
                {"input": input_id, "message": f"unknown action: {action}"}
            )
        elif not is_compatible_control_action(input_id, action):
            errors.append(
                {
                    "input": input_id,
                    "message": f"action {action} is not compatible with input {input_id}",
                }
            )
    engage_count = sum(1 for input_id in CONTROL_INPUT_IDS if bindings.get(input_id) == "engage")
    if engage_count != 1:
        errors.append(
            {
                "input": "",
                "message": f"exactly one input must map to engage, found {engage_count}",
            }
        )
    # Safety (stick reserve): all four direction predicates read the same
    # stick axes, so a diagonal deflection could fire an engage direction and
    # another direction's action in the same frame. When ANY thumbstick
    # direction holds engage, the whole stick is reserved for the clutch:
    # thumbstick_x and the other three directions must all be none.
    try:
        stick_engage = next(
            (
                direction
                for direction in (
                    "thumbstick_left",
                    "thumbstick_right",
                    "thumbstick_up",
                    "thumbstick_down",
                )
                if bindings.get(direction) == "engage"
            ),
            None,
        )
    except (AttributeError, TypeError):
        stick_engage = None
    if stick_engage is not None:
        try:
            reserved_violated = any(
                entry != stick_engage and bindings.get(entry) != "none"
                for entry in (
                    "thumbstick_x",
                    "thumbstick_left",
                    "thumbstick_right",
                    "thumbstick_up",
                    "thumbstick_down",
                )
            )
        except (AttributeError, TypeError):
            reserved_violated = False
        if reserved_violated:
            errors.append(
                {
                    "input": "thumbstick_x",
                    "message": "thumbstick_x and other thumbstick directions must be none when a thumbstick direction is the engage input",
                }
            )
    return (len(errors) == 0), errors


# Fallback log de-dupe: one logger warning per distinct invalid signature so
# a per-frame/per-poll resolver path cannot spam the log.
_logged_fallback_signatures: set[str] = set()


def _fallback_signature(scheme: object, bindings: object) -> str:
    try:
        encoded = json.dumps(bindings, sort_keys=True, default=str)
    except (TypeError, ValueError):
        encoded = str(bindings)
    return f"{scheme}|{encoded}"


def _warn_fallback_once(
    scheme: object, bindings: object, errors: list[dict[str, str]]
) -> None:
    signature = _fallback_signature(scheme, bindings)
    if signature in _logged_fallback_signatures:
        return
    _logged_fallback_signatures.add(signature)
    try:
        logger.warning(
            "invalid control bindings, using Standard preset: %s %s",
            signature,
            errors,
        )
    except Exception:  # logging must never break teleop
        pass


def clear_fallback_log_for_tests() -> None:
    """Reset the once-per-signature fallback log (tests only)."""
    _logged_fallback_signatures.clear()


def effective_control_config(
    scheme: object, bindings: object
) -> tuple[str, dict[str, str], bool, list[dict[str, str]]]:
    """Resolve the effective (scheme, bindings, fallback, errors) tuple.

    Standard/Alternative resolve to their presets (bindings ignored);
    Custom resolves to the validated draft when valid; anything else
    (unknown scheme, invalid Custom draft) falls back to the ENTIRE
    Standard preset, never a partial map.  Fallbacks log once per
    distinct invalid signature.
    """
    if not isinstance(scheme, str) or scheme not in CONTROL_SCHEMES:
        _warn_fallback_once(scheme, bindings, [])
        return DEFAULT_CONTROL_SCHEME, standard_control_bindings(), True, []
    if scheme == "Standard":
        return "Standard", standard_control_bindings(), False, []
    if scheme == "Alternative":
        return "Alternative", alternative_control_bindings(), False, []
    valid, errors = validate_control_bindings(bindings)
    if valid:
        assert isinstance(bindings, Mapping)
        return (
            "Custom",
            {input_id: bindings[input_id] for input_id in CONTROL_INPUT_IDS},
            False,
            [],
        )
    _warn_fallback_once(scheme, bindings, errors)
    return DEFAULT_CONTROL_SCHEME, standard_control_bindings(), True, errors

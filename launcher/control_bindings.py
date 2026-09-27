"""Canonical Python rules for the B7 configurable controller mapping.

This module is the single durable-side source of truth for ``control_scheme``
(``"Standard"`` | ``"Alternative"`` | ``"Custom"``) and ``control_bindings``
(a mapping of the 6 input ids to action id strings).  It mirrors the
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
import time
from collections.abc import Mapping

logger = logging.getLogger(__name__)

# Canonical scheme names.  Unknown scheme strings are treated conservatively
# (-> "Standard") at every load/runtime edge, never coerced or guessed.
CONTROL_SCHEMES = ("Standard", "Alternative", "Custom")
DEFAULT_CONTROL_SCHEME = "Standard"

# Canonical input ids (6 total, in UI order).  The thumbstick is two
# analog axes: ``thumbstick_y`` (Up / Down) and ``thumbstick_x``
# (Left / Right, id kept stable across the round-3 reshape).
CONTROL_INPUT_IDS = (
    "grip",
    "trigger",
    "face_primary",
    "face_secondary",
    "thumbstick_y",
    "thumbstick_x",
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
    "precision_toggle",
)

# Compatibility: input -> allowed actions.  One action per input is inherent
# to the bindings shape, so "trigger cannot be both clutch and analog" needs
# no extra rule beyond this table plus the exactly-one-engage check.
#
# There is no global clutch selector: ``engage`` (Clutch) is an ordinary
# action offered only on the eligible inputs (grip, trigger, face_primary,
# face_secondary).  The thumbstick rows are exactly two analog axes with no
# ``engage`` and no digital pseudo-buttons.
#
# Compatibility-table seam: a future ``base_rotation_analog`` action can be
# added to either axis here with one tuple entry + label + synthesis, without
# redesigning Custom mappings.
CONTROL_BINDING_COMPATIBILITY = {
    # Grip carries ``gripper_analog``: Meta Quest Grip/squeeze confirmed
    # analog 0.0-1.0 (no longer evidence-pending).
    # ``precision_toggle`` is offered on every input (digital and analog):
    # it is an edge-triggered logical action resolved by the same resolver
    # system, so Custom maps support it with no special-casing.
    "grip": ("none", "engage", "gripper_analog", "precision_toggle"),
    "trigger": ("none", "engage", "gripper_analog", "precision_toggle"),
    "face_primary": (
        "none",
        "engage",
        "gripper_open",
        "gripper_close",
        "wrist_roll_left",
        "wrist_roll_right",
        "precision_toggle",
    ),
    "face_secondary": (
        "none",
        "engage",
        "gripper_open",
        "gripper_close",
        "wrist_roll_left",
        "wrist_roll_right",
        "precision_toggle",
    ),
    "thumbstick_y": (
        "none",
        "gripper_analog",
        "wrist_roll_analog",
        "precision_toggle",
    ),
    "thumbstick_x": (
        "none",
        "gripper_analog",
        "wrist_roll_analog",
        "precision_toggle",
    ),
}

# Analog actions: duplicate holders are LEGAL (resolved at runtime by
# deterministic per-action analog arbitration in the resolver).  Kept as a
# constant so arbitration, UI metadata, and snapshots share one action list.
CONTROL_ANALOG_ACTIONS = ("gripper_analog", "wrist_roll_analog")


def standard_control_bindings() -> dict[str, str]:
    """Return the Standard preset (also the default bindings value)."""
    return {
        "grip": "engage",
        "trigger": "gripper_analog",
        "face_primary": "precision_toggle",
        "face_secondary": "none",
        "thumbstick_y": "none",
        "thumbstick_x": "wrist_roll_analog",
    }


def alternative_control_bindings() -> dict[str, str]:
    """Return the Alternative preset.

    Thumbstick Y drives the analog gripper (up = open, down = close via the
    shared Y-up sign), A/B drive digital wrist roll in opposite directions,
    the trigger toggles session-global Precision Mode (edge-triggered with
    the shared analog hysteresis), and thumbstick X is freed (``none``) to
    avoid crosstalk.  The clutch stays on grip alone.
    """
    return {
        "grip": "engage",
        "trigger": "precision_toggle",
        "face_primary": "wrist_roll_right",
        "face_secondary": "wrist_roll_left",
        "thumbstick_y": "gripper_analog",
        "thumbstick_x": "none",
    }


DEFAULT_CONTROL_BINDINGS = standard_control_bindings()

# Option/label tables for UIs (dashboard, snapshots, future panels).
CONTROL_SCHEME_OPTIONS = list(CONTROL_SCHEMES)
CONTROL_SCHEME_LABELS = {
    "Standard": "Standard (grip clutch, analog trigger/roll)",
    "Alternative": "Alternative (grip clutch, stick gripper, face-button roll, trigger precision)",
    "Custom": "Custom (user-defined bindings)",
}
CONTROL_INPUT_LABELS = {
    "grip": "Grip button",
    "trigger": "Trigger",
    "face_primary": "Face button A (primary)",
    "face_secondary": "Face button B (secondary)",
    "thumbstick_y": "Thumbstick Up / Down",
    "thumbstick_x": "Thumbstick Left / Right",
}
# Inputs that can carry the engage (clutch) action, derived from the
# compatibility table so UIs never hard-code the clutch choices.  Clutch is
# an ordinary action on these eligible inputs only (no global selector).
CONTROL_ENGAGE_CAPABLE_INPUTS = tuple(
    input_id
    for input_id in CONTROL_INPUT_IDS
    if "engage" in CONTROL_BINDING_COMPATIBILITY.get(input_id, ())
)
# Whole-preset scheme bindings for UIs that need them without duplicating
# the preset builders.
CONTROL_SCHEME_PRESETS = {
    "Standard": standard_control_bindings(),
    "Alternative": alternative_control_bindings(),
}
CONTROL_ACTION_LABELS = {
    "none": "None (no action)",
    "engage": "Clutch",
    "gripper_analog": "Gripper (analog)",
    "gripper_open": "Gripper open (digital)",
    "gripper_close": "Gripper close (digital)",
    "wrist_roll_analog": "Wrist roll (analog)",
    "wrist_roll_left": "Wrist roll left (digital)",
    "wrist_roll_right": "Wrist roll right (digital)",
    "precision_toggle": "Precision Mode",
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

    Rules: all 6 input keys present exactly (missing/unknown keys invalid),
    every action a known id, every pair compatible, and exactly one
    ``engage`` binding among the eligible inputs.  Duplicate non-Clutch
    (analog) holders are legal; only exactly-one-engage is a uniqueness
    rule.  Errors mirror the JS ``{input, message}`` shape.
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
    return (len(errors) == 0), errors


# Fallback log: per-signature de-dupe plus a bounded rate limit so a burst
# of distinct invalid configs cannot spam the log. At most
# _FALLBACK_WARN_MAX_PER_WINDOW individual warnings are emitted per rolling
# _FALLBACK_WARN_WINDOW_SECONDS window; further distinct invalid configs in
# the same window are suppressed and counted, and the first suppression in
# a window emits exactly one summary line carrying the suppressed count and
# the last reason (corruption is never hidden silently). The window resets
# after it elapses. The clock is injectable for deterministic tests.
_FALLBACK_WARN_MAX_PER_WINDOW = 5
_FALLBACK_WARN_WINDOW_SECONDS = 60.0
# Longest reason text kept in a single warning line (payloads are
# attacker-influenced; reasons are truncated, never multi-line).
_FALLBACK_WARN_MAX_REASON_CHARS = 300

_logged_fallback_signatures: set[str] = set()
_fallback_warn_window_start: float | None = None
_fallback_warn_count_in_window = 0
_fallback_suppressed_in_window = 0
_fallback_summary_emitted_in_window = False
_fallback_warn_clock = time.monotonic


def _fallback_signature(scheme: object, bindings: object) -> str:
    try:
        encoded = json.dumps(bindings, sort_keys=True, default=str)
    except (TypeError, ValueError):
        encoded = str(bindings)
    return f"{scheme}|{encoded}"


def _fallback_reason(scheme: object, errors: list[dict[str, str]]) -> str:
    """Return the one-line human reason carried by a fallback warning."""
    if not isinstance(scheme, str) or scheme not in CONTROL_SCHEMES:
        reason = f"unknown scheme: {scheme!r}"
    elif errors:
        first = errors[0].get("message", "") if isinstance(errors[0], dict) else str(errors[0])
        reason = str(first)
        if len(errors) > 1:
            reason = f"{reason} (+{len(errors) - 1} more errors)"
    else:
        reason = "invalid bindings"
    reason = reason.replace("\r", " ").replace("\n", " ")
    if len(reason) > _FALLBACK_WARN_MAX_REASON_CHARS:
        reason = reason[: _FALLBACK_WARN_MAX_REASON_CHARS - 1] + "…"
    return reason


def _warn_fallback_once(
    scheme: object, bindings: object, errors: list[dict[str, str]]
) -> None:
    signature = _fallback_signature(scheme, bindings)
    if signature in _logged_fallback_signatures:
        return
    _logged_fallback_signatures.add(signature)
    reason = _fallback_reason(scheme, errors)
    global \
        _fallback_warn_window_start, \
        _fallback_warn_count_in_window, \
        _fallback_suppressed_in_window, \
        _fallback_summary_emitted_in_window
    try:
        now = _fallback_warn_clock()
    except Exception:  # a broken test clock must never break teleop
        now = None
    if now is not None:
        start = _fallback_warn_window_start
        if start is None or (now - start) >= _FALLBACK_WARN_WINDOW_SECONDS:
            _fallback_warn_window_start = now
            _fallback_warn_count_in_window = 0
            _fallback_suppressed_in_window = 0
            _fallback_summary_emitted_in_window = False
    if now is None or _fallback_warn_count_in_window < _FALLBACK_WARN_MAX_PER_WINDOW:
        if now is not None:
            _fallback_warn_count_in_window += 1
        try:
            logger.warning(
                "invalid control bindings (%s), using Standard preset",
                reason,
            )
        except Exception:  # logging must never break teleop
            pass
        return
    _fallback_suppressed_in_window += 1
    if _fallback_summary_emitted_in_window:
        return
    _fallback_summary_emitted_in_window = True
    try:
        count = _fallback_suppressed_in_window
        unit = "warning" if count == 1 else "warnings"
        logger.warning(
            "invalid control bindings: %d further %s suppressed "
            "in the last %ds (last reason: %s), using Standard preset",
            count,
            unit,
            int(_FALLBACK_WARN_WINDOW_SECONDS),
            reason,
        )
    except Exception:  # logging must never break teleop
        pass


def clear_fallback_log_for_tests() -> None:
    """Reset the fallback log (signatures, rate-limit window, clock)."""
    global \
        _fallback_warn_window_start, \
        _fallback_warn_count_in_window, \
        _fallback_suppressed_in_window, \
        _fallback_summary_emitted_in_window, \
        _fallback_warn_clock
    _logged_fallback_signatures.clear()
    _fallback_warn_window_start = None
    _fallback_warn_count_in_window = 0
    _fallback_suppressed_in_window = 0
    _fallback_summary_emitted_in_window = False
    _fallback_warn_clock = time.monotonic


def set_fallback_warn_clock_for_tests(clock: object) -> None:
    """Inject the rate-limit clock (tests only); None restores the default."""
    global _fallback_warn_clock
    _fallback_warn_clock = clock if clock is not None else time.monotonic


def effective_control_config(
    scheme: object, bindings: object
) -> tuple[str, dict[str, str], bool, list[dict[str, str]]]:
    """Resolve the effective (scheme, bindings, fallback, errors) tuple.

    Standard/Alternative resolve to their presets (bindings ignored);
    Custom resolves to the validated draft when valid; anything else
    (unknown scheme, invalid Custom draft) falls back to the ENTIRE
    Standard preset, never a partial map.  Fallbacks log one concise line
    (reason + fallback) once per distinct invalid signature, rate-limited
    to a bounded number of individual warnings per rolling window with a
    single suppression summary thereafter.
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

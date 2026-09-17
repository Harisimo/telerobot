"""Shared validation for dashboard teleoperation settings commands.

The HTTP API and the headless supervisor both admit the same command shape.
Keeping the key combinations and value checks here prevents the edge and its
settings owner from drifting while leaving lifecycle and persistence policy
with the owner.
"""

from __future__ import annotations

from collections.abc import Mapping

from .control_bindings import (
    CONTROL_INPUT_IDS,
    CONTROL_SCHEME_OPTIONS,
)
from .launcher_options import (
    END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM,
    END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM,
    END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS,
    JOINT_MOVEMENT_CLAMP_CUSTOM_MAX_DEG,
    JOINT_MOVEMENT_CLAMP_CUSTOM_MIN_DEG,
    JOINT_MOVEMENT_CLAMP_OPTIONS,
    TELEOP_FREQUENCY_MAX,
    TELEOP_FREQUENCY_MIN,
    TELEOP_SETTING_OPTIONS,
    NATURAL_WRIST_ARC_OPTIONS,
    WRIST_PIVOT_COMPENSATION_OPTIONS,
    is_strict_wrist_pivot_mode,
    normalize_wrist_pivot_mode,
)


TELEOP_SETTING_ACCEPTED_KEYS = (
    frozenset({*TELEOP_SETTING_OPTIONS, "teleop_frequency"}),
    frozenset({*TELEOP_SETTING_OPTIONS, "teleop_frequency", "joint_movement_clamp"}),
    frozenset(
        {
            *TELEOP_SETTING_OPTIONS,
            "teleop_frequency",
            "joint_movement_clamp",
            "joint_movement_clamp_custom_deg",
        }
    ),
    frozenset(
        {
            *TELEOP_SETTING_OPTIONS,
            "teleop_frequency",
            "end_effector_movement_clamp",
            "end_effector_movement_clamp_custom_cm",
        }
    ),
    frozenset(
        {
            *TELEOP_SETTING_OPTIONS,
            "teleop_frequency",
            "joint_movement_clamp",
            "joint_movement_clamp_custom_deg",
            "end_effector_movement_clamp",
            "end_effector_movement_clamp_custom_cm",
        }
    ),
    frozenset(
        {
            *TELEOP_SETTING_OPTIONS,
            "teleop_frequency",
            "joint_movement_clamp",
            "end_effector_movement_clamp",
            "end_effector_movement_clamp_custom_cm",
        }
    ),
)

# B7 control keys are optional alongside every previously accepted shape,
# but they are NOT enumerated as key-set tuples: the strict edge rejects
# non-option values (e.g. a bare "Off" filler) for them, so they are
# validated for value-shape below and then removed from the key set before
# the membership check -- exactly like wrist_pivot_compensation and
# natural_wrist_arc above.  The tuples stay byte-identical for backward
# compatibility.


def is_valid_teleop_settings_payload(payload: object) -> bool:
    """Return whether *payload* matches the dashboard teleop command contract.

    This intentionally validates without coercing or mutating values.  The
    supervisor remains responsible for converting accepted custom numeric
    values to its persisted float representation.
    """

    if not isinstance(payload, Mapping):
        return False
    # Shelved reduced_wrist_orientation keys from old dashboards are ignored,
    # not rejected (Mapping-safe pop so non-dict mappings cannot crash).
    try:
        payload = dict(payload)
    except (TypeError, ValueError):
        return False
    payload.pop("reduced_wrist_orientation", None)
    payload_keys = set(payload)
    if "wrist_pivot_compensation" in payload_keys:
        # Strict edge: accept canonical tokens plus known aliases (bool/
        # "On"/"off"/"true"/"false" and the stale development values "Full"/
        # "Roll Only"), but reject any other value outright (no silent
        # coercion to "Off").  Tolerant persistence readers keep the
        # normalize fallback elsewhere.
        if not is_strict_wrist_pivot_mode(payload["wrist_pivot_compensation"]):
            return False
        payload["wrist_pivot_compensation"] = normalize_wrist_pivot_mode(
            payload["wrist_pivot_compensation"]
        )
        if payload["wrist_pivot_compensation"] not in WRIST_PIVOT_COMPENSATION_OPTIONS:
            return False
        payload_keys.remove("wrist_pivot_compensation")
    for key, options in (
        ("natural_wrist_arc", NATURAL_WRIST_ARC_OPTIONS),
    ):
        if key not in payload_keys:
            continue
        if payload[key] not in options:
            return False
        payload_keys.remove(key)
    # B7 control mapping: the scheme must be a known option (unknown scheme
    # strings are rejected at this edge; conservative Standard applies at
    # load/runtime edges instead).  Bindings must be a Mapping with known
    # input keys and string values; semantic validity is NOT required here
    # (invalid Custom drafts are storable/transportable, the EFFECTIVE
    # config falls back to Standard later).  Wrong types are rejected.
    if "control_scheme" in payload_keys:
        if payload["control_scheme"] not in CONTROL_SCHEME_OPTIONS:
            return False
    if "control_bindings" in payload_keys:
        bindings = payload["control_bindings"]
        if (
            bindings is None
            or isinstance(bindings, bool)
            or not isinstance(bindings, Mapping)
        ):
            return False
        try:
            binding_items = list(bindings.items())
        except (AttributeError, TypeError, ValueError):
            return False
        for input_id, action_id in binding_items:
            if input_id not in CONTROL_INPUT_IDS or not isinstance(
                action_id, str
            ):
                return False
    # Validated control keys are removed before the key-set check (same
    # pattern as the wrist keys above): they are optional alongside every
    # accepted shape, and their values were already checked above.
    payload_keys.discard("control_scheme")
    payload_keys.discard("control_bindings")
    if payload_keys not in TELEOP_SETTING_ACCEPTED_KEYS:
        return False
    if (
        not isinstance(payload.get("teleop_frequency"), int)
        or isinstance(payload.get("teleop_frequency"), bool)
        or not TELEOP_FREQUENCY_MIN <= payload["teleop_frequency"] <= TELEOP_FREQUENCY_MAX
    ):
        return False
    if any(payload.get(key) not in values for key, values in TELEOP_SETTING_OPTIONS.items()):
        return False
    if (
        "joint_movement_clamp" in payload
        and payload["joint_movement_clamp"] not in JOINT_MOVEMENT_CLAMP_OPTIONS
    ):
        return False
    if (
        "end_effector_movement_clamp" in payload
        and payload["end_effector_movement_clamp"] not in END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS
    ):
        return False
    if "end_effector_movement_clamp_custom_cm" in payload:
        value = payload["end_effector_movement_clamp_custom_cm"]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM <= float(value) <= END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM
        ):
            return False
    if "joint_movement_clamp_custom_deg" in payload:
        value = payload["joint_movement_clamp_custom_deg"]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not JOINT_MOVEMENT_CLAMP_CUSTOM_MIN_DEG <= float(value) <= JOINT_MOVEMENT_CLAMP_CUSTOM_MAX_DEG
        ):
            return False
    return True

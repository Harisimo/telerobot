"""Shared launcher option values and defaults, independent of presentation."""

from .control_bindings import (
    CONTROL_ACTION_LABELS,
    CONTROL_BINDING_COMPATIBILITY,
    CONTROL_INPUT_LABELS,
    CONTROL_SCHEME_LABELS,
    DEFAULT_CONTROL_BINDINGS,
    DEFAULT_CONTROL_SCHEME,
    CONTROL_ACTION_IDS as CONTROL_BINDING_ACTION_IDS,
    CONTROL_INPUT_IDS as CONTROL_BINDING_INPUT_IDS,
    CONTROL_SCHEME_OPTIONS,
    alternative_control_bindings,
    standard_control_bindings,
)

CAMERA_RESOLUTION_PRESETS = ("640x480", "960x720", "1280x960")
CAMERA_FPS_PRESETS = ("15", "20", "30", "60")
CAMERA_ROLE_PRESETS = (
    "disabled",
    "right_wrist",
    "left_wrist",
    "workspace",
    "side",
    "overhead",
)
DEFAULT_CAMERA_ROLE_ORDER = (
    "right_wrist",
    "workspace",
    "side",
    "overhead",
    "left_wrist",
)

TELEOP_SETTING_OPTIONS = {
    "workspace_scale": ("1:1 (Normal)", "2:1 (Delicate)"),
    "gripper_trigger_mode": (
        "Press Trigger to Close",
        "Press Trigger to Open",
    ),
    "motion_smoothing": ("Off", "Light", "Balanced", "Smooth", "Very Smooth"),
    "gripper_speed_mode": ("Normal", "Slow"),
}
TELEOP_SETTING_DEFAULTS = {
    "workspace_scale": "1:1 (Normal)",
    "gripper_trigger_mode": "Press Trigger to Open",
    "motion_smoothing": "Balanced",
    "gripper_speed_mode": "Normal",
    "wrist_pivot_compensation": "Off",
    "natural_wrist_arc": "Off",
}
WRIST_PIVOT_COMPENSATION_OPTIONS = ("Off", "On")
NATURAL_WRIST_ARC_OPTIONS = ("Off", "On")



def normalize_wrist_pivot_mode(value):
    """Normalize a wrist-pivot mode to the canonical Off/On token.

    Canonical tokens: "Off", "On" (default "Off").
    Aliases True/"true"/"True"/"On"/"on"/"Full"/"full" map to "On";
    False/"false"/"False"/"Off"/"off"/None/missing/"Roll Only"/"roll only"
    (stale development values) map to "Off"; anything else falls back to
    "Off".
    """
    if isinstance(value, bool):
        return "On" if value else "Off"
    if value is None:
        return "Off"
    if not isinstance(value, str):
        return "Off"
    text = value.strip()
    if text in ("Off", "On"):
        return text
    lowered = text.lower()
    if lowered in ("true", "on", "full"):
        return "On"
    if lowered in ("false", "off", "roll only"):
        return "Off"
    return "Off"


def normalize_natural_wrist_arc(value):
    """Normalize a Natural Wrist Arc mode to the canonical Off/On token."""
    if isinstance(value, bool):
        return "On" if value else "Off"
    if not isinstance(value, str):
        return "Off"
    return "On" if value.strip().lower() == "on" else "Off"


def canonicalize_wrist_modes(pivot, arc):
    """Return the canonical (pivot, arc) pair with mutual exclusion applied.

    Natural Arc On implies Wrist Pivot effective Off: whenever the
    normalized arc is "On" the pivot is forced to "Off", no matter what
    the stored/requested pivot says.  This runs after every merge/load/
    apply decision so the combination can never be bypassed by stale
    config, partial packets, reconnect, old clients, rollback, or
    malformed settings.  Turning Arc back Off leaves the pivot Off (the
    stored value was already canonicalized); the user must choose On again.
    """
    arc = normalize_natural_wrist_arc(arc)
    pivot = normalize_wrist_pivot_mode(pivot)
    if arc == "On":
        pivot = "Off"
    return pivot, arc


def is_strict_wrist_pivot_mode(value) -> bool:
    """Return whether *value* is admissible at a strict validation edge.

    Strict edges (dashboard/HTTP command validation, the supervisor owner
    gate, and the websocket accept path) accept exactly the canonical
    tokens (``"Off"``/``"On"``) plus the known aliases (bools,
    case-insensitive ``"on"``/``"off"``/``"true"``/``"false"``/``"full"``,
    and the stale development values ``"Full"``/``"Roll Only"``/
    ``"roll only"``).  Anything else (``"Maybe"``, ``"ROLL ONLY"``,
    numbers, ``None``, ...) is invalid and must be rejected there -- never
    silently coerced.  Tolerant persistence readers keep using
    :func:`normalize_wrist_pivot_mode` (invalid falls back to ``"Off"``).
    """
    if isinstance(value, bool):
        return True
    if not isinstance(value, str):
        return False
    text = value.strip()
    if text in ("Off", "On", "Full", "Roll Only", "roll only"):
        return True
    return text.lower() in ("on", "off", "true", "false", "full")
# Settings schema version meaning "clamp modes are explicit user choices".
# Files without this marker (or with a lower version) are from the legacy
# default-Off era: a stored "Off" there is the old default, not an intentional
# user choice. Version 2 writers emit ``settings_schema: 2`` (config.yaml)
# and ``runtime_settings_schema: 2`` (runtime_settings.yaml); readers migrate
# only marker-less/older clamp "Off" values to "High". Mirrored as
# RUNTIME_SETTINGS_SCHEMA_VERSION in src/telerobot/cli.py.
SETTINGS_SCHEMA_VERSION = 2
JOINT_MOVEMENT_CLAMP_OPTIONS = ("Off", "Low", "Medium", "High", "Custom")
JOINT_MOVEMENT_CLAMP_DEFAULT = "High"
JOINT_MOVEMENT_CLAMP_CUSTOM_DEFAULT_DEG = 10.0
JOINT_MOVEMENT_CLAMP_CUSTOM_MIN_DEG = 0.1
JOINT_MOVEMENT_CLAMP_CUSTOM_MAX_DEG = 100.0
END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS = ("Off", "Low", "Medium", "High", "Custom")
END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT = "High"
END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_DEFAULT_CM = 10.0
END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM = 0.1
END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM = 100.0
TELEOP_FREQUENCY_DEFAULT = 30
TELEOP_FREQUENCY_MIN = 10
TELEOP_FREQUENCY_MAX = 60

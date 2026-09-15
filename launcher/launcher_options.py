"""Shared launcher option values and defaults, independent of presentation."""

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
}
WRIST_PIVOT_COMPENSATION_OPTIONS = ("Off", "On")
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

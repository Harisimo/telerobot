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
}
JOINT_MOVEMENT_CLAMP_OPTIONS = ("Off", "Medium")
JOINT_MOVEMENT_CLAMP_DEFAULT = "Off"
TELEOP_FREQUENCY_DEFAULT = 30
TELEOP_FREQUENCY_MIN = 10
TELEOP_FREQUENCY_MAX = 60

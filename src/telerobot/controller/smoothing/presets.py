"""Preset definitions for controller motion smoothing."""

DEFAULT_PRESET = "Balanced"

MOTION_SMOOTHING_PRESETS = {
    "Off": {
        "enabled": False,
        "min_cutoff": 1.0,
        "beta": 0.0,
        "d_cutoff": 1.0,
        "position_deadzone": 0.0,
        "rotation_deadzone": 0.0,
    },
    "Light": {
        "enabled": True,
        "min_cutoff": 4.0,
        "beta": 0.40,
        "d_cutoff": 1.0,
        "position_deadzone": 0.0005,
        "rotation_deadzone": 0.0015,
    },
    "Balanced": {
        "enabled": True,
        "min_cutoff": 2.5,
        "beta": 0.70,
        "d_cutoff": 1.0,
        "position_deadzone": 0.0010,
        "rotation_deadzone": 0.0030,
    },
    "Smooth": {
        "enabled": True,
        "min_cutoff": 1.5,
        "beta": 1.00,
        "d_cutoff": 1.0,
        "position_deadzone": 0.0015,
        "rotation_deadzone": 0.0045,
    },
    "Very Smooth": {
        "enabled": True,
        "min_cutoff": 0.9,
        "beta": 1.20,
        "d_cutoff": 1.0,
        "position_deadzone": 0.0020,
        "rotation_deadzone": 0.0060,
    },
}


def normalize_preset_name(name: str | None) -> str:
    if not name:
        return DEFAULT_PRESET

    raw = str(name).strip()
    for preset in MOTION_SMOOTHING_PRESETS:
        if raw.lower() == preset.lower():
            return preset

    return DEFAULT_PRESET


def get_preset(name: str | None) -> dict:
    return MOTION_SMOOTHING_PRESETS[normalize_preset_name(name)]

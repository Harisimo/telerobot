from dataclasses import dataclass, field, replace

from .control_bindings import (
    DEFAULT_CONTROL_SCHEME,
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from .launcher_options import (
    END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_DEFAULT_CM,
    END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT,
    JOINT_MOVEMENT_CLAMP_DEFAULT,
    JOINT_MOVEMENT_CLAMP_CUSTOM_DEFAULT_DEG,
    TELEOP_FREQUENCY_DEFAULT,
    TELEOP_SETTING_DEFAULTS,
    canonicalize_wrist_modes,
)


@dataclass(frozen=True)
class LauncherSettings:
    """Desired launcher inputs, independent of any desktop or browser UI."""

    workspace_scale: str = TELEOP_SETTING_DEFAULTS["workspace_scale"]
    gripper_trigger_mode: str = TELEOP_SETTING_DEFAULTS["gripper_trigger_mode"]
    motion_smoothing: str = TELEOP_SETTING_DEFAULTS["motion_smoothing"]
    gripper_speed_mode: str = TELEOP_SETTING_DEFAULTS["gripper_speed_mode"]
    wrist_pivot_compensation: str = TELEOP_SETTING_DEFAULTS["wrist_pivot_compensation"]
    natural_wrist_arc: str = TELEOP_SETTING_DEFAULTS["natural_wrist_arc"]
    # B7 configurable controller mapping.  Both keys are durable (persisted
    # across supervisor restarts like the pivot preference, never reset as
    # session-only).  ``control_bindings`` may hold an invalid Custom draft;
    # the runtime EFFECTIVE config falls back to Standard elsewhere.
    control_scheme: str = DEFAULT_CONTROL_SCHEME
    control_bindings: dict = field(default_factory=standard_control_bindings)
    joint_movement_clamp: str = JOINT_MOVEMENT_CLAMP_DEFAULT
    joint_movement_clamp_custom_deg: float = JOINT_MOVEMENT_CLAMP_CUSTOM_DEFAULT_DEG
    end_effector_movement_clamp: str = END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT
    end_effector_movement_clamp_custom_cm: float = END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_DEFAULT_CM
    teleop_frequency: int = TELEOP_FREQUENCY_DEFAULT
    dummy_mode: bool = False
    no_cameras_mode: bool = False
    debug_logs: bool = False
    camera_resolution: str = "640x480"
    camera_fps: str = "30"
    recording_enabled: bool = True
    repository_id: str = "my_org/telerobot_data"
    dataset_name: str = "telerobot_data"
    task: str = "Teleoperated robot demonstration"
    push_to_hub: bool = False
    reset_after_recording: bool = True

    def __post_init__(self) -> None:
        # Canonicalize at construction so persisted files (config.yaml via
        # LauncherSettingsRepository.save, runtime_settings.yaml writers)
        # always contain canonical tokens ("Off"/"On") even when handed
        # legacy input ("Full"/True).  Mutual exclusion is enforced too:
        # Natural Arc On forces the stored pivot Off, and turning Arc back
        # Off leaves it Off (the user must choose On again).  ``replace``/
        # ``updated`` re-run __init__, so derived values stay canonical too.
        # Read-edge fallbacks are untouched.
        pivot, arc = canonicalize_wrist_modes(
            self.wrist_pivot_compensation, self.natural_wrist_arc
        )
        if pivot != self.wrist_pivot_compensation:
            object.__setattr__(self, "wrist_pivot_compensation", pivot)
        if arc != self.natural_wrist_arc:
            object.__setattr__(self, "natural_wrist_arc", arc)
        # Conservative control-mapping normalization: unknown schemes become
        # Standard; unusable bindings become the Standard preset (storage
        # keeps an invalid Custom DRAFT, the effective fallback is computed
        # later).  Always store a private copy so later mutation of a
        # caller-owned dict cannot change this frozen value.
        scheme = normalize_control_scheme(self.control_scheme)
        if scheme != self.control_scheme:
            object.__setattr__(self, "control_scheme", scheme)
        bindings = normalize_control_bindings(self.control_bindings)
        if bindings is None:
            bindings = standard_control_bindings()
        object.__setattr__(self, "control_bindings", dict(bindings))

    def updated(self, **changes):
        """Return a new settings value so in-flight snapshots stay stable."""
        unknown = set(changes) - set(self.__dataclass_fields__)
        if unknown:
            raise ValueError(f"Unknown launcher settings: {', '.join(sorted(unknown))}")
        return replace(self, **changes)

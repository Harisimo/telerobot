"""Load and validate robot configuration from a YAML file."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
from typing import Any

import yaml
from telerobot.control_bindings import (
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from lerobot.cameras.opencv.configuration_opencv import OpenCVCameraConfig
from lerobot.cameras.configs import Cv2Backends
from lerobot.robots.robot import Robot
from lerobot.robots.so_follower import SOFollower
from lerobot.robots.so_follower.config_so_follower import SOFollowerConfig, SOFollowerRobotConfig
from lerobot.robots.bi_so_follower.config_bi_so_follower import BiSOFollowerConfig
from lerobot.robots.bi_so_follower.bi_so_follower import BiSOFollower


_JOINT_MOVEMENT_CLAMP_OPTIONS = ("Off", "Low", "Medium", "High", "Custom")
# E2.3: fresh/missing/fallback default is Medium. Explicit persisted
# selections (Low/High/Off/Custom, schema-2 marked) are always preserved;
# only legacy marker-less Off migrates (to this current default).
_JOINT_MOVEMENT_CLAMP_DEFAULT = "Medium"
JOINT_MOVEMENT_CLAMP_CUSTOM_DEFAULT_DEG = 10.0
JOINT_MOVEMENT_CLAMP_CUSTOM_MIN_DEG = 0.1
JOINT_MOVEMENT_CLAMP_CUSTOM_MAX_DEG = 100.0
END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS = ("Off", "Low", "Medium", "High", "Custom")
# E2.3: fresh/missing/fallback default is Medium (see joint default above).
END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT = "Medium"
END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_DEFAULT_CM = 10.0
END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM = 0.1
END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM = 100.0
_SO_FOLLOWER_MOTORS = (
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
    "gripper",
)


def precision_mode_to_scales(mode: str) -> tuple[float, float]:
    """Convert launcher workspace scale label into position/rotation sensitivity.

    1:1 Normal   -> 1.0
    2:1 Delicate -> 0.5
    """
    mode = (mode or "").lower()

    if mode.startswith("2:1") or "delicate" in mode:
        return 0.5, 0.5

    return 1.0, 1.0


# E1 canonical speed tables (single source of truth for the Python runtime).
#
# Gripper Speed is universal over digital and analog gripper inputs, with
# linear symmetric spacing around Normal (step 0.625):
#   Slow   -> 0.625 x
#   Normal -> 1.250 x
#   Fast   -> 1.875 x
# Wrist Roll Speed is universal over digital and analog roll inputs.  The
# mapper keeps the full-stick base rate (``WRIST_ROLL_BASE_RATE_RAD_S``
# = 0.7 rad/s) and applies a scale chosen for linear symmetric effective
# rates around Normal (step 0.2625 rad/s):
#   Slow   -> 1.125 x = 0.7875 rad/s
#   Normal -> 1.500 x = 1.0500 rad/s
#   Fast   -> 1.875 x = 1.3125 rad/s
# Unknown spellings conservatively fall back to the Normal behavior, never
# to a faster one.
GRIPPER_SPEED_MODES = ("Slow", "Normal", "Fast")
DEFAULT_GRIPPER_SPEED_MODE = "Normal"
GRIPPER_SPEED_SCALES = {
    "Slow": 0.625,
    "Normal": 1.25,
    "Fast": 1.875,
}

WRIST_ROLL_SPEED_MODES = ("Slow", "Normal", "Fast")
DEFAULT_WRIST_ROLL_SPEED_MODE = "Normal"
WRIST_ROLL_BASE_RATE_RAD_S = 0.7
WRIST_ROLL_SPEED_SCALES = {
    "Slow": 1.125,
    "Normal": 1.5,
    "Fast": 1.875,
}


def normalize_gripper_speed_mode(value: object) -> str:
    """Return the canonical gripper speed token, defaulting to Normal."""
    if isinstance(value, str) and value in GRIPPER_SPEED_MODES:
        return value
    return DEFAULT_GRIPPER_SPEED_MODE


def gripper_speed_scale_for_mode(mode: object) -> float:
    """Return the velocity scale for a gripper speed mode (unknown -> 1.25)."""
    return GRIPPER_SPEED_SCALES.get(
        normalize_gripper_speed_mode(mode), GRIPPER_SPEED_SCALES["Normal"]
    )


def normalize_wrist_roll_speed_mode(value: object) -> str:
    """Return the canonical wrist roll speed token, defaulting to Normal."""
    if isinstance(value, str) and value in WRIST_ROLL_SPEED_MODES:
        return value
    return DEFAULT_WRIST_ROLL_SPEED_MODE


def wrist_roll_speed_scale_for_mode(mode: object) -> float:
    """Return the rate scale for a wrist roll speed mode (unknown -> 1.5)."""
    return WRIST_ROLL_SPEED_SCALES.get(
        normalize_wrist_roll_speed_mode(mode),
        WRIST_ROLL_SPEED_SCALES["Normal"],
    )


def wrist_roll_rate_for_mode(mode: object) -> float:
    """Return the effective full-input wrist roll rate in rad/s."""
    return WRIST_ROLL_BASE_RATE_RAD_S * wrist_roll_speed_scale_for_mode(mode)


@dataclass
class CameraConfig:
    """Configuration for a camera."""
    index: int | str
    width: int = 640
    height: int = 480
    fps: int = 30
    fourcc: str | None = "MJPG"
    warmup_s: int = 15  # Kept for backward config compatibility; passed through to camera config but not used by TeLeRobot's current manual camera paths.
    backend: str = "V4L2"


@dataclass
class ArmConfig:
    """Configuration for a single robot arm."""
    type: str
    port: str
    use_degrees: bool = True
    regularization: float = 1e-3
    end_effector_step_sizes: dict[str, float] = field(default_factory=lambda: {"x": 0.5, "y": 0.5, "z": 0.5})
    end_effector_bounds: dict[str, list[float]] = field(
        default_factory=lambda: {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
    )
    max_ee_step_m: float = 0.0125
    gripper_speed_factor: float = 20.0
    cameras: list[str] = field(default_factory=list)


@dataclass
class DatasetConfig:
    """Configuration for recording episodes to a LeRobot dataset."""
    repo_id: str
    single_task: str
    root: str | None = None
    push_to_hub: bool = False
    reset_after_recording: bool = True


@dataclass
class TeleopConfig:
    """Configuration for VR teleoperation behavior."""

    workspace_scale: str = "1:1 (Normal)"
    position_scale: float = 1.0
    rotation_scale: float = 1.0
    gripper_trigger_mode: str = "Press Trigger to Open"
    motion_smoothing: str = "Balanced"
    gripper_speed_mode: str = "Normal"
    wrist_roll_speed_mode: str = "Normal"
    # Durable B6.2/B6.3 preferences; the live runtime file may override them
    # for the current session while these config values remain restart fallbacks.
    # (The abandoned wrist_pivot_compensation key is ignored when present in
    # old files; it can never become active.)
    natural_wrist_arc: str = "Off"
    # B7 durable control mapping.  The live runtime file may carry an invalid
    # Custom DRAFT in storage; the runtime EFFECTIVE config falls back to
    # Standard at apply time.  Unknown schemes stay conservative (Standard).
    control_scheme: str = "Standard"
    control_bindings: dict = field(default_factory=standard_control_bindings)


def normalize_natural_wrist_arc(value) -> str:
    """Normalize a Natural Wrist Arc mode to the canonical Off/On token."""
    if isinstance(value, bool):
        return "On" if value else "Off"
    if not isinstance(value, str):
        return "Off"
    return "On" if value.strip().lower() == "on" else "Off"


@dataclass
class RobotConfig:
    """Top-level robot configuration."""
    id: str
    fps: int
    cameras: dict[str, CameraConfig]
    arms: dict[str, ArmConfig]
    joint_movement_clamp: str = _JOINT_MOVEMENT_CLAMP_DEFAULT
    joint_movement_clamp_custom_deg: float = JOINT_MOVEMENT_CLAMP_CUSTOM_DEFAULT_DEG
    end_effector_movement_clamp: str = END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT
    end_effector_movement_clamp_custom_cm: float = END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_DEFAULT_CM
    resolved_max_ee_step_m: float = 0.0125
    max_relative_target: dict[str, float] | None = None
    teleop: TeleopConfig = field(default_factory=TeleopConfig)
    dataset: DatasetConfig | None = None
    use_rerun: bool = True


def resolve_reference_per_tick(reference: float, fps: float) -> float:
    """Normalize a 30 Hz reference to the configured control frequency."""
    if not math.isfinite(float(fps)) or float(fps) <= 0:
        raise ValueError("configured control frequency must be positive and finite")
    return float(reference) * 30.0 / float(fps)


def resolve_max_ee_step_m(mode: str, custom_cm: float, fps: float = 30.0) -> float:
    """Resolve the launch-time end-effector clamp to metres per control tick.

    E2.3 references are +25% over the previous table (Low 5.0 / Medium 10.0
    / High 20.0 mm @ 30 Hz): Low 6.25 / Medium 12.5 / High 25.0 mm @ 30 Hz,
    normalized per tick via ``resolve_reference_per_tick`` (so at 60 Hz the
    per-tick steps are 3.125 / 6.25 / 12.5 mm). Custom stays verbatim.
    """
    if mode == "Off":
        return math.inf
    elif mode == "Low":
        reference_mm = 6.25
    elif mode == "Medium":
        reference_mm = 12.5
    elif mode == "High":
        reference_mm = 25.0
    elif mode == "Custom":
        if (
            isinstance(custom_cm, bool)
            or not isinstance(custom_cm, (int, float))
            or not math.isfinite(float(custom_cm))
            or not END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM <= float(custom_cm) <= END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM
        ):
            raise ValueError(
                "end_effector_movement_clamp_custom_cm must be between 0.1 and 100 cm at 30 Hz"
            )
        # Persisted/API custom values intentionally remain centimetres for
        # compatibility. Convert once at this explicit mm boundary.
        reference_mm = float(custom_cm) * 10.0
    elif mode != "Off":
        raise ValueError(f"Unsupported end_effector_movement_clamp: {mode!r}")
    return resolve_reference_per_tick(reference_mm, fps) / 1000.0


def resolve_max_relative_target(mode: str, custom_deg: float, fps: float) -> dict[str, float] | None:
    """Resolve native SO follower joint limits as absolute per-send caps.

    The vendor ``ensure_safe_goal_position`` clamp bounds the instantaneous
    desired-vs-measured jump (``sent = present + clip(goal - present, ±cap)``)
    fresh on every ``send_action``; it takes no frequency argument, so these
    caps are frequency-INDEPENDENT degrees (gripper: 0-100 units) that apply
    unchanged at any control rate. ``fps`` is accepted and validated for
    call-site compatibility only and never scales the returned limits.

    E2.3 preset values are +25% over the previous table (Low 5.0 / Medium
    10.0 / High 20.0 deg): Low 6.25 / Medium 12.5 / High 25.0 deg.
    Custom stays verbatim (no 1.25 factor); Off disables the clamp.
    """
    if mode == "Off":
        return None
    if mode == "Low":
        reference_deg = 6.25
    elif mode == "Medium":
        reference_deg = 12.5
    elif mode == "High":
        reference_deg = 25.0
    elif mode == "Custom":
        if (
            isinstance(custom_deg, bool)
            or not isinstance(custom_deg, (int, float))
            or not math.isfinite(float(custom_deg))
            or not JOINT_MOVEMENT_CLAMP_CUSTOM_MIN_DEG <= float(custom_deg) <= JOINT_MOVEMENT_CLAMP_CUSTOM_MAX_DEG
        ):
            raise ValueError("joint_movement_clamp_custom_deg must be between 0.1 and 100 degrees")
        reference_deg = float(custom_deg)
    else:
        raise ValueError(f"Unsupported joint_movement_clamp: {mode!r}")
    # Frequency-independent: validate fps for compatibility but never scale.
    if not math.isfinite(float(fps)) or float(fps) <= 0:
        raise ValueError("configured control frequency must be positive and finite")
    arm_limit = float(reference_deg)
    return {
        motor: (100.0 if motor == "gripper" else arm_limit)
        for motor in _SO_FOLLOWER_MOTORS
    }


def load_config(path: str | Path) -> RobotConfig:
    """Load a robot configuration from a YAML file.

    Args:
        path: Path to the YAML configuration file.

    Returns:
        A validated RobotConfig instance.

    Raises:
        FileNotFoundError: If the config file does not exist.
        ValueError: If required fields are missing.
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"Config file not found: {path}\n"
            "Copy config.example.yaml to config.yaml and adjust to match your setup."
        )

    with open(path) as f:
        raw: dict[str, Any] = yaml.safe_load(f)

    robot_section = raw.get("robot", {}) or {}
    fps = robot_section.get("fps", 30)
    end_effector_movement_clamp = robot_section.get(
        "end_effector_movement_clamp", END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT
    )
    # YAML 1.1 parses an unquoted ``Off`` scalar as boolean false.  Accept
    # that legacy spelling only for this explicit enum value.
    if end_effector_movement_clamp is False:
        end_effector_movement_clamp = "Off"
    if end_effector_movement_clamp not in END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS:
        end_effector_movement_clamp = END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT
    custom_cm = robot_section.get(
        "end_effector_movement_clamp_custom_cm",
        END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_DEFAULT_CM,
    )
    try:
        custom_cm = float(custom_cm)
        if not math.isfinite(custom_cm) or not END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM <= custom_cm <= END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM:
            raise ValueError
    except (TypeError, ValueError):
        custom_cm = END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_DEFAULT_CM
        if end_effector_movement_clamp == "Custom":
            end_effector_movement_clamp = END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT
    resolved_max_ee_step_m = resolve_max_ee_step_m(
        end_effector_movement_clamp, custom_cm, fps
    )

    # Parse cameras
    cameras: dict[str, CameraConfig] = {}
    for name, cam in raw.get("cameras", {}).items():
        cameras[name] = CameraConfig(
            index=cam["index"],
            width=cam.get("width", 640),
            height=cam.get("height", 480),
            fps=cam.get("fps", 30),
            fourcc=cam.get("fourcc", "MJPG"),
            warmup_s=cam.get("warmup_s", 15),
            backend=cam.get("backend", "V4L2"),
        )

    # Parse arms
    arms: dict[str, ArmConfig] = {}
    for name, arm in raw.get("arms", {}).items():
        arm_cameras = arm.get("cameras", [])
        # Validate that referenced cameras exist
        for cam_name in arm_cameras:
            if cam_name not in cameras:
                raise ValueError(
                    f"Arm '{name}' references camera '{cam_name}' which is not defined in cameras section."
                )
        arms[name] = ArmConfig(
            type=arm["type"],
            port=arm["port"],
            use_degrees=arm.get("use_degrees", True),
            regularization=arm.get("regularization", 1e-3),
            end_effector_step_sizes=arm.get("end_effector_step_sizes", {"x": 0.5, "y": 0.5, "z": 0.5}),
            end_effector_bounds=arm.get("end_effector_bounds", {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}),
            # The desktop launch-time setting is authoritative.  Off is
            # represented as infinity only at this processor construction
            # boundary; capture metadata converts it back to null.
            max_ee_step_m=resolved_max_ee_step_m,
            gripper_speed_factor=(
                arm.get("gripper_speed_factor", 20.0)
                if float(fps) == 30.0
                else float(arm.get("gripper_speed_factor", 20.0))
                * resolve_reference_per_tick(1.0, float(fps))
            ),
            cameras=arm_cameras,
        )

    # Parse dataset config (optional)
    dataset_cfg: DatasetConfig | None = None
    dataset_section = raw.get("dataset")
    if dataset_section is not None:
        repo_id = dataset_section.get("repo_id")
        single_task = dataset_section.get("single_task")
        if not repo_id or not single_task:
            raise ValueError("dataset section requires both 'repo_id' and 'single_task'.")
        reset_after_recording = dataset_section.get("reset_after_recording", True)
        if not isinstance(reset_after_recording, bool):
            reset_after_recording = True
        dataset_cfg = DatasetConfig(
            repo_id=repo_id,
            single_task=single_task,
            root=dataset_section.get("root"),
            push_to_hub=dataset_section.get("push_to_hub", False),
            reset_after_recording=reset_after_recording,
        )

    # Parse teleop config
    teleop_section = raw.get("teleop", {}) or {}
    workspace_scale = teleop_section.get("workspace_scale", teleop_section.get("precision_mode", "1:1 (Normal)"))
    default_position_scale, default_rotation_scale = precision_mode_to_scales(workspace_scale)

    # Legacy reduced_wrist_orientation and wrist_pivot_compensation keys are
    # ignored (the wrist-pivot calibration feature was abandoned); they can
    # never enable anything.
    canonical_arc = normalize_natural_wrist_arc(
        teleop_section.get("natural_wrist_arc", "Off")
    )
    # B7: missing keys behave exactly as before (Standard); unknown schemes
    # stay conservative (-> Standard); unusable bindings become the Standard
    # preset while a semantically invalid Custom DRAFT is preserved verbatim
    # (the EFFECTIVE config falls back to Standard at apply time).
    stored_control_bindings = normalize_control_bindings(
        teleop_section.get("control_bindings")
    )
    teleop_cfg = TeleopConfig(
        workspace_scale=workspace_scale,
        position_scale=teleop_section.get("position_scale", default_position_scale),
        rotation_scale=teleop_section.get("rotation_scale", default_rotation_scale),
        gripper_trigger_mode=teleop_section.get("gripper_trigger_mode", "Press Trigger to Open"),
        motion_smoothing=teleop_section.get("motion_smoothing", "Balanced"),
        gripper_speed_mode=normalize_gripper_speed_mode(
            teleop_section.get("gripper_speed_mode", "Normal")
        ),
        wrist_roll_speed_mode=normalize_wrist_roll_speed_mode(
            teleop_section.get("wrist_roll_speed_mode", "Normal")
        ),
        natural_wrist_arc=canonical_arc,
        control_scheme=normalize_control_scheme(teleop_section.get("control_scheme")),
        control_bindings=(
            dict(stored_control_bindings)
            if stored_control_bindings is not None
            else standard_control_bindings()
        ),
    )

    joint_movement_clamp = robot_section.get(
        "joint_movement_clamp", _JOINT_MOVEMENT_CLAMP_DEFAULT
    )
    if joint_movement_clamp is False:
        joint_movement_clamp = "Off"
    if joint_movement_clamp not in _JOINT_MOVEMENT_CLAMP_OPTIONS:
        joint_movement_clamp = _JOINT_MOVEMENT_CLAMP_DEFAULT
    custom_deg = robot_section.get(
        "joint_movement_clamp_custom_deg", JOINT_MOVEMENT_CLAMP_CUSTOM_DEFAULT_DEG
    )
    try:
        custom_deg = float(custom_deg)
        if not math.isfinite(custom_deg) or not JOINT_MOVEMENT_CLAMP_CUSTOM_MIN_DEG <= custom_deg <= JOINT_MOVEMENT_CLAMP_CUSTOM_MAX_DEG:
            raise ValueError
    except (TypeError, ValueError):
        custom_deg = JOINT_MOVEMENT_CLAMP_CUSTOM_DEFAULT_DEG
        if joint_movement_clamp == "Custom":
            joint_movement_clamp = _JOINT_MOVEMENT_CLAMP_DEFAULT
    return RobotConfig(
        id=robot_section.get("id", "duo_robot"),
        fps=fps,
        joint_movement_clamp=joint_movement_clamp,
        joint_movement_clamp_custom_deg=float(custom_deg),
        end_effector_movement_clamp=end_effector_movement_clamp,
        end_effector_movement_clamp_custom_cm=float(custom_cm),
        resolved_max_ee_step_m=resolved_max_ee_step_m,
        cameras=cameras,
        arms=arms,
        teleop=teleop_cfg,
        dataset=dataset_cfg,
        use_rerun=robot_section.get("use_rerun", True),
    )


def load_robot(path: str | Path) -> tuple[Robot, RobotConfig]:
    """Load config and build a ready-to-use robot.

    Returns a BiSOFollower when the config defines two arms ("left" and "right"),
    or a single SOFollower when only one arm is defined.

    Args:
        path: Path to the YAML configuration file.

    Returns:
        A tuple of (robot_instance, config).
    """
    cfg = load_config(path)

    max_relative_target = None
    if cfg.joint_movement_clamp != "Off":
        if any(not arm.use_degrees for arm in cfg.arms.values()):
            raise ValueError(
                "joint_movement_clamp requires use_degrees: true for every arm"
            )
        max_relative_target = resolve_max_relative_target(
            cfg.joint_movement_clamp, cfg.joint_movement_clamp_custom_deg, float(cfg.fps)
        )
    cfg.max_relative_target = max_relative_target

    # Build camera configs
    camera_configs = {
        name: OpenCVCameraConfig(
            index_or_path=cam.index,
            width=cam.width,
            height=cam.height,
            fps=cam.fps,
            fourcc=cam.fourcc,
            warmup_s=cam.warmup_s,
            backend=getattr(Cv2Backends, cam.backend),
        )
        for name, cam in cfg.cameras.items()
    }

    # Build arm configs
    arm_configs = {}
    for name, arm in cfg.arms.items():
        arm_cameras = {cam_name: camera_configs[cam_name] for cam_name in arm.cameras}
        arm_configs[name] = SOFollowerConfig(
            port=arm.port,
            use_degrees=arm.use_degrees,
            cameras=arm_cameras if arm_cameras else {},
            max_relative_target=max_relative_target,
        )

    if len(arm_configs) == 1:
        # Single-arm configuration
        arm_name, arm_config = next(iter(arm_configs.items()))
        single_config = SOFollowerRobotConfig(
            port=arm_config.port,
            use_degrees=arm_config.use_degrees,
            cameras=arm_config.cameras,
            id=f"{cfg.id}_{arm_name}",
            max_relative_target=max_relative_target,
        )
        robot = SOFollower(single_config)
    else:
        # Dual-arm configuration
        duo_robot_config = BiSOFollowerConfig(
            left_arm_config=arm_configs["left"],
            right_arm_config=arm_configs["right"],
            id=cfg.id,
        )
        robot = BiSOFollower(duo_robot_config)
    # D4C: tracked runtime extension for same-tick Present_Position reuse.
    # Fail-closed: a health-check failure leaves the plain vendor path in
    # place (no clamp bypass); the robot itself still constructs normally.
    try:
        from telerobot.lerobot_present_pos_reuse import install_present_pos_reuse

        install_present_pos_reuse(robot)
    except Exception as exc:
        print(f"D4C Present_Position reuse not installed ({exc}); using vendor send_action.")
    return robot, cfg

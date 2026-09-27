import re
from dataclasses import dataclass
import json
from pathlib import Path
from .control_bindings import (
    CONTROL_INPUT_IDS,
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from .path_utils import to_wsl_path
from .launcher_options import (

    SETTINGS_SCHEMA_VERSION,
    TELEOP_SETTING_DEFAULTS,
    normalize_gripper_speed_mode,
    normalize_natural_wrist_arc,
    normalize_wrist_roll_speed_mode,
)


@dataclass(frozen=True)
class LauncherConfigSnapshot:
    """Plain configuration state persisted by the Windows supervisor."""

    precision: str
    gripper_trigger_mode: str
    motion_smoothing: str
    gripper_speed_mode: str
    wrist_roll_speed_mode: str
    natural_wrist_arc: str
    control_scheme: str
    control_bindings: dict
    teleop_frequency: int
    joint_movement_clamp: str
    joint_movement_clamp_custom_deg: float
    end_effector_movement_clamp: str
    end_effector_movement_clamp_custom_cm: float
    no_cameras: bool
    dummy: bool
    detected_port: str
    detected_cameras: tuple[dict, ...]
    dataset_enabled: bool
    repository_id: str
    dataset_name: str
    task: str
    push_to_hub: bool
    reset_after_recording: bool


def config_snapshot_from_settings(settings, detected_port, detected_cameras):
    """Combine plain desired settings with the latest detected hardware."""
    # Canonical output only: LauncherSettings.__post_init__ already
    # canonicalizes, but a directly-built settings-like value carrying stale
    # input (True) must never reach config.yaml verbatim.
    arc = normalize_natural_wrist_arc(settings.natural_wrist_arc)
    # E1.1 durable speeds: normalize tolerantly at this edge so a stale
    # input can never reach config.yaml verbatim (unknown -> Normal).
    gripper_speed = normalize_gripper_speed_mode(
        getattr(settings, "gripper_speed_mode", "Normal")
    )
    wrist_speed = normalize_wrist_roll_speed_mode(
        getattr(settings, "wrist_roll_speed_mode", "Normal")
    )
    # Conservative control-mapping output: unknown schemes become Standard;
    # unusable bindings become the Standard preset.  A semantically invalid
    # Custom DRAFT is preserved verbatim (the effective fallback to Standard
    # is computed at apply time, never by partially rewriting the draft).
    scheme = normalize_control_scheme(
        getattr(settings, "control_scheme", "Standard")
    )
    stored_bindings = normalize_control_bindings(
        getattr(settings, "control_bindings", None)
    )
    if stored_bindings is None:
        stored_bindings = standard_control_bindings()
    return LauncherConfigSnapshot(
        precision=settings.workspace_scale,
        gripper_trigger_mode=settings.gripper_trigger_mode,
        motion_smoothing=settings.motion_smoothing,
        gripper_speed_mode=gripper_speed,
        wrist_roll_speed_mode=wrist_speed,
        natural_wrist_arc=arc,
        control_scheme=scheme,
        control_bindings=dict(stored_bindings),
        teleop_frequency=settings.teleop_frequency,
        joint_movement_clamp=settings.joint_movement_clamp,
        joint_movement_clamp_custom_deg=settings.joint_movement_clamp_custom_deg,
        end_effector_movement_clamp=settings.end_effector_movement_clamp,
        end_effector_movement_clamp_custom_cm=settings.end_effector_movement_clamp_custom_cm,
        no_cameras=settings.no_cameras_mode,
        dummy=settings.dummy_mode,
        detected_port=detected_port,
        detected_cameras=tuple(dict(camera) for camera in detected_cameras),
        dataset_enabled=settings.recording_enabled,
        repository_id=settings.repository_id,
        dataset_name=settings.dataset_name,
        task=settings.task,
        push_to_hub=settings.push_to_hub,
        reset_after_recording=settings.reset_after_recording,
    )


def recording_dataset_dirname(repo_id):
    """Return a safe project-local directory name for a recording repo ID."""
    name = str(repo_id or "").strip().replace("\\", "__").replace("/", "__")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    name = re.sub(r"\.{2,}", "_", name)
    return name[:120] or "telerobot_data"


def recording_repo_id(repo_id, dataset_name, push_to_hub=False):
    """Return the LeRobot identity for a named local recording."""
    configured = str(repo_id or "").strip()
    if push_to_hub:
        return configured

    namespace = configured.split("/", 1)[0] if "/" in configured else "my_org"
    safe_name = recording_dataset_dirname(dataset_name)
    return f"{namespace}/{safe_name}"


def yaml_scalar(value):
    """Serialize one scalar as a JSON-compatible YAML quoted scalar."""
    return json.dumps(str(value), ensure_ascii=False)


def yaml_control_bindings(bindings):
    """Serialize stored control bindings as an inline YAML mapping.

    Only known input ids (in canonical order) with string values are
    written; values are JSON-escaped so arbitrary draft strings cannot
    break the document.  A missing/unusable value becomes the Standard
    preset, matching the conservative load edge.
    """
    normalized = normalize_control_bindings(bindings)
    if normalized is None:
        normalized = standard_control_bindings()
    # A partial draft keeps exactly its known entries (never a partial
    # rewrite into a full preset); a full map writes all 6 keys.
    entries = ", ".join(
        f"{input_id}: {json.dumps(normalized[input_id], ensure_ascii=False)}"
        for input_id in CONTROL_INPUT_IDS
        if input_id in normalized
    )
    return "{ " + entries + " }"


def recording_dataset_root(config_path, repo_id, dataset_name):
    """Return the project-local root for a named recording dataset."""
    local_repo_id = recording_repo_id(repo_id, dataset_name, push_to_hub=False)
    return (
        Path(config_path).resolve().parent
        / "datasets"
        / "recorded"
        / recording_dataset_dirname(local_repo_id)
    )


def next_available_recording_name(config_path, repo_id, dataset_name):
    """Choose a numbered recording name whose project-local root is unused."""
    base = recording_dataset_dirname(dataset_name)
    candidate = base
    suffix = 2
    while recording_dataset_root(config_path, repo_id, candidate).exists():
        candidate = f"{base}_{suffix}"
        suffix += 1
    return candidate


def windows_path_to_wsl(path):
    """Convert an absolute Windows path to the corresponding WSL mount path."""
    resolved = Path(path).resolve()
    converted = to_wsl_path(resolved)
    if not str(converted).startswith("/mnt/"):
        raise ValueError(f"Recording path must be on a Windows drive: {resolved}")
    return converted


def camera_config_index(cam):
    """Return a numeric OpenCV camera index for config.yaml."""
    raw = cam.get("video_index", cam.get("index", 0))

    if isinstance(raw, int):
        return raw

    raw_text = str(raw)
    match = re.search(r"video(\d+)", raw_text)
    if match:
        return int(match.group(1))

    try:
        return int(raw_text)
    except Exception:
        return raw_text


def camera_config_value(cam):
    value = camera_config_index(cam)
    if isinstance(value, int):
        return str(value)

    return json.dumps(str(value), ensure_ascii=False)


def save_launcher_config(config, config_path):
    """Write config.yaml from a plain launcher configuration snapshot."""
    if config.no_cameras:
        cameras_block = "cameras: {}\n"
        arm_cameras = "\n    cameras: []"
    else:
        cameras = config.detected_cameras or (
            {
                "name": "right_wrist",
                "index": 0,
                "width": 640,
                "height": 480,
                "fps": 30,
                "fourcc": "MJPG",
                "backend": "V4L2",
            },
        )

        camera_lines = ["cameras:"]
        for cam in cameras:
            camera_lines.extend(
                [
                    f"  {cam['name']}:",
                    f"    index: {camera_config_value(cam)}",
                    f"    width: {cam.get('width', 640)}",
                    f"    height: {cam.get('height', 480)}",
                    f"    fps: {cam.get('fps', 30)}",
                    f"    fourcc: {cam.get('fourcc', 'MJPG')}",
                    f"    backend: {cam.get('backend', 'V4L2')}",
                ]
            )

        cameras_block = "\n".join(camera_lines)
        camera_names = ", ".join(cam["name"] for cam in cameras)
        arm_cameras = f"\n    cameras: [{camera_names}]"

    arm_port = "dummy" if config.dummy else config.detected_port

    # Live teleoperation controls are written to runtime_settings.yaml by the
    # launcher. Keep the existing session-only controls at defaults; Natural
    # Arc is intentionally durable in the teleop block.
    yaml_content = f"""# TeLeRobot configuration generated by the Windows supervisor
settings_schema: {SETTINGS_SCHEMA_VERSION}
robot:
  id: single_arm
  fps: {config.teleop_frequency}
  joint_movement_clamp: "{config.joint_movement_clamp}"
  joint_movement_clamp_custom_deg: {config.joint_movement_clamp_custom_deg}
  end_effector_movement_clamp: "{config.end_effector_movement_clamp}"
  end_effector_movement_clamp_custom_cm: {config.end_effector_movement_clamp_custom_cm}
  use_rerun: false

{cameras_block}

arms:
  right:
    type: so100
    port: "{arm_port}"
    use_degrees: true{arm_cameras}
    regularization: 1.0e-3
    end_effector_step_sizes: {{ x: 0.8, y: 0.8, z: 0.8 }}
    end_effector_bounds:
      min: [-1.0, -1.0, -1.0]
      max: [1.0, 1.0, 1.0]
    max_ee_step_m: 0.020
    gripper_speed_factor: 20.0

teleop:
  workspace_scale: "{TELEOP_SETTING_DEFAULTS['workspace_scale']}"
  gripper_trigger_mode: "{TELEOP_SETTING_DEFAULTS['gripper_trigger_mode']}"
  motion_smoothing: "{TELEOP_SETTING_DEFAULTS['motion_smoothing']}"
  gripper_speed_mode: "{config.gripper_speed_mode}"
  wrist_roll_speed_mode: "{config.wrist_roll_speed_mode}"
  natural_wrist_arc: "{config.natural_wrist_arc}"
  control_scheme: "{config.control_scheme}"
  control_bindings: {yaml_control_bindings(config.control_bindings)}
"""

    if not config.dataset_enabled:
        # Keep an explicit opt-out distinguishable from a fresh config, whose
        # default is to record datasets.
        yaml_content += "recording_enabled: false\n"

    if config.dataset_enabled:
        configured_repo_id = config.repository_id
        dataset_name = config.dataset_name
        push_to_hub = config.push_to_hub
        repo_id = recording_repo_id(configured_repo_id, dataset_name, push_to_hub)
        recording_root = recording_dataset_root(
            config_path, configured_repo_id, dataset_name
        )
        recording_root_wsl = windows_path_to_wsl(recording_root)
        yaml_content += f"""dataset:
  repo_id: "{repo_id}"
  single_task: {yaml_scalar(config.task)}
  push_to_hub: {str(push_to_hub).lower()}
  reset_after_recording: {str(config.reset_after_recording).lower()}
  root: "{recording_root_wsl}"
"""

    config_path.write_text(yaml_content, encoding="utf-8")

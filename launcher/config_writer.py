import re
from dataclasses import dataclass
from pathlib import Path
from path_utils import to_wsl_path


@dataclass(frozen=True)
class LauncherConfigSnapshot:
    """Plain configuration state shared by desktop and headless launchers."""

    precision: str
    gripper_trigger_mode: str
    motion_smoothing: str
    gripper_speed_mode: str
    no_cameras: bool
    dummy: bool
    detected_port: str
    detected_cameras: tuple[dict, ...]
    dataset_enabled: bool
    repository_id: str
    dataset_name: str
    task: str
    push_to_hub: bool


def snapshot_launcher_config(app):
    """Copy UI state once so config generation has no Tk dependency."""
    configured_repo = app.repo_var.get()
    dataset_name_var = getattr(app, "dataset_name_var", None)
    task_var = getattr(app, "task_var", None)
    return LauncherConfigSnapshot(
        precision=app.precision_var.get(),
        gripper_trigger_mode=app.gripper_trigger_mode_var.get(),
        motion_smoothing=(
            app.motion_smoothing_var.get()
            if getattr(app, "motion_smoothing_var", None)
            else "Off"
        ),
        gripper_speed_mode=(
            app.gripper_speed_mode_var.get()
            if getattr(app, "gripper_speed_mode_var", None)
            else "Normal"
        ),
        no_cameras=bool(app.no_cameras_var.get()),
        dummy=bool(app.dummy_var.get()),
        detected_port=app.detected_port,
        detected_cameras=tuple(dict(camera) for camera in app.detected_cameras),
        dataset_enabled=bool(app.enable_dataset_var.get()),
        repository_id=configured_repo,
        dataset_name=(
            dataset_name_var.get()
            if dataset_name_var is not None
            else configured_repo.rsplit("/", 1)[-1]
        ),
        task=task_var.get() if task_var is not None else "Teleoperated robot demonstration",
        push_to_hub=bool(app.push_hub_var.get()),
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

    escaped = str(value).replace('"', '"')
    return f'"{escaped}"'


def save_launcher_config(config, config_path):
    """Write config.yaml from a plain launcher configuration snapshot."""
    speed = 100
    smoothing = 5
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

    yaml_content = f"""# Telerobot Configuration generated by the Launcher
robot:
  id: single_arm
  fps: 30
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
    max_ee_step_m: 0.20
    gripper_speed_factor: 20.0

teleop:
  speed: {speed}
  smoothing: {smoothing}
  workspace_scale: "{config.precision}"
  gripper_trigger_mode: "{config.gripper_trigger_mode}"
  motion_smoothing: "{config.motion_smoothing}"
  gripper_speed_mode: "{config.gripper_speed_mode}"
"""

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
  single_task: "{config.task}"
  push_to_hub: {str(push_to_hub).lower()}
  root: "{recording_root_wsl}"
"""

    config_path.write_text(yaml_content, encoding="utf-8")

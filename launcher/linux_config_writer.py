"""Native Linux TeLeRobot configuration generation.

This module is intentionally separate from the Windows/WSL writer.  It emits
native absolute dataset and device paths while preserving the existing config
schema and local LeRobot repository naming rules.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re

import yaml

from .control_bindings import (
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from .launcher_options import (
    SETTINGS_SCHEMA_VERSION,
    TELEOP_SETTING_DEFAULTS,
    normalize_natural_wrist_arc,
)
from .launcher_settings import LauncherSettings


_ROLE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_SERIAL_PATH = re.compile(r"/dev/(?:serial/by-id/[^/]+|ttyACM[0-9]+|ttyUSB[0-9]+)")
_CAMERA_PATH = re.compile(r"/dev/(?:v4l/by-(?:id|path)/[^/]+|video[0-9]+)")


@dataclass(frozen=True)
class LinuxConfiguredCamera:
    role: str
    path: str
    width: int = 640
    height: int = 480
    fps: int = 30
    fourcc: str = "MJPG"

    def __post_init__(self) -> None:
        if not isinstance(self.role, str) or _ROLE.fullmatch(self.role) is None:
            raise ValueError("camera role is invalid")
        if not isinstance(self.path, str) or _CAMERA_PATH.fullmatch(self.path) is None:
            raise ValueError("camera path must be a supported absolute V4L2 path")
        for label, value in (
            ("width", self.width),
            ("height", self.height),
            ("fps", self.fps),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"camera {label} must be a positive integer")
        if not isinstance(self.fourcc, str) or len(self.fourcc) != 4:
            raise ValueError("camera fourcc must contain four characters")


def _recording_dataset_dirname(repo_id: object) -> str:
    name = str(repo_id or "").strip().replace("\\", "__").replace("/", "__")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    name = re.sub(r"\.{2,}", "_", name)
    return name[:120] or "telerobot_data"


def _recording_repo_id(repo_id: object, dataset_name: object, push_to_hub: bool) -> str:
    configured = str(repo_id or "").strip()
    if push_to_hub:
        return configured
    namespace = configured.split("/", 1)[0] if "/" in configured else "my_org"
    return f"{namespace}/{_recording_dataset_dirname(dataset_name)}"


def _native_project_root(config_path: str | PurePosixPath) -> PurePosixPath:
    path = PurePosixPath(str(config_path))
    if not path.is_absolute() or str(path).startswith("/mnt/"):
        raise ValueError("Linux config path must be native and absolute")
    return path.parent


def build_linux_config_document(
    settings: LauncherSettings,
    *,
    config_path: str | PurePosixPath,
    detected_port: str,
    cameras: Sequence[LinuxConfiguredCamera] = (),
) -> dict:
    """Build the existing TeLeRobot schema using native Linux paths."""
    if not isinstance(settings, LauncherSettings):
        raise TypeError("settings must be a LauncherSettings value")
    project_root = _native_project_root(config_path)
    configured_cameras = tuple(cameras)
    if settings.no_cameras_mode and configured_cameras:
        raise ValueError("no-cameras mode cannot include configured cameras")
    if not settings.no_cameras_mode and not configured_cameras:
        raise ValueError("camera-enabled mode requires at least one camera")
    roles = [camera.role for camera in configured_cameras]
    if len(set(roles)) != len(roles):
        raise ValueError("camera roles must be unique")

    if settings.dummy_mode:
        arm_port = "dummy"
    elif not isinstance(detected_port, str) or _SERIAL_PATH.fullmatch(detected_port) is None:
        raise ValueError("detected_port must be a supported absolute Linux serial path")
    else:
        arm_port = detected_port

    # Canonical output only (Off/On); the settings value itself is already
    # canonical via __post_init__.
    arc = normalize_natural_wrist_arc(settings.natural_wrist_arc)
    # B7 durable control mapping.  The settings value is already
    # conservatively normalized via __post_init__; an invalid Custom DRAFT
    # persists verbatim (the EFFECTIVE config falls back to Standard at
    # apply time) and unknown schemes stay conservative (-> Standard).
    scheme = normalize_control_scheme(
        getattr(settings, "control_scheme", "Standard")
    )
    stored_bindings = normalize_control_bindings(
        getattr(settings, "control_bindings", None)
    )
    if stored_bindings is None:
        stored_bindings = standard_control_bindings()
    document = {
        "settings_schema": SETTINGS_SCHEMA_VERSION,
        "robot": {
            "id": "single_arm",
            "fps": settings.teleop_frequency,
            "joint_movement_clamp": settings.joint_movement_clamp,
            "joint_movement_clamp_custom_deg": settings.joint_movement_clamp_custom_deg,
            "end_effector_movement_clamp": settings.end_effector_movement_clamp,
            "end_effector_movement_clamp_custom_cm": settings.end_effector_movement_clamp_custom_cm,
            "use_rerun": False,
        },
        "cameras": {
            camera.role: {
                "index": camera.path,
                "width": camera.width,
                "height": camera.height,
                "fps": camera.fps,
                "fourcc": camera.fourcc,
                "backend": "V4L2",
            }
            for camera in configured_cameras
        },
        "arms": {
            "right": {
                "type": "so100",
                "port": arm_port,
                "use_degrees": True,
                "cameras": roles,
                "regularization": 1.0e-3,
                "end_effector_step_sizes": {"x": 0.8, "y": 0.8, "z": 0.8},
                "end_effector_bounds": {
                    "min": [-1.0, -1.0, -1.0],
                    "max": [1.0, 1.0, 1.0],
                },
                "max_ee_step_m": 0.020,
                "gripper_speed_factor": 20.0,
            }
        },
        "teleop": {
            "workspace_scale": settings.workspace_scale,
            "gripper_trigger_mode": settings.gripper_trigger_mode,
            "motion_smoothing": settings.motion_smoothing,
            "gripper_speed_mode": settings.gripper_speed_mode,
            "wrist_roll_speed_mode": getattr(
                settings,
                "wrist_roll_speed_mode",
                TELEOP_SETTING_DEFAULTS["wrist_roll_speed_mode"],
            ),
            # Defensive: LauncherSettings.__post_init__ already canonicalizes,
            # but stale input must never reach the persisted document.
            "natural_wrist_arc": arc,
            "control_scheme": scheme,
            "control_bindings": dict(stored_bindings),
        },
    }
    if settings.recording_enabled:
        repo_id = _recording_repo_id(
            settings.repository_id, settings.dataset_name, settings.push_to_hub
        )
        local_root = project_root / "datasets" / "recorded" / _recording_dataset_dirname(repo_id)
        document["dataset"] = {
            "repo_id": repo_id,
            "single_task": settings.task,
            "push_to_hub": settings.push_to_hub,
            "reset_after_recording": settings.reset_after_recording,
            "root": str(local_root),
        }
    else:
        document["recording_enabled"] = False
    return document


def save_linux_config(document: dict, config_path: str | Path) -> Path:
    """Atomically persist one already-validated Linux config document."""
    if not isinstance(document, dict):
        raise TypeError("document must be a dictionary")
    path = Path(config_path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        temporary.write_text(
            "# TeLeRobot configuration generated by the native Linux supervisor\n"
            + yaml.safe_dump(document, sort_keys=False),
            encoding="utf-8",
        )
        temporary.replace(path)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path

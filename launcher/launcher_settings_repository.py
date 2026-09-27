"""Tk-free persistence for launcher settings stored in ``config.yaml``."""

from __future__ import annotations

import logging
from pathlib import Path

import yaml

from .config_writer import config_snapshot_from_settings, save_launcher_config
from .control_bindings import (
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from .launcher_options import (
    CAMERA_FPS_PRESETS,
    CAMERA_RESOLUTION_PRESETS,
    END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM,
    END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM,
    END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS,
    TELEOP_FREQUENCY_MAX,
    TELEOP_FREQUENCY_MIN,
    TELEOP_SETTING_DEFAULTS,
    JOINT_MOVEMENT_CLAMP_OPTIONS,
    JOINT_MOVEMENT_CLAMP_CUSTOM_MAX_DEG,
    JOINT_MOVEMENT_CLAMP_CUSTOM_MIN_DEG,
    SETTINGS_SCHEMA_VERSION,
    normalize_gripper_speed_mode,
    normalize_natural_wrist_arc,
    normalize_wrist_roll_speed_mode,
)


def launcher_settings_schema_version(document: object) -> int:
    """Return the schema version of a loaded config.yaml document."""
    if not isinstance(document, dict):
        return 0
    version = document.get("settings_schema", 0)
    if isinstance(version, bool):
        return 0
    try:
        return int(version)
    except (TypeError, ValueError, OverflowError):
        return 0
from .launcher_settings import LauncherSettings


class LauncherSettingsRepository:
    """Load and atomically save launcher settings through existing contracts."""

    def __init__(self, config_path: Path):
        self.config_path = Path(config_path)

    def load(self) -> LauncherSettings:
        try:
            document = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, yaml.YAMLError):
            document = None
        return launcher_settings_from_document(document)

    def save(
        self,
        settings: LauncherSettings,
        *,
        detected_port: str = "/dev/ttyACM0",
        detected_cameras=(),
    ) -> None:
        # E1.1: workspace/trigger/smoothing stay session-only, but the two
        # speed modes are durable (like Natural Arc below) so a normal
        # restart preserves them.  (Reduced orientation was shelved and the
        # wrist-pivot compensation was abandoned; neither is ever durable.)
        durable_session_defaults = {
            key: value
            for key, value in TELEOP_SETTING_DEFAULTS.items()
            if key not in {"natural_wrist_arc", "gripper_speed_mode", "wrist_roll_speed_mode"}
        }
        durable_settings = settings.updated(**durable_session_defaults)
        snapshot = config_snapshot_from_settings(
            durable_settings, detected_port, detected_cameras
        )
        temporary = self.config_path.with_suffix(".tmp")
        try:
            save_launcher_config(snapshot, temporary)
            temporary.replace(self.config_path)
        except Exception:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def launcher_settings_from_document(document: object) -> LauncherSettings:
    """Parse desired launcher settings from the shared backend YAML schema."""
    defaults = LauncherSettings()
    if not isinstance(document, dict):
        return defaults

    teleop = document.get("teleop")
    teleop = teleop if isinstance(teleop, dict) else {}
    cameras = document.get("cameras")
    cameras = cameras if isinstance(cameras, dict) else None
    arms = document.get("arms")
    arms = arms if isinstance(arms, dict) else {}
    right_arm = arms.get("right")
    right_arm = right_arm if isinstance(right_arm, dict) else {}
    dataset = document.get("dataset")
    dataset = dataset if isinstance(dataset, dict) else None
    robot = document.get("robot")
    robot = robot if isinstance(robot, dict) else {}

    # Workspace/trigger/smoothing stay session-only: ignore legacy values
    # still present in older config.yaml files; a new supervisor starts them
    # from the documented defaults and the launcher/runtime file applies
    # current-session edits explicitly.  E1.1: the two speed modes are
    # durable — they load here (unknown/legacy spellings -> Normal) and are
    # preserved by save above.
    changes = {}
    changes["gripper_speed_mode"] = normalize_gripper_speed_mode(
        teleop.get("gripper_speed_mode", "Normal")
    )
    changes["wrist_roll_speed_mode"] = normalize_wrist_roll_speed_mode(
        teleop.get("wrist_roll_speed_mode", "Normal")
    )
    # Legacy reduced_wrist_orientation and wrist_pivot_compensation keys are
    # ignored (shelved/abandoned); they can never enable anything in
    # production.  Natural Arc normalizes tolerantly to Off/On.
    changes["natural_wrist_arc"] = normalize_natural_wrist_arc(
        teleop.get("natural_wrist_arc", "Off")
    )
    # B7 control mapping is durable like the Natural Arc preference.  Missing
    # behave exactly as before (Standard); an unknown scheme is treated
    # conservatively (-> Standard); malformed bindings become the Standard
    # preset with a log line.  A semantically invalid Custom DRAFT is kept
    # verbatim in storage -- the runtime EFFECTIVE config falls back to
    # Standard at apply/display time.
    if "control_scheme" in teleop:
        changes["control_scheme"] = normalize_control_scheme(
            teleop.get("control_scheme")
        )
    if "control_bindings" in teleop:
        stored = normalize_control_bindings(teleop.get("control_bindings"))
        if stored is None:
            logging.getLogger(__name__).warning(
                "ignoring malformed stored control_bindings; using Standard preset"
            )
            stored = standard_control_bindings()
        changes["control_bindings"] = stored
    frequency = robot.get("fps")
    if (
        isinstance(frequency, int)
        and not isinstance(frequency, bool)
        and TELEOP_FREQUENCY_MIN <= frequency <= TELEOP_FREQUENCY_MAX
    ):
        changes["teleop_frequency"] = frequency

    # Marker-gated legacy migration: a missing/older settings_schema means a
    # stored "Off" is the legacy default, not an explicit user choice, so
    # only those two clamp keys map "Off" -> "Medium" (E2.3 current default).
    # Marked (>= 2) explicit Off values are honored exactly. All other
    # fields pass through unchanged.
    legacy_schema = launcher_settings_schema_version(document) < SETTINGS_SCHEMA_VERSION
    joint_movement_clamp = robot.get("joint_movement_clamp")
    if joint_movement_clamp is False:
        joint_movement_clamp = "Off"
    if legacy_schema and joint_movement_clamp == "Off":
        joint_movement_clamp = "Medium"
    if joint_movement_clamp in JOINT_MOVEMENT_CLAMP_OPTIONS:
        changes["joint_movement_clamp"] = joint_movement_clamp
    custom_deg = robot.get("joint_movement_clamp_custom_deg")
    custom_deg_valid = (
        isinstance(custom_deg, (int, float))
        and not isinstance(custom_deg, bool)
        and JOINT_MOVEMENT_CLAMP_CUSTOM_MIN_DEG <= custom_deg <= JOINT_MOVEMENT_CLAMP_CUSTOM_MAX_DEG
    )
    if custom_deg_valid:
        changes["joint_movement_clamp_custom_deg"] = float(custom_deg)
    elif changes.get("joint_movement_clamp") == "Custom":
        changes.pop("joint_movement_clamp", None)

    end_effector_movement_clamp = robot.get("end_effector_movement_clamp")
    if end_effector_movement_clamp is False:
        end_effector_movement_clamp = "Off"
    if legacy_schema and end_effector_movement_clamp == "Off":
        end_effector_movement_clamp = "Medium"
    if end_effector_movement_clamp in END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS:
        changes["end_effector_movement_clamp"] = end_effector_movement_clamp
    custom_cm = robot.get("end_effector_movement_clamp_custom_cm")
    custom_valid = (
        isinstance(custom_cm, (int, float))
        and not isinstance(custom_cm, bool)
        and END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM <= custom_cm <= END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM
    )
    if (
        custom_valid
    ):
        changes["end_effector_movement_clamp_custom_cm"] = float(custom_cm)
    elif changes.get("end_effector_movement_clamp") == "Custom":
        changes.pop("end_effector_movement_clamp", None)

    changes["dummy_mode"] = right_arm.get("port") == "dummy"
    changes["no_cameras_mode"] = cameras == {}

    if cameras:
        first = next(
            (camera for camera in cameras.values() if isinstance(camera, dict)),
            None,
        )
        if first is not None:
            resolution = f"{first.get('width')}x{first.get('height')}"
            fps = str(first.get("fps"))
            if resolution in CAMERA_RESOLUTION_PRESETS:
                changes["camera_resolution"] = resolution
            if fps in CAMERA_FPS_PRESETS:
                changes["camera_fps"] = fps

    # A missing dataset section is the fresh-install state, so recording is
    # enabled by default.  Once the launcher has saved an explicit disabled
    # choice it writes ``recording_enabled: false`` and we preserve it.
    if dataset is not None:
        changes["recording_enabled"] = True
    else:
        changes["recording_enabled"] = document.get("recording_enabled", True) is not False
    if dataset is not None:
        repo_id = dataset.get("repo_id")
        task = dataset.get("single_task")
        push_to_hub = dataset.get("push_to_hub")
        if isinstance(repo_id, str) and repo_id.strip():
            changes["repository_id"] = repo_id.strip()
            changes["dataset_name"] = repo_id.rsplit("/", 1)[-1]
        if isinstance(task, str):
            changes["task"] = task
        if isinstance(push_to_hub, bool):
            changes["push_to_hub"] = push_to_hub
        if isinstance(dataset.get("reset_after_recording"), bool):
            changes["reset_after_recording"] = dataset["reset_after_recording"]
    return defaults.updated(**changes)

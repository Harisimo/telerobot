"""Read-only projection of supervisor state into the dashboard contract."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from .browser_recording_target import RecordingTargetDescription
from .control_bindings import (
    CONTROL_ACTION_IDS,
    CONTROL_ACTION_LABELS,
    CONTROL_ANALOG_ACTIONS,
    CONTROL_BINDING_COMPATIBILITY,
    CONTROL_ENGAGE_CAPABLE_INPUTS,
    CONTROL_INPUT_IDS,
    CONTROL_INPUT_LABELS,
    CONTROL_SCHEME_LABELS,
    CONTROL_SCHEME_OPTIONS,
    CONTROL_SCHEME_PRESETS,
    effective_control_config,
)
from .launcher_options import (
    CAMERA_FPS_PRESETS,
    CAMERA_RESOLUTION_PRESETS,
    CAMERA_ROLE_PRESETS,
    END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS,
    TELEOP_SETTING_OPTIONS,
    WRIST_PIVOT_COMPENSATION_OPTIONS,
    NATURAL_WRIST_ARC_OPTIONS,
    JOINT_MOVEMENT_CLAMP_OPTIONS,
)
from .launcher_settings import LauncherSettings
from .policy_pose_controller import PolicyPoseSnapshot
from .runtime_telemetry import RuntimeTelemetry
from .training_checkpoint_controller import TrainingCheckpointSnapshot
from .training_configuration import (
    GENERAL_TRAINING_PRESETS,
    TRAINING_BATCH_SIZES,
    TRAINING_PRESETS,
    policy_catalog,
    get_policy_spec,
)


def _camera_assignment(
    assignment: object | None, supported_reads: Collection[str]
) -> dict[str, Any]:
    candidates = []
    for candidate in getattr(assignment, "candidates", []):
        preview_id = candidate.get("preview_id")
        preview_url = (
            f"/api/v1/cameras/previews/{preview_id}.jpg"
            if "camera-previews" in supported_reads
            and candidate.get("preview_status") == "ready"
            and isinstance(preview_id, str)
            and len(preview_id) == 16
            else None
        )
        candidates.append(
            {
                "key": candidate.get("key"),
                "name": candidate.get("usb_name")
                or candidate.get("name")
                or candidate.get("busid")
                or "Camera",
                "busid": candidate.get("busid"),
                "role": candidate.get("role", "disabled"),
                "preview_url": preview_url,
                "preview_status": candidate.get("preview_status", "unavailable"),
            }
        )
    return {
        "scan_status": getattr(assignment, "scan_status", "idle"),
        "resume_pending": bool(getattr(assignment, "pending_start", None)),
        "workflow_state": getattr(assignment, "workflow", "idle"),
        "launch_id": getattr(assignment, "launch_id", None),
        "role_options": list(CAMERA_ROLE_PRESETS),
        "serial_key": getattr(assignment, "serial_key", None),
        "serial_candidates": [
            {
                "key": item.get("key"),
                "name": item.get("name") or item.get("path") or "Serial device",
            }
            for item in getattr(assignment, "serial_candidates", [])
        ],
        "candidates": candidates,
    }


def project_supervisor_observation(
    *,
    lifecycle: Mapping[str, Any],
    settings: LauncherSettings,
    recording: RecordingTargetDescription,
    runtime_telemetry: RuntimeTelemetry,
    assignment: object | None,
    supported_commands: Collection[str],
    supported_reads: Collection[str],
    profile_requires_new_dataset: bool,
    validation: Mapping[str, Any],
    selected_dataset: Path | None,
    dataset_library: Sequence[Mapping[str, Any]],
    training_snapshot: TrainingCheckpointSnapshot | None,
    trained_runs: Mapping[str, Any],
    system_health: Mapping[str, Any] | None,
    calibration: Mapping[str, Any] | None,
    policy_snapshot: PolicyPoseSnapshot | None,
    cameras: Sequence[Mapping[str, Any]],
    last_error: str | None,
    policy_environments: Mapping[str, Mapping[str, Any]] | None = None,
    training_resume_available: bool = False,
    inference_config: Mapping[str, Any] | None = None,
    dataset_fusion: Mapping[str, Any] | None = None,
    runtime_settings_state: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    """Build one dashboard observation without mutating supervisor state."""
    desired = {
        **dict(vars(settings)),
        "capabilities": {
            "version": 1,
            "commands": sorted(supported_commands),
            "reads": sorted(supported_reads),
            "features": {"teleop_live": True},
        },
        "launcher_toggles": {
            "dummy_mode": settings.dummy_mode,
            "no_cameras_mode": settings.no_cameras_mode,
            "debug_logs": settings.debug_logs,
        },
        "camera_profile": {
            "resolution": settings.camera_resolution,
            "fps": int(settings.camera_fps),
            "resolution_options": list(CAMERA_RESOLUTION_PRESETS),
            "fps_options": [int(value) for value in CAMERA_FPS_PRESETS],
        },
        "camera_assignment": _camera_assignment(assignment, supported_reads),
        "teleop_options": {
            **{key: list(values) for key, values in TELEOP_SETTING_OPTIONS.items()},
            "joint_movement_clamp": list(JOINT_MOVEMENT_CLAMP_OPTIONS),
            "end_effector_movement_clamp": list(END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS),
            "wrist_pivot_compensation": list(WRIST_PIVOT_COMPENSATION_OPTIONS),
            "natural_wrist_arc": list(NATURAL_WRIST_ARC_OPTIONS),
            "control_scheme": list(CONTROL_SCHEME_OPTIONS),
            "control_scheme_labels": dict(CONTROL_SCHEME_LABELS),
            "control_binding_inputs": list(CONTROL_INPUT_IDS),
            "control_binding_input_labels": dict(CONTROL_INPUT_LABELS),
            "control_binding_actions": list(CONTROL_ACTION_IDS),
            "control_action_labels": dict(CONTROL_ACTION_LABELS),
            "control_binding_compatibility": {
                input_id: list(actions)
                for input_id, actions in CONTROL_BINDING_COMPATIBILITY.items()
            },
            "control_engage_inputs": list(CONTROL_ENGAGE_CAPABLE_INPUTS),
            "control_analog_actions": list(CONTROL_ANALOG_ACTIONS),
            "control_scheme_presets": {
                scheme: dict(bindings)
                for scheme, bindings in CONTROL_SCHEME_PRESETS.items()
            },
        },
        "recording_config": {
            "enabled": settings.recording_enabled,
            "dataset_name": settings.dataset_name,
            "repository_id": settings.repository_id,
            "task_instruction": settings.task,
            "push_to_hub": settings.push_to_hub,
            "reset_after_recording": settings.reset_after_recording,
        },
        "recording_target": recording.as_dict(),
        "runtime_telemetry": runtime_telemetry.as_dict(),
        "dataset_library": [dict(item) for item in dataset_library],
        "dataset_fusion": dict(dataset_fusion or {"status": "idle"}),
    }
    # B7 truthful effective state: the robot follows the APPLIED teleop
    # settings, so the human-facing effective scheme/bindings (and the
    # validity/errors fields used to warn the user) are computed from the
    # applied values, not the desired draft. The desired draft may hold an
    # invalid Custom map the robot is NOT running; its own validity is
    # exposed separately (draft_* fields) for the editor's invalid-draft
    # warning. When no applied state is available, fall back to desired.
    _applied = (runtime_settings_state or {}).get("applied", {})
    if not isinstance(_applied, Mapping):
        _applied = {}
    if "control_scheme" in _applied or "control_bindings" in _applied:
        _effective_source_scheme = _applied.get(
            "control_scheme", getattr(settings, "control_scheme", "Standard")
        )
        _effective_source_bindings = _applied.get(
            "control_bindings", getattr(settings, "control_bindings", None)
        )
    else:
        _effective_source_scheme = getattr(settings, "control_scheme", "Standard")
        _effective_source_bindings = getattr(settings, "control_bindings", None)
    _effective_scheme, _effective_bindings, _control_fallback, _control_errors = (
        effective_control_config(
            _effective_source_scheme,
            _effective_source_bindings,
        )
    )
    desired["effective_control_scheme"] = _effective_scheme
    desired["effective_control_bindings"] = dict(_effective_bindings)
    desired["control_bindings_valid"] = not _control_fallback
    desired["control_bindings_errors"] = [dict(item) for item in _control_errors]
    _draft_scheme, _draft_bindings, _draft_fallback, _draft_errors = (
        effective_control_config(
            getattr(settings, "control_scheme", "Standard"),
            getattr(settings, "control_bindings", None),
        )
    )
    desired["draft_control_scheme"] = _draft_scheme
    desired["draft_control_bindings"] = dict(_draft_bindings)
    desired["draft_control_bindings_valid"] = not _draft_fallback
    desired["draft_control_bindings_errors"] = [dict(item) for item in _draft_errors]

    if training_snapshot is not None:
        try:
            policy_label = get_policy_spec(training_snapshot.policy_type).type
        except ValueError:
            policy_label = training_snapshot.policy_type
        desired["training_config"] = {
            "policy": policy_label,
            "batch_size": training_snapshot.batch_size,
            "preset": training_snapshot.preset,
            "checkpoint_interval": getattr(training_snapshot, "checkpoint_interval", 5_000),
            "custom_steps": getattr(training_snapshot, "custom_steps", None),
            "resume": training_snapshot.resume,
            "output_name": training_snapshot.output_name,
            "policy_options": [str(spec["type"]) for spec in policy_catalog()],
            "batch_size_options": list(TRAINING_BATCH_SIZES),
            "preset_options": list(GENERAL_TRAINING_PRESETS),
            "policy_catalog": policy_catalog(),
            "resume_available": bool(training_resume_available),
        }
        desired["trained_runs"] = {
            "choices": [
                {"label": str(label), "checkpoint": str(path)}
                for label, path in trained_runs.items()
            ],
            "selected": next(
                (str(label) for label, path in trained_runs.items()
                 if str(path).replace("\\", "/").rstrip("/") == str(getattr(training_snapshot, "checkpoint_path", "")).replace("\\", "/").rstrip("/")),
                "",
            ),
            "checkpoint_details": getattr(
                training_snapshot,
                "checkpoint_details",
                "Checkpoint Status: Not selected",
            ),
        }
        checkpoint_policy = getattr(training_snapshot, "checkpoint_policy_type", "")
        try:
            checkpoint_spec = get_policy_spec(checkpoint_policy)
        except ValueError:
            checkpoint_spec = None
        dataset_task = (inference_config or {}).get("dataset_task") or validation.get(
            "summary", {}
        ).get("task_instruction", "")
        configured_task = (inference_config or {}).get("task_instruction")
        smoothing_supported = bool(
            checkpoint_spec and checkpoint_spec.inference_smoothing_supported
        )
        desired["inference_config"] = {
            "policy_type": checkpoint_spec.type if checkpoint_spec else "",
            "requires_task": bool(checkpoint_spec and checkpoint_spec.requires_task),
            "task_instruction": (
                configured_task if configured_task is not None else dataset_task
            ),
            "action_smoothing": str(
                (inference_config or {}).get("action_smoothing", "off")
            ),
            "action_smoothing_options": (
                [
                    {"value": "off", "text": "Off (checkpoint output)"},
                    {"value": "light", "text": "Light"},
                    {"value": "balanced", "text": "Balanced"},
                ]
                if smoothing_supported else []
            ),
        }
    if policy_environments is not None:
        desired["policy_addons"] = {
            str(family): dict(status)
            for family, status in policy_environments.items()
        }
    if system_health is not None:
        desired["system_health"] = dict(system_health)
    if calibration is not None:
        desired["calibration"] = dict(calibration)

    advanced = (
        training_snapshot.as_dict()
        if training_snapshot is not None
        else {"training": {"status": "idle"}, "checkpoint": {"status": "idle"}}
    )
    return {
        "server": dict(lifecycle),
        "recording": {
            "status": (
                runtime_telemetry.recording_status
                if settings.recording_enabled
                else "disabled"
            ),
            "dataset_id": settings.repository_id,
            "task_instruction": settings.task,
            "episode_index": runtime_telemetry.episode_index,
        },
        "dataset": {
            "status": validation["status"],
            "path": str(selected_dataset) if selected_dataset else "",
            "repository_id": settings.repository_id,
            "name": settings.dataset_name,
            "fresh_target_required": profile_requires_new_dataset,
        },
        "validation": dict(validation),
        "dataset_fusion": dict(dataset_fusion or {"status": "idle"}),
        "training": advanced["training"],
        "checkpoint": advanced["checkpoint"],
        "policy": {
            "status": policy_snapshot.policy_state if policy_snapshot else "idle",
            "pose_status": (
                policy_snapshot.pose_state if policy_snapshot else "not_prepared"
            ),
            "reset_status": policy_snapshot.reset_state if policy_snapshot else "idle",
        },
        "settings": {
            "desired": desired,
            "applied": dict((runtime_settings_state or {}).get("applied", {})),
            "revisions": dict((runtime_settings_state or {}).get("revisions", {})),
        },
        "cameras": [dict(camera) for camera in cameras],
        "interlocks": ([{"code": last_error}] if last_error else []),
    }

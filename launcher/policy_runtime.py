"""Pure policy rollout, dataset-task, and pose preparation helpers."""

import json
import re
from pathlib import Path
from collections.abc import Mapping


TASK_INSTRUCTION_MAX_LENGTH = 500


def normalize_task_instruction(value, *, max_length=TASK_INSTRUCTION_MAX_LENGTH):
    """Return a safe one-line task instruction, or ``None`` when invalid."""
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized or len(normalized) > max_length:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in normalized):
        return None
    return normalized


def _first_task(value):
    """Extract one non-empty natural-language task from common metadata forms."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, Mapping):
        for key in ("task", "instruction", "language", "text", "name"):
            task = _first_task(value.get(key))
            if task:
                return task
        for item in value.values():
            task = _first_task(item)
            if task:
                return task
    if isinstance(value, (list, tuple)):
        for item in value:
            task = _first_task(item)
            if task:
                return task
    return None


def _task_values(value):
    """Collect task values while preserving the one-task-per-dataset rule."""
    if isinstance(value, str):
        task = normalize_task_instruction(value)
        return [task] if task else []
    if isinstance(value, Mapping):
        if any(key in value for key in ("task", "instruction", "language", "text")):
            task = normalize_task_instruction(_first_task(value))
            return [task] if task else []
        tasks = []
        for item in value.values():
            tasks.extend(_task_values(item))
        return tasks
    if isinstance(value, (list, tuple)):
        tasks = []
        for item in value:
            tasks.extend(_task_values(item))
        return tasks
    return []


def extract_dataset_task(dataset_info, dataset_path=None):
    """Read one task from canonical LeRobot metadata without loading frames."""
    if dataset_path:
        root = Path(dataset_path)
        for relative in ("meta/tasks.jsonl", "meta/tasks.json"):
            candidate = root / relative
            tasks = []
            try:
                if candidate.suffix == ".json":
                    tasks.extend(
                        _task_values(json.loads(candidate.read_text(encoding="utf-8")))
                    )
                else:
                    for line in candidate.read_text(encoding="utf-8").splitlines():
                        if line.strip():
                            tasks.extend(_task_values(json.loads(line)))
            except (OSError, ValueError, TypeError):
                continue
            unique_tasks = list(dict.fromkeys(tasks))
            if len(unique_tasks) == 1:
                return unique_tasks[0]
            if len(unique_tasks) > 1:
                return None
    if isinstance(dataset_info, Mapping):
        for key in ("single_task", "task", "instruction", "language", "tasks"):
            if key == "tasks":
                unique_tasks = list(dict.fromkeys(_task_values(dataset_info.get(key))))
                if len(unique_tasks) == 1:
                    return unique_tasks[0]
                continue
            task = normalize_task_instruction(_first_task(dataset_info.get(key)))
            if task:
                return task
    return None


def build_dataset_pose_helper_argv(
    script,
    target,
    digest,
    *,
    venv_python,
    preview=False,
    command_prefix=("wsl.exe",),
):
    argv = [
        *command_prefix,
        venv_python,
        "-u",
        script,
        "--target-json",
        json.dumps(target, allow_nan=False, separators=(",", ":")),
        "--dataset-digest",
        digest,
    ]
    if preview:
        argv.append("--preview")
    return argv


def parse_dataset_pose_output(output):
    start_marker = "__DATASET_POSE_JSON_START__"
    end_marker = "__DATASET_POSE_JSON_END__"
    start = output.find(start_marker)
    end = output.find(end_marker)
    if start == -1 or end == -1:
        raise RuntimeError("Dataset-pose helper returned no structured result")
    return json.loads(output[start + len(start_marker) : end])


def is_policy_rollout_progress_line(text):
    return (
        re.fullmatch(r"Policy Rollout: \d+ actions sent", text) is not None
        or re.fullmatch(
            r"Policy Rollout: delivered \d+(?:\.\d+)? Hz \| queue \d+ \| "
            r"inference \d+(?:\.\d+)? ms \| underruns \d+",
            text,
        ) is not None
    )


def policy_rollout_final_status(returncode, requested):
    if requested:
        return (
            "Policy Rollout: stopped by user.\n"
            "  Robot left at its current pose; clear the gripper before "
            "starting another movement."
        )
    if returncode == 0:
        return "Policy Rollout: stopped."
    return f"Policy Rollout: failed (exit {returncode})."


def evaluate_offline_compatibility(config, dataset_info, dataset_path=None):
    """Compare checkpoint requirements against loaded dataset metadata."""
    from .training_configuration import get_policy_spec

    policy_type = config.get("type") or config.get("policy", {}).get("type")
    try:
        spec = get_policy_spec(policy_type)
    except ValueError:
        return False, f"Unsupported policy type: {policy_type}", None
    if spec.requires_task and not extract_dataset_task(dataset_info, dataset_path):
        return False, "Task instruction missing from dataset metadata", None
    checkpoint_cameras = {
        key.replace("observation.images.", "")
        for key in config.get("input_features", {})
        if key.startswith("observation.images.")
    }
    output_features = config.get("output_features", {})
    action_shape = output_features.get("action", {}).get("shape", [])
    checkpoint_action_dim = action_shape[0] if action_shape else None

    dataset_features = dataset_info.get("features", {})
    dataset_cameras = {
        key.replace("observation.images.", "")
        for key in dataset_features
        if key.startswith("observation.images.")
    }
    dataset_action_shape = dataset_features.get("action", {}).get("shape", [])
    dataset_action_dim = dataset_action_shape[0] if dataset_action_shape else None
    if (
        checkpoint_action_dim is not None
        and dataset_action_dim is not None
        and checkpoint_action_dim != dataset_action_dim
    ):
        return (
            False,
            f"Action dim mismatch: checkpoint {checkpoint_action_dim} vs dataset {dataset_action_dim}",
            None,
        )
    if checkpoint_cameras == dataset_cameras:
        return True, "Compatible", None

    known_map = {"right_wrist": "wrist"}
    mapped_checkpoint = {known_map.get(camera, camera) for camera in checkpoint_cameras}
    if mapped_checkpoint == dataset_cameras:
        return True, "Compatible with camera mapping: right_wrist -> wrist", known_map

    missing = checkpoint_cameras - dataset_cameras
    extra = dataset_cameras - checkpoint_cameras
    parts = []
    if missing:
        parts.append(f"checkpoint needs {missing}")
    if extra:
        parts.append(f"dataset has extra {extra}")
    return False, "Camera mismatch: " + ", ".join(parts), None

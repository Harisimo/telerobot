"""Pure policy rollout and dataset-pose preparation helpers."""

import json
import re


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
    return re.fullmatch(r"Policy Rollout: \d+ actions sent", text) is not None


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


def evaluate_offline_compatibility(config, dataset_info):
    """Compare checkpoint requirements against loaded dataset metadata."""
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

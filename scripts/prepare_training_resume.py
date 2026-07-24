#!/usr/bin/env python3
"""Inspect and prepare a local LeRobot checkpoint for native training resume."""

import argparse
import json
import os
import tempfile
from pathlib import Path


REQUIRED_TRAINING_STATE_FILES = (
    "optimizer_state.safetensors",
    "optimizer_param_groups.json",
    "rng_state.safetensors",
    "training_step.json",
)
RESUME_CONFIG_NAME = "telerobot_resume_config.json"
LEGACY_RABC_FIELDS = (
    "use_rabc",
    "rabc_progress_path",
    "rabc_kappa",
    "rabc_epsilon",
    "rabc_head_mode",
)


def normalize_checkpoint_path(path):
    checkpoint = Path(path).expanduser().resolve()
    if checkpoint.name == "pretrained_model":
        checkpoint = checkpoint.parent
    return checkpoint


def migrate_training_config(config):
    """Return a LeRobot 0.6-compatible copy without changing the saved config."""
    migrated = dict(config)
    if "eval_freq" in migrated:
        migrated.setdefault("env_eval_freq", migrated["eval_freq"])
        migrated.pop("eval_freq", None)

    use_rabc = bool(migrated.pop("use_rabc", False))
    legacy_values = {
        key: migrated.pop(key, None)
        for key in LEGACY_RABC_FIELDS
        if key != "use_rabc"
    }
    if use_rabc and migrated.get("sample_weighting") is None:
        sample_weighting = {"type": "rabc"}
        field_names = {
            "rabc_progress_path": "progress_path",
            "rabc_kappa": "kappa",
            "rabc_epsilon": "epsilon",
            "rabc_head_mode": "head_mode",
        }
        for old_name, new_name in field_names.items():
            value = legacy_values.get(old_name)
            if value is not None:
                sample_weighting[new_name] = value
        migrated["sample_weighting"] = sample_weighting

    migrated.pop("checkpoint_path", None)
    migrated["resume"] = True
    return migrated


def inspect_resume_checkpoint(path):
    checkpoint = normalize_checkpoint_path(path)
    policy_dir = checkpoint / "pretrained_model"
    state_dir = checkpoint / "training_state"
    config_path = policy_dir / "train_config.json"
    model_path = policy_dir / "model.safetensors"

    missing = []
    for required in (config_path, model_path):
        if not required.is_file():
            missing.append(str(required))
    for name in REQUIRED_TRAINING_STATE_FILES:
        required = state_dir / name
        if not required.is_file():
            missing.append(str(required))
    if missing:
        raise ValueError(
            "Checkpoint is missing native resume state: " + ", ".join(missing)
        )

    config = json.loads(config_path.read_text(encoding="utf-8"))
    step_payload = json.loads(
        (state_dir / "training_step.json").read_text(encoding="utf-8")
    )
    step = step_payload.get("step")
    if isinstance(step, bool) or not isinstance(step, int) or step < 1:
        raise ValueError("Checkpoint training step is invalid")

    policy = config.get("policy") or {}
    dataset = config.get("dataset") or {}
    policy_type = policy.get("type")
    dataset_root = dataset.get("root")
    batch_size = config.get("batch_size")
    if not isinstance(policy_type, str) or not policy_type:
        raise ValueError("Checkpoint policy type is missing")
    if not isinstance(dataset_root, str) or not dataset_root:
        raise ValueError("Checkpoint dataset root is missing")
    if isinstance(batch_size, bool) or not isinstance(batch_size, int):
        raise ValueError("Checkpoint batch size is invalid")

    return {
        "checkpoint": str(checkpoint),
        "config_path": str(config_path),
        "resume_config_path": str(policy_dir / RESUME_CONFIG_NAME),
        "step": step,
        "policy_type": policy_type,
        "batch_size": batch_size,
        "dataset_root": dataset_root.rstrip("/"),
        "config": config,
    }


def write_resume_config(report):
    destination = Path(report["resume_config_path"])
    migrated = migrate_training_config(report["config"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{RESUME_CONFIG_NAME}.", dir=destination.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(migrated, handle, indent=2)
            handle.write("\n")
        os.replace(temporary_name, destination)
    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise
    return destination


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--prepare", action="store_true")
    args = parser.parse_args()

    try:
        report = inspect_resume_checkpoint(args.checkpoint)
        if args.prepare:
            write_resume_config(report)
        report.pop("config", None)
        report["resumable"] = True
        report["prepared"] = bool(args.prepare)
        print(json.dumps(report, sort_keys=True))
    except Exception as exc:
        print(
            json.dumps(
                {
                    "resumable": False,
                    "prepared": False,
                    "error": f"{type(exc).__name__}: {exc}",
                },
                sort_keys=True,
            )
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()

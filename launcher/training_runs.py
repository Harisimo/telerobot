"""Pure local path and registry helpers for launcher training runs."""

import json


def normalize_checkpoint_path(path):
    """Normalize a checkpoint path for registry lookup and storage."""
    return str(path).replace("\\", "/").rstrip("/")


def local_path_key(path):
    """Return a case-insensitive local path comparison key."""
    return str(path or "").replace("\\", "/").rstrip("/").casefold()


def completed_checkpoint_candidate(output_dir, completed_step):
    """Build the concrete checkpoint path expected for a completed step."""
    return f"{output_dir.rstrip('/')}/checkpoints/{int(completed_step):06d}"


def load_training_run_links(registry_path):
    """Load a training-run registry, treating absent or invalid data as empty."""
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}


def training_runs_for_dataset(links, dataset_path):
    """Return registered checkpoints associated with one local dataset."""
    dataset_key = local_path_key(dataset_path)
    if not dataset_key:
        return []
    matches = []
    for checkpoint, metadata in links.items():
        if not isinstance(metadata, dict):
            continue
        if local_path_key(metadata.get("dataset_path")) != dataset_key:
            continue
        checkpoint = normalize_checkpoint_path(checkpoint)
        parts = checkpoint.split("/")
        checkpoint_name = parts[-1]
        if len(parts) >= 3 and parts[-2] == "checkpoints":
            run_name = parts[-3]
        else:
            run_name = parts[-2] if len(parts) >= 2 else "run"
        policy = str(metadata.get("policy") or "").upper()
        step = metadata.get("step")
        details = [value for value in (policy, f"step {step}" if step else "") if value]
        label = f"{run_name} / {checkpoint_name}"
        if details:
            label += f" — {', '.join(details)}"
        matches.append((label, checkpoint, int(step or 0)))
    return sorted(matches, key=lambda item: (item[2], item[0]), reverse=True)

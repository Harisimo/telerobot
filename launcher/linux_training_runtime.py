"""Shell-free native Linux commands for offline training and resume checks."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable


def build_linux_policy_environment_command(
    project_root: str | Path, python_executable: str | Path, policy_type: str
) -> list[str]:
    """Build a no-download native prerequisite check for one policy."""
    return [
        native_linux_path(python_executable),
        str(Path(project_root).resolve() / "scripts" / "check_policy_environment.py"),
        "--policy", policy_type,
    ]


def native_linux_path(value: str | Path) -> str:
    raw = str(value).strip()
    return str(Path(raw).expanduser().resolve()) if raw else ""


def build_linux_training_command(
    project_root: str,
    train_bin: str,
    train_arguments: Iterable[str],
    log_dir: str,
    log_path: str,
) -> list[str]:
    """Build direct training argv; progress remains owned by the controller."""
    del project_root, log_dir, log_path
    executable = native_linux_path(train_bin)
    if not executable:
        raise ValueError("training executable is required")
    arguments = [str(argument) for argument in train_arguments]
    if any(not argument for argument in arguments):
        raise ValueError("training arguments must be non-empty")
    return [executable, *arguments]


def build_linux_resume_inspector_command(
    project_root: str | Path,
    python_executable: str | Path,
    checkpoint: str | Path,
    prepare: bool = False,
) -> list[str]:
    python_path = native_linux_path(python_executable)
    if not python_path:
        raise ValueError("Python executable is required")
    checkpoint_path = native_linux_path(checkpoint)
    if not checkpoint_path:
        raise ValueError("checkpoint path is required")
    command = [
        python_path,
        str(Path(project_root).resolve() / "scripts" / "prepare_training_resume.py"),
        "--checkpoint",
        checkpoint_path,
    ]
    if prepare:
        command.append("--prepare")
    return command

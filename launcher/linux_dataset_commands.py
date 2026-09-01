"""Native Linux argv builders for offline dataset operations."""

from __future__ import annotations

from pathlib import Path


_VALIDATION_SCRIPTS = {
    "quick": "audit_dataset_motion.py",
    "deep": "validate_dataset.py",
}


def build_linux_dataset_validation_command(
    project_root: str | Path,
    python_executable: str | Path,
    mode: str,
    dataset_path: str | Path,
    structure_only: bool = False,
) -> list[str]:
    """Build a shell-free native command for one bounded dataset check."""
    try:
        script_name = _VALIDATION_SCRIPTS[mode]
    except KeyError as exc:
        raise ValueError(f"unsupported validation mode: {mode}") from exc
    root = Path(project_root).resolve()
    dataset = Path(dataset_path).resolve()
    if not dataset.is_absolute():  # Defensive; resolve() is absolute on supported hosts.
        raise ValueError("dataset path must resolve to an absolute path")
    command = [
        str(Path(python_executable).resolve()),
        str(root / "scripts" / script_name),
        str(dataset),
        "--json",
    ]
    if structure_only:
        command.append("--structure-only")
    return command

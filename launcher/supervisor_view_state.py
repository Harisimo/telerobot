"""Tk-free projection values rendered by the supervisor dashboard."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TrainingSelection:
    policy: str = "ACT (Recommended)"
    batch_size: str = "8"
    preset: str = "Quick Test: 200 steps"
    resume: bool = False
    output_name: str = "telerobot_training_run"


@dataclass
class HeadlessSupervisorState:
    """Owner-thread projection state that never stores Tk objects."""

    dataset_path: str = ""
    dataset_status_text: str = "Dataset Status: Not selected"
    dataset_summary_text: str = "None selected"
    validation_progress_text: str | None = None
    training: TrainingSelection = field(default_factory=TrainingSelection)
    selected_trained_run: str = "Select a dataset first"
    checkpoint_path: str = ""
    checkpoint_details: str = "Checkpoint Status: Not selected"
    dataset_pose_status: str = "Dataset start pose: not prepared"
    system_health: dict[str, str] = field(default_factory=dict)

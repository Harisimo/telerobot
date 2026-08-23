"""Tk-free recording-target decisions for browser-driven server starts."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from .config_writer import (
    next_available_recording_name,
    recording_dataset_dirname,
    recording_dataset_root,
)
from .launcher_settings import LauncherSettings


@dataclass(frozen=True)
class RecordingTargetDescription:
    """The choice a client must make before the next recording launch."""

    enabled: bool
    decision: str
    dataset_name: Optional[str] = None
    suggested_new_name: Optional[str] = None

    def as_dict(self) -> dict:
        result = {"enabled": self.enabled, "decision": self.decision}
        if self.dataset_name is not None:
            result["dataset_name"] = self.dataset_name
        if self.suggested_new_name is not None:
            result["suggested_new_name"] = self.suggested_new_name
        return result


@dataclass(frozen=True)
class RecordingTargetValidation:
    """Immutable validation of one explicit resume/new browser choice."""

    accepted: bool
    reason_code: Optional[str]
    mode: Optional[str] = None
    dataset_name: Optional[str] = None
    dataset_root: Optional[Path] = None


@dataclass(frozen=True)
class RecordingTargetPreparation:
    """The explicit settings/profile update to commit for an accepted choice."""

    accepted: bool
    reason_code: Optional[str]
    settings: LauncherSettings
    profile_requires_new_dataset: bool
    log_message: Optional[str] = None
    validation: Optional[RecordingTargetValidation] = None


class BrowserRecordingTargetService:
    """Apply launcher recording-target rules without UI or hidden mutation."""

    def __init__(self, config_path: Path):
        self.config_path = Path(config_path)
        self._recorded_root = (
            self.config_path.resolve().parent / "datasets" / "recorded"
        )

    def describe(
        self,
        settings: LauncherSettings,
        *,
        profile_requires_new_dataset: bool = False,
    ) -> RecordingTargetDescription:
        if not settings.recording_enabled:
            return RecordingTargetDescription(False, "not_required")

        requested = settings.dataset_name.strip()
        if not self._is_safe_name(requested):
            return RecordingTargetDescription(True, "invalid_name")

        try:
            root = self._safe_dataset_root(settings.repository_id.strip(), requested)
            exists = root.exists()
            valid_dataset = (root / "meta" / "info.json").is_file()
        except OSError:
            return RecordingTargetDescription(True, "unavailable")

        if not exists:
            return RecordingTargetDescription(True, "new", requested)
        if not valid_dataset:
            return RecordingTargetDescription(True, "unavailable", requested)

        suggestion = next_available_recording_name(
            self.config_path, settings.repository_id.strip(), requested
        )
        if profile_requires_new_dataset:
            return RecordingTargetDescription(
                True, "new_required", requested, suggestion
            )
        return RecordingTargetDescription(
            True, "resume_or_new", requested, suggestion
        )

    def validate(
        self,
        settings: LauncherSettings,
        decision: object,
        *,
        profile_requires_new_dataset: bool = False,
    ) -> RecordingTargetValidation:
        default_reason = "recording_target_confirmation_required"
        if not isinstance(decision, Mapping):
            return RecordingTargetValidation(False, default_reason)

        requested = settings.dataset_name.strip()
        if not self._is_safe_name(requested):
            return RecordingTargetValidation(False, "invalid_dataset_name")

        repo_id = settings.repository_id.strip()
        root = self._safe_dataset_root(repo_id, requested)
        mode = decision.get("recording_mode")
        if mode == "resume":
            info_path = root / "meta" / "info.json"
            if (
                not root.exists()
                or not info_path.is_file()
                or profile_requires_new_dataset
            ):
                return RecordingTargetValidation(
                    False,
                    "recording_resume_unavailable",
                    "resume",
                    requested,
                    root,
                )
            return RecordingTargetValidation(
                True, None, "resume", requested, root
            )

        if mode != "new":
            return RecordingTargetValidation(False, default_reason)

        raw_new_name = decision.get("new_dataset_name", "")
        new_name = raw_new_name.strip() if isinstance(raw_new_name, str) else ""
        if not self._is_safe_name(new_name):
            return RecordingTargetValidation(False, "invalid_dataset_name", "new")

        new_root = self._safe_dataset_root(repo_id, new_name)
        if new_root.exists():
            return RecordingTargetValidation(
                False, "dataset_already_exists", "new", new_name, new_root
            )
        return RecordingTargetValidation(True, None, "new", new_name, new_root)

    def prepare(
        self,
        settings: LauncherSettings,
        decision: object,
        *,
        profile_requires_new_dataset: bool = False,
    ) -> RecordingTargetPreparation:
        validation = self.validate(
            settings,
            decision,
            profile_requires_new_dataset=profile_requires_new_dataset,
        )
        if not validation.accepted:
            return RecordingTargetPreparation(
                False,
                validation.reason_code,
                settings,
                profile_requires_new_dataset,
                validation=validation,
            )

        if validation.mode == "resume":
            return RecordingTargetPreparation(
                True,
                None,
                settings,
                profile_requires_new_dataset,
                f"Dataset recording will resume: {validation.dataset_name}\n",
                validation,
            )

        updated = settings.updated(dataset_name=validation.dataset_name)
        return RecordingTargetPreparation(
            True,
            None,
            updated,
            False,
            f"New dataset selected: {validation.dataset_name}\n",
            validation,
        )

    @staticmethod
    def _is_safe_name(name: str) -> bool:
        return bool(name) and recording_dataset_dirname(name) == name

    def _safe_dataset_root(self, repository_id: str, dataset_name: str) -> Path:
        root = recording_dataset_root(
            self.config_path, repository_id, dataset_name
        ).resolve()
        root.relative_to(self._recorded_root)
        return root

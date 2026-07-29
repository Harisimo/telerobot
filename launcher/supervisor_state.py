"""Thread-safe, process-independent state model for the future Web UI supervisor."""

from __future__ import annotations

import copy
import json
import math
import threading
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Mapping, Sequence


class OperationStatus(str, Enum):
    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class RobotStatus(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    READY = "ready"
    BUSY = "busy"
    FAULT = "fault"
    UNKNOWN = "unknown"


class RecordingStatus(str, Enum):
    DISABLED = "disabled"
    CONFIGURED = "configured"
    RECORDING = "recording"
    FINALIZING = "finalizing"
    FINALIZED = "finalized"
    FAILED = "failed"
    UNKNOWN = "unknown"


class RevisionConflict(ValueError):
    """Raised when a caller tries to update a stale supervisor revision."""


_DEFAULT_SECTIONS = {
    "server": {
        "status": OperationStatus.IDLE.value,
        "ready": False,
        "session_id": None,
        "started_at": None,
        "stopped_at": None,
        "last_exit_code": None,
        "last_error_code": None,
        "restart_pending": False,
    },
    "robot": {
        "status": RobotStatus.DISCONNECTED.value,
        "backend_session_id": None,
        "active_operation": None,
    },
    "cameras": [],
    "recording": {
        "status": RecordingStatus.DISABLED.value,
        "dataset_id": None,
        "episode_index": None,
        "backend_revision": None,
        "observed_at": None,
    },
    "dataset": {
        "status": OperationStatus.IDLE.value,
        "identity": None,
        "path": None,
        "repository_id": None,
        "name": None,
        "exists": False,
        "compatibility": None,
        "fresh_target_required": False,
    },
    "validation": {
        "status": OperationStatus.IDLE.value,
        "mode": None,
        "progress": None,
        "summary": None,
        "dataset_id": None,
    },
    "training": {
        "status": OperationStatus.IDLE.value,
        "run_id": None,
        "policy_type": None,
        "progress": None,
        "output_id": None,
        "resumable_checkpoint": None,
        "stop_requested": False,
    },
    "checkpoint": {
        "status": OperationStatus.IDLE.value,
        "selection": None,
        "associated_dataset_id": None,
        "compatibility": None,
    },
    "policy": {
        "status": OperationStatus.IDLE.value,
        "phase": None,
        "session_id": None,
        "sequence": None,
        "stop_reason": None,
        "return_pose_status": None,
    },
    "settings": {"desired": {}, "applied": {}, "revisions": {}},
    "interlocks": [],
    "logs": {"cursor": 0, "truncated": False},
}

_OPERATION_SECTIONS = {
    "server",
    "dataset",
    "validation",
    "training",
    "checkpoint",
    "policy",
}
_SENSITIVE_KEY_PARTS = (
    "secret",
    "token",
    "bridge_url",
    "stream_url",
    "command_line",
    "environment",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_payload(value: Any, path: str = "value") -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path} contains a non-string key")
            normalized = key.lower()
            if any(part in normalized for part in _SENSITIVE_KEY_PARTS):
                raise ValueError(f"{path}.{key} is not allowed in supervisor state")
            _validate_payload(child, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            _validate_payload(child, f"{path}[{index}]")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{path} must be finite")
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{path} is not JSON-safe") from exc


class SupervisorStateStore:
    """Own a versioned JSON snapshot without depending on Tk or hardware."""

    schema_version = 1

    def __init__(
        self,
        *,
        instance_id: str | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ):
        self._lock = threading.RLock()
        self._clock = clock
        self._instance_id = instance_id or uuid.uuid4().hex
        self._revision = 0
        self._generated_at = _timestamp(self._clock())
        self._sections = copy.deepcopy(_DEFAULT_SECTIONS)

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "schema_version": self.schema_version,
                "supervisor_instance_id": self._instance_id,
                "revision": self._revision,
                "generated_at": self._generated_at,
                **copy.deepcopy(self._sections),
            }

    def update_section(
        self,
        section: str,
        changes: Mapping[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> int:
        if section not in _DEFAULT_SECTIONS:
            raise KeyError(f"Unknown supervisor section: {section}")
        if section in {"cameras", "interlocks"}:
            raise ValueError(f"Use replace_{section}() for the {section} section")
        if not isinstance(changes, Mapping):
            raise TypeError("Section changes must be a mapping")
        _validate_payload(changes, section)

        with self._lock:
            self._check_revision(expected_revision)
            current = self._sections[section]
            updated = {**current, **copy.deepcopy(dict(changes))}
            self._validate_status(section, updated.get("status"))
            _validate_payload(updated, section)
            if updated == current:
                return self._revision
            self._sections[section] = updated
            return self._advance()

    def replace_cameras(
        self,
        cameras: Sequence[Mapping[str, Any]],
        *,
        expected_revision: int | None = None,
    ) -> int:
        return self._replace_collection(
            "cameras", cameras, maximum=8, expected_revision=expected_revision
        )

    def replace_interlocks(
        self,
        interlocks: Sequence[Mapping[str, Any]],
        *,
        expected_revision: int | None = None,
    ) -> int:
        return self._replace_collection(
            "interlocks", interlocks, maximum=128, expected_revision=expected_revision
        )

    def _replace_collection(
        self,
        section: str,
        values: Sequence[Mapping[str, Any]],
        *,
        maximum: int,
        expected_revision: int | None,
    ) -> int:
        if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
            raise TypeError(f"{section} must be a sequence")
        if len(values) > maximum:
            raise ValueError(f"{section} exceeds the limit of {maximum}")
        replacement = copy.deepcopy(list(values))
        if any(not isinstance(item, Mapping) for item in replacement):
            raise TypeError(f"Each {section} entry must be a mapping")
        _validate_payload(replacement, section)
        with self._lock:
            self._check_revision(expected_revision)
            if replacement == self._sections[section]:
                return self._revision
            self._sections[section] = replacement
            return self._advance()

    def _check_revision(self, expected_revision: int | None) -> None:
        if expected_revision is not None and expected_revision != self._revision:
            raise RevisionConflict(
                f"Expected revision {expected_revision}, current revision {self._revision}"
            )

    @staticmethod
    def _validate_status(section: str, status: Any) -> None:
        if section in _OPERATION_SECTIONS:
            allowed = {item.value for item in OperationStatus}
        elif section == "robot":
            allowed = {item.value for item in RobotStatus}
        elif section == "recording":
            allowed = {item.value for item in RecordingStatus}
        else:
            return
        if status not in allowed:
            raise ValueError(f"Invalid {section} status: {status!r}")

    def _advance(self) -> int:
        self._revision += 1
        self._generated_at = _timestamp(self._clock())
        return self._revision

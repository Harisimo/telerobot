"""Tk-free runtime primitives for the Windows supervisor boundary.

This module deliberately owns neither a process nor hardware. A launcher may
publish plain, already-redacted observations and consume bounded, authenticated
requests on its own thread.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict, deque
from typing import Any, Mapping

try:
    from .supervisor_state import SupervisorStateStore
except ImportError:  # pragma: no cover - direct launcher imports
    from supervisor_state import SupervisorStateStore


class SupervisorCommandQueue:
    """Bounded exact-once handoff for supported supervisor write commands."""

    ALLOWED_TYPES = frozenset(
        {
            "server.start",
            "server.stop",
            "camera.profile",
            "camera.profile.restart",
            "camera.scan",
            "camera.roles",
            "camera.assignment.cancel",
            "launcher.toggles",
            "teleop.settings",
            "recording.config",
            "dataset.select",
            "dataset.import_path",
            "validation.deep.start",
            "validation.deep.cancel",
            "training.config",
            "training.start",
            "training.stop",
            "training.output.open",
            "checkpoint.select",
            "checkpoint.select_path",
            "policy.start",
            "policy.stop",
            "policy.pose",
            "server.reset_pose",
            "calibration.import",
            "calibration.delete",
            "health.refresh",
            "health.repair",
            "health.certificates",
            "launcher.restart",
            "launcher.exit",
        }
    )

    def __init__(self, instance_id: str, *, capacity: int = 32, result_capacity: int = 128):
        if capacity < 1 or result_capacity < 1:
            raise ValueError("Queue bounds must be positive")
        self.instance_id = instance_id
        self._capacity, self._result_capacity = capacity, result_capacity
        self._pending: deque[str] = deque()
        self._commands: dict[str, dict[str, Any]] = {}
        self._fingerprints: dict[str, str] = {}
        self._results: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._taken: set[str] = set()
        self._lock = threading.RLock()

    @staticmethod
    def _fingerprint(command: Mapping[str, Any]) -> str:
        return hashlib.sha256(json.dumps(command, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def submit(self, command: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(command, Mapping):
            raise TypeError("Command must be a mapping")
        required = {"command_id", "type", "supervisor_instance_id"}
        if set(command) - (required | {"payload"}) or not required <= set(command):
            return {"status": "rejected", "reason_code": "invalid_command"}
        command = dict(command)
        command_id = command["command_id"]
        if not isinstance(command_id, str) or not command_id or command["type"] not in self.ALLOWED_TYPES:
            return {"status": "rejected", "reason_code": "invalid_command"}
        fingerprint = self._fingerprint(command)
        with self._lock:
            if command["supervisor_instance_id"] != self.instance_id:
                return {
                    "status": "rejected",
                    "reason_code": "stale_supervisor_instance",
                }
            previous = self._fingerprints.get(command_id)
            if previous is not None:
                if previous != fingerprint:
                    return {"status": "rejected", "reason_code": "command_id_reused"}
                result = self._results.get(command_id)
                if result:
                    return {"status": "already_applied", "command_id": command_id, "result": dict(result)}
                return {"status": "accepted", "command_id": command_id}
            if len(self._pending) >= self._capacity:
                return {"status": "rejected", "reason_code": "command_queue_full"}
            self._fingerprints[command_id] = fingerprint
            self._commands[command_id] = command
            self._pending.append(command_id)
            return {"status": "accepted", "command_id": command_id}

    def take(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._pending:
                return None
            command_id = self._pending.popleft()
            self._taken.add(command_id)
            return dict(self._commands[command_id])

    def complete(self, command_id: str, result: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(result, Mapping):
            raise TypeError("Result must be a mapping")
        with self._lock:
            if command_id not in self._taken or command_id in self._results:
                raise ValueError("Command was not taken exactly once")
            final = {"command_id": command_id, **dict(result)}
            self._results[command_id] = final
            self._results.move_to_end(command_id)
            while len(self._results) > self._result_capacity:
                expired_id, _expired = self._results.popitem(last=False)
                self._fingerprints.pop(expired_id, None)
                self._commands.pop(expired_id, None)
                self._taken.discard(expired_id)
            return dict(final)


class LauncherStateBridge:
    """Map launcher-owned plain observations to conservative public state."""

    _SECTIONS = (
        "server",
        "robot",
        "recording",
        "dataset",
        "validation",
        "training",
        "checkpoint",
        "policy",
        "settings",
    )
    _OPERATION_STATUSES = {
        "idle",
        "starting",
        "running",
        "stopping",
        "succeeded",
        "failed",
        "cancelled",
        "unknown",
    }
    _STATUSES = {
        "server": _OPERATION_STATUSES,
        "robot": {"disconnected", "connecting", "ready", "busy", "fault", "unknown"},
        "recording": {"disabled", "configured", "recording", "finalizing", "finalized", "failed", "unknown"},
        "dataset": _OPERATION_STATUSES,
        "validation": _OPERATION_STATUSES,
        "training": _OPERATION_STATUSES,
        "checkpoint": _OPERATION_STATUSES,
        "policy": _OPERATION_STATUSES,
    }
    _FIELDS = {
        "server": {"status", "ready", "session_id", "started_at", "stopped_at", "last_exit_code", "last_error_code", "restart_pending"},
        "robot": {"status", "backend_session_id", "active_operation"},
        "recording": {"status", "dataset_id", "episode_index", "backend_revision", "observed_at"},
        "dataset": {"status", "identity", "path", "repository_id", "name", "exists", "compatibility", "fresh_target_required"},
        "validation": {"status", "mode", "progress", "summary", "dataset_id"},
        "training": {"status", "run_id", "policy_type", "progress", "output_id", "resumable_checkpoint", "stop_requested"},
        "checkpoint": {"status", "selection", "associated_dataset_id", "compatibility"},
        "policy": {"status", "phase", "session_id", "sequence", "stop_reason", "return_pose_status", "stop_available"},
        "settings": {"desired", "applied", "revisions"},
    }

    def __init__(self, state_store: SupervisorStateStore):
        self.state_store = state_store

    def publish(self, observation: Mapping[str, Any]) -> int:
        if not isinstance(observation, Mapping):
            raise TypeError("Observation must be a plain mapping")
        revision = self.state_store.revision
        for section in self._SECTIONS:
            if section not in observation:
                continue
            value = observation[section]
            if not isinstance(value, Mapping):
                value = {"status": "unknown"} if section in self._STATUSES else {}
            clean = {key: item for key, item in value.items() if key in self._FIELDS[section]}
            if section in self._STATUSES and clean.get("status") not in self._STATUSES[section]:
                clean["status"] = "unknown"
            try:
                revision = self.state_store.update_section(section, clean)
            except (TypeError, ValueError):
                # Child observations are untrusted; preserve public safety by
                # reporting uncertainty rather than leaking/guessing fields.
                if section in self._STATUSES:
                    revision = self.state_store.update_section(section, {"status": "unknown"})
        for collection, method in (("cameras", self.state_store.replace_cameras), ("interlocks", self.state_store.replace_interlocks)):
            if collection in observation:
                value = observation[collection]
                try:
                    revision = method(value if isinstance(value, list) else [])
                except (TypeError, ValueError):
                    revision = method([])
        if "log_cursor" in observation:
            cursor = observation["log_cursor"]
            if isinstance(cursor, int) and cursor >= 0:
                revision = self.state_store.update_section("logs", {"cursor": cursor, "truncated": bool(observation.get("logs_truncated", False))})
        return revision

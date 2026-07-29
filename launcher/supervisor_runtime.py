"""Tk-free runtime primitives for the Windows supervisor boundary.

This module deliberately owns neither a process nor hardware.  A launcher may
publish plain, already-redacted observations and consume the two allowed
server-lifecycle requests on its own thread.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import uuid
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Callable, Mapping

try:
    from .supervisor_state import SupervisorStateStore
except ImportError:  # pragma: no cover - direct launcher imports
    from supervisor_state import SupervisorStateStore


class RuntimeLockHeld(RuntimeError):
    """The supervisor runtime directory already has an owner."""


class RuntimeInstanceLock:
    """Atomic lock file plus atomically replaced, non-secret metadata.

    ``O_EXCL`` is supported by NTFS and POSIX filesystems.  The lock is not
    automatically broken: a stale lock is intentionally fail-closed and must
    be recovered by an explicit operator/supervisor recovery policy.
    """

    def __init__(self, runtime_dir: str | os.PathLike[str], instance_id: str | None = None):
        self.runtime_dir = Path(runtime_dir)
        self.instance_id = instance_id or uuid.uuid4().hex
        self.lock_path = self.runtime_dir / "supervisor.lock"
        self.metadata_path = self.runtime_dir / "supervisor.json"
        self._owned = False

    @staticmethod
    def _encode(value: Mapping[str, Any]) -> bytes:
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def acquire(self, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        record = {**dict(metadata or {}), "supervisor_instance_id": self.instance_id}
        data = self._encode(record)
        try:
            fd = os.open(str(self.lock_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise RuntimeLockHeld(str(self.lock_path)) from exc
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            self._owned = True
            self.write_metadata(record)
            return record
        except BaseException:
            try:
                self.lock_path.unlink()
            except OSError:
                pass
            raise

    def write_metadata(self, metadata: Mapping[str, Any]) -> None:
        if not self._owned:
            raise RuntimeError("Runtime lock is not held")
        record = {**dict(metadata), "supervisor_instance_id": self.instance_id}
        fd, temporary = tempfile.mkstemp(prefix="supervisor-", suffix=".tmp", dir=self.runtime_dir)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(self._encode(record))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.metadata_path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def release(self) -> None:
        if not self._owned:
            return
        try:
            # Do not remove a lock that was unexpectedly replaced.
            if json.loads(self.lock_path.read_text(encoding="utf-8")).get("supervisor_instance_id") == self.instance_id:
                self.lock_path.unlink()
                try:
                    if json.loads(self.metadata_path.read_text(encoding="utf-8")).get(
                        "supervisor_instance_id"
                    ) == self.instance_id:
                        self.metadata_path.unlink()
                except (FileNotFoundError, json.JSONDecodeError, OSError):
                    pass
        finally:
            self._owned = False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_args):
        self.release()


class SupervisorCommandQueue:
    """Bounded exact-once handoff for the only Phase-3 write commands."""

    ALLOWED_TYPES = frozenset({"server.start", "server.stop"})

    def __init__(self, instance_id: str, revision: Callable[[], int], *, capacity: int = 32, result_capacity: int = 128):
        if capacity < 1 or result_capacity < 1:
            raise ValueError("Queue bounds must be positive")
        self.instance_id, self._revision = instance_id, revision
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
        required = {"command_id", "type", "supervisor_instance_id", "expected_revision"}
        if set(command) - (required | {"payload"}) or not required <= set(command):
            return {"status": "rejected", "reason_code": "invalid_command"}
        command = dict(command)
        command_id = command["command_id"]
        if not isinstance(command_id, str) or not command_id or command["type"] not in self.ALLOWED_TYPES:
            return {"status": "rejected", "reason_code": "invalid_command"}
        fingerprint = self._fingerprint(command)
        with self._lock:
            current_revision = self._revision()
            if command["supervisor_instance_id"] != self.instance_id:
                return {
                    "status": "rejected",
                    "reason_code": "stale_supervisor_instance",
                    "current_revision": current_revision,
                }
            if (
                isinstance(command["expected_revision"], bool)
                or not isinstance(command["expected_revision"], int)
                or command["expected_revision"] != current_revision
            ):
                return {
                    "status": "rejected",
                    "reason_code": "stale_revision",
                    "current_revision": current_revision,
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
            final = {"command_id": command_id, **dict(result), "current_revision": self._revision()}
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
        "policy": {"status", "phase", "session_id", "sequence", "stop_reason", "return_pose_status"},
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

"""Tk-free runtime primitives for the Windows supervisor boundary.

This module owns only process identity and control-plane transitions; it never
touches hardware or UI objects. A launcher may publish plain, already-redacted
observations and consume bounded, authenticated requests on its owner thread.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

try:
    from .supervisor_state import SupervisorStateStore
except ImportError:  # pragma: no cover - direct launcher imports
    from supervisor_state import SupervisorStateStore


@dataclass(frozen=True)
class BackendProcessIdentity:
    """Opaque identity for one attached backend process.

    A PID is deliberately not used for lifecycle ownership: operating systems
    may reuse PIDs, while a late worker event must never be allowed to change
    the state of a newer backend process.
    """

    sequence: int


@dataclass(frozen=True)
class ShutdownRequest:
    """The process and generation captured by one shutdown transition."""

    process: object | None
    generation: int

    def __iter__(self):
        """Allow callers to unpack a request as ``process, generation``."""
        yield self.process
        yield self.generation


class BackendLifecycle:
    """Thread-safe, Tk-free lifecycle owner for one backend process.

    The owner keeps the actual process private.  Asynchronous readers must use
    the opaque identity returned from :meth:`attach_process` (or the exact
    process object for compatibility with existing reader callbacks).  This
    rejects delayed readiness and exit events from a previous process.

    All public methods return plain values and :meth:`snapshot` intentionally
    contains no process object, Tk state, or secret material.
    """

    _IDLE = "idle"
    _STARTING = "starting"
    _RUNNING = "running"
    _STOPPING = "stopping"

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._process: object | None = None
        self._process_identity: BackendProcessIdentity | None = None
        self._process_sequence = 0
        self._status = self._IDLE
        self._ready = False
        self._started_at: str | None = None
        self._stopped_at: str | None = None
        self._session_id: str | None = None
        self._shutdown_in_progress = False
        self._shutdown_generation = 0
        self._shutdown_had_process = False
        self._last_exit_code: int | None = None
        self._last_error_code: str | None = None
        self._close_after_shutdown = False

    def begin(self) -> None:
        """Begin launch preparation before a backend session/process exists.

        Preparation is a real active state even before a process exists.  A
        caller must finish or abort the previous transition before beginning
        another one.
        """
        with self._lock:
            if self._status != self._IDLE or self._shutdown_in_progress:
                raise RuntimeError("Backend lifecycle is already active")
            self._status = self._STARTING
            self._ready = False
            self._started_at = None
            self._stopped_at = None
            self._session_id = None
            self._last_exit_code = None
            self._last_error_code = None

    def attach_process(
        self, process: object, session_id: str
    ) -> BackendProcessIdentity:
        """Attach a process/session created during ``begin`` and return its identity."""
        if process is None:
            raise ValueError("process must not be None")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        with self._lock:
            if self._status != self._STARTING or self._shutdown_in_progress:
                raise RuntimeError("A process can only attach while starting")
            if self._process is not None:
                raise RuntimeError("A backend process is already attached")
            self._process_sequence += 1
            identity = BackendProcessIdentity(self._process_sequence)
            self._process = process
            self._process_identity = identity
            self._session_id = session_id
            return identity

    def abort(self, *, error_code: str | None = "launch_aborted") -> bool:
        """Abort process-less launch preparation and restore the idle state."""
        if error_code is not None and (
            not isinstance(error_code, str) or not error_code
        ):
            raise ValueError("error_code must be a non-empty string or None")
        with self._lock:
            if self._status == self._IDLE and self._process is None:
                self._last_error_code = error_code
                return True
            if self._status != self._STARTING or self._process is not None:
                return False
            self._status = self._IDLE
            self._ready = False
            self._session_id = None
            self._stopped_at = self._timestamp()
            self._last_error_code = error_code
            return True

    @property
    def process(self) -> object | None:
        """Return the currently owned process for the single lifecycle owner."""
        with self._lock:
            return self._process

    def mark_ready(self, identity: BackendProcessIdentity | object) -> bool:
        """Mark the currently attached backend ready if ``identity`` matches."""
        with self._lock:
            if (
                self._status != self._STARTING
                or self._shutdown_in_progress
                or not self._matches_process(identity)
            ):
                return False
            self._status = self._RUNNING
            self._ready = True
            if self._started_at is None:
                self._started_at = self._timestamp()
            return True

    def backend_exited(
        self,
        identity: BackendProcessIdentity | object,
        exit_code: int | None,
    ) -> bool:
        """Record an exit only when it belongs to the current backend."""
        if exit_code is not None and (
            isinstance(exit_code, bool) or not isinstance(exit_code, int)
        ):
            raise ValueError("exit_code must be an integer or None")
        with self._lock:
            if self._shutdown_in_progress or not self._matches_process(identity):
                return False
            self._clear_process_ownership()
            self._status = self._IDLE
            self._ready = False
            self._session_id = None
            self._stopped_at = self._timestamp()
            self._last_exit_code = exit_code
            self._last_error_code = (
                None if exit_code == 0 else "backend_exit_unexpected"
            )
            return True

    def request_shutdown(self, *, close_after: bool = False) -> ShutdownRequest | None:
        """Start shutdown once and capture the process owned by this generation.

        Repeated callers only latch ``close_after``; they receive ``None`` and
        must not start another worker.
        """
        with self._lock:
            self._close_after_shutdown = self._close_after_shutdown or bool(close_after)
            if self._shutdown_in_progress:
                return None
            self._shutdown_in_progress = True
            self._shutdown_generation += 1
            request = ShutdownRequest(self._process, self._shutdown_generation)
            self._shutdown_had_process = self._process is not None
            self._clear_process_ownership()
            self._status = self._STOPPING
            self._ready = False
            self._session_id = None
            return request

    def finish_shutdown(
        self,
        generation: int,
        *,
        errors: object = (),
        exit_code: int | None = None,
    ) -> bool:
        """Finish only the active shutdown generation and return whether applied."""
        if isinstance(generation, bool) or not isinstance(generation, int):
            raise ValueError("generation must be an integer")
        if exit_code is not None and (
            isinstance(exit_code, bool) or not isinstance(exit_code, int)
        ):
            raise ValueError("exit_code must be an integer or None")
        with self._lock:
            if not self._shutdown_in_progress or generation != self._shutdown_generation:
                return False
            self._shutdown_in_progress = False
            self._status = self._IDLE
            self._ready = False
            self._stopped_at = self._timestamp()
            if self._shutdown_had_process:
                self._last_exit_code = exit_code
            self._last_error_code = "shutdown_incomplete" if bool(errors) else None
            self._shutdown_had_process = False
            return True

    def snapshot(self) -> dict[str, Any]:
        """Return a defensive, JSON-safe snapshot of the lifecycle state."""
        with self._lock:
            return {
                "status": self._status,
                "ready": self._ready,
                "session_id": self._session_id,
                "started_at": self._started_at,
                "stopped_at": self._stopped_at,
                "last_exit_code": self._last_exit_code,
                "last_error_code": self._last_error_code,
                "shutdown_in_progress": self._shutdown_in_progress,
                "shutdown_generation": self._shutdown_generation,
                "close_after_shutdown": self._close_after_shutdown,
                "process_attached": self._process is not None,
            }

    def _matches_process(self, identity: BackendProcessIdentity | object) -> bool:
        return self._process_identity is not None and (
            identity is self._process or identity is self._process_identity
        )

    def _clear_process_ownership(self) -> None:
        self._process = None
        self._process_identity = None

    def _timestamp(self) -> str:
        value = self._clock()
        if not isinstance(value, datetime):
            raise TypeError("clock must return a datetime")
        if value.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        )


class SupervisorOwnerCycle:
    """Run one bounded supervisor-owner cycle without a UI dependency.

    The owner supplies the bounded drain/publish callbacks.  Keeping their
    ordering here means desktop and headless hosts can share the same safety
    boundary: worker events first, a conservative state publication second,
    then accepted commands.  A failure stops the rest of that cycle and is
    offered to the recovery callback without allowing recovery itself to leak.
    """

    def __init__(
        self,
        drain_events: Callable[[], None],
        publish_safely: Callable[[], None],
        drain_commands: Callable[[], None],
        recover: Callable[[Exception], None],
    ):
        callbacks = (drain_events, publish_safely, drain_commands, recover)
        if not all(callable(callback) for callback in callbacks):
            raise TypeError("Supervisor cycle callbacks must be callable")
        self._drain_events = drain_events
        self._publish_safely = publish_safely
        self._drain_commands = drain_commands
        self._recover = recover

    def run(self) -> bool:
        """Run the ordered cycle and report whether all three stages completed."""
        try:
            self._drain_events()
            self._publish_safely()
            self._drain_commands()
        except Exception as exc:
            try:
                self._recover(exc)
            except Exception:
                pass
            return False
        return True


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
                return {
                    "status": "accepted",
                    "command_id": command_id,
                    "newly_accepted": False,
                }
            if len(self._pending) >= self._capacity:
                return {"status": "rejected", "reason_code": "command_queue_full"}
            self._fingerprints[command_id] = fingerprint
            self._commands[command_id] = command
            self._pending.append(command_id)
            return {
                "status": "accepted",
                "command_id": command_id,
                "newly_accepted": True,
            }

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

    def reject_pending(
        self, command_id: str, result: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Finalize one queued-but-not-taken command without dispatching it.

        Admission hooks use this to reject a command that the queue accepted
        before a host-side precondition could be established.  It preserves
        the normal exact-once replay result while ensuring no owner loop can
        execute the rejected command later.
        """
        if not isinstance(result, Mapping):
            raise TypeError("Result must be a mapping")
        with self._lock:
            if command_id in self._taken or command_id not in self._commands:
                raise ValueError("Command is not pending")
            try:
                self._pending.remove(command_id)
            except ValueError as exc:
                raise ValueError("Command is not pending") from exc
            self._taken.add(command_id)
            return self.complete(command_id, result)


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

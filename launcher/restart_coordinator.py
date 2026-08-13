"""Bounded, Tk-free restart state machine for the browser application.

The browser supervisor has two deliberately different restart paths:

* a camera-profile change stops and relaunches only the backend, so the
  dashboard process and its existing tab stay alive; and
* a launcher restart shuts down the whole application, then starts one
  successor using a short-lived dashboard-session handoff.

This module owns the transition state only.  The embedding application keeps
the OS work explicit by supplying small callbacks for backend shutdown/launch
and, for an application restart, process creation.  No Tk or hardware imports
are permitted here.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any


_IDLE = "idle"
_CAMERA_WAITING = "camera_waiting_for_shutdown"
_CAMERA_RELAUNCHING = "camera_relaunching"
_APPLICATION_WAITING = "application_waiting_for_shutdown"
_APPLICATION_READY = "application_ready_to_exit"
_APPLICATION_SPAWNING = "application_spawning"
_FAILED = "failed"


@dataclass(frozen=True)
class RestartResult:
    """A JSON-friendly result for a command or lifecycle transition."""

    status: str
    reason_code: str | None = None

    def as_dict(self) -> dict[str, str]:
        result = {"status": self.status}
        if self.reason_code:
            result["reason_code"] = self.reason_code
        return result


@dataclass(frozen=True)
class CameraProfileRestart:
    """The confirmed profile that must be used for one backend relaunch."""

    resolution: str
    fps: int


@dataclass(frozen=True)
class SuccessorLaunch:
    """A prepared successor command.  It deliberately contains no token."""

    handoff_id: str
    argv: tuple[str, ...]


@dataclass(frozen=True)
class RestartSnapshot:
    phase: str
    profile: CameraProfileRestart | None
    last_error: str | None

    @property
    def application_restart_ready(self) -> bool:
        return self.phase == _APPLICATION_READY

    @property
    def transition_active(self) -> bool:
        return self.phase not in {_IDLE, _FAILED}


class RestartCoordinator:
    """Coordinate one orderly restart at a time.

    ``request_shutdown`` must begin the shared backend lifecycle shutdown and
    return ``True`` only when that request was accepted.  The embedding owner
    calls :meth:`finish_backend_shutdown` after its normal shutdown event has
    been applied.  For a profile restart it then claims the single backend
    relaunch through :meth:`claim_camera_relaunch`.

    For application restarts, the embedding loop notices
    ``snapshot().application_restart_ready``, closes its API/owner resources,
    and finally calls :meth:`spawn_successor`.  This ordering keeps the mutex,
    HTTP port, and existing dashboard tab handoff deterministic.
    """

    def __init__(
        self,
        *,
        lifecycle_snapshot: Callable[[], Mapping[str, Any]],
        request_shutdown: Callable[[], bool],
        profile_supported: Callable[[str, int], bool],
        current_profile: Callable[[], tuple[str, int]],
        persist_profile: Callable[[str, int], None],
        restore_profile: Callable[[str, int], None],
        recording_active: Callable[[], bool] = lambda: False,
        interlock_reason: Callable[[], str | None] = lambda: None,
        command_token: Callable[[], str] | None = None,
        create_handoff: Callable[[str], str] | None = None,
        discard_handoff: Callable[[str], None] | None = None,
        successor_argv: Callable[[str], Sequence[str]] | None = None,
        release_instance_guard: Callable[[], None] | None = None,
        spawn_process: Callable[[Sequence[str]], object] | None = None,
    ) -> None:
        callbacks = (
            lifecycle_snapshot,
            request_shutdown,
            profile_supported,
            current_profile,
            persist_profile,
            restore_profile,
            recording_active,
            interlock_reason,
        )
        if not all(callable(callback) for callback in callbacks):
            raise TypeError("Restart coordinator callbacks must be callable")
        successor_callbacks = (
            command_token,
            create_handoff,
            discard_handoff,
            successor_argv,
            release_instance_guard,
            spawn_process,
        )
        if any(callback is not None for callback in successor_callbacks) and not all(
            callable(callback) for callback in successor_callbacks
        ):
            raise TypeError("Application restart callbacks must be configured together")
        self._lifecycle_snapshot = lifecycle_snapshot
        self._request_shutdown = request_shutdown
        self._profile_supported = profile_supported
        self._current_profile = current_profile
        self._persist_profile = persist_profile
        self._restore_profile = restore_profile
        self._recording_active = recording_active
        self._interlock_reason = interlock_reason
        self._command_token = command_token
        self._create_handoff = create_handoff
        self._discard_handoff = discard_handoff
        self._successor_argv = successor_argv
        self._release_instance_guard = release_instance_guard
        self._spawn_process = spawn_process
        self._lock = threading.RLock()
        self._phase = _IDLE
        self._profile: CameraProfileRestart | None = None
        self._last_error: str | None = None
        self._successor: SuccessorLaunch | None = None
        self._camera_relaunch_claimed = False

    def snapshot(self) -> RestartSnapshot:
        with self._lock:
            return RestartSnapshot(self._phase, self._profile, self._last_error)

    def request_camera_profile_restart(
        self, resolution: object, fps: object, *, confirmed: object
    ) -> RestartResult:
        """Persist one confirmed profile and begin an orderly backend stop."""
        if confirmed is not True:
            return RestartResult("rejected", "camera_profile_not_confirmed")
        if not isinstance(resolution, str) or isinstance(fps, bool) or not isinstance(fps, int):
            return RestartResult("rejected", "unsupported_camera_profile")
        try:
            supported = self._profile_supported(resolution, fps)
        except Exception:
            return RestartResult("failed", "camera_profile_validation_failed")
        if supported is not True:
            return RestartResult("rejected", "unsupported_camera_profile")
        with self._lock:
            if self._phase not in {_IDLE, _FAILED}:
                return RestartResult("rejected", "restart_transition_active")
            reason = self._safe_interlock_reason()
            if reason is not None:
                return RestartResult("rejected", reason)
            if self._safe_recording_active():
                return RestartResult("rejected", "recording_active")
            lifecycle = self._safe_lifecycle()
            if lifecycle.get("status") != "running":
                return RestartResult("rejected", "server_must_be_running")
            try:
                previous = self._current_profile()
            except Exception:
                return RestartResult("failed", "camera_profile_state_invalid")
            if not self._valid_profile(previous):
                return RestartResult("failed", "camera_profile_state_invalid")
            target = CameraProfileRestart(resolution, fps)
            try:
                self._persist_profile(target.resolution, target.fps)
            except Exception:
                return RestartResult("failed", "camera_profile_persist_failed")
            if not self._request_shutdown():
                try:
                    self._restore_profile(*previous)
                except Exception:
                    self._last_error = "camera_profile_restore_failed"
                    return RestartResult("failed", self._last_error)
                return RestartResult("rejected", "server_stop_rejected")
            self._phase = _CAMERA_WAITING
            self._profile = target
            self._camera_relaunch_claimed = False
            self._last_error = None
            return RestartResult("succeeded")

    def request_launcher_restart(self) -> RestartResult:
        """Start a full application restart without spawning a second process."""
        with self._lock:
            if self._command_token is None:
                return RestartResult("rejected", "launcher_restart_unavailable")
            if self._phase not in {_IDLE, _FAILED}:
                return RestartResult("rejected", "restart_transition_active")
            reason = self._safe_interlock_reason()
            if reason is not None:
                return RestartResult("rejected", reason)
            lifecycle = self._safe_lifecycle()
            status = lifecycle.get("status")
            if status == "idle":
                self._phase = _APPLICATION_READY
                self._last_error = None
                return RestartResult("succeeded")
            if status not in {"starting", "running"}:
                return RestartResult("rejected", "server_transition_active")
            if not self._request_shutdown():
                return RestartResult("rejected", "server_stop_rejected")
            self._phase = _APPLICATION_WAITING
            self._last_error = None
            return RestartResult("succeeded")

    def finish_backend_shutdown(self, errors: object = ()) -> RestartResult:
        """Advance a requested restart only after the real shutdown completed."""
        normalized_errors = self._normalize_errors(errors)
        with self._lock:
            if self._phase not in {_CAMERA_WAITING, _APPLICATION_WAITING}:
                return RestartResult("rejected", "restart_not_waiting_for_shutdown")
            if normalized_errors:
                self._phase = _FAILED
                self._last_error = "shutdown_incomplete"
                return RestartResult("failed", self._last_error)
            if self._phase == _CAMERA_WAITING:
                self._phase = _CAMERA_RELAUNCHING
            else:
                self._phase = _APPLICATION_READY
            return RestartResult("succeeded")

    def claim_camera_relaunch(self) -> CameraProfileRestart | None:
        """Return the profile for one relaunch, exactly once after clean stop."""
        with self._lock:
            if self._phase != _CAMERA_RELAUNCHING:
                return None
            if self._camera_relaunch_claimed:
                return None
            # Keep the transition active while the embedding host starts the
            # backend. A second command therefore cannot trigger another start.
            self._camera_relaunch_claimed = True
            return self._profile

    def finish_camera_relaunch(self, succeeded: bool) -> RestartResult:
        with self._lock:
            if self._phase != _CAMERA_RELAUNCHING:
                return RestartResult("rejected", "camera_relaunch_not_active")
            if succeeded:
                self._phase = _IDLE
                self._profile = None
                self._camera_relaunch_claimed = False
                self._last_error = None
                return RestartResult("succeeded")
            self._phase = _FAILED
            self._last_error = "camera_relaunch_failed"
            return RestartResult("failed", self._last_error)

    def prepare_successor(self) -> SuccessorLaunch | None:
        """Create one token handoff after application resources are stopped."""
        with self._lock:
            if self._phase != _APPLICATION_READY:
                return None
            assert self._command_token is not None
            assert self._create_handoff is not None
            assert self._successor_argv is not None
            handoff_id: str | None = None
            try:
                token = self._command_token()
                handoff_id = self._create_handoff(token)
                argv = tuple(str(item) for item in self._successor_argv(handoff_id))
                if not argv or token in argv or not any(
                    item == f"--dashboard-handoff={handoff_id}" for item in argv
                ):
                    raise ValueError("successor command does not safely include handoff")
            except Exception:
                if handoff_id is not None:
                    assert self._discard_handoff is not None
                    self._discard_handoff(handoff_id)
                self._phase = _FAILED
                self._last_error = "launcher_handoff_failed"
                return None
            self._successor = SuccessorLaunch(handoff_id, argv)
            self._phase = _APPLICATION_SPAWNING
            return self._successor

    def spawn_successor(self) -> RestartResult:
        """Release the single-instance guard and create the prepared successor."""
        with self._lock:
            if self._phase != _APPLICATION_SPAWNING or self._successor is None:
                return RestartResult("rejected", "launcher_restart_not_ready")
            assert self._release_instance_guard is not None
            assert self._spawn_process is not None
            assert self._discard_handoff is not None
            successor = self._successor
            try:
                self._release_instance_guard()
                self._spawn_process(successor.argv)
            except Exception:
                self._discard_handoff(successor.handoff_id)
                self._phase = _FAILED
                self._last_error = "launcher_successor_failed"
                return RestartResult("failed", self._last_error)
            self._phase = _IDLE
            self._successor = None
            self._last_error = None
            return RestartResult("succeeded")

    def _safe_lifecycle(self) -> Mapping[str, Any]:
        try:
            snapshot = self._lifecycle_snapshot()
        except Exception:
            return {}
        return snapshot if isinstance(snapshot, Mapping) else {}

    def _safe_interlock_reason(self) -> str | None:
        try:
            reason = self._interlock_reason()
        except Exception:
            return "restart_interlock_unknown"
        return reason if isinstance(reason, str) and reason else None

    def _safe_recording_active(self) -> bool:
        try:
            return self._recording_active() is True
        except Exception:
            return True

    @staticmethod
    def _valid_profile(value: object) -> bool:
        return (
            isinstance(value, tuple)
            and len(value) == 2
            and isinstance(value[0], str)
            and isinstance(value[1], int)
            and not isinstance(value[1], bool)
        )

    @staticmethod
    def _normalize_errors(errors: object) -> tuple[object, ...]:
        if errors is None:
            return ()
        if isinstance(errors, (str, bytes)):
            return (errors,) if errors else ()
        try:
            return tuple(errors)
        except TypeError:
            return (errors,)

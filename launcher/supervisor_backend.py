"""Tk-free start/stop command adapter shared by platform supervisors.

The existing launcher remains responsible for its hardware pipeline.  This
adapter only owns the plain command decisions, immutable launcher settings,
and lifecycle transitions around injected launch/stop callbacks.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import Any

from .launcher_settings import LauncherSettings
from .supervisor_runtime import BackendLifecycle, ShutdownRequest


class SupervisorBackend:
    """Own plain server.start/server.stop decisions without UI dependencies.

    ``launch_server`` receives a stable :class:`LauncherSettings` snapshot,
    the startup cancellation event, and the command payload.  It returns a
    truthy value only when it accepted responsibility for the launch.  It may
    attach a real process to :attr:`lifecycle` itself when appropriate.

    ``stop_server`` receives the lifecycle's captured :class:`ShutdownRequest`
    and is responsible for beginning physical shutdown work.  The callback (or
    a later worker event) must call ``lifecycle.finish_shutdown`` once cleanup
    is complete.
    """

    def __init__(
        self,
        *,
        launch_server: Callable[
            [LauncherSettings, threading.Event, Mapping[str, Any]], bool
        ],
        stop_server: Callable[[ShutdownRequest], None],
        settings: LauncherSettings | None = None,
        settings_provider: Callable[[], LauncherSettings] | None = None,
        lifecycle: BackendLifecycle | None = None,
        busy_reason: Callable[[], str | None] | None = None,
        startup_cancel_event: threading.Event | None = None,
    ):
        if not callable(launch_server) or not callable(stop_server):
            raise TypeError("launch_server and stop_server must be callable")
        if busy_reason is not None and not callable(busy_reason):
            raise TypeError("busy_reason must be callable")
        if settings_provider is not None and not callable(settings_provider):
            raise TypeError("settings_provider must be callable")
        if settings is not None and not isinstance(settings, LauncherSettings):
            raise TypeError("settings must be a LauncherSettings value")
        if startup_cancel_event is not None and not all(
            callable(getattr(startup_cancel_event, name, None))
            for name in ("set", "clear", "is_set")
        ):
            raise TypeError("startup_cancel_event must provide Event methods")
        self._launch_server = launch_server
        self._stop_server = stop_server
        self._settings = settings or LauncherSettings()
        self._settings_provider = settings_provider
        self.lifecycle = lifecycle or BackendLifecycle()
        self._busy_reason = busy_reason or (lambda: None)
        self.startup_cancel_event = startup_cancel_event or threading.Event()
        self._lock = threading.RLock()
        self._start_admitted = False
        self._cancelled_start_stop_pending = False

    @property
    def settings(self) -> LauncherSettings:
        """Return the immutable desired settings used by the next start."""
        with self._lock:
            return self._current_settings()

    def update_settings(self, **changes: Any) -> LauncherSettings:
        """Replace desired settings without mutating an in-flight snapshot."""
        with self._lock:
            if self._settings_provider is not None:
                raise RuntimeError("settings_provider owns the desired settings")
            self._settings = self._settings.updated(**changes)
            return self._settings

    def request_stop_cancellation(self) -> bool:
        """Synchronously latch cancellation while a process-less start is active."""
        with self._lock:
            # API admission latches this before the queued Stop reaches the
            # owner. The owner-side call must consume that latch instead of
            # treating it as another pre-launch cancellation request.
            if self._cancelled_start_stop_pending:
                return False
            snapshot = self.lifecycle.snapshot()
            if snapshot["status"] != "starting" or snapshot["process_attached"]:
                return False
            self.startup_cancel_event.set()
            self._cancelled_start_stop_pending = True
            return True

    def accept_start_request(self) -> str | None:
        """Atomically admit a queued Start before its owner-loop wakeup.

        ``None`` means the request owns the process-less ``starting`` state.
        A non-empty string is a stable rejection reason and makes no state
        change.  The host may therefore finalize a rejected queued command
        without risking a launch after an immediate Stop request.
        """
        with self._lock:
            snapshot = self.lifecycle.snapshot()
            if snapshot["status"] != "idle" or snapshot["shutdown_in_progress"]:
                return "server_transition_active"
            reason = self._busy_reason()
            if reason:
                return "launcher_busy"
            self.startup_cancel_event.clear()
            self._cancelled_start_stop_pending = False
            self.lifecycle.begin()
            self._start_admitted = True
            return None

    def reject_admitted_start(self, error_code: str = "launch_rejected") -> bool:
        """Release a process-less Start admission rejected by outer preflight.

        Start admission deliberately happens at the HTTP boundary so an
        immediate Stop can cancel startup.  Validation owned by the outer
        supervisor may still reject that accepted command before this adapter
        gets to execute it; that path must not leave the lifecycle stranded in
        ``starting``.
        """
        with self._lock:
            self._start_admitted = False
            self._cancelled_start_stop_pending = False
            self.startup_cancel_event.clear()
            snapshot = self.lifecycle.snapshot()
            if snapshot["status"] != "starting" or snapshot["process_attached"]:
                return False
            return self.lifecycle.abort(error_code=error_code)

    def execute_command(self, command: Mapping[str, Any]) -> dict[str, Any]:
        """Execute a server.start/server.stop command on the owner thread."""
        if not isinstance(command, Mapping):
            raise TypeError("command must be a mapping")
        command_type = command.get("type")
        if command_type == "server.start":
            return self._start(command.get("payload", {}))
        if command_type == "server.stop":
            return self._stop()
        return {"status": "rejected", "reason_code": "unknown_command"}

    def _start(self, payload: object) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            with self._lock:
                if self._start_admitted:
                    self._start_admitted = False
                    self.lifecycle.abort(error_code="invalid_command")
            return {"status": "rejected", "reason_code": "invalid_command"}
        with self._lock:
            snapshot = self.lifecycle.snapshot()
            preaccepted = self._start_admitted
            if preaccepted and (
                snapshot["status"] != "starting" or snapshot["process_attached"]
            ):
                self._start_admitted = False
                return {
                    "status": "rejected",
                    "reason_code": "server_transition_active",
                }
            if not preaccepted and (
                snapshot["status"] != "idle" or snapshot["shutdown_in_progress"]
            ):
                return {
                    "status": "rejected",
                    "reason_code": "server_transition_active",
                }
            if not preaccepted:
                reason = self.accept_start_request()
                if reason is not None:
                    result = {"status": "rejected", "reason_code": reason}
                    if reason == "launcher_busy":
                        result["message"] = str(self._busy_reason())
                    return result
            try:
                settings = self._current_settings()
            except Exception as exc:
                self._start_admitted = False
                self._abort_start_if_still_owned("settings_unavailable")
                return {"status": "failed", "reason_code": type(exc).__name__}
            self._start_admitted = False
            cancelled = self.startup_cancel_event.is_set()
        if cancelled:
            self.lifecycle.abort(error_code="start_cancelled")
            return {"status": "cancelled", "reason_code": "start_cancelled"}
        try:
            accepted = bool(
                self._launch_server(settings, self.startup_cancel_event, payload)
            )
        except Exception as exc:
            self._abort_start_if_still_owned("backend_start_failed")
            return {"status": "failed", "reason_code": type(exc).__name__}
        if self.startup_cancel_event.is_set():
            self._abort_start_if_still_owned("start_cancelled")
            return {"status": "cancelled", "reason_code": "start_cancelled"}
        if not accepted:
            self._abort_start_if_still_owned("backend_start_rejected")
            return {"status": "failed", "reason_code": "backend_start_rejected"}
        return {"status": "succeeded"}

    def _stop(self) -> dict[str, Any]:
        if self.request_stop_cancellation():
            return {"status": "succeeded"}
        with self._lock:
            if self._cancelled_start_stop_pending:
                self._cancelled_start_stop_pending = False
                snapshot = self.lifecycle.snapshot()
                if snapshot["status"] == "starting" and not snapshot["process_attached"]:
                    self.lifecycle.abort(error_code="start_cancelled")
                    return {"status": "succeeded"}
                if snapshot["status"] == "idle":
                    return {"status": "succeeded"}
            snapshot = self.lifecycle.snapshot()
            if snapshot["status"] == "stopping":
                return {"status": "succeeded"}
            if snapshot["status"] not in {"running", "starting"}:
                return {"status": "rejected", "reason_code": "server_not_running"}
            if snapshot["status"] == "starting" and not snapshot["process_attached"]:
                return {"status": "rejected", "reason_code": "server_not_running"}
            request = self.lifecycle.request_shutdown()
        try:
            self._stop_server(request)
        except Exception as exc:
            self.lifecycle.finish_shutdown(
                request.generation, errors=(type(exc).__name__,)
            )
            return {"status": "failed", "reason_code": type(exc).__name__}
        return {"status": "succeeded"}

    def _current_settings(self) -> LauncherSettings:
        settings = (
            self._settings_provider()
            if self._settings_provider is not None
            else self._settings
        )
        if not isinstance(settings, LauncherSettings):
            raise TypeError("settings_provider must return LauncherSettings")
        return settings

    def _abort_start_if_still_owned(self, error_code: str) -> None:
        """Abort only a transition this adapter still owns.

        A launch callback may already have recorded a more specific lifecycle
        failure.  Do not replace that authoritative reason with a generic
        adapter error after the callback returns or raises.
        """
        snapshot = self.lifecycle.snapshot()
        if snapshot["status"] == "starting" and not snapshot["process_attached"]:
            self.lifecycle.abort(error_code=error_code)

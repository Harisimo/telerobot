"""Tk-free owner loop for the browser supervisor runtime.

This is a deliberately small composition root.  It owns only thread-safe
runtime primitives and accepts all application-specific work as callbacks, so
it can run without importing Tk, cameras, or backend hardware code.
"""

from __future__ import annotations

import queue
import threading
from collections.abc import Callable, Mapping
from typing import Any

try:
    from .supervisor_api import FilteredLogBuffer
    from .supervisor_runtime import (
        BackendLifecycle,
        LauncherStateBridge,
        SupervisorCommandQueue,
        SupervisorOwnerCycle,
    )
    from .supervisor_state import SupervisorStateStore
except ImportError:  # pragma: no cover - direct launcher imports
    from supervisor_api import FilteredLogBuffer
    from supervisor_runtime import (
        BackendLifecycle,
        LauncherStateBridge,
        SupervisorCommandQueue,
        SupervisorOwnerCycle,
    )
    from supervisor_state import SupervisorStateStore


class SupervisorHost:
    """Own a headless supervisor loop and its bounded runtime primitives.

    ``execute_command``, ``build_observation``, and ``apply_event`` run only
    on this host's owner thread.  ``dispatch_command`` and ``queue_event`` are
    safe for API/worker threads.  A stop request can synchronously set a
    process-less startup cancellation latch via ``on_stop_requested`` before
    the owner thread reaches the queued command.  ``on_start_accepted`` is an
    admission hook called after queue acceptance but before the owner wakeup.
    """

    def __init__(
        self,
        *,
        execute_command: Callable[[Mapping[str, Any]], Mapping[str, Any]],
        build_observation: Callable[[], Mapping[str, Any]],
        apply_event: Callable[[Mapping[str, Any]], None],
        recover: Callable[[Exception], None],
        on_start_accepted: Callable[[], str | None] | None = None,
        on_stop_requested: Callable[[], None] | None = None,
        cycle_interval: float = 0.2,
        command_capacity: int = 32,
        state_store: SupervisorStateStore | None = None,
        log_buffer: FilteredLogBuffer | None = None,
        ai_log_buffer: FilteredLogBuffer | None = None,
        command_queue: SupervisorCommandQueue | None = None,
        events: queue.Queue | None = None,
        lifecycle: BackendLifecycle | None = None,
        state_bridge: LauncherStateBridge | None = None,
    ):
        callbacks = (execute_command, build_observation, apply_event, recover)
        if not all(callable(callback) for callback in callbacks):
            raise TypeError("Supervisor host callbacks must be callable")
        if on_stop_requested is not None and not callable(on_stop_requested):
            raise TypeError("on_stop_requested must be callable")
        if on_start_accepted is not None and not callable(on_start_accepted):
            raise TypeError("on_start_accepted must be callable")
        if cycle_interval <= 0:
            raise ValueError("cycle_interval must be positive")

        self.state_store = (
            state_store if state_store is not None else SupervisorStateStore()
        )
        self.log_buffer = (
            log_buffer if log_buffer is not None else FilteredLogBuffer(capacity=2000)
        )
        self.ai_log_buffer = (
            ai_log_buffer
            if ai_log_buffer is not None
            else FilteredLogBuffer(capacity=2000)
        )
        self.command_queue = (
            command_queue
            if command_queue is not None
            else SupervisorCommandQueue(
                self.state_store.instance_id, capacity=command_capacity
            )
        )
        if self.command_queue.instance_id != self.state_store.instance_id:
            raise ValueError("command_queue belongs to a different supervisor")
        self.events = events if events is not None else queue.Queue()
        self.lifecycle = lifecycle if lifecycle is not None else BackendLifecycle()
        self.state_bridge = (
            state_bridge
            if state_bridge is not None
            else LauncherStateBridge(self.state_store)
        )
        if self.state_bridge.state_store is not self.state_store:
            raise ValueError("state_bridge belongs to a different supervisor")
        self._execute_command = execute_command
        self._build_observation = build_observation
        self._apply_event = apply_event
        self._recover = recover
        self._on_start_accepted = on_start_accepted
        self._on_stop_requested = on_stop_requested
        self._cycle_interval = cycle_interval
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_lock = threading.RLock()
        self._cycle_lock = threading.Lock()
        self._command_admission_lock = threading.RLock()
        self._cycle = SupervisorOwnerCycle(
            self._drain_events,
            self._publish_observation,
            self._drain_commands,
            self._recover_safely,
        )

    @property
    def owner_thread(self) -> threading.Thread | None:
        """Return the currently running owner thread, if any."""
        with self._thread_lock:
            return self._thread

    @property
    def is_running(self) -> bool:
        thread = self.owner_thread
        return bool(thread and thread.is_alive())

    def start(self) -> bool:
        """Start the owner loop once; return ``False`` when already running."""
        with self._thread_lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._wake_event.clear()
            self._thread = threading.Thread(
                target=self._owner_loop,
                name="telerobot-supervisor-owner",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self) -> None:
        """Ask the owner loop to stop promptly after its current callback."""
        self._stop_event.set()
        self._wake_event.set()

    def join(self, timeout: float | None = None) -> bool:
        """Join the owner loop and report whether it has stopped."""
        thread = self.owner_thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def run_once(self) -> bool:
        """Run one ordered owner cycle; useful for deterministic tests/hosts."""
        thread = self.owner_thread
        if (
            thread is not None
            and thread.is_alive()
            and threading.current_thread() is not thread
        ):
            raise RuntimeError("Only the supervisor owner thread may run a live cycle")
        with self._cycle_lock:
            return self._cycle.run()

    def queue_event(self, event: Mapping[str, Any]) -> None:
        """Queue a plain worker completion event and wake the owner loop."""
        if not isinstance(event, Mapping):
            raise TypeError("event must be a mapping")
        self.events.put(dict(event))
        self._wake_event.set()

    def submit_command(self, command: Mapping[str, Any]) -> dict[str, Any]:
        """Submit a pre-built supervisor command and wake the owner loop."""
        result = self.command_queue.submit(command)
        if result.get("status") == "accepted":
            self._wake_event.set()
        return result

    def dispatch_command(self, action: str, envelope: Mapping[str, Any]) -> dict[str, Any]:
        """Accept an API action/envelope using the shared command queue format."""
        if not isinstance(action, str) or not action:
            raise ValueError("action must be a non-empty string")
        if not isinstance(envelope, Mapping) or not isinstance(
            envelope.get("command_id"), str
        ):
            return {"status": "rejected", "reason_code": "invalid_command"}
        payload = envelope.get("payload", {})
        if not isinstance(payload, Mapping):
            return {"status": "rejected", "reason_code": "invalid_command"}
        command = {
            "command_id": envelope["command_id"],
            "type": f"server.{action}" if action in {"start", "stop"} else action,
            "supervisor_instance_id": self.state_store.instance_id,
            "payload": dict(payload),
        }
        # Do not wake the owner until an accepted Stop has synchronously
        # latched startup cancellation. A rejected command must have no side
        # effects, and the owner must never overtake the cancellation latch.
        with self._command_admission_lock:
            result = self.command_queue.submit(command)
            if (
                result.get("status") == "accepted"
                and result.get("newly_accepted") is True
            ):
                if action == "start" and self._on_start_accepted is not None:
                    try:
                        reason = self._on_start_accepted()
                        if reason is not None and (
                            not isinstance(reason, str) or not reason
                        ):
                            raise TypeError(
                                "on_start_accepted must return str or None"
                            )
                    except Exception as exc:
                        reason = type(exc).__name__
                        self._recover_safely(exc)
                    if reason is not None:
                        self.command_queue.reject_pending(
                            command["command_id"],
                            {"status": "rejected", "reason_code": reason},
                        )
                        return {
                            "status": "rejected",
                            "operation_id": command["command_id"],
                            "reason_code": reason,
                        }
                if action == "stop" and self._on_stop_requested is not None:
                    self._on_stop_requested()
            if result.get("status") == "accepted":
                self._wake_event.set()
        response = {"status": result["status"], "operation_id": command["command_id"]}
        if result.get("reason_code"):
            response["reason_code"] = result["reason_code"]
        return response

    def snapshot(self) -> dict[str, Any]:
        """Return the current plain public supervisor snapshot."""
        return self.state_store.snapshot()

    def _owner_loop(self) -> None:
        while not self._stop_event.is_set():
            self.run_once()
            self._wake_event.wait(self._cycle_interval)
            self._wake_event.clear()

    def _drain_events(self) -> None:
        for _index in range(8):
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                return
            try:
                self._apply_event(event)
            except Exception as exc:
                self._recover_safely(exc)

    def _publish_observation(self) -> None:
        # State rendering is observability, not command authority. A malformed
        # observation must never strand an already accepted command.
        try:
            observation = self._build_observation()
            if not isinstance(observation, Mapping):
                raise TypeError("build_observation must return a mapping")
            self.state_bridge.publish(observation)
        except Exception as exc:
            self._recover_safely(exc)

    def _drain_commands(self) -> None:
        completed_any = False
        for _index in range(4):
            # Dispatch/admission holds this lock while it turns an accepted
            # Start into a lifecycle transition (or rejects it).  Never take
            # between those two steps, even if an existing owner loop wakes on
            # its regular interval rather than a new queue wakeup.
            with self._command_admission_lock:
                command = self.command_queue.take()
            if command is None:
                break
            failure = None
            try:
                result = self._execute_command(command)
                if not isinstance(result, Mapping):
                    raise TypeError("execute_command must return a mapping")
            except Exception as exc:
                failure = exc
                result = {"status": "failed", "reason_code": type(exc).__name__}
            self.command_queue.complete(command["command_id"], result)
            completed_any = True
            if failure is not None:
                self._recover_safely(failure)
        if completed_any:
            self._publish_observation()

    def _recover_safely(self, exc: Exception) -> None:
        """Keep diagnostic failures outside the command/event authority path."""
        try:
            self._recover(exc)
        except Exception:
            pass

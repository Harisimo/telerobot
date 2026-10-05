"""Tk-free application wrapper for the browser supervisor and HTTPS API."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .headless_browser_supervisor import HeadlessBrowserSupervisor
from .supervisor_api import SupervisorAPIServer


class HeadlessBrowserApplication:
    """Own exactly one supervisor owner loop and one management API server."""

    def __init__(
        self,
        supervisor: HeadlessBrowserSupervisor,
        *,
        api_factory: Callable[..., object] = SupervisorAPIServer,
        host: str = "127.0.0.1",
        port: int = 0,
        command_token: str | None = None,
        ssl_context: object | None = None,
        public_base_url: str | None = None,
        asset_dir: str | Path | None = None,
        secure_cookie: bool = False,
        authentication_required: bool = True,
        camera_preview_provider: Callable[[str], bytes | None] | None = None,
        calibration_export_provider: Callable[[], Mapping | None] | None = None,
        trace_file_provider: Callable[[str], object] | None = None,
        request_activity: Callable[[], None] | None = None,
        startup_status_provider: Callable[[], Mapping] | None = None,
        join_timeout: float = 5.0,
    ) -> None:
        if not isinstance(supervisor, HeadlessBrowserSupervisor):
            raise TypeError("supervisor must be a HeadlessBrowserSupervisor")
        if not callable(api_factory):
            raise TypeError("api_factory must be callable")
        if camera_preview_provider is not None and not callable(
            camera_preview_provider
        ):
            raise TypeError("camera_preview_provider must be callable")
        if trace_file_provider is not None and not callable(trace_file_provider):
            raise TypeError("trace_file_provider must be callable")
        self.supervisor = supervisor
        self._join_timeout = float(join_timeout)
        self._lock = threading.RLock()
        self._started = False
        supported_reads = {"snapshot", "logs", "logs.ai"}
        if self._is_public_http_url(public_base_url):
            supported_reads.update({"remote-link", "webxr-link"})
        if camera_preview_provider is not None:
            supported_reads.add("camera-previews")
        if calibration_export_provider is not None:
            supported_reads.add("calibration-export")
        supervisor.configure_read_capabilities(supported_reads)
        self.api = api_factory(
            supervisor.host.state_store,
            log_buffer=supervisor.host.log_buffer,
            ai_log_buffer=supervisor.host.ai_log_buffer,
            host=host,
            port=port,
            command_token=command_token,
            command_dispatch=supervisor.dispatch_command,
            camera_preview_provider=camera_preview_provider,
            calibration_export_provider=calibration_export_provider,
            trace_file_provider=trace_file_provider,
            request_activity=request_activity,
            startup_status_provider=startup_status_provider,
            secure_cookie=secure_cookie,
            authentication_required=authentication_required,
            ssl_context=ssl_context,
            public_base_url=public_base_url,
            asset_dir=asset_dir,
        )

    @staticmethod
    def _is_public_http_url(value: str | None) -> bool:
        if not isinstance(value, str) or not value.strip():
            return False
        try:
            parsed = urlsplit(value)
        except ValueError:
            return False
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)

    @property
    def started(self) -> bool:
        with self._lock:
            return self._started

    @property
    def address(self) -> tuple[str, int] | None:
        with self._lock:
            return self.api.address if self._started else None

    def start(self) -> tuple[str, int]:
        """Start the sole owner before exposing its command API."""
        with self._lock:
            if self._started:
                return self.api.address
            if self.supervisor.start() is not True:
                raise RuntimeError("Headless supervisor owner is already running")
            try:
                address = self.api.start()
            except Exception:
                try:
                    self.api.stop()
                finally:
                    self.supervisor.stop()
                    self.supervisor.join(self._join_timeout)
                raise
            self._started = True
            return address

    def stop(self) -> bool:
        """Close command admission, then stop and join the sole owner loop."""
        with self._lock:
            if not self._started:
                return False
            lifecycle = self.supervisor.backend.lifecycle.snapshot()
            if lifecycle.get("status") != "idle":
                raise RuntimeError(
                    "Cannot stop the headless application while the backend is active"
                )
            self._started = False
            failure = None
            try:
                self.api.stop()
            except Exception as exc:  # finish owner cleanup before propagating
                failure = exc
            try:
                self.supervisor.stop()
            finally:
                self.supervisor.join(self._join_timeout)
            if failure is not None:
                raise failure
            return True

    def shutdown(self, timeout: float = 30.0) -> bool:
        """Stop an active backend cleanly, then close API and owner resources."""
        with self._lock:
            if not self._started:
                return False
        lifecycle = self.supervisor.backend.lifecycle
        if lifecycle.snapshot().get("status") != "idle":
            response = self.dispatch_command(
                "stop",
                {"command_id": f"shutdown-{uuid.uuid4().hex}", "payload": {}},
            )
            if response.get("status") not in {"accepted", "succeeded"}:
                raise RuntimeError(
                    f"Backend shutdown was rejected: {response.get('reason_code', 'unknown')}"
                )
            # The queued Stop consumes the cancellation latch on the
            # supervisor owner thread. Waiting for that transition keeps a
            # launch callback from attaching a process after shutdown has
            # already forced the lifecycle back to idle.
            deadline = time.monotonic() + max(0.0, float(timeout))
            while lifecycle.snapshot().get("status") != "idle":
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for backend shutdown")
                time.sleep(0.05)
        return self.stop()

    def snapshot(self) -> dict[str, Any]:
        return self.supervisor.host.snapshot()

    def logs(self, *, after: int = 0, limit: int = 200) -> dict[str, Any]:
        return self.supervisor.host.log_buffer.read(after=after, limit=limit)

    def ai_logs(self, *, after: int = 0, limit: int = 200) -> dict[str, Any]:
        return self.supervisor.host.ai_log_buffer.read(after=after, limit=limit)

    def dispatch_command(
        self, action: str, envelope: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self.supervisor.dispatch_command(action, envelope)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, _type, _value, _traceback):
        self.shutdown()

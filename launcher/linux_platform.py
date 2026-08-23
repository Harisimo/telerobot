"""Native Linux dummy/no-camera composition for the browser supervisor."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from .launcher_settings import LauncherSettings
    from .linux_backend_process import LinuxBackendProcess
    from .linux_settings_repository import LinuxLauncherSettingsRepository
    from .supervisor_runtime import BackendLifecycle, ShutdownRequest
except ImportError:  # pragma: no cover - direct imports from launcher/.
    from launcher_settings import LauncherSettings
    from linux_backend_process import LinuxBackendProcess
    from linux_settings_repository import LinuxLauncherSettingsRepository
    from supervisor_runtime import BackendLifecycle, ShutdownRequest


class HeadlessLinuxPlatform:
    """Own a native backend while hardware modes remain explicitly gated."""

    _STAGE_MESSAGES = {
        "config": "Saving native Linux launch settings",
        "backend": "Starting WebXR and teleoperation services",
    }

    def __init__(
        self,
        *,
        root_dir: str | Path,
        runtime_dir: str | Path,
        config_path: str | Path,
        python_executable: str | Path,
        lifecycle: BackendLifecycle,
        event_sink: Callable[[Mapping[str, Any]], None],
        log: Callable[[str], None],
        settings_repository: LinuxLauncherSettingsRepository,
        public_host: str | None = None,
        library_dirs: Sequence[str | Path] = (),
        backend_owner_factory: Callable[..., object] = LinuxBackendProcess,
        backend_owner_kwargs: Mapping[str, Any] | None = None,
        preflight: Callable[[LauncherSettings], object] | None = None,
    ) -> None:
        if not isinstance(lifecycle, BackendLifecycle):
            raise TypeError("lifecycle must be a BackendLifecycle")
        if not isinstance(settings_repository, LinuxLauncherSettingsRepository):
            raise TypeError(
                "settings_repository must be LinuxLauncherSettingsRepository"
            )
        if not all(callable(value) for value in (event_sink, log, backend_owner_factory)):
            raise TypeError("Linux platform callbacks must be callable")
        if preflight is not None and not callable(preflight):
            raise TypeError("preflight must be callable")
        self.lifecycle = lifecycle
        self.log = log
        self.settings_repository = settings_repository
        self._preflight = preflight
        self._lock = threading.RLock()
        self._status_lock = threading.RLock()
        self._launch_status = "idle"
        self._launch_stage = "idle"
        kwargs = dict(backend_owner_kwargs or {})
        reserved = {
            "root_dir",
            "runtime_dir",
            "config_path",
            "python_executable",
            "lifecycle",
            "emit_event",
            "public_host",
            "library_dirs",
        }
        overlap = reserved.intersection(kwargs)
        if overlap:
            raise ValueError(
                "backend_owner_kwargs cannot replace platform ownership: "
                + ", ".join(sorted(overlap))
            )
        self.backend_process = backend_owner_factory(
            root_dir=root_dir,
            runtime_dir=runtime_dir,
            config_path=config_path,
            python_executable=python_executable,
            lifecycle=lifecycle,
            emit_event=lambda event: self._relay_event(event_sink, event),
            public_host=public_host,
            library_dirs=library_dirs,
            **kwargs,
        )
        if getattr(self.backend_process, "lifecycle", None) is not lifecycle:
            raise ValueError("backend process must share the platform lifecycle")

    def launch_snapshot(self) -> dict[str, str]:
        with self._status_lock:
            return {
                "status": self._launch_status,
                "stage": self._launch_stage,
                "message": self._STAGE_MESSAGES.get(self._launch_stage, ""),
            }

    def launch_server(
        self,
        settings: LauncherSettings,
        cancel_event: object,
        payload: Mapping[str, Any],
        assignments: Sequence[Mapping[str, object]],
    ) -> bool:
        if not isinstance(settings, LauncherSettings):
            raise TypeError("settings must be a LauncherSettings value")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        if not callable(getattr(cancel_event, "is_set", None)):
            raise TypeError("cancel_event must provide is_set")
        with self._lock:
            if not settings.dummy_mode or not settings.no_cameras_mode:
                self._set_status("failed", "idle")
                self.log(
                    "Native Linux hardware mode is not enabled yet; use Dummy Mode "
                    "with No Cameras for this foundation checkpoint.\n"
                )
                return False
            if assignments:
                raise ValueError(
                    "Linux dummy/no-camera launch accepts no camera assignments"
                )
            if cancel_event.is_set():
                self._set_status("cancelled", "idle")
                return False
            try:
                if self._preflight is not None:
                    report = self._preflight(settings)
                    if getattr(report, "ready", None) is not True:
                        for issue in getattr(report, "errors", ()):
                            self.log(f"Linux readiness: {issue.message} {issue.remedy}\n")
                        self._set_status("failed", "idle")
                        return False
                self._set_status("starting", "config")
                self.settings_repository.write_backend_config(
                    settings, detected_port="dummy", cameras=()
                )
                if cancel_event.is_set():
                    self._set_status("cancelled", "idle")
                    return False
                self._set_status("starting", "backend")
                self.backend_process.start(
                    settings=settings,
                    detected_port="dummy",
                    inference_only=False,
                )
                if not self.lifecycle.snapshot()["process_attached"]:
                    raise RuntimeError(
                        "Backend start returned without attaching a process"
                    )
            except Exception:
                self._set_status("failed", self._launch_stage)
                raise
            self._set_status("started", "backend")
            return True

    def stop_server(self, request: ShutdownRequest) -> object:
        if not isinstance(request, ShutdownRequest):
            raise TypeError("request must be a ShutdownRequest")
        self._set_status("stopping", "backend")
        return self.backend_process.begin_shutdown(request)

    def _set_status(self, status: str, stage: str) -> None:
        with self._status_lock:
            changed = status != self._launch_status or stage != self._launch_stage
            self._launch_status = status
            self._launch_stage = stage
        if changed and status == "starting":
            message = self._STAGE_MESSAGES.get(stage)
            if message:
                self.log(f"{message}…\n")

    def _relay_event(
        self,
        event_sink: Callable[[Mapping[str, Any]], None],
        event: Mapping[str, Any],
    ) -> None:
        copied = dict(event)
        if copied.get("type") == "shutdown_finished":
            self._set_status("idle", "idle")
        event_sink(copied)

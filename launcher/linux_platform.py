"""Native Linux hardware composition for the browser supervisor."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .launcher_settings import LauncherSettings
from .launcher_options import CAMERA_ROLE_PRESETS
from .linux_backend_process import LinuxBackendProcess
from .linux_config_writer import LinuxConfiguredCamera
from .linux_device_roles import LinuxDeviceRoleStore
from .linux_devices import (
    LinuxDeviceSelectionError,
    select_camera_candidate,
    select_serial_candidate,
)
from .linux_host_probe import LinuxDeviceInventory
from .linux_settings_repository import LinuxLauncherSettingsRepository
from .supervisor_runtime import BackendLifecycle, ShutdownRequest


class HeadlessLinuxPlatform:
    """Resolve native devices and own one supervised backend child."""

    _STAGE_MESSAGES = {
        "devices": "Checking native Linux devices",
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
        inventory_provider: Callable[[], LinuxDeviceInventory] | None = None,
        role_store: LinuxDeviceRoleStore | None = None,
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
        if inventory_provider is not None and not callable(inventory_provider):
            raise TypeError("inventory_provider must be callable")
        if role_store is not None and not isinstance(
            role_store, LinuxDeviceRoleStore
        ):
            raise TypeError("role_store must be a LinuxDeviceRoleStore")
        self.lifecycle = lifecycle
        self.log = log
        self.settings_repository = settings_repository
        self._preflight = preflight
        self._inventory_provider = inventory_provider
        self._role_store = role_store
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
            if settings.no_cameras_mode and assignments:
                raise ValueError(
                    "Linux no-camera launch accepts no camera assignments"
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
                self._set_status("starting", "devices")
                detected_port, cameras = self._resolve_devices(settings, assignments)
                if cancel_event.is_set():
                    self._set_status("cancelled", "idle")
                    return False
                self._set_status("starting", "config")
                self.settings_repository.write_backend_config(
                    settings, detected_port=detected_port, cameras=cameras
                )
                if cancel_event.is_set():
                    self._set_status("cancelled", "idle")
                    return False
                self._set_status("starting", "backend")
                self.backend_process.start(
                    settings=settings,
                    detected_port=detected_port,
                    inference_only=False,
                )
                if not self.lifecycle.snapshot()["process_attached"]:
                    raise RuntimeError(
                        "Backend start returned without attaching a process"
                    )
            except LinuxDeviceSelectionError:
                self._set_status("failed", self._launch_stage)
                return False
            except Exception:
                self._set_status("failed", self._launch_stage)
                raise
            self._set_status("started", "backend")
            return True

    def _resolve_devices(
        self,
        settings: LauncherSettings,
        assignments: Sequence[Mapping[str, object]],
    ) -> tuple[str, tuple[LinuxConfiguredCamera, ...]]:
        if settings.dummy_mode and settings.no_cameras_mode:
            return "dummy", ()
        if self._inventory_provider is None:
            raise RuntimeError("Native Linux device inventory is unavailable")
        inventory = self._inventory_provider()
        if not isinstance(inventory, LinuxDeviceInventory):
            raise TypeError("inventory_provider must return LinuxDeviceInventory")
        saved = self._role_store.load() if self._role_store is not None else None

        detected_port = "dummy"
        if not settings.dummy_mode:
            serial_key = saved.serial_key if saved is not None else None
            try:
                detected_port = select_serial_candidate(
                    inventory.serial, serial_key
                ).path
            except LinuxDeviceSelectionError as exc:
                self.log(f"Linux robot device is not ready: {exc}.\n")
                raise

        if settings.no_cameras_mode:
            return detected_port, ()

        try:
            width_text, height_text = settings.camera_resolution.lower().split("x", 1)
            width, height = int(width_text), int(height_text)
            fps = int(settings.camera_fps)
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("Linux camera profile is invalid") from exc

        configured = []
        seen_keys: set[str] = set()
        seen_roles: set[str] = set()
        for assignment in assignments:
            key, role = assignment.get("key"), assignment.get("role")
            if (
                not isinstance(key, str)
                or not isinstance(role, str)
                or key in seen_keys
                or role in seen_roles
                or role not in CAMERA_ROLE_PRESETS
                or role == "disabled"
            ):
                raise ValueError("Linux camera assignments are invalid")
            candidate = select_camera_candidate(inventory.cameras, key)
            configured.append(
                LinuxConfiguredCamera(
                    role=role,
                    path=candidate.path,
                    width=width,
                    height=height,
                    fps=fps,
                )
            )
            seen_keys.add(key)
            seen_roles.add(role)
        if not configured:
            raise LinuxDeviceSelectionError(
                "No enabled Linux camera assignment is available"
            )
        return detected_port, tuple(configured)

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

"""Tk-free Windows hardware composition for the browser supervisor."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from .launcher_settings import LauncherSettings
    from .supervisor_runtime import BackendLifecycle, ShutdownRequest
    from .windows_camera_bridge_pipeline import WindowsCameraBridgePipeline
    from .windows_camera_runtime import WindowsCameraRuntime
    from .windows_launch_pipeline import LaunchStatus, WindowsLaunchPipeline
    from .windows_native_camera_setup import WindowsNativeCameraSetup
    from .windows_physical_runtime import WindowsPhysicalRuntime
except ImportError:  # pragma: no cover - direct imports from launcher/.
    from launcher_settings import LauncherSettings
    from supervisor_runtime import BackendLifecycle, ShutdownRequest
    from windows_camera_bridge_pipeline import WindowsCameraBridgePipeline
    from windows_camera_runtime import WindowsCameraRuntime
    from windows_launch_pipeline import LaunchStatus, WindowsLaunchPipeline
    from windows_native_camera_setup import WindowsNativeCameraSetup
    from windows_physical_runtime import WindowsPhysicalRuntime


@dataclass(frozen=True)
class BridgeLaunchDependencies:
    """Explicit OS/network inputs needed by WindowsCameraBridgePipeline."""

    bridge_script: Path
    root_dir: Path
    profile: Callable[[LauncherSettings], tuple[int, int, int, int]]
    saved_vidpid_for_role: Callable[[str], str]
    source_ready: Callable[[dict, int], bool]
    format_health: Callable[[dict, int], str]
    redact: Callable[[object], str]
    process_factory: Callable[..., object]
    urlopen: Callable[..., object]
    token_factory: Callable[[int], str]
    token_path_factory: Callable[[int], Path]
    wall_clock: Callable[[], float]
    sleep: Callable[[float], None]
    executable: str
    creationflags: int
    max_attempts: int
    retry_delay_seconds: float
    before_start: Callable[[], None] = lambda: None


class HeadlessWindowsPlatform:
    """Provide launch/stop callbacks expected by HeadlessBrowserSupervisor.

    The platform owns only composition and plain launch state.  All physical
    operations remain in the extracted services and every OS-facing dependency
    enters through an injected service, callback, path, or factory.
    """

    _BACKEND_RESERVED = frozenset(
        {
            "root_dir",
            "runtime_dir",
            "wsl_venv_path",
            "lifecycle",
            "emit_event",
            "stop_keepalive",
            "stop_camera",
        }
    )
    _STAGE_MESSAGES = {
        "begin": "Preparing server start",
        "scan_usb": "Checking connected USB devices",
        "camera_roles": "Checking camera roles",
        "wsl_keepalive": "Preparing the robot connection",
        "robot_arm": "Connecting the robot arm",
        "physical_cameras": "Starting Windows cameras",
        "camera_validation": "Checking camera streams",
        "settings_saved": "Saving launch settings",
        "calibration": "Checking robot calibration",
        "backend": "Starting WebXR and teleoperation services",
    }

    def __init__(
        self,
        *,
        root_dir: str | Path,
        runtime_dir: str | Path,
        wsl_venv_path: str,
        lifecycle: BackendLifecycle,
        event_sink: Callable[[Mapping[str, Any]], None],
        log: Callable[[str], None],
        abort: Callable[[str], None],
        physical_runtime: WindowsPhysicalRuntime,
        camera_runtime: WindowsCameraRuntime,
        bridge_dependencies: BridgeLaunchDependencies,
        backend_owner_factory: Callable[..., object],
        backend_owner_kwargs: Mapping[str, Any],
        camera_buses: Callable[
            [str, Sequence[Mapping[str, object]]], Sequence[str]
        ],
        require_camera_index: Callable[[Mapping[str, object]], int],
        release_cameras: Callable[[Sequence[str]], object],
        stop_camera_bridges: Callable[[], object],
        validate_cameras: Callable[
            [Sequence[Mapping[str, object]], LauncherSettings], bool
        ],
        stop_helpers: Callable[[], None] = lambda: None,
        bridge_pipeline: WindowsCameraBridgePipeline | None = None,
        native_camera_setup: WindowsNativeCameraSetup | None = None,
    ) -> None:
        callbacks = (
            event_sink,
            log,
            abort,
            backend_owner_factory,
            camera_buses,
            require_camera_index,
            release_cameras,
            stop_camera_bridges,
            validate_cameras,
            stop_helpers,
        )
        if not all(callable(callback) for callback in callbacks):
            raise TypeError("Headless Windows platform dependencies must be callable")
        if not isinstance(lifecycle, BackendLifecycle):
            raise TypeError("lifecycle must be a BackendLifecycle")
        if not isinstance(physical_runtime, WindowsPhysicalRuntime):
            raise TypeError("physical_runtime must be a WindowsPhysicalRuntime")
        if not isinstance(camera_runtime, WindowsCameraRuntime):
            raise TypeError("camera_runtime must be a WindowsCameraRuntime")
        overlap = self._BACKEND_RESERVED.intersection(backend_owner_kwargs)
        if overlap:
            raise ValueError(
                "backend_owner_kwargs cannot replace platform ownership: "
                + ", ".join(sorted(overlap))
            )

        self.root_dir = Path(root_dir).resolve()
        self.runtime_dir = Path(runtime_dir).resolve()
        self.lifecycle = lifecycle
        self.event_sink = event_sink
        self.log = log
        self.abort = abort
        self.physical = physical_runtime
        self.camera_runtime = camera_runtime
        self.bridge_dependencies = bridge_dependencies
        self.bridge_pipeline = bridge_pipeline or WindowsCameraBridgePipeline(
            camera_runtime
        )
        self.native_camera_setup = native_camera_setup or WindowsNativeCameraSetup(
            camera_runtime
        )
        self._camera_buses = camera_buses
        self._require_camera_index = require_camera_index
        self._release_cameras = release_cameras
        self._stop_camera_bridges_callback = stop_camera_bridges
        self._validate_cameras_callback = validate_cameras
        self.detected_cameras: list[dict[str, Any]] = []
        self._settings: LauncherSettings | None = None
        self._cancel_event: object | None = None
        self._assignments: tuple[dict[str, object], ...] = ()
        self._usbipd_output = ""
        self._camera_stopped = True
        self._lock = threading.RLock()
        self._status_lock = threading.RLock()
        self._launch_stage = "idle"
        self._launch_status = "idle"

        backend_kwargs = dict(backend_owner_kwargs)
        self.backend_process = backend_owner_factory(
            root_dir=self.root_dir,
            runtime_dir=self.runtime_dir,
            wsl_venv_path=wsl_venv_path,
            lifecycle=lifecycle,
            emit_event=lambda event: self.event_sink(dict(event)),
            stop_keepalive=self.physical.stop_wsl_keepalive,
            stop_camera=self.stop_camera_bridges,
            stop_helpers=stop_helpers,
            **backend_kwargs,
        )
        if getattr(self.backend_process, "lifecycle", None) is not lifecycle:
            raise ValueError("backend process must share the platform lifecycle")

        self.launch_pipeline = WindowsLaunchPipeline(
            begin_launch=self._begin_launch,
            cancel_requested=self._cancel_requested,
            scan_windows_usb_devices=self._scan_usb,
            prepare_camera_role_selection=self._prepare_roles,
            keep_wsl_alive_for_usbipd=self.physical.keep_wsl_alive_for_usbipd,
            setup_robot_arm=self._setup_robot,
            setup_physical_cameras=self._setup_cameras,
            validate_cameras_before_launch=self._validate_cameras,
            has_detected_cameras=lambda: bool(self.detected_cameras),
            write_runtime_settings=self._write_runtime_settings,
            save_config=self._save_config,
            handle_first_time_calibration=self._calibration_gate,
            start_backend_server=self._start_backend,
            stop_camera_bridge=self.stop_camera_bridges,
            abort_launch=self.abort,
            stage_changed=self._set_launch_stage,
        )

    def launch_snapshot(self) -> dict[str, str]:
        """Return live startup progress without waiting for the launch lock."""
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
        """Run one complete physical start for HeadlessBrowserSupervisor."""
        if not isinstance(settings, LauncherSettings):
            raise TypeError("settings must be a LauncherSettings value")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        if not callable(getattr(cancel_event, "is_set", None)):
            raise TypeError("cancel_event must provide is_set")
        with self._lock:
            self._settings = settings
            self._cancel_event = cancel_event
            self._assignments = tuple(dict(item) for item in assignments)
            self._camera_stopped = False
            try:
                result = self.launch_pipeline.launch(settings)
            except Exception:
                with self._status_lock:
                    self._launch_status = "failed"
                self._cleanup_pre_backend()
                raise
            finally:
                self._cancel_event = None
        with self._status_lock:
            self._launch_status = result.status.value
            self._launch_stage = result.stage
        if result.status is not LaunchStatus.STARTED:
            self._cleanup_pre_backend()
            if result.status is LaunchStatus.CANCELLED:
                self.log("Server start cancelled. Hardware startup has stopped.\n")
        return result.status is LaunchStatus.STARTED

    def stop_server(self, request: ShutdownRequest) -> object:
        """Begin lifecycle-captured backend/camera/WSL shutdown."""
        if not isinstance(request, ShutdownRequest):
            raise TypeError("request must be a ShutdownRequest")
        return self.backend_process.begin_shutdown(request)

    def stop_camera_bridges(self) -> object:
        """Stop bridges and clear the plain detected-camera projection."""
        if self._camera_stopped and not self.detected_cameras:
            self.detected_cameras.clear()
            return None
        self._camera_stopped = True
        try:
            return self._stop_camera_bridges_callback()
        finally:
            self.detected_cameras.clear()

    def _begin_launch(self) -> bool:
        snapshot = self.lifecycle.snapshot()
        if snapshot["status"] != "starting" or snapshot["process_attached"]:
            return False
        self.physical.detected_port = "/dev/ttyACM0"
        self.detected_cameras.clear()
        self.log("\n⏳ Starting server…\n")
        return True

    def _cancel_requested(self) -> bool:
        event = self._cancel_event
        return bool(event is not None and event.is_set())

    def _set_launch_stage(self, stage: str) -> None:
        with self._status_lock:
            changed = stage != self._launch_stage or self._launch_status != "starting"
            self._launch_stage = stage
            self._launch_status = "starting"
        if changed:
            message = self._STAGE_MESSAGES.get(stage)
            if message:
                self.log(f"⏳ {message}…\n")

    def _scan_usb(self) -> str:
        self._usbipd_output = self.physical.scan_windows_usb_devices()
        return self._usbipd_output

    def _prepare_roles(self, _usbipd_output: str) -> bool:
        assert self._settings is not None
        return self._settings.no_cameras_mode or bool(self._assignments)

    def _setup_robot(self, usbipd_output: str) -> bool:
        assert self._settings is not None
        return self.physical.setup_robot_arm(usbipd_output, self._settings)

    def _setup_cameras(self, usbipd_output: str) -> bool:
        assert self._settings is not None
        buses = self._camera_buses(usbipd_output, self._assignments)
        result = self.native_camera_setup.setup(
            self._settings,
            assignments=self._assignments,
            camera_buses=buses,
            roles_prompted=bool(self._assignments),
            explicit_role_indexes=True,
            require_index=self._require_camera_index,
            release_cameras=self._release_cameras,
            start_bridges=self._start_bridges,
            stop_bridges=self.stop_camera_bridges,
            log=self.log,
            abort=self.abort,
        )
        self.detected_cameras = [dict(camera) for camera in result.detected_cameras]
        return result.ready

    def _start_bridges(
        self, role_indices: Sequence[tuple[str, int]]
    ) -> Mapping[str, str]:
        assert self._settings is not None
        deps = self.bridge_dependencies
        deps.before_start()
        return self.bridge_pipeline.start(
            role_indices,
            bridge_script=Path(deps.bridge_script),
            root_dir=Path(deps.root_dir),
            profile=deps.profile(self._settings),
            saved_vidpid_for_role=deps.saved_vidpid_for_role,
            source_ready=deps.source_ready,
            format_health=deps.format_health,
            redact=deps.redact,
            log=self.log,
            stop_event=self._cancel_event,
            process_factory=deps.process_factory,
            urlopen=deps.urlopen,
            token_factory=deps.token_factory,
            token_path_factory=deps.token_path_factory,
            wall_clock=deps.wall_clock,
            sleep=deps.sleep,
            executable=deps.executable,
            creationflags=deps.creationflags,
            max_attempts=deps.max_attempts,
            retry_delay_seconds=deps.retry_delay_seconds,
        )

    def _validate_cameras(self) -> bool:
        assert self._settings is not None
        if self._settings.no_cameras_mode:
            return True
        return bool(
            self._validate_cameras_callback(self.detected_cameras, self._settings)
        )

    def _write_runtime_settings(self) -> None:
        assert self._settings is not None
        self.physical.write_runtime_settings(self._settings, quiet=True)

    def _save_config(self) -> None:
        assert self._settings is not None
        self.physical.save_config(self._settings, self.detected_cameras)

    def _calibration_gate(self) -> bool:
        assert self._settings is not None
        return self.physical.handle_first_time_calibration_if_needed(
            self._settings, self.abort
        )

    def _start_backend(self, settings: LauncherSettings) -> None:
        self.backend_process.start(
            settings=settings,
            detected_port=self.physical.detected_port,
            inference_only=False,
        )
        if not self.lifecycle.snapshot()["process_attached"]:
            raise RuntimeError("Backend start returned without attaching a process")

    def _cleanup_pre_backend(self) -> None:
        try:
            self.stop_camera_bridges()
        finally:
            self.physical.stop_wsl_keepalive()

"""Tk-free orchestration of the Windows hardware launch sequence.

The concrete USB, camera, calibration, and backend operations remain injected
because they are platform/hardware specific.  This module owns the *order* of
those operations and the cancellation boundaries used by the browser
starts.  Keeping that order in one small service is a prerequisite for a
browser supervisor which does not need to construct a hidden Tk application.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .launcher_settings import LauncherSettings


class LaunchStatus(str, Enum):
    """Terminal result of one physical server launch attempt."""

    STARTED = "started"
    CANCELLED = "cancelled"
    FAILED = "failed"
    CALIBRATION_REQUIRED = "calibration_required"


@dataclass(frozen=True)
class LaunchResult:
    """Plain launch outcome suitable for a supervisor command response."""

    status: LaunchStatus
    stage: str

    @property
    def started(self) -> bool:
        return self.status is LaunchStatus.STARTED


class WindowsLaunchPipeline:
    """Run the established Windows launch stages with explicit cancellation.

    The callbacks intentionally match existing launcher operations rather than
    duplicating USBIPD, camera bridge, or calibration code.  ``cancel_requested``
    must perform the normal cancellation cleanup itself and return whether a
    stop was observed; this preserves the current safe shutdown ownership.
    """

    _CAMERA_ROLE_ABORT = (
        "Camera roles must be assigned in the Web Dashboard before launching "
        "the server."
    )
    _ARM_ABORT = (
        "❌ Robot arm was not attached or no ttyACM/ttyUSB port was detected. "
        "Server launch aborted."
    )
    _NO_CAMERA_ABORT = (
        "No usable camera was detected. Connect a camera and try again, "
        "or enable No Cameras Mode if you want to run without cameras."
    )

    def __init__(
        self,
        *,
        begin_launch: Callable[[], bool],
        cancel_requested: Callable[[], bool],
        scan_windows_usb_devices: Callable[[], str],
        prepare_camera_role_selection: Callable[[str], bool],
        keep_wsl_alive_for_usbipd: Callable[[], None],
        setup_robot_arm: Callable[[str], bool],
        setup_physical_cameras: Callable[[str], bool],
        validate_cameras_before_launch: Callable[[], bool],
        has_detected_cameras: Callable[[], bool],
        write_runtime_settings: Callable[[], None],
        save_config: Callable[[], None],
        handle_first_time_calibration: Callable[[], bool],
        start_backend_server: Callable[[LauncherSettings], None],
        stop_camera_bridge: Callable[[], None],
        abort_launch: Callable[[str], None],
        stage_changed: Callable[[str], None] = lambda _stage: None,
    ):
        dependencies = (
            begin_launch,
            cancel_requested,
            scan_windows_usb_devices,
            prepare_camera_role_selection,
            keep_wsl_alive_for_usbipd,
            setup_robot_arm,
            setup_physical_cameras,
            validate_cameras_before_launch,
            has_detected_cameras,
            write_runtime_settings,
            save_config,
            handle_first_time_calibration,
            start_backend_server,
            stop_camera_bridge,
            abort_launch,
            stage_changed,
        )
        if not all(callable(callback) for callback in dependencies):
            raise TypeError("Windows launch pipeline dependencies must be callable")
        self._begin_launch = begin_launch
        self._cancel_requested = cancel_requested
        self._scan_windows_usb_devices = scan_windows_usb_devices
        self._prepare_camera_role_selection = prepare_camera_role_selection
        self._keep_wsl_alive_for_usbipd = keep_wsl_alive_for_usbipd
        self._setup_robot_arm = setup_robot_arm
        self._setup_physical_cameras = setup_physical_cameras
        self._validate_cameras_before_launch = validate_cameras_before_launch
        self._has_detected_cameras = has_detected_cameras
        self._write_runtime_settings = write_runtime_settings
        self._save_config = save_config
        self._handle_first_time_calibration = handle_first_time_calibration
        self._start_backend_server = start_backend_server
        self._stop_camera_bridge = stop_camera_bridge
        self._abort_launch = abort_launch
        self._stage_changed = stage_changed

    def launch(
        self, settings: LauncherSettings | Callable[[], LauncherSettings]
    ) -> LaunchResult:
        """Run one launch with the established safe stage ordering."""
        if not isinstance(settings, LauncherSettings) and not callable(settings):
            raise TypeError("settings must be LauncherSettings or a settings provider")
        self._stage("begin")
        if not self._begin_launch():
            return LaunchResult(LaunchStatus.FAILED, "begin")
        if self._cancelled("begin"):
            return LaunchResult(LaunchStatus.CANCELLED, "begin")

        resolved_settings = self._resolve_settings(settings)
        # Dummy + no-cameras mode has no robot or camera USB devices to
        # enumerate.  Keep the camera workflow intact for dummy runs that
        # still use cameras, and leave all normal hardware paths unchanged.
        skip_robot_usb = resolved_settings.dummy_mode and resolved_settings.no_cameras_mode
        usbipd_out = ""
        if not skip_robot_usb:
            self._stage("scan_usb")
            usbipd_out = self._scan_windows_usb_devices()
        if self._cancelled("scan_usb"):
            return LaunchResult(LaunchStatus.CANCELLED, "scan_usb")
        self._stage("camera_roles")
        if not self._prepare_camera_role_selection(usbipd_out):
            self._abort_launch(self._CAMERA_ROLE_ABORT)
            return LaunchResult(LaunchStatus.FAILED, "camera_roles")
        if self._cancelled("camera_roles"):
            return LaunchResult(LaunchStatus.CANCELLED, "camera_roles")

        if not skip_robot_usb:
            self._stage("wsl_keepalive")
            self._keep_wsl_alive_for_usbipd()
            if self._cancelled("wsl_keepalive"):
                return LaunchResult(LaunchStatus.CANCELLED, "wsl_keepalive")
            self._stage("robot_arm")
            if not self._setup_robot_arm(usbipd_out):
                if self._cancelled("robot_arm"):
                    return LaunchResult(LaunchStatus.CANCELLED, "robot_arm")
                self._abort_launch(self._ARM_ABORT)
                return LaunchResult(LaunchStatus.FAILED, "robot_arm")
            if self._cancelled("robot_arm"):
                return LaunchResult(LaunchStatus.CANCELLED, "robot_arm")

        self._stage("physical_cameras")
        if not self._setup_physical_cameras(usbipd_out):
            if self._cancelled("physical_cameras"):
                return LaunchResult(LaunchStatus.CANCELLED, "physical_cameras")
            return LaunchResult(LaunchStatus.FAILED, "physical_cameras")
        if self._cancelled("physical_cameras"):
            return LaunchResult(LaunchStatus.CANCELLED, "physical_cameras")

        self._stage("camera_validation")
        if not self._validate_cameras_before_launch():
            if self._cancelled("camera_validation"):
                return LaunchResult(LaunchStatus.CANCELLED, "camera_validation")
            return LaunchResult(LaunchStatus.FAILED, "camera_validation")
        if self._cancelled("camera_validation"):
            return LaunchResult(LaunchStatus.CANCELLED, "camera_validation")

        if not resolved_settings.no_cameras_mode and not self._has_detected_cameras():
            self._abort_launch(self._NO_CAMERA_ABORT)
            return LaunchResult(LaunchStatus.FAILED, "camera_presence")

        self._stage("settings_saved")
        self._write_runtime_settings()
        self._save_config()
        if self._cancelled("settings_saved"):
            return LaunchResult(LaunchStatus.CANCELLED, "settings_saved")
        self._stage("calibration")
        if self._handle_first_time_calibration():
            return LaunchResult(LaunchStatus.CALIBRATION_REQUIRED, "calibration")
        if self._cancelled("calibration"):
            return LaunchResult(LaunchStatus.CANCELLED, "calibration")

        try:
            self._stage("backend")
            self._start_backend_server(resolved_settings)
        except Exception as exc:
            try:
                self._stop_camera_bridge()
            except Exception:
                pass
            self._abort_launch(f"Backend failed to start: {type(exc).__name__}: {exc}")
            return LaunchResult(LaunchStatus.FAILED, "backend")
        return LaunchResult(LaunchStatus.STARTED, "backend")

    def _cancelled(self, _stage: str) -> bool:
        """Check an owned stop latch at one intentional hardware boundary."""
        return bool(self._cancel_requested())

    def _stage(self, stage: str) -> None:
        self._stage_changed(stage)

    @staticmethod
    def _resolve_settings(
        settings: LauncherSettings | Callable[[], LauncherSettings],
    ) -> LauncherSettings:
        resolved = settings() if callable(settings) else settings
        if not isinstance(resolved, LauncherSettings):
            raise TypeError("settings provider must return LauncherSettings")
        return resolved

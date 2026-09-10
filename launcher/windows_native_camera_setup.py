"""Tk-free orchestration for the Windows-native camera setup branch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

from .launcher_settings import LauncherSettings
from .windows_camera_runtime import WindowsCameraRuntime


@dataclass(frozen=True)
class WindowsNativeCameraSetupResult:
    ready: bool
    detected_cameras: tuple[dict, ...] = ()


class WindowsNativeCameraSetup:
    """Resolve roles, start bridges, and project only successfully ready cameras."""

    def __init__(self, runtime: WindowsCameraRuntime) -> None:
        self.runtime = runtime

    def setup(
        self,
        settings: LauncherSettings,
        *,
        assignments: Sequence[Mapping[str, object]],
        camera_buses: Sequence[str],
        roles_prompted: bool,
        explicit_role_indexes: bool,
        require_index: Callable[[Mapping[str, object]], int],
        release_cameras: Callable[[Sequence[str]], object],
        start_bridges: Callable[[Sequence[tuple[str, int]]], Mapping[str, str]],
        stop_bridges: Callable[[], object],
        log: Callable[[str], None],
        abort: Callable[[str], object],
    ) -> WindowsNativeCameraSetupResult:
        if not isinstance(settings, LauncherSettings):
            raise TypeError("settings must be a LauncherSettings value")
        if settings.no_cameras_mode:
            log(
                ">> No Cameras Mode Active: Bypassing physical Camera connection.\n"
            )
            return WindowsNativeCameraSetupResult(True)

        log("✅ Windows Native Camera Service Active: cameras remain on Windows.\n")
        if camera_buses:
            log(">> Preparing selected cameras for Windows-native capture...\n")
            release_cameras(camera_buses)

        role_indices = self._role_indices(
            assignments,
            roles_prompted=roles_prompted,
            explicit_role_indexes=explicit_role_indexes,
            require_index=require_index,
            abort=abort,
        )
        if role_indices is None:
            return WindowsNativeCameraSetupResult(False)

        urls = dict(start_bridges(role_indices))
        width = self.runtime.last_width
        height = self.runtime.last_height
        fps = self.runtime.last_fps
        expected_roles = {role for role, _index in role_indices}
        missing_roles = sorted(expected_roles.difference(urls))
        unexpected_roles = sorted(set(urls).difference(expected_roles))

        if unexpected_roles:
            stop_bridges()
            missing_detail = (
                f" Missing roles: {', '.join(missing_roles)}."
                if missing_roles
                else ""
            )
            unexpected_detail = (
                f" Unexpected roles: {', '.join(unexpected_roles)}."
                if unexpected_roles
                else ""
            )
            abort(
                "❌ Windows-native camera startup was incomplete; all camera "
                f"services were stopped.{missing_detail}{unexpected_detail} "
                "Server launch aborted."
            )
            return WindowsNativeCameraSetupResult(False)

        if not urls:
            stop_bridges()
            abort(
                "❌ Windows-native cameras did not provide live frames. "
                "Check their connection or close other camera apps, then try again. "
                "Server launch aborted."
            )
            return WindowsNativeCameraSetupResult(False)

        if missing_roles:
            stop_bridges()
            abort(
                "❌ Windows-native camera startup could not start all assigned "
                f"cameras. Missing roles: {', '.join(missing_roles)}. "
                "Reconnect or reassign the missing camera, then try again. "
                "Server launch aborted."
            )
            return WindowsNativeCameraSetupResult(False)

        cameras = tuple(
            {
                "name": role,
                "index": url,
                "width": width,
                "height": height,
                "fps": fps,
                "fourcc": "MJPG",
                "backend": "ANY",
                "usb_name": "Windows Native Camera Service",
            }
            for role, url in urls.items()
        )
        log(
            f"✅ Windows-native cameras ready: {', '.join(urls)} "
            f"({width}x{height}@{fps}).\n"
        )
        return WindowsNativeCameraSetupResult(True, cameras)

    @staticmethod
    def _role_indices(
        assignments: Sequence[Mapping[str, object]],
        *,
        roles_prompted: bool,
        explicit_role_indexes: bool,
        require_index: Callable[[Mapping[str, object]], int],
        abort: Callable[[str], object],
    ) -> list[tuple[str, int]] | None:
        if not roles_prompted:
            return [("workspace", 0)]

        enabled = [item for item in assignments if item.get("role") != "disabled"]
        if not enabled:
            abort(
                "❌ No enabled camera role was selected for Windows-native "
                "capture. Server launch aborted."
            )
            return None
        if explicit_role_indexes:
            try:
                return [
                    (str(item.get("role", "workspace")), require_index(item))
                    for item in enabled
                ]
            except ValueError:
                abort(
                    "Browser camera roles are missing an explicit Windows camera "
                    "index. Scan and save camera roles again before launch."
                )
                return None
        return [
            (str(item.get("role", "workspace")), index)
            for index, item in enumerate(assignments)
            if item.get("role") != "disabled"
        ]

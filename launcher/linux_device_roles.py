"""Pure, stable Linux serial and camera role selection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml

try:
    from .launcher_options import CAMERA_ROLE_PRESETS
    from .linux_config_writer import LinuxConfiguredCamera
    from .linux_devices import (
        LinuxCameraCandidate,
        LinuxSerialCandidate,
        MissingLinuxDeviceError,
        select_camera_candidate,
        select_serial_candidate,
    )
    from .linux_host_probe import LinuxDeviceInventory
except ImportError:  # pragma: no cover - direct imports from launcher/.
    from launcher_options import CAMERA_ROLE_PRESETS
    from linux_config_writer import LinuxConfiguredCamera
    from linux_devices import (
        LinuxCameraCandidate,
        LinuxSerialCandidate,
        MissingLinuxDeviceError,
        select_camera_candidate,
        select_serial_candidate,
    )
    from linux_host_probe import LinuxDeviceInventory


_ROLE_VERSION = 1
_ENABLED_ROLES = frozenset(CAMERA_ROLE_PRESETS) - {"disabled"}


@dataclass(frozen=True)
class LinuxDeviceRoleSelection:
    serial_key: str | None
    camera_roles: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class LinuxResolvedRoleSelection:
    serial: LinuxSerialCandidate | None
    cameras: tuple[LinuxConfiguredCamera, ...]


def build_linux_role_selection(
    *,
    serial_key: str | None,
    assignments: Sequence[Mapping[str, object]],
    available_cameras: Sequence[LinuxCameraCandidate],
) -> LinuxDeviceRoleSelection:
    """Validate one exact dashboard assignment against one inventory snapshot."""
    if serial_key is not None and (
        not isinstance(serial_key, str) or not serial_key.strip()
    ):
        raise ValueError("serial_key must be a non-empty string or None")
    candidates = {candidate.key: candidate for candidate in available_cameras}
    requested = {}
    for item in assignments:
        if not isinstance(item, Mapping):
            raise ValueError("camera assignments must be mappings")
        key, role = item.get("key"), item.get("role")
        if not isinstance(key, str) or key in requested:
            raise ValueError("camera assignment keys must be unique strings")
        if role not in CAMERA_ROLE_PRESETS:
            raise ValueError("camera assignment role is unsupported")
        requested[key] = role
    if set(requested) != set(candidates):
        raise ValueError("camera assignments do not match the current inventory")
    enabled = [(role, key) for key, role in requested.items() if role != "disabled"]
    if not enabled:
        raise ValueError("at least one camera role must be enabled")
    roles = [role for role, _key in enabled]
    if len(roles) != len(set(roles)):
        raise ValueError("enabled camera roles must be unique")
    if len(enabled) > 8:
        raise ValueError("at most eight camera roles may be enabled")
    return LinuxDeviceRoleSelection(
        serial_key=serial_key,
        camera_roles=tuple(sorted(enabled)),
    )


def resolve_linux_role_selection(
    selection: LinuxDeviceRoleSelection,
    inventory: LinuxDeviceInventory,
    *,
    require_serial: bool,
    require_cameras: bool,
    width: int = 640,
    height: int = 480,
    fps: int = 30,
    fourcc: str = "MJPG",
) -> LinuxResolvedRoleSelection:
    """Resolve saved stable keys against the current enumeration or fail closed."""
    if not isinstance(selection, LinuxDeviceRoleSelection):
        raise TypeError("selection must be LinuxDeviceRoleSelection")
    if not isinstance(inventory, LinuxDeviceInventory):
        raise TypeError("inventory must be LinuxDeviceInventory")
    serial = None
    if require_serial:
        if selection.serial_key is None:
            raise MissingLinuxDeviceError("No saved Linux serial device is selected")
        serial = select_serial_candidate(inventory.serial, selection.serial_key)

    configured = []
    for role, key in selection.camera_roles:
        candidate = select_camera_candidate(inventory.cameras, key)
        configured.append(
            LinuxConfiguredCamera(
                role=role,
                path=candidate.path,
                width=width,
                height=height,
                fps=fps,
                fourcc=fourcc,
            )
        )
    if require_cameras and not configured:
        raise MissingLinuxDeviceError("No saved Linux camera roles are selected")
    return LinuxResolvedRoleSelection(serial=serial, cameras=tuple(configured))


class LinuxDeviceRoleStore:
    """Persist only stable Linux identities; session-number fallbacks stay ephemeral."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> LinuxDeviceRoleSelection | None:
        try:
            document = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, yaml.YAMLError):
            return None
        if not isinstance(document, dict) or document.get("version") != _ROLE_VERSION:
            return None
        serial_key = document.get("serial_key")
        roles = document.get("camera_roles")
        if serial_key is not None and (
            not isinstance(serial_key, str) or not serial_key.strip()
        ):
            return None
        if not isinstance(roles, dict) or len(roles) > 8:
            return None
        camera_roles = []
        for role, key in roles.items():
            if (
                role not in _ENABLED_ROLES
                or not isinstance(key, str)
                or not key.strip()
            ):
                return None
            camera_roles.append((role, key))
        if len({key for _role, key in camera_roles}) != len(camera_roles):
            return None
        return LinuxDeviceRoleSelection(serial_key, tuple(sorted(camera_roles)))

    def save(
        self,
        selection: LinuxDeviceRoleSelection,
        inventory: LinuxDeviceInventory,
    ) -> None:
        resolved = resolve_linux_role_selection(
            selection,
            inventory,
            require_serial=selection.serial_key is not None,
            require_cameras=bool(selection.camera_roles),
        )
        if resolved.serial is not None and not resolved.serial.persistent:
            raise ValueError("A transient serial device number cannot be persisted")
        camera_by_role = {camera.role: camera for camera in resolved.cameras}
        candidates = {candidate.key: candidate for candidate in inventory.cameras}
        for role, key in selection.camera_roles:
            if not candidates[key].persistent or role not in camera_by_role:
                raise ValueError("A transient camera device number cannot be persisted")
        document = {
            "version": _ROLE_VERSION,
            "serial_key": selection.serial_key,
            "camera_roles": {
                role: key for role, key in selection.camera_roles
            },
        }
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            temporary.write_text(
                yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
            )
            temporary.replace(self.path)
        except Exception:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise

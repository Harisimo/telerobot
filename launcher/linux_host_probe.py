"""Read-only native Linux fact collection for preflight evaluation."""

from __future__ import annotations

import glob
import importlib.util
import os
import platform
import shutil
import socket
import ssl
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

try:
    from .linux_devices import (
        LinuxCameraCandidate,
        LinuxDeviceSelectionError,
        LinuxSerialCandidate,
        build_camera_candidates,
        build_serial_candidates,
        select_serial_candidate,
    )
    from .linux_preflight import (
        LINUX_CAMERA_COMMANDS,
        LINUX_REQUIRED_COMMANDS,
        LINUX_REQUIRED_MODULES,
        LINUX_REQUIRED_PORTS,
        LinuxPreflightFacts,
        LinuxPreflightRequirements,
    )
except ImportError:  # pragma: no cover - direct imports from launcher/.
    from linux_devices import (
        LinuxCameraCandidate,
        LinuxDeviceSelectionError,
        LinuxSerialCandidate,
        build_camera_candidates,
        build_serial_candidates,
        select_serial_candidate,
    )
    from linux_preflight import (
        LINUX_CAMERA_COMMANDS,
        LINUX_REQUIRED_COMMANDS,
        LINUX_REQUIRED_MODULES,
        LINUX_REQUIRED_PORTS,
        LinuxPreflightFacts,
        LinuxPreflightRequirements,
    )


@dataclass(frozen=True)
class LinuxDeviceInventory:
    serial: tuple[LinuxSerialCandidate, ...]
    cameras: tuple[LinuxCameraCandidate, ...]


def _symlink_map(directory: str | Path) -> dict[str, str]:
    root = Path(directory)
    try:
        entries = tuple(root.iterdir())
    except OSError:
        return {}
    links = {}
    for entry in entries:
        try:
            if entry.is_symlink():
                links[entry.as_posix()] = os.readlink(entry)
        except OSError:
            continue
    return links


def _character_nodes(pattern: str) -> tuple[str, ...]:
    nodes = []
    for raw_path in glob.glob(pattern):
        path = Path(raw_path)
        try:
            if stat.S_ISCHR(path.stat().st_mode):
                nodes.append(path.as_posix())
        except OSError:
            continue
    return tuple(nodes)


def collect_linux_device_inventory() -> LinuxDeviceInventory:
    """List verified device nodes and stable aliases without opening them."""
    serial_nodes = _character_nodes("/dev/ttyACM*") + _character_nodes(
        "/dev/ttyUSB*"
    )
    video_nodes = _character_nodes("/dev/video*")
    return LinuxDeviceInventory(
        serial=build_serial_candidates(
            _symlink_map("/dev/serial/by-id"), serial_nodes
        ),
        cameras=build_camera_candidates(
            _symlink_map("/dev/v4l/by-id"),
            _symlink_map("/dev/v4l/by-path"),
            video_nodes,
        ),
    )


def _distribution(path: str | Path = "/etc/os-release") -> tuple[str, str]:
    values = {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return "", ""
    for line in lines:
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"\'')
    return values.get("ID", ""), values.get("VERSION_ID", "")


def _port_available(port: int) -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _certificates_valid(cert_path: str | Path, key_path: str | Path) -> bool:
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert_path), str(key_path))
        return True
    except (OSError, ssl.SSLError, ValueError):
        return False


def collect_linux_preflight_facts(
    requirements: LinuxPreflightRequirements,
    *,
    cert_path: str | Path,
    key_path: str | Path,
    selected_serial_key: str | None = None,
    inventory: LinuxDeviceInventory | None = None,
) -> LinuxPreflightFacts:
    """Collect all facts once; evaluation remains pure and independently tested."""
    if not isinstance(requirements, LinuxPreflightRequirements):
        raise TypeError("requirements must be LinuxPreflightRequirements")
    devices = inventory or collect_linux_device_inventory()
    distribution_id, distribution_version = _distribution()
    required_commands = set(LINUX_REQUIRED_COMMANDS) | set(LINUX_CAMERA_COMMANDS)
    commands = {name: shutil.which(name) is not None for name in required_commands}
    modules = {
        name: importlib.util.find_spec(name) is not None
        for name in LINUX_REQUIRED_MODULES
    }
    ports = {port: _port_available(port) for port in LINUX_REQUIRED_PORTS}

    serial_access = False
    if devices.serial:
        try:
            selected = select_serial_candidate(devices.serial, selected_serial_key)
        except LinuxDeviceSelectionError:
            selected = None
        if selected is not None:
            serial_access = os.access(selected.resolved_path, os.R_OK | os.W_OK)
    camera_access = bool(devices.cameras) and all(
        os.access(candidate.resolved_path, os.R_OK | os.W_OK)
        for candidate in devices.cameras
    )

    return LinuxPreflightFacts(
        system=platform.system(),
        distribution_id=distribution_id,
        distribution_version=distribution_version,
        python_version=(sys.version_info.major, sys.version_info.minor, sys.version_info.micro),
        commands=commands,
        modules=modules,
        ports_available=ports,
        certificates_valid=_certificates_valid(cert_path, key_path),
        serial_candidates=devices.serial,
        selected_serial_key=selected_serial_key,
        serial_access=serial_access,
        camera_candidates=devices.cameras,
        camera_access=camera_access,
    )

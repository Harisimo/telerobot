"""Pure readiness evaluation for the planned native Linux launcher.

This module performs no probing itself.  A future Linux entrypoint will collect
read-only facts and pass them to :func:`evaluate_linux_preflight`.  Tests can
therefore exercise every failure path without inspecting the host or ``/dev``.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from collections.abc import Mapping, Sequence


LINUX_REQUIRED_PORTS = (8765, 8770, 8080)
LINUX_REQUIRED_COMMANDS = ("ffmpeg", "openssl")
LINUX_CAMERA_COMMANDS = ("v4l2-ctl",)
LINUX_REQUIRED_MODULES = (
    "aiohttp",
    "aiortc",
    "cv2",
    "lerobot",
    "placo",
    "scservo_sdk",
    "telerobot",
    "yaml",
)


@dataclass(frozen=True)
class LinuxPreflightRequirements:
    """Runtime modes that decide which device checks are required."""

    dummy_mode: bool = False
    no_cameras_mode: bool = False
    dashboard_running: bool = False


@dataclass(frozen=True)
class LinuxPreflightFacts:
    """Read-only facts collected by an outer Linux probe."""

    system: str
    distribution_id: str
    distribution_version: str
    python_version: tuple[int, int, int]
    commands: Mapping[str, bool]
    modules: Mapping[str, bool]
    ports_available: Mapping[int, bool]
    certificates_valid: bool
    serial_candidates: Sequence[object] = ()
    selected_serial_key: str | None = None
    serial_access: bool = False
    camera_candidates: Sequence[object] = ()
    camera_access: bool = False


@dataclass(frozen=True)
class LinuxPreflightIssue:
    severity: str
    code: str
    message: str
    remedy: str


@dataclass(frozen=True)
class LinuxPreflightReport:
    issues: tuple[LinuxPreflightIssue, ...]
    checked_ports: tuple[int, ...]
    checked_commands: tuple[str, ...]
    checked_modules: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not any(issue.severity == "error" for issue in self.issues)

    @property
    def errors(self) -> tuple[LinuxPreflightIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "error")

    @property
    def warnings(self) -> tuple[LinuxPreflightIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "warning")


def _issue(severity: str, code: str, message: str, remedy: str) -> LinuxPreflightIssue:
    return LinuxPreflightIssue(severity, code, message, remedy)


def _normalized_flags(values: Mapping[object, object], label: str) -> Mapping:
    if not isinstance(values, Mapping):
        raise TypeError(f"{label} must be a mapping")
    return MappingProxyType(dict(values))


def evaluate_linux_preflight(
    facts: LinuxPreflightFacts,
    requirements: LinuxPreflightRequirements = LinuxPreflightRequirements(),
) -> LinuxPreflightReport:
    """Return stable actionable issues without changing the machine."""
    if not isinstance(facts, LinuxPreflightFacts):
        raise TypeError("facts must be a LinuxPreflightFacts value")
    if not isinstance(requirements, LinuxPreflightRequirements):
        raise TypeError("requirements must be a LinuxPreflightRequirements value")

    commands = _normalized_flags(facts.commands, "commands")
    modules = _normalized_flags(facts.modules, "modules")
    ports = _normalized_flags(facts.ports_available, "ports_available")
    issues: list[LinuxPreflightIssue] = []

    if facts.system.strip().lower() != "linux":
        issues.append(_issue(
            "error",
            "unsupported_platform",
            "Native Linux mode requires a Linux host.",
            "Run the Windows reference launcher on Windows or use Ubuntu 24.04 for native Linux.",
        ))

    distribution = facts.distribution_id.strip().lower()
    version = facts.distribution_version.strip()
    if distribution != "ubuntu" or not version.startswith("24.04"):
        issues.append(_issue(
            "warning",
            "untested_distribution",
            f"{facts.distribution_id or 'Unknown Linux'} {version or 'unknown'} is not the initial tested target.",
            "Use Ubuntu 24.04 LTS for the first supported native Linux release.",
        ))

    version_tuple = tuple(facts.python_version)
    if len(version_tuple) < 2 or version_tuple[:2] != (3, 12):
        issues.append(_issue(
            "error",
            "unsupported_python",
            "The initial native Linux runtime requires Python 3.12.",
            "Create the TeLeRobot virtual environment with Python 3.12.",
        ))

    required_commands = list(LINUX_REQUIRED_COMMANDS)
    if not requirements.no_cameras_mode:
        required_commands.extend(LINUX_CAMERA_COMMANDS)
    for command in required_commands:
        if commands.get(command) is not True:
            issues.append(_issue(
                "error",
                f"missing_command_{command.replace('-', '_')}",
                f"Required command '{command}' is unavailable.",
                f"Install '{command}' through the supported Linux setup before starting TeLeRobot.",
            ))

    for module in LINUX_REQUIRED_MODULES:
        if modules.get(module) is not True:
            issues.append(_issue(
                "error",
                f"missing_module_{module}",
                f"Required Python module '{module}' is unavailable.",
                "Repair the pinned TeLeRobot Linux virtual environment.",
            ))

    required_ports = tuple(
        port
        for port in LINUX_REQUIRED_PORTS
        if not (requirements.dashboard_running and port == 8770)
    )
    for port in required_ports:
        if ports.get(port) is not True:
            issues.append(_issue(
                "error",
                f"port_{port}_unavailable",
                f"Local port {port} is already in use or cannot be bound.",
                "Stop the conflicting service, then rerun the readiness check.",
            ))

    if facts.certificates_valid is not True:
        issues.append(_issue(
            "error",
            "invalid_certificates",
            "The HTTPS certificate and private key are missing, invalid, or mismatched.",
            "Generate a local certificate covering localhost and the current LAN address.",
        ))

    if not requirements.dummy_mode:
        serial_candidates = tuple(facts.serial_candidates)
        if not serial_candidates:
            issues.append(_issue(
                "error",
                "serial_device_missing",
                "No supported SO-100 serial device is available.",
                "Connect the arm and verify /dev/serial/by-id or /dev/ttyACM*/ttyUSB*.",
            ))
        elif len(serial_candidates) > 1 and not facts.selected_serial_key:
            issues.append(_issue(
                "error",
                "serial_device_ambiguous",
                "Multiple serial devices are available and none is selected.",
                "Select the arm's stable /dev/serial/by-id identity.",
            ))
        if facts.serial_access is not True:
            issues.append(_issue(
                "error",
                "serial_permission_denied",
                "The current user cannot open the selected serial device.",
                "Grant the user the appropriate dialout/udev permission, then sign in again.",
            ))

    if not requirements.no_cameras_mode:
        if not tuple(facts.camera_candidates):
            issues.append(_issue(
                "error",
                "camera_device_missing",
                "No usable V4L2 capture device is available.",
                "Connect a camera and verify /dev/v4l/by-id, /dev/v4l/by-path, or /dev/video*.",
            ))
        if facts.camera_access is not True:
            issues.append(_issue(
                "error",
                "camera_permission_denied",
                "The current user cannot open the available V4L2 camera devices.",
                "Grant the user the appropriate video/udev permission, then sign in again.",
            ))

    return LinuxPreflightReport(
        issues=tuple(issues),
        checked_ports=required_ports,
        checked_commands=tuple(required_commands),
        checked_modules=tuple(LINUX_REQUIRED_MODULES),
    )

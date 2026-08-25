"""Native Linux health projection and bounded maintenance operations."""

from __future__ import annotations

import importlib.util
import ipaddress
import os
import ssl
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .health_service import HealthOperationResult
from .linux_host_probe import LinuxDeviceInventory


class LinuxSystemHealthService:
    """Check and repair only the current native Linux installation."""

    def __init__(
        self,
        *,
        root_dir: str | Path,
        python_executable: str | Path,
        calibration_root: str | Path,
        inventory_provider: Callable[[], LinuxDeviceInventory],
        local_lan_ip: Callable[[], str],
        run_command: Callable[..., Any] = subprocess.run,
        module_available: Callable[[str], bool] | None = None,
    ) -> None:
        if not callable(inventory_provider) or not callable(local_lan_ip):
            raise TypeError("Linux health providers must be callable")
        self.root_dir = Path(root_dir).resolve()
        self.python_executable = str(Path(python_executable).resolve())
        self.calibration_root = Path(calibration_root).expanduser().resolve()
        self._inventory_provider = inventory_provider
        self._local_lan_ip = local_lan_ip
        self._run = run_command
        self._module_available = module_available or (
            lambda name: importlib.util.find_spec(name) is not None
        )
        self.status: dict[str, str] = {}

    def _call(self, argv: list[str], timeout: float):
        return self._run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )

    @staticmethod
    def _ok(result: object) -> bool:
        return getattr(result, "returncode", 1) == 0

    @staticmethod
    def _output(result: object) -> str:
        return (
            (getattr(result, "stdout", "") or "")
            + "\n"
            + (getattr(result, "stderr", "") or "")
        ).strip()

    def _lan_ip(self) -> str:
        try:
            return str(ipaddress.ip_address(self._local_lan_ip()))
        except ValueError:
            return "127.0.0.1"

    def _certificate_status(self) -> str:
        certificate = self.root_dir / "ssl_cert" / "server.crt"
        private_key = self.root_dir / "ssl_cert" / "server.key"
        if not certificate.is_file() or not private_key.is_file():
            return "Missing"
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(certificate), str(private_key))
            current = self._call(
                [
                    "openssl",
                    "x509",
                    "-in",
                    str(certificate),
                    "-noout",
                    "-checkend",
                    "86400",
                ],
                10,
            )
            network = self._call(
                [
                    "openssl", "x509", "-in", str(certificate), "-noout",
                    "-checkip", self._lan_ip(),
                ],
                10,
            )
        except Exception:
            return "Needs rebuild"
        return "Ready" if self._ok(current) and self._ok(network) else "Needs rebuild"

    def _record(self, result: HealthOperationResult) -> HealthOperationResult:
        self.status["Last maintenance"] = result.message
        return result

    def refresh(self) -> dict[str, str]:
        required = (
            self.root_dir / "Setup_TeLeRobot_Linux.sh",
            self.root_dir / "Run_UI_Linux.sh",
            self.root_dir / "install" / "setup_linux.sh",
            self.root_dir / "install" / "requirements-wsl-lock.txt",
        )
        result = {
            "Project Folder": str(self.root_dir),
            "Setup files": (
                "Ready" if all(path.is_file() for path in required) else "Missing files"
            ),
        }
        try:
            modules_ready = all(
                self._module_available(name)
                for name in ("aiohttp", "aiortc", "cv2", "lerobot", "yaml")
            )
        except (ImportError, ModuleNotFoundError, ValueError):
            modules_ready = False
        result["Linux runtime packages"] = (
            "Ready" if modules_ready else "Repair needed"
        )
        try:
            package = self._call(
                [
                    self.python_executable,
                    "-c",
                    "import pathlib,telerobot; print(pathlib.Path(telerobot.__file__).resolve())",
                ],
                15,
            )
            package_path = self._output(package)
            linked = self._ok(package) and str(self.root_dir) in package_path
        except Exception:
            linked = False
        result["Current package install"] = (
            "Linked to this folder" if linked else "Missing or linked elsewhere"
        )
        result["SSL certificates"] = self._certificate_status()
        try:
            calibration_found = any(self.calibration_root.glob("*.json"))
        except OSError:
            calibration_found = False
        result["Calibration"] = "Found" if calibration_found else "Missing"
        try:
            inventory = self._inventory_provider()
        except Exception:
            inventory = LinuxDeviceInventory(serial=(), cameras=())
        result["Robot serial devices"] = str(len(inventory.serial))
        result["V4L2 cameras"] = str(len(inventory.cameras))
        result["Serial permissions"] = (
            "Ready"
            if inventory.serial
            and all(
                os.access(item.resolved_path, os.R_OK | os.W_OK)
                for item in inventory.serial
            )
            else "No accessible serial device"
        )
        result["Camera permissions"] = (
            "Ready"
            if inventory.cameras
            and all(
                os.access(item.resolved_path, os.R_OK | os.W_OK)
                for item in inventory.cameras
            )
            else "No accessible camera"
        )
        self.status = result
        return dict(result)

    def repair_install(self) -> HealthOperationResult:
        try:
            completed = self._call(
                [
                    self.python_executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-deps",
                    "-e",
                    str(self.root_dir),
                ],
                120,
            )
        except Exception as exc:
            return self._record(
                HealthOperationResult(
                    False, f"Project-link repair failed: {type(exc).__name__}: {exc}"
                )
            )
        if not self._ok(completed):
            return self._record(
                HealthOperationResult(
                    False, f"Project-link repair failed: {self._output(completed)}"
                )
            )
        self.refresh()
        return self._record(
            HealthOperationResult(True, "Current native Linux project link repaired.")
        )

    def ensure_certificates(self) -> HealthOperationResult:
        if self._certificate_status() == "Ready":
            return self._record(
                HealthOperationResult(
                    True, "Local certificate already covers the current network."
                )
            )
        directory = self.root_dir / "ssl_cert"
        key_new = directory / "server.key.new"
        certificate_new = directory / "server.crt.new"
        directory.mkdir(parents=True, exist_ok=True)
        sans = f"subjectAltName=DNS:localhost,IP:127.0.0.1,IP:{self._lan_ip()}"
        try:
            completed = self._call(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:4096",
                    "-keyout", str(key_new), "-out", str(certificate_new),
                    "-days", "365", "-nodes", "-subj", "/CN=localhost",
                    "-addext", sans,
                ],
                60,
            )
            if not self._ok(completed):
                raise RuntimeError(self._output(completed))
            key_new.replace(directory / "server.key")
            certificate_new.replace(directory / "server.crt")
            os.chmod(directory / "server.key", 0o600)
            if self._certificate_status() != "Ready":
                raise RuntimeError("generated certificate validation failed")
        except Exception as exc:
            key_new.unlink(missing_ok=True)
            certificate_new.unlink(missing_ok=True)
            return self._record(
                HealthOperationResult(
                    False, f"Certificate rebuild failed: {type(exc).__name__}: {exc}"
                )
            )
        self.refresh()
        return self._record(
            HealthOperationResult(
                True, "Generated a valid local certificate for the current network."
            )
        )

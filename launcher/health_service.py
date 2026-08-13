"""Tk-free, injected system health checks and bounded repair actions."""

from __future__ import annotations

import ipaddress
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class HealthOperationResult:
    succeeded: bool
    message: str


class SystemHealthService:
    """Own health projection and OS work without importing Tk or launcher state."""

    def __init__(
        self,
        *,
        root_dir: str | Path,
        wsl_venv_path: str,
        to_wsl_path: Callable[[str], str],
        firewall_rule_exists: Callable[[str], bool],
        local_lan_ip: Callable[[], str],
        run_command: Callable[..., Any] = subprocess.run,
    ) -> None:
        self.root_dir = Path(root_dir).resolve()
        self._wsl_venv_path = wsl_venv_path
        self._to_wsl_path = to_wsl_path
        self._firewall_rule_exists = firewall_rule_exists
        self._local_lan_ip = local_lan_ip
        self._run = run_command
        self.status: dict[str, str] = {}

    def _call(self, argv: list[str], timeout: float):
        return self._run(argv, capture_output=True, text=True, timeout=timeout)

    @staticmethod
    def _ok(value: object) -> bool:
        return not isinstance(value, Exception) and getattr(value, "returncode", 1) == 0

    @staticmethod
    def _output(value: object) -> str:
        return ((getattr(value, "stdout", "") or "") + "\n" + (getattr(value, "stderr", "") or "")).strip()

    def _project_wsl(self) -> str:
        return self._to_wsl_path(str(self.root_dir))

    def refresh(self) -> dict[str, str]:
        """Run bounded checks and return a replacement status projection."""
        result: dict[str, str] = {"Project Folder": str(self.root_dir)}
        try:
            wsl = self._call(["wsl.exe", "--status"], 8)
        except Exception as exc:
            wsl = exc
        result["WSL"] = "Ready" if self._ok(wsl) else "Problem / not installed"

        try:
            venv = self._call(["wsl.exe", "--", "bash", "-lc", f"test -f {shlex.quote(self._wsl_venv_path + '/bin/activate')}"], 8)
        except Exception:
            venv = None
        result["WSL venv"] = "Found" if self._ok(venv) else "Missing"

        project_wsl = self._project_wsl()
        package_command = (
            f"source {shlex.quote(self._wsl_venv_path + '/bin/activate')} 2>/dev/null && "
            "python3 -c \"import pathlib, telerobot; print(pathlib.Path(telerobot.__file__).resolve())\""
        )
        try:
            package = self._call(["wsl.exe", "--", "bash", "-lc", package_command], 12)
        except Exception:
            package = None
        if not self._ok(package):
            result["Current package install"] = "Missing or broken"
        else:
            package_path = (getattr(package, "stdout", "") or "").strip()
            result["Current package install"] = (
                "Linked to this folder" if project_wsl.lower() in package_path.lower()
                else f"Different folder: {package_path}"
            )

        result["SSL certificates"] = (
            "Found" if (self.root_dir / "ssl_cert" / "server.crt").is_file()
            and (self.root_dir / "ssl_cert" / "server.key").is_file() else "Missing"
        )
        try:
            calibration = self._call([
                "wsl.exe", "--", "bash", "-lc",
                "find ~/.cache/huggingface/lerobot/calibration/robots/so_follower "
                "-maxdepth 1 -type f -name '*.json' -print -quit 2>/dev/null | grep -q .",
            ], 10)
        except Exception:
            calibration = None
        result["Calibration"] = "Found" if self._ok(calibration) else "Missing"
        for port, label in ((8080, "TeLeRobot 8080"), (8765, "TeLeRobot 8765"), (8770, "TeLeRobot Dashboard 8770")):
            result[f"Firewall {port}"] = "OK" if self._firewall_rule_exists(label) else "Missing"

        try:
            usbipd = self._call(["usbipd", "list"], 8)
        except Exception:
            usbipd = None
        if not self._ok(usbipd):
            result["usbipd"] = "Missing or not working"
            result["Robot arm USB"] = "Not checked"
        else:
            output = getattr(usbipd, "stdout", "") or ""
            result["usbipd"] = "Ready"
            result["Robot arm USB"] = "Found" if any("1a86:55d3" in line or "CH34" in line for line in output.splitlines()) else "Not found"
        try:
            serial = self._call(["wsl.exe", "--", "bash", "-lc", "ls /dev/ttyACM* /dev/ttyUSB* 2>/dev/null | head -n 1"], 8)
        except Exception:
            serial = None
        serial_path = (getattr(serial, "stdout", "") or "").strip()
        result["WSL serial port"] = serial_path if self._ok(serial) and serial_path else "Not connected yet"
        self.status = result
        return dict(result)

    def repair_install(self) -> HealthOperationResult:
        project = self._project_wsl()
        command = (
            f"source {shlex.quote(self._wsl_venv_path + '/bin/activate')} && cd "
            f"{shlex.quote(project)} && python3 -m pip install -e . --no-deps"
        )
        try:
            completed = self._call(["wsl.exe", "--", "bash", "-lc", command], 60)
        except Exception as exc:
            return HealthOperationResult(False, f"Repair failed: {type(exc).__name__}: {exc}")
        if self._ok(completed):
            self.refresh()
            return HealthOperationResult(True, "Current folder install repaired successfully.")
        return HealthOperationResult(False, f"Repair failed: {self._output(completed)}")

    def ensure_certificates(self) -> HealthOperationResult:
        try:
            lan_ip = str(ipaddress.ip_address(self._local_lan_ip()))
        except ValueError:
            lan_ip = "127.0.0.1"
        project = self._project_wsl()
        sans = f"DNS:localhost,IP:127.0.0.1,IP:{lan_ip}"
        command = (
            f"cd {shlex.quote(project)} && mkdir -p ssl_cert && "
            "if [ ! -f ssl_cert/server.key ] || [ ! -f ssl_cert/server.crt ] || "
            f"! openssl x509 -in ssl_cert/server.crt -noout -checkip {shlex.quote(lan_ip)} >/dev/null 2>&1; then "
            "openssl req -x509 -newkey rsa:4096 -keyout ssl_cert/server.key.new -out ssl_cert/server.crt.new "
            f"-days 365 -nodes -subj '/CN=localhost' -addext 'subjectAltName={sans}' && "
            "mv ssl_cert/server.key.new ssl_cert/server.key && mv ssl_cert/server.crt.new ssl_cert/server.crt; "
            "echo SSL_GENERATED; else echo SSL_EXISTS; fi"
        )
        try:
            completed = self._call(["wsl.exe", "--", "bash", "-lc", command], 60)
        except Exception as exc:
            return HealthOperationResult(False, f"SSL generation failed: {type(exc).__name__}: {exc}")
        if not self._ok(completed):
            return HealthOperationResult(False, f"SSL generation failed: {self._output(completed)}")
        self.refresh()
        if "SSL_GENERATED" in self._output(completed):
            return HealthOperationResult(True, "Generated new local certificates.")
        return HealthOperationResult(True, "Certificates already exist.")

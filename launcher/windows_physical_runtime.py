"""Tk-free Windows USB, robot, settings, and calibration operations."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .config_writer import config_snapshot_from_settings, save_launcher_config
from .control_bindings import (
    CONTROL_INPUT_IDS,
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from .launcher_options import SETTINGS_SCHEMA_VERSION, normalize_natural_wrist_arc
from .launcher_settings import LauncherSettings
from .path_utils import to_wsl_path
from .usb import (
    _terminate_owned_process,
    attach_usbipd_device_to_wsl,
    ensure_usbipd_buses_shared,
    find_wsl_serial_port,
    is_usbipd_busid,
)


class WindowsPhysicalRuntime:
    """Own non-camera physical launch state without importing Tk.

    Camera bridge creation and validation deliberately remain injected into the
    higher-level launch pipeline.  This service owns only operations whose
    existing Windows commands and timeouts can be preserved independently.
    """

    _CALIBRATION_CHECK = (
        "if find ~/.cache/huggingface/lerobot/calibration "
        "-type f -name '*.json' 2>/dev/null | head -1 | grep -q .; then "
        "echo CALIBRATION_OK; else echo NEEDS_CALIBRATION; fi"
    )

    def __init__(
        self,
        *,
        root_dir: str | Path,
        runtime_dir: str | Path,
        config_path: str | Path,
        runtime_settings_path: str | Path,
        wsl_venv_path: str,
        log: Callable[[str], None],
        process_factory: Callable[..., object] = subprocess.Popen,
        command_runner: Callable[..., object] = subprocess.run,
        sleep: Callable[[float], None] = time.sleep,
        ensure_shared: Callable[..., None] = ensure_usbipd_buses_shared,
        attach_device: Callable[..., tuple[bool, str]] = attach_usbipd_device_to_wsl,
        find_serial_port: Callable[..., str | None] = find_wsl_serial_port,
        busid_validator: Callable[[object], bool] = is_usbipd_busid,
        config_writer: Callable[..., None] = save_launcher_config,
        path_to_wsl: Callable[[object], str] = to_wsl_path,
        cancel_requested: Callable[[], bool] | None = None,
        create_no_window: int | None = None,
        create_new_console: int | None = None,
    ) -> None:
        dependencies = (
            log,
            process_factory,
            command_runner,
            sleep,
            ensure_shared,
            attach_device,
            find_serial_port,
            busid_validator,
            config_writer,
            path_to_wsl,
        )
        if not all(callable(item) for item in dependencies):
            raise TypeError("Windows physical runtime dependencies must be callable")
        if not isinstance(wsl_venv_path, str) or not wsl_venv_path:
            raise ValueError("wsl_venv_path must be a non-empty string")
        self.root_dir = Path(root_dir).resolve()
        self.runtime_dir = Path(runtime_dir).resolve()
        self.config_path = Path(config_path).resolve()
        self.runtime_settings_path = Path(runtime_settings_path).resolve()
        self.wsl_venv_path = wsl_venv_path
        self.log_to_terminal = log
        self._process_factory = process_factory
        self._command_runner = command_runner
        self._sleep = sleep
        self._ensure_shared = ensure_shared
        self._attach_device = attach_device
        self._find_serial_port = find_serial_port
        self._busid_validator = busid_validator
        self._config_writer = config_writer
        self._path_to_wsl = path_to_wsl
        self._cancel_requested = cancel_requested or (lambda: False)
        self._create_no_window = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if create_no_window is None
            else int(create_no_window)
        )
        self._create_new_console = (
            getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            if create_new_console is None
            else int(create_new_console)
        )
        self.use_owned_usb_helpers = True
        self.detected_port = "/dev/ttyACM0"
        self.wsl_keepalive_process: object | None = None

    def set_cancel_requested(self, checker: Callable[[], bool] | None) -> None:
        """Install the current launch cancellation latch for USB helpers."""
        self._cancel_requested = checker or (lambda: False)

    def cancel_requested(self) -> bool:
        return bool(self._cancel_requested())

    def scan_windows_usb_devices(self) -> str:
        """Return raw output from the existing ``usbipd list`` command."""
        self.log_to_terminal(">> Scanning Windows for USB Devices...\n")
        try:
            result = self._command_runner(
                ["usbipd", "list"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=self._create_no_window,
            )
            return result.stdout
        except Exception as exc:
            self.log_to_terminal(f"⚠️ Error running usbipd: {exc}\n")
            return ""

    def keep_wsl_alive_for_usbipd(self) -> None:
        """Keep WSL alive during USB attach using the established command."""
        try:
            existing = self.wsl_keepalive_process
            if existing is not None and existing.poll() is None:
                return
            self.wsl_keepalive_process = self._process_factory(
                ["wsl", "--", "bash", "-lc", "sleep infinity"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=self._create_no_window,
            )
            self._sleep(1.0)
        except Exception as exc:
            self.log_to_terminal(f"⚠️ Warning keeping WSL alive: {exc}\n")

    def stop_wsl_keepalive(self) -> None:
        process = self.wsl_keepalive_process
        if process is None:
            return
        try:
            if process.poll() is None:
                _terminate_owned_process(process)
        except Exception:
            pass
        self.wsl_keepalive_process = None

    def setup_robot_arm(self, usbipd_output: str, settings: LauncherSettings) -> bool:
        """Attach the known SO-101 USB serial device and resolve its WSL port."""
        self._require_settings(settings)
        if settings.dummy_mode:
            self.log_to_terminal(">> Dummy Mode Active: Bypassing physical Arm connection.\n")
            return True
        self.log_to_terminal(">> Setting up Robot Arm...\n")
        try:
            arm_busid = None
            for line in str(usbipd_output).splitlines():
                if "1a86:55d3" in line or "CH34" in line:
                    parts = line.split()
                    if parts and self._busid_validator(parts[0]):
                        arm_busid = parts[0]
                        break
            if not arm_busid:
                self.log_to_terminal("⚠️ WARNING: No robot arm found via usbipd list.\n")
                return False
            self._ensure_shared(self, arm_busid, "Arm")
            attached, attach_text = self._attach_device(
                self, arm_busid, "Arm", attempts=3
            )
            if not attached:
                lines = attach_text.splitlines()
                detail = (lines[-1] if lines else attach_text).strip()
                self.log_to_terminal(
                    f"⚠️ Failed to attach Arm BUSID {arm_busid}: {detail}\n"
                )
                return False
            self.log_to_terminal(f"✨ Successfully attached Arm BUSID {arm_busid}!\n")
            port = self._find_serial_port(self, attempts=12, delay_s=1.0)
            if not port:
                self.log_to_terminal(
                    "⚠️ Arm attached, but no ttyACM/ttyUSB serial port appeared.\n"
                )
                return False
            self.detected_port = port
            self.log_to_terminal(f"✨ Auto-detected Arm Port: {port}\n")
            return True
        except Exception as exc:
            self.log_to_terminal(f"⚠️ Error attaching Arm: {exc}\n")
            return False

    def write_runtime_settings(
        self, settings: LauncherSettings, *, quiet: bool = False, backend_running: bool = False
    ) -> None:
        """Write live teleoperation settings consumed by the backend."""
        self._require_settings(settings)
        try:
            # Canonical output only (Off/On).
            # LauncherSettings.__post_init__ already canonicalizes, but
            # stale input must never reach the persisted runtime file.
            arc = normalize_natural_wrist_arc(settings.natural_wrist_arc)
            scheme = normalize_control_scheme(
                getattr(settings, "control_scheme", "Standard")
            )
            stored = normalize_control_bindings(
                getattr(settings, "control_bindings", None)
            )
            if stored is None:
                stored = standard_control_bindings()
            bindings_yaml = "{ " + ", ".join(
                f"{input_id}: {json.dumps(stored[input_id], ensure_ascii=False)}"
                for input_id in CONTROL_INPUT_IDS
                if input_id in stored
            ) + " }"
            content = (
                "# Runtime teleop settings generated by launcher\n"
                f"runtime_settings_schema: {SETTINGS_SCHEMA_VERSION}\n"
                f'workspace_scale: "{settings.workspace_scale}"\n'
                f'gripper_trigger_mode: "{settings.gripper_trigger_mode}"\n'
                f'motion_smoothing: "{settings.motion_smoothing}"\n'
                f'gripper_speed_mode: "{settings.gripper_speed_mode}"\n'
                f'wrist_roll_speed_mode: "{getattr(settings, "wrist_roll_speed_mode", "Normal")}"\n'
                f'natural_wrist_arc: "{arc}"\n'
                f'control_scheme: "{scheme}"\n'
                f"control_bindings: {bindings_yaml}\n"
                f'joint_movement_clamp: "{settings.joint_movement_clamp}"\n'
                f'joint_movement_clamp_custom_deg: {settings.joint_movement_clamp_custom_deg}\n'
                f'end_effector_movement_clamp: "{settings.end_effector_movement_clamp}"\n'
                f'end_effector_movement_clamp_custom_cm: {settings.end_effector_movement_clamp_custom_cm}\n'
            )
            self.runtime_settings_path.write_text(content, encoding="utf-8")
            if not quiet and backend_running:
                self.log_to_terminal(
                    "⚙️ Runtime settings sent: "
                    f"{settings.workspace_scale}, {settings.gripper_trigger_mode}, "
                    f"gripper_speed={settings.gripper_speed_mode}, "
                    f"wrist_roll_speed={getattr(settings, 'wrist_roll_speed_mode', 'Normal')}\n"
                )
        except Exception as exc:
            self.log_to_terminal(f"⚠️ Failed to write runtime settings: {exc}\n")

    def save_config(
        self, settings: LauncherSettings, detected_cameras: Sequence[dict[str, Any]]
    ) -> None:
        self._require_settings(settings)
        snapshot = config_snapshot_from_settings(
            settings, self.detected_port, detected_cameras
        )
        self._config_writer(snapshot, self.config_path)

    def calibration_missing(self, settings: LauncherSettings) -> bool:
        self._require_settings(settings)
        if settings.dummy_mode:
            return False
        try:
            result = self._command_runner(
                ["wsl", "--", "bash", "-lc", self._CALIBRATION_CHECK],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=self._create_no_window,
            )
            output = (result.stdout or "") + (result.stderr or "")
            return "NEEDS_CALIBRATION" in output
        except Exception as exc:
            self.log_to_terminal(
                f"WARNING: Could not check robot calibration state: {exc}\n"
            )
            return True

    def open_calibration_terminal(self) -> Path:
        self.runtime_dir.mkdir(exist_ok=True)
        root_wsl = self._path_to_wsl(self.root_dir)
        path = self.runtime_dir / "run_first_time_calibration.bat"
        lines = [
            "@echo off",
            "title TeLeRobot First-Time Arm Calibration",
            "echo.",
            "echo ============================================================",
            "echo  TeLeRobot First-Time Arm Calibration",
            "echo ============================================================",
            "echo.",
            "echo Follow the instructions shown by LeRobot.",
            "echo Move the arm carefully when asked.",
            "echo Press ENTER in this window when LeRobot asks.",
            "echo.",
            "echo When calibration/server exits, WSL will be shut down automatically.",
            "echo Then close this window and click Start Server again.",
            "echo.",
            f'wsl -- bash -lc "cd \'{root_wsl}\' && source {self.wsl_venv_path}/bin/activate && PY_SITE=$(python3 -c \'import site; print(site.getsitepackages()[0])\') && export LD_LIBRARY_PATH=$PY_SITE/cmeel.prefix/lib:$LD_LIBRARY_PATH && telerobot --config config.yaml --calibrate-only"',
            "echo.",
            "echo Calibration command ended.",
            "echo Shutting down WSL to release USB devices and ports...",
            "wsl --shutdown",
            "echo.",
            "echo WSL shutdown complete.",
            "echo You may close this window and click Start Server again.",
        ]
        path.write_text("\r\n".join(lines) + "\r\n", encoding="ascii", errors="replace")
        self._process_factory(
            ["cmd.exe", "/c", str(path)], creationflags=self._create_new_console
        )
        return path

    def handle_first_time_calibration_if_needed(
        self,
        settings: LauncherSettings,
        abort_launch: Callable[[str], None],
        *,
        calibration_missing: Callable[[], bool] | None = None,
        open_terminal: Callable[[], object] | None = None,
    ) -> bool:
        if not callable(abort_launch):
            raise TypeError("abort_launch must be callable")
        missing = calibration_missing or (lambda: self.calibration_missing(settings))
        opener = open_terminal or self.open_calibration_terminal
        if not missing():
            return False
        self.log_to_terminal(
            "\n⚠️ First-time robot calibration is required.\n"
            "   A calibration terminal window will open.\n"
            "   Follow the instructions there.\n"
            "   After it finishes, WSL will shut down automatically.\n"
            "   Then click Start Server again.\n"
        )
        opener()
        abort_launch(
            "⚠️ Calibration required. Complete calibration in the opened terminal, "
            "then launch again."
        )
        return True

    @staticmethod
    def _require_settings(settings: LauncherSettings) -> None:
        if not isinstance(settings, LauncherSettings):
            raise TypeError("settings must be a LauncherSettings value")

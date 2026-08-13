"""Tk-free Windows dashboard entrypoint for core teleoperation.

This entrypoint is intentionally not the default until the complete command
surface has Tk-free owners. It already composes the real HTTPS dashboard,
camera-role workflow, Windows camera bridges, WSL backend and orderly shutdown.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import webbrowser
from pathlib import Path
from types import SimpleNamespace

from browser_camera_coordinator import BrowserCameraCoordinator
from camera_candidates import build_windows_camera_candidates, camera_role_key
from headless_browser_app import HeadlessBrowserApplication
from headless_browser_supervisor import HeadlessBrowserSupervisor
from headless_windows_platform import BridgeLaunchDependencies, HeadlessWindowsPlatform
from dataset_validation_controller import DatasetValidationController
from dataset_workspace import DatasetWorkspaceService
from training_checkpoint_controller import TrainingCheckpointController
from training_runtime import build_resume_inspector_command, parse_resume_inspector_result
from training_runs import completed_checkpoint_candidate
from calibration_service import CalibrationService
from health_service import SystemHealthService
from instance_guard import acquire_launcher_instance
from launcher_settings import LauncherSettings
from launcher_settings_repository import LauncherSettingsRepository
from launcher_options import CAMERA_ROLE_PRESETS
from path_utils import to_wsl_path
from supervisor_runtime import BackendLifecycle
from usb import is_usbipd_busid, release_usbipd_devices_to_windows
from windows_backend_process import WindowsBackendProcess
from windows_camera_bridge_pipeline import (
    format_windows_camera_health,
    windows_camera_source_ready,
)
from windows_camera_runtime import WindowsCameraRuntime
from windows_camera_indices import (
    MAX_WINDOWS_CAMERA_INDICES,
    parse_available_windows_indices,
    require_windows_index,
    saved_windows_role_assignments,
    windows_camera_preview_id,
    windows_index_candidates,
)
from windows_physical_runtime import WindowsPhysicalRuntime
from process_runtime import taskkill_argv, wsl_termination_argv


ROOT_DIR = Path(__file__).resolve().parent.parent
RUNTIME_DIR = ROOT_DIR / "_runtime"
CONFIG_PATH = ROOT_DIR / "config.yaml"
RUNTIME_SETTINGS_PATH = ROOT_DIR / "runtime_settings.yaml"
ASSET_DIR = ROOT_DIR / "launcher" / "web_dashboard"
UI_ABSENCE_TIMEOUT_SECONDS = 60.0


class DashboardPresenceMonitor:
    """Track dashboard polling without treating startup as an absent client."""

    def __init__(self, timeout: float = UI_ABSENCE_TIMEOUT_SECONDS, *, clock=time.monotonic):
        if float(timeout) <= 0:
            raise ValueError("timeout must be positive")
        self.timeout = float(timeout)
        self.clock = clock
        self._lock = threading.RLock()
        self._last_seen: float | None = None

    def mark_seen(self) -> None:
        with self._lock:
            self._last_seen = float(self.clock())

    def expired(self) -> bool:
        with self._lock:
            return self._last_seen is not None and (
                float(self.clock()) - self._last_seen >= self.timeout
            )


def _local_lan_ip() -> str:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return str(probe.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def _camera_profile(settings: LauncherSettings) -> tuple[int, int, int, int]:
    width_text, height_text = settings.camera_resolution.split("x", 1)
    return int(width_text), int(height_text), int(settings.camera_fps), 50


def _wsl_venv_path() -> str:
    configured = os.environ.get("TELEROBOT_WSL_VENV", "").strip()
    if configured:
        return configured
    username = os.environ.get("USERNAME", "user").strip().lower() or "user"
    return f"/home/{username}/telerobot-venv-0.6"


def build_application(
    *,
    exit_event: threading.Event | None = None,
    presence_monitor: DashboardPresenceMonitor | None = None,
) -> HeadlessBrowserApplication:
    """Compose the real no-camera Windows application without importing Tk."""
    RUNTIME_DIR.mkdir(exist_ok=True)
    lifecycle = BackendLifecycle()
    exit_event = exit_event or threading.Event()
    presence_monitor = presence_monitor or DashboardPresenceMonitor()
    holder: dict[str, object] = {}

    def log(line: str) -> None:
        supervisor = holder.get("supervisor")
        if supervisor is not None:
            supervisor.host.log_buffer.append(str(line))
        if sys.stdout is not None:
            try:
                sys.stdout.write(str(line))
                sys.stdout.flush()
            except OSError:
                pass

    physical = WindowsPhysicalRuntime(
        root_dir=ROOT_DIR,
        runtime_dir=RUNTIME_DIR,
        config_path=CONFIG_PATH,
        runtime_settings_path=RUNTIME_SETTINGS_PATH,
        wsl_venv_path=_wsl_venv_path(),
        log=log,
    )
    camera_runtime = WindowsCameraRuntime(
        role_store_path=RUNTIME_DIR / "windows_camera_roles.json"
    )
    coordinator = BrowserCameraCoordinator(
        runtime_dir=RUNTIME_DIR,
        snapshot_script=ROOT_DIR / "launcher" / "camera_snapshot_windows.py",
        root_dir=ROOT_DIR,
        max_indices=MAX_WINDOWS_CAMERA_INDICES,
        role_presets=CAMERA_ROLE_PRESETS,
        selected_profile=lambda: _camera_profile(
            holder["supervisor"].settings
        )[:3],
        load_roles=camera_runtime.load_roles,
        saved_assignments=saved_windows_role_assignments,
        windows_candidates=windows_index_candidates,
        preview_id=windows_camera_preview_id,
        role_key=camera_role_key,
        require_index=require_windows_index,
        parse_indices=parse_available_windows_indices,
        save_roles=lambda assignments: camera_runtime.save_roles(
            assignments,
            role_presets=CAMERA_ROLE_PRESETS,
            role_key=camera_role_key,
        ),
        event_sink=lambda event: holder["supervisor"].queue_event(event),
        start_callback=lambda _decision, _assignments: False,
        log=log,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    def stop_cameras() -> object:
        platform = holder.get("platform")
        cameras = getattr(platform, "detected_cameras", [])
        return camera_runtime.stop(cameras=cameras, config_path=CONFIG_PATH, log=log)

    bridge_dependencies = BridgeLaunchDependencies(
        bridge_script=ROOT_DIR / "launcher" / "camera_bridge_windows.py",
        root_dir=ROOT_DIR,
        profile=_camera_profile,
        saved_vidpid_for_role=camera_runtime.saved_vidpid_for_role,
        source_ready=windows_camera_source_ready,
        format_health=format_windows_camera_health,
        redact=camera_runtime.redact,
        process_factory=subprocess.Popen,
        urlopen=urllib.request.urlopen,
        token_factory=secrets.token_urlsafe,
        token_path_factory=lambda port: RUNTIME_DIR
        / f"camera_bridge_token_{port}_{uuid.uuid4().hex}.txt",
        wall_clock=time.time,
        sleep=time.sleep,
        executable=sys.executable,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        max_attempts=2,
        retry_delay_seconds=0.75,
        before_start=coordinator.stop_preview,
    )

    platform = HeadlessWindowsPlatform(
        root_dir=ROOT_DIR,
        runtime_dir=RUNTIME_DIR,
        wsl_venv_path=_wsl_venv_path(),
        lifecycle=lifecycle,
        event_sink=lambda event: holder["supervisor"].queue_event(event),
        log=log,
        abort=lambda message: log(f"{message}\n"),
        physical_runtime=physical,
        camera_runtime=camera_runtime,
        bridge_dependencies=bridge_dependencies,
        backend_owner_factory=WindowsBackendProcess,
        backend_owner_kwargs={},
        camera_buses=lambda usb, roles: camera_runtime.enabled_camera_buses(
            usb,
            roles_prompted=bool(roles),
            pending_roles=roles,
            build_candidates=build_windows_camera_candidates,
            is_busid=is_usbipd_busid,
        ),
        require_camera_index=lambda item: int(item["windows_index"]),
        release_cameras=lambda buses: release_usbipd_devices_to_windows(
            physical, buses, label="Camera", settle_s=2.0
        ),
        stop_camera_bridges=stop_cameras,
        validate_cameras=lambda cameras, settings: settings.no_cameras_mode
        or bool(cameras),
    )
    holder["platform"] = platform

    dataset_workspace = DatasetWorkspaceService(ROOT_DIR / "datasets")
    dataset_validation = DatasetValidationController(
        event_sink=lambda event: holder["supervisor"].queue_event(event),
        project_root=ROOT_DIR,
        wsl_venv_path=_wsl_venv_path(),
        to_wsl_path=to_wsl_path,
    )

    wsl_home = str(Path(_wsl_venv_path()).parent)

    def wsl_file_exists(path: str) -> bool:
        result = subprocess.run(
            ["wsl.exe", "--", "test", "-f", path], capture_output=True,
            timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.returncode == 0

    def read_wsl_json(path: str) -> object:
        result = subprocess.run(
            ["wsl.exe", "--", "cat", "--", path], capture_output=True, text=True,
            timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            raise FileNotFoundError(path)
        return json.loads(result.stdout)

    def inspect_resume(checkpoint: str, prepare: bool) -> object:
        result = subprocess.run(
            build_resume_inspector_command(
                to_wsl_path(str(ROOT_DIR)), _wsl_venv_path(), checkpoint, prepare
            ), capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return parse_resume_inspector_result(result.returncode, result.stdout, result.stderr)

    def terminate_training(process: object) -> None:
        try:
            subprocess.run(
                taskkill_argv(process), capture_output=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    def open_wsl_folder(path: str) -> bool:
        result = subprocess.run(
            ["wsl.exe", "wslpath", "-w", path], capture_output=True, text=True,
            timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        windows_path = (result.stdout or "").strip()
        if result.returncode != 0 or not windows_path:
            return False
        os.startfile(windows_path)
        return True
        command = wsl_termination_argv("training")
        if command is not None:
            try:
                subprocess.run(
                    command, capture_output=True, timeout=8,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass

    training = TrainingCheckpointController(
        event_sink=lambda event: holder["supervisor"].queue_event(event),
        project_wsl=to_wsl_path(str(ROOT_DIR)), venv_path=_wsl_venv_path(),
        output_root=f"{wsl_home}/telerobot_outputs", to_wsl_path=to_wsl_path,
        registry_path=RUNTIME_DIR / "training_run_links.json",
        checkpoint_file_exists=wsl_file_exists, read_json=read_wsl_json,
        resume_inspector=inspect_resume,
        output_exists=lambda path: subprocess.run(
            ["wsl.exe", "--", "test", "-d", path], capture_output=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).returncode == 0,
        checkpoint_resolver=lambda output, step: (
            completed_checkpoint_candidate(output, step)
            if wsl_file_exists(
                completed_checkpoint_candidate(output, step) + "/pretrained_model/model.safetensors"
            ) else None
        ),
        terminate_process=terminate_training,
        output_opener=open_wsl_folder,
    )
    calibration = CalibrationService(
        runtime_dir=RUNTIME_DIR, wsl_home=wsl_home, to_wsl_path=to_wsl_path,
    )

    def firewall_exists(name: str) -> bool:
        result = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name={name}"],
            capture_output=True, text=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.returncode == 0 and "No rules match" not in (result.stdout or "")

    health = SystemHealthService(
        root_dir=ROOT_DIR, wsl_venv_path=_wsl_venv_path(), to_wsl_path=to_wsl_path,
        firewall_rule_exists=firewall_exists, local_lan_ip=_local_lan_ip,
    )

    supervisor = HeadlessBrowserSupervisor(
        config_path=CONFIG_PATH,
        launch_server=platform.launch_server,
        stop_server=platform.stop_server,
        camera_coordinator=coordinator,
        dataset_workspace=dataset_workspace,
        dataset_validation=dataset_validation,
        training=training,
        calibration=calibration,
        health=health,
        backend_process=platform.backend_process,
        request_exit=exit_event,
        log=None,
    )
    holder["supervisor"] = supervisor

    cert_path = ROOT_DIR / "ssl_cert" / "server.crt"
    key_path = ROOT_DIR / "ssl_cert" / "server.key"
    if not cert_path.is_file() or not key_path.is_file():
        raise FileNotFoundError(
            "Dashboard certificate is missing. Run Setup_TeLeRobot.bat first."
        )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(str(cert_path), str(key_path))
    public_url = f"https://{_local_lan_ip()}:8770"
    app = HeadlessBrowserApplication(
        supervisor,
        host="0.0.0.0",
        port=8770,
        ssl_context=tls,
        public_base_url=public_url,
        asset_dir=ASSET_DIR,
        authentication_required=False,
        secure_cookie=False,
        camera_preview_provider=lambda preview_id: _read_camera_preview(preview_id),
        calibration_export_provider=calibration.export,
        request_activity=presence_monitor.mark_seen,
    )
    holder["application"] = app
    return app


def _read_camera_preview(preview_id: str) -> bytes | None:
    if len(preview_id) != 16 or any(char not in "0123456789abcdef" for char in preview_id):
        return None
    path = RUNTIME_DIR / "camera_previews" / f"{preview_id}.jpg"
    try:
        return path.read_bytes() if path.is_file() else None
    except OSError:
        return None


def run_smoke_test() -> int:
    """Exercise real HTTP, owner, Start and Stop paths without WSL or hardware."""
    with tempfile.TemporaryDirectory() as directory:
        config_path = Path(directory) / "config.yaml"
        LauncherSettingsRepository(config_path).save(
            LauncherSettings(
                dummy_mode=True,
                no_cameras_mode=True,
                recording_enabled=False,
            )
        )
        holder: dict[str, HeadlessBrowserSupervisor] = {}

        def launch(_settings, _cancel, _payload, _assignments):
            lifecycle = holder["supervisor"].backend.lifecycle
            process = SimpleNamespace(poll=lambda: None, returncode=None)
            identity = lifecycle.attach_process(process, "smoke")
            lifecycle.mark_ready(identity)
            return True

        def stop(request):
            holder["supervisor"].backend.lifecycle.finish_shutdown(
                request.generation, exit_code=0
            )

        supervisor = HeadlessBrowserSupervisor(
            config_path=config_path,
            launch_server=launch,
            stop_server=stop,
        )
        holder["supervisor"] = supervisor
        app = HeadlessBrowserApplication(
            supervisor,
            host="127.0.0.1",
            port=0,
            authentication_required=False,
            asset_dir=ASSET_DIR,
        )
        host, port = app.start()
        base = f"http://{host}:{port}"
        with urllib.request.urlopen(base + "/healthz", timeout=3) as response:
            if json.loads(response.read())["status"] != "ok":
                raise RuntimeError("health check failed")
        start = app.dispatch_command(
            "start", {"command_id": "smoke-start", "payload": {}}
        )
        if start.get("status") != "accepted":
            raise RuntimeError(f"start rejected: {start}")
        deadline = time.monotonic() + 3
        while supervisor.backend.lifecycle.snapshot()["status"] != "running":
            if time.monotonic() >= deadline:
                raise TimeoutError("smoke start timed out")
            time.sleep(0.02)
        app.shutdown(timeout=3)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke-test", action="store_true")
    args = parser.parse_args(argv)
    if args.smoke_test:
        return run_smoke_test()

    guard = acquire_launcher_instance()
    if guard is None:
        webbrowser.open("https://127.0.0.1:8770/", new=2)
        return 0
    exit_event = threading.Event()
    presence_monitor = DashboardPresenceMonitor()
    app = None
    try:
        for signal_name in ("SIGINT", "SIGTERM"):
            if hasattr(signal, signal_name):
                signal.signal(getattr(signal, signal_name), lambda *_args: exit_event.set())
        app = build_application(
            exit_event=exit_event, presence_monitor=presence_monitor
        )
        app.start()
        threading.Thread(
            target=webbrowser.open,
            args=("https://127.0.0.1:8770/",),
            kwargs={"new": 2},
            daemon=True,
        ).start()
        app.supervisor.host.log_buffer.append(
            f"Remote dashboard: https://{_local_lan_ip()}:8770\n"
        )
        def watch_presence() -> None:
            while not exit_event.wait(1.0):
                if presence_monitor.expired():
                    app.supervisor.host.log_buffer.append(
                        "No dashboard has been connected for 60 seconds; "
                        "shutting down TeLeRobot.\n"
                    )
                    exit_event.set()
                    return

        threading.Thread(
            target=watch_presence,
            name="telerobot-dashboard-presence",
            daemon=True,
        ).start()
        exit_event.wait()
        app.shutdown(timeout=30)
        return 0
    except Exception as exc:
        RUNTIME_DIR.mkdir(exist_ok=True)
        (RUNTIME_DIR / "headless_launcher_error.log").write_text(
            f"{type(exc).__name__}: {exc}\n", encoding="utf-8"
        )
        if app is not None and app.started:
            try:
                app.shutdown(timeout=10)
            except Exception:
                pass
        return 1
    finally:
        guard.close()


if __name__ == "__main__":
    raise SystemExit(main())

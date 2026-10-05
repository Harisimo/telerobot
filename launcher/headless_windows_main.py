"""Default Tk-free Windows dashboard entrypoint for TeLeRobot.

It composes the complete dashboard command surface, camera-role workflow,
Windows camera bridges, WSL backend, advanced workflows and orderly shutdown.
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
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

from .browser_camera_coordinator import BrowserCameraCoordinator
from .dashboard_assets import DASHBOARD_ASSET_MANIFEST, validate_dashboard_asset_manifest
from .camera_candidates import build_windows_camera_candidates, camera_role_key
from .dashboard_presence import DashboardPresenceMonitor
from .headless_browser_app import HeadlessBrowserApplication
from .headless_browser_supervisor import HeadlessBrowserSupervisor
from .headless_windows_platform import BridgeLaunchDependencies, HeadlessWindowsPlatform
from .dataset_validation_controller import DatasetValidationController
from .dataset_workspace import DatasetWorkspaceService
from .dataset_fusion import (
    DatasetFusionController,
    build_wsl_fusion_command,
    build_wsl_fusion_review_command,
    build_wsl_validation_command,
)
from .training_checkpoint_controller import TrainingCheckpointController
from .optional_policy_lifecycle import (
    OptionalPolicyEnvironmentService,
    WslEnvironmentOperations,
    build_wsl_optional_health_command,
    build_wsl_optional_install_command,
)
from .training_runtime import (
    build_policy_environment_command,
    build_resume_inspector_command,
    parse_policy_environment_result,
    parse_resume_inspector_result,
)
from .training_runs import completed_checkpoint_candidate
from .calibration_service import CalibrationService
from .health_service import SystemHealthService
from .instance_guard import acquire_launcher_instance, project_mutex_name
from .launcher_settings import LauncherSettings
from .launcher_settings_repository import LauncherSettingsRepository
from .launcher_options import CAMERA_ROLE_PRESETS, CAMERA_RESOLUTION_PRESETS, CAMERA_FPS_PRESETS
from .network_utils import local_lan_ip
from .policy_runtime import evaluate_offline_compatibility, extract_dataset_task
from .training_configuration import get_policy_spec, optional_policy_targets
from .path_utils import to_wsl_path
from .supervisor_runtime import BackendLifecycle
from .usb import is_usbipd_busid, release_usbipd_devices_to_windows
from .windows_backend_process import WindowsBackendProcess
from .windows_camera_bridge_pipeline import (
    format_windows_camera_health,
    windows_camera_source_ready,
)
from .windows_camera_runtime import WindowsCameraRuntime
from .windows_camera_identities import query_windows_camera_identities
from .windows_camera_indices import (
    MAX_WINDOWS_CAMERA_INDICES,
    parse_available_windows_indices,
    require_windows_index,
    saved_windows_role_assignments,
    windows_camera_preview_id,
    windows_index_candidates,
)
from .windows_physical_runtime import WindowsPhysicalRuntime
from .process_runtime import taskkill_argv, wsl_termination_argv
from .policy_pose_controller import PolicyPoseController, PolicyPoseReadiness
from .policy_pose_transport import PolicyPoseTransport, dataset_pose_digest
from .restart_coordinator import RestartCoordinator
from .webxr_log_mirror import WebXRLogMirror


ROOT_DIR = Path(__file__).resolve().parent.parent
RUNTIME_DIR = ROOT_DIR / "_runtime"
CONFIG_PATH = ROOT_DIR / "config.yaml"
RUNTIME_SETTINGS_PATH = ROOT_DIR / "runtime_settings.yaml"
ASSET_DIR = ROOT_DIR / "launcher" / "web_dashboard"
UI_ABSENCE_TIMEOUT_SECONDS = 60.0


def verify_runtime_provenance() -> None:
    """Fail closed if the launcher or dashboard assets come from another checkout."""
    expected_text = os.environ.get("TELEROBOT_PROJECT_ROOT", "").strip()
    expected_root = Path(expected_text).resolve() if expected_text else ROOT_DIR
    if expected_root != ROOT_DIR.resolve():
        raise RuntimeError(
            "TeLeRobot launcher provenance mismatch: "
            f"expected {expected_root}, loaded {ROOT_DIR.resolve()}"
        )
    launcher_file = Path(__file__).resolve()
    if launcher_file.parent.parent != ROOT_DIR.resolve():
        raise RuntimeError(
            "TeLeRobot launcher module is outside its active project root: "
            f"{launcher_file}"
        )
    for name in DASHBOARD_ASSET_MANIFEST:
        asset = (ASSET_DIR / name).resolve()
        if asset.parent != ASSET_DIR.resolve() or not asset.is_file():
            raise RuntimeError(
                "TeLeRobot dashboard asset is not under the active project root: "
                f"{asset}"
            )
    try:
        validate_dashboard_asset_manifest(ROOT_DIR)
    except (OSError, UnicodeError, ValueError) as exc:
        raise RuntimeError(f"TeLeRobot dashboard asset manifest is invalid: {exc}") from exc


def ensure_dashboard_port_available(host: str = "127.0.0.1", port: int = 8770) -> None:
    """Reject another checkout already occupying the fixed dashboard port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        if probe.connect_ex((host, port)) == 0:
            raise RuntimeError(
                f"TeLeRobot dashboard port {port} is already occupied; "
                "refusing to adopt another checkout"
            )

# Windows owns camera capture and USB enumeration; WSL owns the robot/backend
# process. Keep this composition boundary explicit when adding launch stages.

def _local_lan_ip() -> str:
    return local_lan_ip()


def _camera_profile(settings: LauncherSettings) -> tuple[int, int, int, int]:
    width_text, height_text = settings.camera_resolution.split("x", 1)
    return int(width_text), int(height_text), int(settings.camera_fps), 50


def _wsl_venv_path() -> str:
    configured = os.environ.get("TELEROBOT_WSL_VENV", "").strip()
    if configured:
        return configured
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["wsl.exe", "--", "sh", "-lc", 'printf "%s" "$HOME"'],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            wsl_home = (result.stdout or "").strip().rstrip("/")
            if result.returncode == 0 and wsl_home.startswith("/"):
                return f"{wsl_home}/telerobot-venv-0.6"
        except (OSError, subprocess.TimeoutExpired):
            pass
    username = os.environ.get("USERNAME", "user").strip().lower() or "user"
    return f"/home/{username}/telerobot-venv-0.6"


def build_application(
    *,
    exit_event: threading.Event | None = None,
    restart_event: threading.Event | None = None,
    presence_monitor: DashboardPresenceMonitor | None = None,
    public_host: str | None = None,
) -> HeadlessBrowserApplication:
    """Compose the real no-camera Windows application without importing Tk."""
    verify_runtime_provenance()
    RUNTIME_DIR.mkdir(exist_ok=True)
    lifecycle = BackendLifecycle()
    exit_event = exit_event or threading.Event()
    restart_event = restart_event or threading.Event()
    presence_monitor = presence_monitor or DashboardPresenceMonitor()
    public_host = public_host or _local_lan_ip()
    wsl_venv_path = _wsl_venv_path()
    holder: dict[str, object] = {}
    log_mirror = WebXRLogMirror(lambda: holder["supervisor"].host.log_buffer)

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
        wsl_venv_path=wsl_venv_path,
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
        camera_identity_enumeration=query_windows_camera_identities,
        save_camera_identities=camera_runtime.save_camera_identities,
        load_camera_identities=camera_runtime.load_camera_identities,
    )

    def cleanup_orphan_camera_bridges() -> None:
        # A killed parent can leave a child bridge holding Media Foundation.
        command = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { ($_.Name -like 'python*.exe' -or $_.Name -eq 'py.exe') "
            "-and $_.CommandLine -match 'camera_bridge_windows.py' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
            "-ErrorAction SilentlyContinue }"
        )

        subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def stop_cameras() -> object:
        platform = holder.get("platform")
        cameras = getattr(platform, "detected_cameras", [])
        return camera_runtime.stop(
            cameras=cameras,
            config_path=CONFIG_PATH,
            log=log,
            orphan_cleanup=cleanup_orphan_camera_bridges,
        )

    def settle_camera_handoff() -> None:
        # Preview/probe processes can exit before Windows Camera Frame Server
        # releases their device handle. Preserve the existing bounded handoff
        # delay before opening the long-lived bridge.
        coordinator.stop_preview()
        camera_runtime.settle_preview_handoff(
            preview_process=None,
            preview_released_at=coordinator.state.preview_released_at,
            preview_settle_seconds=1.5,
            bridge_settle_seconds=1.5,
            is_process_live=lambda process: bool(
                process is not None and process.poll() is None
            ),
            stop_preview=coordinator.stop_preview,
            log=log,
        )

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
        # Orphan discovery uses CIM and can block on restricted Windows
        # accounts, so it belongs to shutdown. This path only releases the
        # preview and gives Windows a bounded handle-settle interval.
        before_start=settle_camera_handoff,
    )

    platform = HeadlessWindowsPlatform(
        root_dir=ROOT_DIR,
        runtime_dir=RUNTIME_DIR,
        wsl_venv_path=wsl_venv_path,
        lifecycle=lifecycle,
        event_sink=lambda event: holder["supervisor"].queue_event(event),
        log=log,
        abort=lambda message: log(f"{message}\n"),
        physical_runtime=physical,
        camera_runtime=camera_runtime,
        bridge_dependencies=bridge_dependencies,
        backend_owner_factory=WindowsBackendProcess,
        backend_owner_kwargs={
            "start_log_mirror": log_mirror.start,
            "stop_log_mirror": log_mirror.stop,
            "public_host": public_host,
        },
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
        wsl_venv_path=wsl_venv_path,
        to_wsl_path=to_wsl_path,
    )

    wsl_home = str(PurePosixPath(wsl_venv_path).parent)

    wsl_distro = os.environ.get("TELEROBOT_WSL_DISTRO", "").strip()
    if not wsl_distro:
        install_state_path = RUNTIME_DIR / "install_state.json"
        try:
            install_state = json.loads(install_state_path.read_text(encoding="utf-8"))
            wsl_distro = str(install_state.get("selected_wsl_distro") or "").strip()
        except (OSError, ValueError, AttributeError):
            wsl_distro = ""
    wsl_distro = wsl_distro or "Ubuntu-24.04"

    def optional_runner(command: list[str], timeout: float) -> object:
        return subprocess.run(
            command, capture_output=True, text=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    optional_operations = WslEnvironmentOperations(
        f"{wsl_home}/.local/share/telerobot/optional-policies",
        wsl_distro,
        optional_runner,
    )
    project_root_wsl = to_wsl_path(str(ROOT_DIR))
    optional_environments = OptionalPolicyEnvironmentService(
        targets=optional_policy_targets(),
        operations=optional_operations,
        command_builder=lambda target, staging, environment, download_weights=False, pretrained_id=None: build_wsl_optional_install_command(
            target, distro=wsl_distro, project_root_wsl=project_root_wsl,
            staging_path=staging, environment_path=environment,
            python_executable="python3",
            download_weights=download_weights, pretrained_id=pretrained_id,
        ),
        health_command_builder=lambda target, environment: build_wsl_optional_health_command(
            target, distro=wsl_distro, environment_path=environment,
        ),
        runner=optional_runner,
    )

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
                to_wsl_path(str(ROOT_DIR)), wsl_venv_path, checkpoint, prepare
            ), capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return parse_resume_inspector_result(result.returncode, result.stdout, result.stderr)

    def check_policy_environment(policy_type: str) -> object:
        result = subprocess.run(
            build_policy_environment_command(
                to_wsl_path(str(ROOT_DIR)), wsl_venv_path, policy_type
            ), capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return parse_policy_environment_result(result.returncode, result.stdout, result.stderr)

    def resolve_policy_environment(policy_type: str) -> object:
        spec = get_policy_spec(policy_type)
        if spec.optional_environment is None:
            return {
                **dict(check_policy_environment(policy_type)),
                "python_environment": wsl_venv_path,
            }
        return optional_environments.resolve(spec.optional_environment.family)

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
        command = wsl_termination_argv("training")
        if command is not None:
            try:
                subprocess.run(
                    command, capture_output=True, timeout=8,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass

    def terminate_fusion(process: object) -> None:
        try:
            # Fire the scoped Windows process-tree termination without waiting
            # on the owner/command loop.  The fusion worker waits on its own
            # wrapper and quarantines staging if exit cannot be proven.
            subprocess.Popen(
                taskkill_argv(process), stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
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

    training = TrainingCheckpointController(
        event_sink=lambda event: holder["supervisor"].queue_event(event),
        project_wsl=to_wsl_path(str(ROOT_DIR)), venv_path=wsl_venv_path,
        output_root=f"{wsl_home}/telerobot_outputs", to_wsl_path=to_wsl_path,
        registry_path=RUNTIME_DIR / "training_run_links.json",
        checkpoint_file_exists=wsl_file_exists, read_json=read_wsl_json,
        resume_inspector=inspect_resume,
        environment_resolver=resolve_policy_environment,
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
        root_dir=ROOT_DIR, wsl_venv_path=wsl_venv_path, to_wsl_path=to_wsl_path,
        firewall_rule_exists=firewall_exists, local_lan_ip=_local_lan_ip,
    )

    dataset_fusion = DatasetFusionController(
        library_root=ROOT_DIR / "datasets",
        fusion_command=lambda request, output, **kwargs: build_wsl_fusion_command(
            project_root_wsl, wsl_venv_path, request, output, to_wsl_path, **kwargs
        ),
        review_command=lambda sources, **kwargs: build_wsl_fusion_review_command(
            project_root_wsl, wsl_venv_path, sources, to_wsl_path, **kwargs
        ),
        validation_command=lambda output, **kwargs: build_wsl_validation_command(
            project_root_wsl, wsl_venv_path, output, to_wsl_path,
            structure_only=True, **kwargs
        ),
        terminate_process=terminate_fusion,
        event_sink=lambda event: holder["supervisor"].queue_event(event),
    )

    supervisor = HeadlessBrowserSupervisor(
        config_path=CONFIG_PATH,
        launch_server=platform.launch_server,
        stop_server=platform.stop_server,
        camera_coordinator=coordinator,
        dataset_workspace=dataset_workspace,
        dataset_validation=dataset_validation,
        dataset_fusion=dataset_fusion,
        training=training,
        optional_policy_environments=optional_environments,
        calibration=calibration,
        health=health,
        camera_snapshot=lambda: tuple(
            dict(camera)
            for camera in getattr(holder.get("platform"), "detected_cameras", ())
        ),
        backend_process=platform.backend_process,
        backend_exit_cleanup=platform.stop_camera_bridges,
        request_exit=exit_event,
        log=None,
    )
    holder["supervisor"] = supervisor
    # Environment health is useful for training commands but is not needed to
    # construct or expose the dashboard.  Keep the initial snapshot truthful
    # (available=None) and perform the potentially cold WSL check in the
    # background so launch latency is independent of WSL startup.
    threading.Thread(
        target=training.refresh_environment,
        name="telerobot-training-environment-refresh",
        daemon=True,
    ).start()
    optional_environments.refresh_async()
    # Reclaim private staging left by fusion processes that died before this
    # supervisor started; this runs before the dashboard can submit any
    # operation so a stale directory can never collide with a new run.
    dataset_fusion.reclaim_stale_staging()

    def pose_target() -> list[float]:
        report = dataset_validation.motion_audit()
        pose = report.get("inference_start_pose", {})
        target = pose.get("target") if isinstance(pose, dict) else None
        if not isinstance(target, list) or len(target) != 6:
            raise RuntimeError("Validated dataset start pose is unavailable")
        return [float(value) for value in target]

    transport = PolicyPoseTransport(
        project_root=ROOT_DIR, wsl_venv_path=wsl_venv_path,
        backend_process=platform.backend_process,
        event_sink=supervisor.queue_event,
        checkpoint_path=lambda: training.snapshot().checkpoint_path,
        dataset_pose_target=pose_target,
        policy_camera_map=lambda: {},
        dataset_fps=lambda: (
            dataset_validation.snapshot().summary.get("motion_audit", {})
            .get("dataset", {}).get("fps", dataset_validation.snapshot().summary.get("fps", 30))
        ),
        environment_resolver=resolve_policy_environment,
    )
    policy = PolicyPoseController(
        prepare_dataset_pose=transport.prepare_dataset_pose,
        start_policy=transport.start_policy,
        stop_policy=transport.stop_policy,
        reset_server_pose=transport.reset_server_pose,
        cancel_dataset_pose=transport.cancel_dataset_pose,
    )

    def policy_readiness() -> PolicyPoseReadiness:
        lifecycle_state = lifecycle.snapshot()
        selected = dataset_workspace.selected_path
        validation_state = dataset_validation.snapshot()
        target = pose_target() if selected and validation_state.status == "succeeded" else []
        digest = dataset_pose_digest(str(selected), target) if target else ""
        compatible = False
        policy_type = ""
        rollout_supported = True
        task_instruction = ""
        environment_available = True
        environment_message = ""
        checkpoint = training.snapshot().checkpoint_path
        if checkpoint and selected:
            try:
                config = read_wsl_json(checkpoint + "/pretrained_model/config.json")
                dataset_info = json.loads(
                    (selected / "meta" / "info.json").read_text(encoding="utf-8")
                )
                policy_type = str(config.get("type") or config.get("policy", {}).get("type") or "")
                spec = get_policy_spec(policy_type)
                rollout_supported = spec.rollout_supported
                task_instruction = extract_dataset_task(dataset_info, selected) or ""
                compatible = bool(evaluate_offline_compatibility(config, dataset_info, selected)[0])
                environment = resolve_policy_environment(policy_type)
                environment_available = bool(environment.get("available"))
                environment_message = str(environment.get("message") or "")
            except Exception:
                compatible = False
                rollout_supported = False
                environment_available = False
                environment_message = "Selected policy environment is unavailable"
        return PolicyPoseReadiness(
            backend_session_id=lifecycle_state.get("session_id"),
            backend_ready=bool(lifecycle_state.get("ready")),
            checkpoint_valid=training.snapshot().checkpoint_valid,
            dataset_valid=validation_state.status == "succeeded",
            dataset_path=str(selected or ""), dataset_digest=digest,
            action_authorized=bool(platform.backend_process.action_secret),
            compatible=compatible, operation_busy=transport.active,
            rollout_supported=rollout_supported, policy_type=policy_type,
            task_instruction=task_instruction,
            environment_available=environment_available,
            environment_message=environment_message,
        )

    supervisor.configure_policy_pose(policy, policy_readiness)

    restart = RestartCoordinator(
        lifecycle_snapshot=lifecycle.snapshot,
        request_shutdown=lambda: supervisor.backend.execute_command(
            {"type": "server.stop", "payload": {}}
        ).get("status") == "succeeded",
        profile_supported=lambda resolution, fps: (
            resolution in CAMERA_RESOLUTION_PRESETS
            and str(fps) in CAMERA_FPS_PRESETS
        ),
        current_profile=lambda: (
            supervisor.settings.camera_resolution, int(supervisor.settings.camera_fps)
        ),
        persist_profile=supervisor.persist_camera_profile,
        restore_profile=supervisor.persist_camera_profile,
        recording_active=lambda: supervisor.settings.recording_enabled,
        interlock_reason=lambda: (
            "camera_assignment_active"
            if coordinator.state.pending_start is not None else None
        ),
    )

    def camera_profile_restart(payload: object) -> dict[str, str]:
        if not isinstance(payload, dict):
            return {"status": "rejected", "reason_code": "unsupported_camera_profile"}
        return restart.request_camera_profile_restart(
            payload.get("resolution"), payload.get("fps"),
            confirmed=payload.get("confirmed"),
        ).as_dict()

    # Application restart is intentionally a clean exit in the unauthenticated
    # dashboard: Run_UI reopens an existing supervisor, while a full process
    # successor handoff adds no value without a session token to preserve.
    def launcher_restart() -> dict[str, str]:
        if lifecycle.snapshot()["status"] != "idle":
            return {"status": "rejected", "reason_code": "server_must_be_stopped"}
        restart_event.set()
        exit_event.set()
        return {"status": "succeeded"}

    supervisor.configure_restart_commands(
        camera_profile_restart=camera_profile_restart,
        launcher_restart=launcher_restart,
    )
    supervisor.set_restart_coordinator(restart)
    holder["restart"] = restart

    cert_path = ROOT_DIR / "ssl_cert" / "server.crt"
    key_path = ROOT_DIR / "ssl_cert" / "server.key"
    if not cert_path.is_file() or not key_path.is_file():
        raise FileNotFoundError(
            "Dashboard certificate is missing. Run Setup_TeLeRobot.bat first."
        )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(str(cert_path), str(key_path))
    public_url = f"https://{public_host}:8770"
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
        trace_file_provider=supervisor.read_teleop_trace_file,
        request_activity=presence_monitor.mark_seen,
        startup_status_provider=platform.launch_snapshot,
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
        supervisor.update_settings(
            dummy_mode=True, no_cameras_mode=True, recording_enabled=False,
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
    parser.add_argument("--restart-successor", action="store_true")
    args = parser.parse_args(argv)
    if args.smoke_test:
        return run_smoke_test()

    guard = acquire_launcher_instance(mutex_name=project_mutex_name(ROOT_DIR))
    if guard is None:
        webbrowser.open("https://127.0.0.1:8770/", new=2)
        return 0
    exit_event = threading.Event()
    restart_event = threading.Event()
    presence_monitor = DashboardPresenceMonitor()
    app = None
    try:
        for signal_name in ("SIGINT", "SIGTERM"):
            if hasattr(signal, signal_name):
                signal.signal(getattr(signal, signal_name), lambda *_args: exit_event.set())
        public_host = _local_lan_ip()
        verify_runtime_provenance()
        ensure_dashboard_port_available()
        app = build_application(
            exit_event=exit_event, restart_event=restart_event,
            presence_monitor=presence_monitor, public_host=public_host,
        )
        if restart_event.is_set():
            raise RuntimeError("restart event was set before application startup")
        app.start()
        if not args.restart_successor:
            threading.Thread(
                target=webbrowser.open,
                args=("https://127.0.0.1:8770/",),
                kwargs={"new": 2},
                daemon=True,
            ).start()
        app.supervisor.host.log_buffer.append(
            f"Remote dashboard: https://{public_host}:8770\n"
        )
        def watch_presence() -> None:
            while not exit_event.wait(1.0):
                if presence_monitor.expired():
                    app.supervisor.host.log_buffer.append(
                        "No dashboard is connected; shutting down TeLeRobot.\n"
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
        if restart_event.is_set():
            guard.close()
            try:
                subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "launcher.headless_windows_main",
                        "--restart-successor",
                    ],
                    cwd=str(ROOT_DIR),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                return 1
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

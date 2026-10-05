"""Native Linux browser-dashboard entrypoint for TeLeRobot."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parent.parent
SOURCE_DIR = ROOT_DIR / "src"
if str(SOURCE_DIR) not in sys.path:
    sys.path.insert(0, str(SOURCE_DIR))

from .dashboard_presence import DashboardPresenceMonitor
from .dataset_validation_controller import DatasetValidationController
from .dataset_workspace import DatasetWorkspaceService
from .dataset_fusion import DatasetFusionController, build_fusion_command, build_fusion_review_command
from .headless_browser_app import HeadlessBrowserApplication
from .headless_browser_supervisor import HeadlessBrowserSupervisor
from .launcher_options import (
    CAMERA_FPS_PRESETS,
    CAMERA_RESOLUTION_PRESETS,
    CAMERA_ROLE_PRESETS,
)
from .linux_camera_coordinator import LinuxCameraCoordinator
from .linux_calibration_service import LinuxCalibrationService
from .linux_device_roles import LinuxDeviceRoleStore
from .linux_host_probe import (
    collect_linux_device_inventory,
    collect_linux_preflight_facts,
)
from .linux_health_service import LinuxSystemHealthService
from .linux_instance_guard import acquire_linux_instance
from .linux_dataset_commands import build_linux_dataset_validation_command
from .linux_platform import HeadlessLinuxPlatform
from .linux_preflight import (
    LinuxPreflightRequirements,
    evaluate_linux_preflight,
)
from .linux_settings_repository import LinuxLauncherSettingsRepository
from .linux_training_runtime import (
    build_linux_resume_inspector_command,
    build_linux_training_command,
    build_linux_policy_environment_command,
    native_linux_path,
)
from .optional_policy_lifecycle import (
    LocalEnvironmentOperations,
    OptionalPolicyEnvironmentService,
    build_native_optional_health_command,
    build_native_optional_install_command,
)
from .network_utils import local_lan_ip
from .policy_pose_controller import PolicyPoseController, PolicyPoseReadiness
from .policy_pose_transport import PolicyPoseTransport, dataset_pose_digest
from .policy_runtime import evaluate_offline_compatibility, extract_dataset_task
from .training_configuration import get_policy_spec, optional_policy_targets
from .restart_coordinator import RestartCoordinator
from .supervisor_runtime import BackendLifecycle
from .training_checkpoint_controller import TrainingCheckpointController
from .training_runs import completed_checkpoint_candidate
from .training_runtime import parse_policy_environment_result, parse_resume_inspector_result
from .webxr_log_mirror import WebXRLogMirror


RUNTIME_DIR = ROOT_DIR / ".runtime" / "linux"
CONFIG_PATH = ROOT_DIR / "config.linux.yaml"
SETTINGS_PATH = RUNTIME_DIR / "desired_settings.yaml"


def _selected_role_keys(saved_roles) -> tuple[str | None, tuple[str, ...] | None]:
    """Project one saved role assignment into preflight device keys."""
    if saved_roles is None:
        return None, None
    return saved_roles.serial_key, tuple(key for _role, key in saved_roles.camera_roles)


def _native_library_dirs(python_executable: str | Path) -> tuple[Path, ...]:
    executable = Path(python_executable).resolve()
    environment_root = executable.parent.parent
    candidates = sorted(
        environment_root.glob("lib/python*/site-packages/cmeel.prefix/lib")
    )
    return tuple(path for path in candidates if path.is_dir())


def _tls_context(root_dir: Path) -> ssl.SSLContext:
    cert_path = root_dir / "ssl_cert" / "server.crt"
    key_path = root_dir / "ssl_cert" / "server.key"
    if not cert_path.is_file() or not key_path.is_file():
        raise FileNotFoundError(
            "Dashboard certificate is missing; generate the local TeLeRobot certificate first."
        )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_path), str(key_path))
    return context


def _start_linux_training_process(argv: list[str], **kwargs):
    kwargs.pop("creationflags", None)
    return subprocess.Popen(argv, start_new_session=True, **kwargs)


def _terminate_linux_training_process(process: object) -> None:
    if getattr(process, "poll")() is not None:
        return
    try:
        process_group = os.getpgid(int(getattr(process, "pid")))
    except (AttributeError, OSError, TypeError, ValueError):
        getattr(process, "kill")()
        return
    for stop_signal, timeout in ((signal.SIGINT, 5.0), (signal.SIGTERM, 3.0)):
        try:
            os.killpg(process_group, stop_signal)
            getattr(process, "wait")(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            continue
        except ProcessLookupError:
            return
    try:
        os.killpg(process_group, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _open_linux_directory(path: str | Path) -> bool:
    directory = Path(path).resolve()
    opener = shutil.which("xdg-open")
    if not directory.is_dir() or opener is None:
        return False
    try:
        subprocess.Popen(
            [opener, str(directory)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    return True


def build_application(
    *,
    exit_event: threading.Event | None = None,
    restart_event: threading.Event | None = None,
    presence_monitor: DashboardPresenceMonitor | None = None,
    root_dir: str | Path = ROOT_DIR,
    runtime_dir: str | Path = RUNTIME_DIR,
    config_path: str | Path = CONFIG_PATH,
    settings_path: str | Path = SETTINGS_PATH,
    dataset_root: str | Path | None = None,
    calibration_root: str | Path | None = None,
    python_executable: str | Path = sys.executable,
    host: str = "0.0.0.0",
    port: int = 8770,
    public_host: str | None = None,
) -> HeadlessBrowserApplication:
    """Compose the shared dashboard with Linux-only process/config owners."""
    root = Path(root_dir).resolve()
    runtime = Path(runtime_dir).resolve()
    runtime.mkdir(parents=True, exist_ok=True)
    exit_event = exit_event or threading.Event()
    restart_event = restart_event or threading.Event()
    presence_monitor = presence_monitor or DashboardPresenceMonitor()
    public_host = public_host or local_lan_ip()
    repository = LinuxLauncherSettingsRepository(config_path, settings_path)
    dataset_workspace = DatasetWorkspaceService(dataset_root or root / "datasets")
    calibration = LinuxCalibrationService(
        calibration_root
        or Path.home()
        / ".cache"
        / "huggingface"
        / "lerobot"
        / "calibration"
        / "robots"
        / "so_follower"
    )
    health = LinuxSystemHealthService(
        root_dir=root,
        python_executable=python_executable,
        calibration_root=calibration.root,
        inventory_provider=collect_linux_device_inventory,
        local_lan_ip=local_lan_ip,
    )
    lifecycle = BackendLifecycle()
    holder: dict[str, object] = {}
    log_mirror = WebXRLogMirror(lambda: holder["supervisor"].host.log_buffer)

    def console_log(line: str) -> None:
        if sys.stdout is not None:
            try:
                sys.stdout.write(str(line))
                sys.stdout.flush()
            except OSError:
                pass

    def log(line: str) -> None:
        supervisor = holder.get("supervisor")
        if supervisor is not None:
            supervisor.host.log_buffer.append(str(line))
        console_log(line)

    role_store = LinuxDeviceRoleStore(runtime / "device_roles.yaml")

    def preflight(settings):
        requirements = LinuxPreflightRequirements(
            dummy_mode=settings.dummy_mode,
            no_cameras_mode=settings.no_cameras_mode,
            dashboard_running=True,
        )
        selected_serial_key, selected_camera_keys = _selected_role_keys(
            role_store.load()
        )
        facts = collect_linux_preflight_facts(
            requirements,
            cert_path=root / "ssl_cert" / "server.crt",
            key_path=root / "ssl_cert" / "server.key",
            selected_serial_key=selected_serial_key,
            selected_camera_keys=selected_camera_keys,
        )
        return evaluate_linux_preflight(facts, requirements)

    platform = HeadlessLinuxPlatform(
        root_dir=root,
        runtime_dir=runtime,
        config_path=config_path,
        python_executable=python_executable,
        lifecycle=lifecycle,
        event_sink=lambda event: holder["supervisor"].queue_event(event),
        log=log,
        settings_repository=repository,
        public_host=public_host,
        library_dirs=_native_library_dirs(python_executable),
        backend_owner_kwargs={
            "start_log_mirror": log_mirror.start,
            "stop_log_mirror": log_mirror.stop,
        },
        preflight=preflight,
        inventory_provider=collect_linux_device_inventory,
        role_store=role_store,
    )
    camera_coordinator = LinuxCameraCoordinator(
        inventory_provider=collect_linux_device_inventory,
        role_store=role_store,
        role_presets=CAMERA_ROLE_PRESETS,
        start_callback=lambda _decision, _assignments: False,
        log=log,
    )
    dataset_validation = DatasetValidationController(
        event_sink=lambda event: holder["supervisor"].queue_event(event),
        project_root=root,
        command_builder=lambda mode, path: build_linux_dataset_validation_command(
            root, python_executable, mode, path
        ),
    )
    environment_root = Path(python_executable).resolve().parent.parent

    optional_operations = LocalEnvironmentOperations(
        runtime / "optional-policies", source_root=root
    )

    def optional_runner(command: list[str], timeout: float) -> object:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)

    optional_environments = OptionalPolicyEnvironmentService(
        targets=optional_policy_targets(),
        operations=optional_operations,
        command_builder=lambda target, staging, environment, download_weights=False, pretrained_id=None: build_native_optional_install_command(
            target, project_root=root, staging_path=staging,
            environment_path=environment, python_executable=python_executable,
            download_weights=download_weights, pretrained_id=pretrained_id,
        ),
        health_command_builder=lambda target, environment: build_native_optional_health_command(
            target, environment
        ),
        runner=optional_runner,
    )

    def resolve_policy_environment(policy_type: str) -> object:
        spec = get_policy_spec(policy_type)
        if spec.optional_environment is None:
            return {
                **dict(check_policy_environment(policy_type)),
                "python_environment": str(environment_root),
            }
        return optional_environments.resolve(spec.optional_environment.family)

    def read_json(path: str) -> object:
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def inspect_resume(checkpoint: str, prepare: bool) -> object:
        completed = subprocess.run(
            build_linux_resume_inspector_command(
                root, python_executable, checkpoint, prepare
            ),
            capture_output=True,
            text=True,
            timeout=30,
        )
        return parse_resume_inspector_result(
            completed.returncode, completed.stdout, completed.stderr
        )

    def check_policy_environment(policy_type: str) -> object:
        completed = subprocess.run(
            build_linux_policy_environment_command(root, python_executable, policy_type),
            capture_output=True, text=True, timeout=30,
        )
        return parse_policy_environment_result(
            completed.returncode, completed.stdout, completed.stderr
        )

    def resolve_checkpoint(output: str, step: int) -> str | None:
        candidate = completed_checkpoint_candidate(output, step)
        model = Path(candidate) / "pretrained_model" / "model.safetensors"
        return candidate if model.is_file() else None

    training = TrainingCheckpointController(
        event_sink=lambda event: holder["supervisor"].queue_event(event),
        project_wsl=str(root),
        venv_path=str(environment_root),
        output_root=str(root / "checkpoints"),
        to_wsl_path=native_linux_path,
        registry_path=runtime / "training_run_links.json",
        training_command_builder=build_linux_training_command,
        process_factory=_start_linux_training_process,
        checkpoint_file_exists=lambda path: Path(path).is_file(),
        read_json=read_json,
        resume_inspector=inspect_resume,
        environment_resolver=resolve_policy_environment,
        output_exists=lambda path: Path(path).is_dir(),
        checkpoint_resolver=resolve_checkpoint,
        terminate_process=_terminate_linux_training_process,
        output_opener=_open_linux_directory,
    )
    training.refresh_environment()
    dataset_fusion = DatasetFusionController(
        library_root=dataset_workspace.root,
        fusion_command=lambda request, output: build_fusion_command(
            root, python_executable, request, output
        ),
        review_command=lambda sources: build_fusion_review_command(
            root, python_executable, sources
        ),
        validation_command=lambda output: build_linux_dataset_validation_command(
            root, python_executable, "deep", output, structure_only=True
        ),
        terminate_process=_terminate_linux_training_process,
        event_sink=lambda event: holder["supervisor"].queue_event(event),
    )
    supervisor = HeadlessBrowserSupervisor(
        config_path=config_path,
        launch_server=platform.launch_server,
        stop_server=platform.stop_server,
        camera_coordinator=camera_coordinator,
        dataset_workspace=dataset_workspace,
        dataset_validation=dataset_validation,
        dataset_fusion=dataset_fusion,
        training=training,
        optional_policy_environments=optional_environments,
        calibration=calibration,
        health=health,
        backend_process=platform.backend_process,
        settings_repository=repository,
        request_exit=exit_event,
        log=console_log,
    )
    holder["supervisor"] = supervisor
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

    def policy_compatibility() -> tuple[bool, dict[str, str]]:
        checkpoint = training.snapshot().checkpoint_path
        selected = dataset_workspace.selected_path
        if not checkpoint or selected is None:
            return False, {}
        try:
            config = read_json(
                str(Path(checkpoint) / "pretrained_model" / "config.json")
            )
            dataset_info = read_json(str(selected / "meta" / "info.json"))
            compatible, _message, camera_map = evaluate_offline_compatibility(
                config, dataset_info, selected
            )
            return bool(compatible), dict(camera_map or {})
        except Exception:
            return False, {}

    transport = PolicyPoseTransport(
        project_root=root,
        wsl_venv_path=str(environment_root),
        backend_process=platform.backend_process,
        event_sink=supervisor.queue_event,
        checkpoint_path=lambda: training.snapshot().checkpoint_path,
        dataset_pose_target=pose_target,
        policy_camera_map=lambda: policy_compatibility()[1],
        dataset_fps=lambda: (
            dataset_validation.snapshot()
            .summary.get("motion_audit", {})
            .get("dataset", {})
            .get("fps", dataset_validation.snapshot().summary.get("fps", 30))
        ),
        path_to_wsl=native_linux_path,
        command_prefix=(),
        process_factory=_start_linux_training_process,
        terminate_process=_terminate_linux_training_process,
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
        target = (
            pose_target()
            if selected is not None and validation_state.status == "succeeded"
            else []
        )
        digest = dataset_pose_digest(str(selected), target) if target else ""
        compatible, _camera_map = policy_compatibility()
        checkpoint_state = training.snapshot()
        policy_type = ""
        rollout_supported = True
        task_instruction = ""
        environment_available = True
        environment_message = ""
        if checkpoint_state.checkpoint_path and selected is not None:
            try:
                config = read_json(
                    str(Path(checkpoint_state.checkpoint_path) / "pretrained_model" / "config.json")
                )
                policy_type = str(config.get("type") or config.get("policy", {}).get("type") or "")
                rollout_supported = get_policy_spec(policy_type).rollout_supported
                task_instruction = extract_dataset_task(
                    read_json(str(selected / "meta" / "info.json")), selected
                ) or ""
                environment = resolve_policy_environment(policy_type)
                environment_available = bool(environment.get("available"))
                environment_message = str(environment.get("message") or "")
            except Exception:
                rollout_supported = False
                environment_available = False
                environment_message = "Selected policy environment is unavailable"
        return PolicyPoseReadiness(
            backend_session_id=lifecycle_state.get("session_id"),
            backend_ready=bool(lifecycle_state.get("ready")),
            checkpoint_valid=checkpoint_state.checkpoint_valid,
            dataset_valid=validation_state.status == "succeeded",
            dataset_path=str(selected or ""),
            dataset_digest=digest,
            action_authorized=bool(platform.backend_process.action_secret),
            compatible=compatible,
            operation_busy=transport.active,
            rollout_supported=rollout_supported,
            policy_type=policy_type,
            task_instruction=task_instruction,
            environment_available=environment_available,
            environment_message=environment_message,
        )

    supervisor.configure_policy_pose(policy, policy_readiness)

    restart = RestartCoordinator(
        lifecycle_snapshot=lifecycle.snapshot,
        request_shutdown=lambda: supervisor.backend.execute_command(
            {"type": "server.stop", "payload": {}}
        ).get("status")
        == "succeeded",
        profile_supported=lambda resolution, fps: (
            resolution in CAMERA_RESOLUTION_PRESETS
            and str(fps) in CAMERA_FPS_PRESETS
        ),
        current_profile=lambda: (
            supervisor.settings.camera_resolution,
            int(supervisor.settings.camera_fps),
        ),
        persist_profile=supervisor.persist_camera_profile,
        restore_profile=supervisor.persist_camera_profile,
        recording_active=lambda: supervisor.recording_active,
        interlock_reason=lambda: (
            "camera_assignment_active"
            if camera_coordinator.state.pending_start is not None
            else None
        ),
    )

    def camera_profile_restart(payload: object) -> dict[str, str]:
        if not isinstance(payload, dict):
            return {
                "status": "rejected",
                "reason_code": "unsupported_camera_profile",
            }
        return restart.request_camera_profile_restart(
            payload.get("resolution"),
            payload.get("fps"),
            confirmed=payload.get("confirmed"),
        ).as_dict()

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
    application = HeadlessBrowserApplication(
        supervisor,
        host=host,
        port=port,
        ssl_context=_tls_context(root),
        public_base_url=f"https://{public_host}:{port}" if port else None,
        asset_dir=root / "launcher" / "web_dashboard",
        calibration_export_provider=calibration.export,
        trace_file_provider=supervisor.read_teleop_trace_file,
        authentication_required=False,
        secure_cookie=False,
        request_activity=presence_monitor.mark_seen,
        startup_status_provider=platform.launch_snapshot,
    )
    return application


def _request_json(
    url: str,
    *,
    context: ssl.SSLContext,
    data: dict | None = None,
) -> dict:
    body = None if data is None else json.dumps(data, separators=(",", ":")).encode()
    request = urllib.request.Request(
        url,
        data=body,
        method="GET" if body is None else "POST",
        headers={} if body is None else {"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5, context=context) as response:
        return json.loads(response.read())


def _command_envelope(revision: int) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "command_id": str(uuid.uuid4()),
        "expected_revision": revision,
        "issued_at": now.isoformat().replace("+00:00", "Z"),
        "expires_at": (now + timedelta(seconds=20))
        .isoformat()
        .replace("+00:00", "Z"),
        "payload": {},
    }


def _wait_for_server_status(
    base_url: str,
    expected: str,
    *,
    context: ssl.SSLContext,
    timeout: float,
) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        snapshot = _request_json(base_url + "/api/v1/snapshot", context=context)
        if snapshot.get("server", {}).get("status") == expected:
            return snapshot
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for server status {expected}")
        time.sleep(0.1)


def run_smoke_test(timeout: float = 60.0) -> int:
    """Exercise real HTTPS management and backend lifecycle without hardware."""
    with tempfile.TemporaryDirectory(prefix="telerobot-linux-smoke-") as directory:
        root = Path(directory)
        app = build_application(
            root_dir=ROOT_DIR,
            runtime_dir=root / "runtime",
            config_path=root / "config.yaml",
            settings_path=root / "desired.yaml",
            dataset_root=root / "datasets",
            calibration_root=root / "calibration",
            host="127.0.0.1",
            port=0,
            public_host="127.0.0.1",
        )
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        try:
            host, port = app.start()
            base = f"https://{host}:{port}"
            health = _request_json(base + "/healthz", context=context)
            if health.get("status") != "ok":
                raise RuntimeError("Linux dashboard health check failed")
            with urllib.request.urlopen(base + "/", timeout=5, context=context) as response:
                if response.status != 200 or b"TeLeRobot" not in response.read():
                    raise RuntimeError("Linux dashboard asset did not respond")
            for cycle in (1, 2):
                snapshot = _request_json(
                    base + "/api/v1/snapshot", context=context
                )
                start = _request_json(
                    base + "/api/v1/server/start",
                    context=context,
                    data=_command_envelope(int(snapshot["revision"])),
                )
                if start.get("status") != "accepted":
                    raise RuntimeError(f"Linux smoke Start rejected: {start}")
                _wait_for_server_status(
                    base, "running", context=context, timeout=timeout
                )
                with urllib.request.urlopen(
                    "https://127.0.0.1:8765/", timeout=5, context=context
                ) as response:
                    if response.status != 200:
                        raise RuntimeError("WebXR endpoint did not respond")
                current = _request_json(
                    base + "/api/v1/snapshot", context=context
                )
                stop = _request_json(
                    base + "/api/v1/server/stop",
                    context=context,
                    data=_command_envelope(int(current["revision"])),
                )
                if stop.get("status") != "accepted":
                    raise RuntimeError(f"Linux smoke Stop rejected: {stop}")
                _wait_for_server_status(
                    base, "idle", context=context, timeout=timeout
                )
                print(f"Native Linux lifecycle cycle {cycle} passed.")
            app.stop()
            print("Native Linux dashboard/backend smoke passed.")
            return 0
        finally:
            if app.started:
                app.shutdown(timeout=timeout)


def run_preflight() -> int:
    """Print concise native-host readiness without changing the machine."""
    if ROOT_DIR.as_posix().startswith("/mnt/"):
        print(
            "ERROR: The project is on a WSL-mounted Windows drive. "
            "Use a native Linux checkout for the Linux edition."
        )
        return 1
    repository = LinuxLauncherSettingsRepository(CONFIG_PATH, SETTINGS_PATH)
    settings = repository.load()
    requirements = LinuxPreflightRequirements(
        dummy_mode=settings.dummy_mode,
        no_cameras_mode=settings.no_cameras_mode,
    )
    selected_serial_key, selected_camera_keys = _selected_role_keys(
        LinuxDeviceRoleStore(RUNTIME_DIR / "device_roles.yaml").load()
    )
    facts = collect_linux_preflight_facts(
        requirements,
        cert_path=ROOT_DIR / "ssl_cert" / "server.crt",
        key_path=ROOT_DIR / "ssl_cert" / "server.key",
        selected_serial_key=selected_serial_key,
        selected_camera_keys=selected_camera_keys,
    )
    report = evaluate_linux_preflight(facts, requirements)
    for issue in report.issues:
        print(f"{issue.severity.upper()}: {issue.message} {issue.remedy}")
    if report.ready:
        print("Native Linux readiness check passed.")
        return 0
    print(f"Native Linux readiness check found {len(report.errors)} blocking issue(s).")
    return 1


def _dashboard_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("dashboard port must be an integer") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("dashboard port must be between 1 and 65535")
    return port


def _positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a number") from exc
    if seconds <= 0:
        raise argparse.ArgumentTypeError("timeout must be positive")
    return seconds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke-test", action="store_true")
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--restart-successor", action="store_true")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=_dashboard_port, default=8770)
    parser.add_argument("--presence-timeout", type=_positive_seconds, default=60.0)
    args = parser.parse_args(argv)
    if args.smoke_test:
        return run_smoke_test()
    if args.preflight:
        return run_preflight()
    if ROOT_DIR.as_posix().startswith("/mnt/"):
        print(
            "Native Linux mode requires a checkout on the Linux filesystem; "
            "the WSL-mounted Windows project remains the Windows edition.",
            file=sys.stderr,
        )
        return 1

    guard = acquire_linux_instance(RUNTIME_DIR / "launcher.lock")
    if guard is None:
        if not args.no_browser:
            webbrowser.open(f"https://127.0.0.1:{args.port}/", new=2)
        return 0
    exit_event = threading.Event()
    restart_event = threading.Event()
    presence = DashboardPresenceMonitor(timeout=args.presence_timeout)
    app = None
    try:
        for signal_name in ("SIGINT", "SIGTERM"):
            if hasattr(signal, signal_name):
                signal.signal(
                    getattr(signal, signal_name), lambda *_args: exit_event.set()
                )
        public_host = local_lan_ip()
        app = build_application(
            exit_event=exit_event,
            restart_event=restart_event,
            presence_monitor=presence,
            host=args.host,
            port=args.port,
            public_host=public_host,
        )
        _bound_host, bound_port = app.start()
        app.supervisor.host.log_buffer.append(
            f"Remote dashboard: https://{public_host}:{bound_port}\n"
        )
        if not args.no_browser and not args.restart_successor:
            threading.Thread(
                target=webbrowser.open,
                args=(f"https://127.0.0.1:{bound_port}/",),
                kwargs={"new": 2},
                daemon=True,
            ).start()
        while not exit_event.wait(1.0):
            if presence.expired():
                app.supervisor.host.log_buffer.append(
                    "No dashboard is connected; shutting down TeLeRobot.\n"
                )
                exit_event.set()
        app.shutdown()
        if restart_event.is_set():
            guard.close()
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "launcher.linux_main",
                    "--restart-successor",
                    *(["--no-browser"] if args.no_browser else []),
                    "--host",
                    args.host,
                    "--port",
                    str(args.port),
                    "--presence-timeout",
                    str(args.presence_timeout),
                ],
                cwd=str(ROOT_DIR),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        return 0
    except Exception as exc:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        message = f"{type(exc).__name__}: {exc}"
        try:
            (RUNTIME_DIR / "launcher_error.log").write_text(
                message + "\n", encoding="utf-8"
            )
        except OSError:
            pass
        print(f"TeLeRobot Linux launcher failed: {message}", file=sys.stderr)
        return 1
    finally:
        if app is not None and app.started:
            app.shutdown()
        guard.close()


if __name__ == "__main__":
    raise SystemExit(main())

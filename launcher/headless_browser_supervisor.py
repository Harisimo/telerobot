"""Tk-free composition shell for the default browser supervisor.

It joins the extracted physical and browser services while the Windows
entrypoint supplies concrete platform callbacks. This shell owns the command
loop and no Tk objects.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .browser_camera_coordinator import BrowserCameraCoordinator
from .browser_recording_target import BrowserRecordingTargetService
from .dataset_validation_controller import DatasetValidationController
from .dataset_workspace import DatasetWorkspaceService
from .dataset_fusion import DatasetFusionController, FusionRequest
from .training_checkpoint_controller import TrainingCheckpointController
from .optional_policy_lifecycle import OptionalPolicyEnvironmentService
from .policy_pose_controller import PolicyPoseController, PolicyPoseReadiness
from .calibration_service import CalibrationService
from .health_service import SystemHealthService
from .maintenance_guard import mutation_rejection
from .launcher_settings import LauncherSettings
from .launcher_settings_repository import LauncherSettingsRepository
from .supervisor_host import SupervisorHost
from .supervisor_runtime import BackendLifecycle, ShutdownRequest
from .supervisor_backend import SupervisorBackend
from .supervisor_api import FilteredLogBuffer
from .log_filters import NormalModeLogCompactor, should_hide_log_line
from .control_bindings import (
    CONTROL_INPUT_IDS,
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from .launcher_options import (
    CAMERA_FPS_PRESETS,
    CAMERA_RESOLUTION_PRESETS,
    END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS,
    END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM,
    END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM,
    JOINT_MOVEMENT_CLAMP_OPTIONS,
    JOINT_MOVEMENT_CLAMP_CUSTOM_MIN_DEG,
    JOINT_MOVEMENT_CLAMP_CUSTOM_MAX_DEG,
    TELEOP_SETTING_OPTIONS,
    SETTINGS_SCHEMA_VERSION,
    normalize_gripper_speed_mode,
    normalize_natural_wrist_arc,
    normalize_wrist_roll_speed_mode,
)
from .teleop_settings_contract import (
    is_valid_teleop_settings_payload,
)
from .config_writer import recording_dataset_dirname
from .supervisor_contract import HEADLESS_CORE_COMMANDS, PART_2_COMMANDS
from .runtime_telemetry import RuntimeTelemetry
from .supervisor_snapshot import project_supervisor_observation
from .policy_runtime import extract_dataset_task, normalize_task_instruction


_BASE_READS = frozenset({"snapshot", "logs", "logs.ai"})
_OPTIONAL_READS = frozenset({"remote-link", "webxr-link", "camera-previews", "calibration-export"})
_KNOWN_READS = _BASE_READS | _OPTIONAL_READS
# Server-side D1B teleop-trace bridge. The desktop dashboard cannot reach
# the browser-local ``/api/d1b/capture`` records; its trace is the
# backend's D1B session rings, driven through a one-shot command file the
# CLI polls (mirroring the quest-capture handoff) and observed through a
# status sidecar plus the genuine ``teleop_trace_*.json`` artifacts.
_TELEOP_TRACE_ACTIONS = frozenset({"start", "stop", "save"})
_TELEOP_TRACE_SESSIONS = frozenset({"idle", "recording", "stopped"})
_TELEOP_TRACE_COMMAND_NAME = ".teleop_trace_command.json"
_TELEOP_TRACE_STATUS_NAME = ".teleop_trace_status.json"
# Only the real server-side trace artifacts are ever listed or served:
# ``teleop_trace_<UTC>.json`` (legacy shutdown dump),
# ``teleop_trace_session_<UTC>_<hex8>.json`` (explicit desktop-session save),
# and ``teleop_trace_browser_<UTC>_<us>Z_<hex8>.json`` (browser upload capture).
_TELEOP_TRACE_FILE_PATTERN = re.compile(
    r"^teleop_trace_(\d{8}T\d{6}Z|session_\d{8}T\d{6}Z_[0-9a-f]{8}|browser_\d{8}T\d{6}_\d{6}Z_[0-9a-f]{8})\.json$"
)
_TELEOP_TRACE_MAX_FILES = 50
# B7 control keys ride the same runtime-settings channel as the other live
# teleop controls, but they are DURABLE (never reset as session-only; see
# _reset_session_teleop_settings and LauncherSettingsRepository.save).
_SESSION_TELEOP_FIELDS = frozenset({
    *TELEOP_SETTING_OPTIONS,
    "natural_wrist_arc",
    "control_scheme",
    "control_bindings",
})
# Durable live controls: excluded from the per-session reset that clears the
# workspace/trigger/smoothing choices after each backend session.  E1.1: the
# two speed modes are durable like the arc/mapping preferences, so a normal
# restart preserves the operator's selected speeds.
_DURABLE_TELEOP_FIELDS = frozenset({
    "natural_wrist_arc",
    "control_scheme",
    "control_bindings",
    "gripper_speed_mode",
    "wrist_roll_speed_mode",
})


def _teleop_field_value(settings, key):
    """Read one live teleop control tolerating settings without B7 attrs.

    Older settings-like objects (and test doubles) predate the B7 fields;
    they behave exactly as before (Standard) instead of raising.  The E1
    wrist roll speed field is likewise tolerant (missing key -> Normal).
    """
    if key == "control_scheme":
        return normalize_control_scheme(getattr(settings, "control_scheme", "Standard"))
    if key == "control_bindings":
        stored = normalize_control_bindings(getattr(settings, "control_bindings", None))
        return dict(stored) if stored is not None else standard_control_bindings()
    if key == "wrist_roll_speed_mode":
        # Normalized like every other E1 edge: a stored garbage value
        # ("slow"/"TURBO"/"") can never propagate raw into the result-file
        # merge or the runtime YAML writer (both read through here).
        return normalize_wrist_roll_speed_mode(
            getattr(settings, "wrist_roll_speed_mode", "Normal")
        )
    if key == "gripper_speed_mode":
        # E1.1 symmetric hardening for the same reason.
        return normalize_gripper_speed_mode(
            getattr(settings, "gripper_speed_mode", "Normal")
        )
    return getattr(settings, key)


def _control_bindings_yaml(bindings) -> str:
    """Render stored bindings as an inline YAML mapping (values escaped)."""
    normalized = normalize_control_bindings(bindings)
    if normalized is None:
        normalized = standard_control_bindings()
    entries = ", ".join(
        f"{input_id}: {json.dumps(normalized[input_id], ensure_ascii=False)}"
        for input_id in CONTROL_INPUT_IDS
        if input_id in normalized
    )
    return "{ " + entries + " }"
_RUNTIME_CLAMP_FIELDS = frozenset(
    {
        "joint_movement_clamp",
        "joint_movement_clamp_custom_deg",
        "end_effector_movement_clamp",
        "end_effector_movement_clamp_custom_cm",
    }
)
_TELEOP_SETTINGS_STOPPED_STATUSES = frozenset(
    {"idle", "failed", "succeeded", "cancelled"}
)
_RUNTIME_SETTINGS_RESULT_NAME = ".runtime_settings_applied.json"


class HeadlessBrowserSupervisor:
    """Compose the reusable browser lifecycle pieces without importing Tk.

    ``launch_server`` is deliberately an injected physical-platform adapter.
    It receives the immutable settings, cancellation event, command payload,
    and resolved camera assignments. The Windows platform adapter owns the
    USB/camera setup without changing robot behavior. ``backend_process`` is
    optional, but when supplied must share
    this composition's lifecycle; its stdout events can then be sent to
    :meth:`queue_event` directly.
    """

    def __init__(
        self,
        *,
        config_path: str | Path,
        launch_server: Callable[
            [LauncherSettings, object, Mapping[str, Any], Sequence[Mapping[str, object]]],
            bool,
        ],
        stop_server: Callable[[ShutdownRequest], None],
        camera_coordinator: BrowserCameraCoordinator | None = None,
        dataset_workspace: DatasetWorkspaceService | None = None,
        dataset_validation: DatasetValidationController | None = None,
        dataset_fusion: DatasetFusionController | None = None,
        training: TrainingCheckpointController | None = None,
        optional_policy_environments: OptionalPolicyEnvironmentService | None = None,
        policy_pose: PolicyPoseController | None = None,
        policy_readiness: Callable[[], PolicyPoseReadiness] | None = None,
        calibration: CalibrationService | None = None,
        health: SystemHealthService | None = None,
        camera_snapshot: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        camera_profile_restart: Callable[[object], Mapping[str, Any]] | None = None,
        launcher_restart: Callable[[], Mapping[str, Any]] | None = None,
        backend_process: object | None = None,
        backend_exit_cleanup: Callable[[], object] | None = None,
        settings_repository: object | None = None,
        request_exit: object | None = None,
        profile_requires_new_dataset: bool = False,
        log: Callable[[str], None] | None = None,
    ) -> None:
        if not callable(launch_server) or not callable(stop_server):
            raise TypeError("launch_server and stop_server must be callable")
        if log is not None and not callable(log):
            raise TypeError("log must be callable")
        exit_callback = request_exit if callable(request_exit) else getattr(
            request_exit, "set", None
        )
        if request_exit is not None and not callable(exit_callback):
            raise TypeError("request_exit must be callable or an event")

        self.settings_repository = (
            settings_repository
            if settings_repository is not None
            else LauncherSettingsRepository(Path(config_path))
        )
        if not all(
            callable(getattr(self.settings_repository, method, None))
            for method in ("load", "save")
        ):
            raise TypeError("settings_repository must provide load and save")
        self.recording_target = BrowserRecordingTargetService(Path(config_path))
        self._quest_capture_command_path = (
            Path(config_path).resolve().parent / ".quest_motion_capture_command.json"
        )
        self._teleop_trace_command_path = (
            Path(config_path).resolve().parent / _TELEOP_TRACE_COMMAND_NAME
        )
        self._teleop_trace_status_path = (
            Path(config_path).resolve().parent / _TELEOP_TRACE_STATUS_NAME
        )
        # These switches belong to a running dashboard session, not the saved
        # preferences. Server restarts reuse this instance and keep user choices.
        self._settings = self.settings_repository.load().updated(
            dummy_mode=False, no_cameras_mode=False, recording_enabled=True,
        )
        self._profile_requires_new_dataset = bool(profile_requires_new_dataset)
        self._launch_server = launch_server
        self._stop_server = stop_server
        self._camera = camera_coordinator
        if (dataset_workspace is None) != (dataset_validation is None):
            raise ValueError("dataset workspace and validation must be configured together")
        self._datasets = dataset_workspace
        self._validation = dataset_validation
        self._fusion = dataset_fusion
        self._training = training
        self._optional_policy_environments = optional_policy_environments
        self._policy_pose = policy_pose
        self._policy_readiness = policy_readiness
        self._policy_task_instruction: str | None = None
        self._policy_action_smoothing = "off"
        self._calibration = calibration
        self._health = health
        self._camera_snapshot = camera_snapshot
        self._camera_profile_restart = camera_profile_restart
        self._launcher_restart = launcher_restart

        if (policy_pose is None) != (policy_readiness is None):
            raise ValueError("policy controller and readiness provider must be configured together")
        self._request_exit = exit_callback
        # Optional HTTP resources belong to the application composition, not
        # this lifecycle owner.  The application explicitly enables them only
        # when their URL/provider is actually wired.
        self._supported_reads = _BASE_READS
        self._external_log = log
        self._last_error: str | None = None
        self._runtime_telemetry = RuntimeTelemetry(
            control_target_hz=self._settings.teleop_frequency
        )
        self._runtime_settings_generation = 0
        self._runtime_settings_applied_generation = 0
        self._runtime_settings_result_fingerprint: str | None = None
        self._runtime_settings_pending: dict[str, Any] | None = None
        self._runtime_settings_apply_state = "applied"
        self._runtime_settings_apply_error: str | None = None
        self._applied_teleop_settings = {
            key: _teleop_field_value(self._settings, key)
            for key in (*_SESSION_TELEOP_FIELDS, *_RUNTIME_CLAMP_FIELDS)
        }
        self._normal_log_compactor = NormalModeLogCompactor()
        lifecycle = (
            backend_process.lifecycle
            if backend_process is not None
            else BackendLifecycle()
        )
        self.backend_process = backend_process
        if backend_exit_cleanup is not None and not callable(backend_exit_cleanup):
            raise TypeError("backend_exit_cleanup must be callable")
        self._backend_exit_cleanup = backend_exit_cleanup
        self.backend = SupervisorBackend(
            launch_server=self._launch_after_preflight,
            stop_server=self._stop_server,
            settings_provider=lambda: self._settings,
            lifecycle=lifecycle,
            busy_reason=self._busy_reason,
        )
        if backend_process is not None and backend_process.lifecycle is not self.backend.lifecycle:
            raise ValueError("backend_process must share the supervisor lifecycle")

        def filter_control_log(line: str) -> str | None:
            clean = str(line).strip("\r\n")
            if not clean or should_hide_log_line(
                clean, debug_enabled=self._settings.debug_logs
            ):
                return None
            return clean

        self.host = SupervisorHost(
            execute_command=self._execute_command,
            build_observation=self._build_observation,
            apply_event=self._apply_event,
            recover=self._recover,
            on_start_accepted=self.backend.accept_start_request,
            on_stop_requested=self.backend.request_stop_cancellation,
            lifecycle=self.backend.lifecycle,
            log_buffer=FilteredLogBuffer(
                capacity=2000, filter_line=filter_control_log
            ),
        )
        if self._camera is not None:
            # The coordinator owns scan state only.  It consumes its pending
            # launch before calling this exact-once continuation.
            self._camera.start_callback = self._resume_camera_start
            self._camera.event_sink = self.queue_event
            self._camera.log = self._log

    def set_restart_coordinator(self, coordinator: object) -> None:
        if self.host.is_running:
            raise RuntimeError("Cannot configure restart coordinator while running")
        self._restart_coordinator = coordinator

    @property
    def settings(self) -> LauncherSettings:
        """Return the immutable desired configuration for the next launch."""
        return self._settings

    @property
    def recording_active(self) -> bool:
        """Report only an episode currently observed as recording."""
        return self._runtime_telemetry.recording_status == "recording"

    @property
    def supported_commands(self) -> frozenset[str]:
        """Expose the intentionally small command surface of this shell."""
        commands = HEADLESS_CORE_COMMANDS
        if self._datasets is not None:
            commands |= PART_2_COMMANDS
            if self._fusion is None:
                commands -= {
                    "dataset.fusion.review", "dataset.fusion.start", "dataset.fusion.cancel"
                }
        if self._training is not None:
            commands |= {
                "training.config", "training.start", "training.stop", "training.output.open",
                "checkpoint.select", "checkpoint.select_path",
            }
        if self._optional_policy_environments is not None:
            commands |= {"policy.environment.install", "policy.environment.uninstall"}
        if self._policy_pose is not None:
            commands |= {
                "policy.start", "policy.stop", "policy.pose", "policy.config",
                "server.reset_pose",
            }
        if self._calibration is not None:
            commands |= {"calibration.import", "calibration.delete"}
        if self._health is not None:
            commands |= {"health.refresh", "health.repair", "health.certificates"}
        if self._camera_profile_restart is not None:
            commands |= {"camera.profile.restart"}
        if self._launcher_restart is not None:
            commands |= {"launcher.restart"}
        if self._camera is None:
            commands -= {
                "camera.scan",
                "camera.roles",
                "camera.assignment.cancel",
            }
        if self._request_exit is not None:
            commands |= {"launcher.exit"}
        return commands

    @property
    def supported_reads(self) -> frozenset[str]:
        """Return only management reads backed by the current application."""
        return self._supported_reads

    def configure_read_capabilities(self, reads: Sequence[str]) -> None:
        """Configure optional API reads before the owner starts."""
        if self.host.is_running:
            raise RuntimeError("Cannot configure reads while the supervisor is running")
        selected = frozenset(reads)
        unknown = selected - _KNOWN_READS
        if unknown:
            raise ValueError(f"Unknown read capabilities: {sorted(unknown)!r}")
        if not _BASE_READS.issubset(selected):
            raise ValueError("Core read capabilities cannot be disabled")
        self._supported_reads = selected

    def start(self) -> bool:
        """Start the owner thread once."""
        return self.host.start()

    def stop(self) -> None:
        """Stop the owner thread and release only the assignment preview."""
        if self._validation is not None:
            self._validation.shutdown()
        if self._fusion is not None and self._fusion.active:
            self._fusion.cancel()
        if self._training is not None:
            self._training.shutdown()
        if self._optional_policy_environments is not None:
            self._optional_policy_environments.shutdown()
        if self._policy_pose is not None:
            self._policy_pose.shutdown()
        self.host.stop()
        if self._camera is not None:
            self._camera.stop_preview()

    def join(self, timeout: float | None = None) -> bool:
        return self.host.join(timeout)

    def run_once(self) -> bool:
        self._consume_runtime_settings_result()
        return self.host.run_once()

    @property
    def _runtime_settings_result_path(self) -> Path:
        return self.recording_target.config_path.resolve().parent / _RUNTIME_SETTINGS_RESULT_NAME

    def _consume_runtime_settings_result(self) -> None:
        """Consume only an explicit CLI apply result, never desired YAML alone."""
        path = self._runtime_settings_result_path
        try:
            raw = path.read_text(encoding="utf-8")
            fingerprint = raw
            document = json.loads(raw)
        except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
            return
        if fingerprint == self._runtime_settings_result_fingerprint:
            return
        self._runtime_settings_result_fingerprint = fingerprint
        if not isinstance(document, Mapping):
            return
        generation = document.get("generation", 0)
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            return
        applied = document.get("settings")
        if not isinstance(applied, Mapping):
            return
        status = document.get("status")
        source = document.get("source", "desktop")
        if source not in {"desktop", "vr"}:
            return
        pending = self._runtime_settings_pending
        if pending is not None and (
            source != "desktop" or generation != pending["generation"]
        ):
            # A newer VR-owned transaction can only appear if an older
            # controller loop raced the desktop request. Resolve the desktop
            # request as rejected rather than leaving the dashboard pending;
            # never treat the VR result as its acknowledgement.
            if source == "vr" and generation >= pending["generation"]:
                self._settings = pending["previous"]
                self._write_runtime_settings_file()
                self._runtime_settings_pending = None
                self._runtime_settings_apply_state = "rejected"
                self._runtime_settings_apply_error = "runtime_settings_channel_conflict"
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            return
        if status != "applied":
            if pending is not None:
                self._settings = pending["previous"]
                self._write_runtime_settings_file()
                self._runtime_settings_pending = None
            self._runtime_settings_apply_state = "rejected"
            self._runtime_settings_apply_error = str(document.get("error") or "runtime_settings_apply_failed")
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        candidate = {
            key: applied[key]
            for key in (*_SESSION_TELEOP_FIELDS, *_RUNTIME_CLAMP_FIELDS)
            if key in applied
        }
        # Stale result files may still carry the shelved reduced key or the
        # abandoned pivot key; the known-fields filter above drops both (no
        # wedge).  A missing Natural Arc falls back to the previous value.
        if "natural_wrist_arc" not in candidate:
            fallback_settings = pending["previous"] if pending is not None else self._settings
            candidate["natural_wrist_arc"] = getattr(fallback_settings, "natural_wrist_arc", "Off")
        # Older CLI result writers predate B7 and omit the control keys.  A
        # missing scheme/bindings pair is only backward-compatible when it
        # leaves the requested durable values unchanged; a pending explicit
        # update is still rejected until a B7-aware result confirms it.
        # Unknown stored/transported schemes stay conservative (-> Standard).
        if "control_scheme" not in candidate:
            fallback_settings = pending["previous"] if pending is not None else self._settings
            candidate["control_scheme"] = _teleop_field_value(
                fallback_settings, "control_scheme"
            )
        else:
            candidate["control_scheme"] = normalize_control_scheme(
                candidate["control_scheme"]
            )
        if "control_bindings" not in candidate:
            fallback_settings = pending["previous"] if pending is not None else self._settings
            candidate["control_bindings"] = _teleop_field_value(
                fallback_settings, "control_bindings"
            )
        else:
            stored = normalize_control_bindings(candidate["control_bindings"])
            candidate["control_bindings"] = (
                dict(stored) if stored is not None else standard_control_bindings()
            )
        # E1: older CLI result writers predate the wrist roll speed mode
        # and omit it. A missing wrist mode falls back to the previous
        # value (like the control scheme above); a present value
        # normalizes conservatively to Slow/Normal/Fast.
        if "wrist_roll_speed_mode" not in candidate:
            fallback_settings = pending["previous"] if pending is not None else self._settings
            candidate["wrist_roll_speed_mode"] = _teleop_field_value(
                fallback_settings, "wrist_roll_speed_mode"
            )
        else:
            candidate["wrist_roll_speed_mode"] = normalize_wrist_roll_speed_mode(
                candidate["wrist_roll_speed_mode"]
            )
        # E1.1: symmetric gripper fallback for result files that omit the
        # speed (very old writers). A missing gripper mode falls back to the
        # previous value; a present value normalizes conservatively.
        if "gripper_speed_mode" not in candidate:
            fallback_settings = pending["previous"] if pending is not None else self._settings
            candidate["gripper_speed_mode"] = normalize_gripper_speed_mode(
                getattr(fallback_settings, "gripper_speed_mode", "Normal")
            )
        else:
            candidate["gripper_speed_mode"] = normalize_gripper_speed_mode(
                candidate["gripper_speed_mode"]
            )
        # Tolerant read edge: a stale result value normalizes to Off/On.
        candidate["natural_wrist_arc"] = normalize_natural_wrist_arc(
            candidate["natural_wrist_arc"]
        )
        if len(candidate) != len(_SESSION_TELEOP_FIELDS | _RUNTIME_CLAMP_FIELDS):
            return
        if pending is not None and candidate != {
            key: pending["desired"][key]
            for key in (*_SESSION_TELEOP_FIELDS, *_RUNTIME_CLAMP_FIELDS)
        }:
            return
        try:
        # ``LauncherSettingsRepository.save`` intentionally strips the
            # three session-only controls while retaining confirmed clamp
            # values and the durable arc/control/speed preferences.
            if pending is None:
                # A VR/Quest-applied change arrives with no desktop
                # transaction in flight: persist the durable control mapping
                # (scheme + draft bindings) into the supervisor's settings
                # exactly like the Natural Arc preference, so a later
                # file write (session reset, unrelated desktop edit,
                # reject-restore) emits the Quest-applied values instead of
                # reverting them, and a backend restart reloads them.
                # Canonical durable source: every member of
                # _DURABLE_TELEOP_FIELDS plus the durable clamp fields.
                changes = {
                    key: candidate[key]
                    for key in (_DURABLE_TELEOP_FIELDS | _RUNTIME_CLAMP_FIELDS)
                    if getattr(self._settings, key) != candidate[key]
                }
                if changes:
                    self._settings = self._settings.updated(**changes)
            self.settings_repository.save(self._settings)
        except Exception as exc:
            self._log(f"Failed to persist applied runtime settings: {exc}")
            return
        self._applied_teleop_settings = dict(candidate)
        self._runtime_settings_applied_generation = generation
        self._runtime_settings_pending = None
        self._runtime_settings_apply_state = "applied"
        self._runtime_settings_apply_error = None
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def queue_event(self, event: Mapping[str, Any]) -> None:
        self.host.queue_event(event)

    def configure_policy_pose(
        self,
        controller: PolicyPoseController,
        readiness: Callable[[], PolicyPoseReadiness],
    ) -> None:
        """Bind the concrete signed transport before the owner starts."""
        if self.host.is_running:
            raise RuntimeError("Cannot configure policy transport while running")
        if not isinstance(controller, PolicyPoseController) or not callable(readiness):
            raise TypeError("A policy controller and readiness callback are required")
        self._policy_pose = controller
        self._policy_readiness = readiness

    def configure_restart_commands(
        self,
        *,
        camera_profile_restart: Callable[[object], Mapping[str, Any]],
        launcher_restart: Callable[[], Mapping[str, Any]],
    ) -> None:
        if self.host.is_running:
            raise RuntimeError("Cannot configure restart commands while running")
        if not callable(camera_profile_restart) or not callable(launcher_restart):
            raise TypeError("Restart callbacks must be callable")
        self._camera_profile_restart = camera_profile_restart
        self._launcher_restart = launcher_restart

    def dispatch_command(self, action: str, envelope: Mapping[str, Any]) -> dict[str, Any]:
        command_type = (
            f"server.{action}" if action in {"start", "stop"} else action
        )
        if command_type not in self.supported_commands:
            return {
                "status": "rejected",
                "reason_code": "unsupported_headless_command",
            }
        return self.host.dispatch_command(action, envelope)

    def update_settings(self, **changes: Any) -> LauncherSettings:
        """Persist a desired-settings change made by a trusted embedding host."""
        if mutation_rejection(self.backend.lifecycle.snapshot()["status"] != "idle"):
            raise RuntimeError("Settings cannot change during a server transition")
        self._settings = self._settings.updated(**changes)
        self.settings_repository.save(self._settings)
        return self._settings

    def persist_camera_profile(self, resolution: str, fps: int) -> None:
        self._persist_settings(camera_resolution=resolution, camera_fps=str(fps))

    def _busy_reason(self) -> str | None:
        if self._fusion is not None and self._fusion.active:
            return "dataset_fusion_active"
        if self._camera is not None and self._camera.state.pending_start is not None:
            return "camera_assignment_active"
        return None

    def _execute_command(self, command: Mapping[str, Any]) -> Mapping[str, Any]:
        command_type = command.get("type")
        if command_type not in self.supported_commands:
            return {"status": "rejected", "reason_code": "unsupported_headless_command"}
        if command_type == "server.start":
            try:
                result = self._start(command)
            except Exception:
                self.backend.reject_admitted_start("start_preflight_failed")
                raise
            if result.get("status") != "succeeded":
                self.backend.reject_admitted_start(
                    str(result.get("reason_code") or "start_preflight_rejected")
                )
            return result
        if command_type == "server.stop":
            return self._stop_command(command)
        if command_type == "launcher.exit":
            reason = self._settings_change_interlock()
            if reason is not None:
                return {"status": "rejected", "reason_code": reason}
            assert self._request_exit is not None
            self._request_exit()
            return {"status": "succeeded"}
        if command_type == "launcher.restart":
            assert self._launcher_restart is not None
            return dict(self._launcher_restart())
        if command_type == "camera.profile.restart":
            assert self._camera_profile_restart is not None
            return dict(self._camera_profile_restart(command.get("payload")))
        if command_type in {
            "camera.profile",
            "launcher.toggles",
            "recording.config",
        }:
            reason = self._settings_change_interlock()
            if reason is not None:
                return {"status": "rejected", "reason_code": reason}
        if command_type == "camera.profile":
            return self._set_camera_profile(command.get("payload"))
        if command_type == "launcher.toggles":
            return self._set_launcher_toggles(command.get("payload"))
        if command_type == "teleop.settings":
            return self._set_teleop_settings(command.get("payload"))
        if command_type == "teleop.capture":
            return self._set_teleop_capture(command.get("payload"))
        if command_type == "teleop.trace":
            return self._set_teleop_trace(command.get("payload"))
        if command_type == "recording.config":
            return self._set_recording_config(command.get("payload"))
        if command_type in PART_2_COMMANDS:
            return self._execute_dataset_command(command_type, command.get("payload"))
        if command_type.startswith("training.") or command_type.startswith("checkpoint."):
            return self._execute_training_command(command_type, command.get("payload"))
        if command_type == "policy.config":
            return self._set_policy_config(command.get("payload"))
        if command_type.startswith("policy.environment."):
            return self._execute_optional_environment_command(command_type, command.get("payload"))
        if command_type.startswith("policy.") or command_type == "server.reset_pose":
            return self._execute_policy_command(command_type, command.get("payload"))
        if command_type.startswith("calibration."):
            return self._execute_calibration_command(command_type, command.get("payload"))
        if command_type.startswith("health."):
            return self._execute_health_command(command_type)
        if self._camera is None:
            return {"status": "rejected", "reason_code": "camera_workflow_unavailable"}
        if command_type == "camera.scan":
            if self.backend.lifecycle.snapshot()["status"] != "idle":
                return {"status": "rejected", "reason_code": "server_must_be_stopped"}
            return self._scan_cameras()
        if command_type == "camera.assignment.cancel":
            launch_id = command.get("payload", {}).get("launch_id")
            if not self._camera.cancel(launch_id, stop_scan=True):
                return {"status": "rejected", "reason_code": "stale_camera_assignment"}
            # Camera-role confirmation is part of an admitted server start.
            # Cancelling only the preview worker used to clear the camera
            # state while leaving the shared lifecycle in ``starting``
            # forever.  Reuse the backend's existing process-less start
            # cancellation path so the startup cancel latch and lifecycle
            # transition remain atomic and no hardware stop is attempted.
            # This command is already running on the owner thread, so it did
            # not pass through ``SupervisorHost.dispatch_command``'s
            # admission hook. Explicitly perform that hook before consuming
            # it through the normal backend stop path; the two steps together
            # abort the process-less lifecycle instead of merely latching a
            # cancellation for a later command.
            self.backend.request_stop_cancellation()
            result = self.backend.execute_command({"type": "server.stop", "payload": {}})
            if result.get("status") != "succeeded":
                return result
            return {"status": "succeeded"}
        payload = command.get("payload", {})
        assignments = payload.get("assignments", []) if isinstance(payload, Mapping) else []
        launch_id = payload.get("launch_id") if isinstance(payload, Mapping) else None
        serial_key = payload.get("serial_key") if isinstance(payload, Mapping) else None
        if serial_key is not None:
            set_serial_key = getattr(self._camera, "set_serial_key", None)
            if not callable(set_serial_key):
                return {"status": "rejected", "reason_code": "serial_selection_unavailable"}
            serial_result = set_serial_key(serial_key)
            if serial_result.get("status") != "succeeded":
                return serial_result
        return self._camera.apply_roles(launch_id, assignments)

    @staticmethod
    def _operation_result(result: object) -> Mapping[str, Any]:
        accepted = bool(getattr(result, "accepted", False))
        response = {"status": "succeeded" if accepted else "rejected"}
        reason = getattr(result, "reason_code", None)
        if reason:
            response["reason_code"] = reason
        message = getattr(result, "message", None)
        if message:
            response["message"] = message
        return response

    def _execute_training_command(self, command_type: str, payload: object) -> Mapping[str, Any]:
        assert self._training is not None
        payload = payload if isinstance(payload, Mapping) else {}
        if command_type == "training.config":
            return self._operation_result(self._training.configure(payload))
        if command_type == "training.start":
            # Symmetric with ``_fusion_conflict_reason``: a multi-minute fusion
            # (heavy Parquet/video copies plus its disk-space reservation) must
            # not run while training writes checkpoints to the same volume.
            if self._fusion is not None and self._fusion.active:
                return {"status": "rejected", "reason_code": "dataset_fusion_active"}
            path = self._datasets.selected_path if self._datasets is not None else None
            valid = self._validation is not None and self._validation.snapshot().status == "succeeded"
            validation_snapshot = self._validation.snapshot() if self._validation is not None else None
            summary = validation_snapshot.summary if validation_snapshot is not None else {}
            dataset_task = summary.get("task_instruction") if isinstance(summary, Mapping) else None
            if not dataset_task and path is not None:
                dataset_task = extract_dataset_task({}, path)
            result = self._training.start(
                dataset_path=str(path or ""), dataset_valid=valid,
                confirm_batch_change=bool(payload.get("confirm_batch_change", False)),
                dataset_task=str(dataset_task) if dataset_task else None,
                tasks_present=bool(summary.get("tasks_present", False)) if isinstance(summary, Mapping) else False,
            )
            if result.accepted:
                snapshot = self._training.snapshot()
                self._ai_log(
                    f"🚀 Training {snapshot.policy_type.upper()} started — "
                    f"{snapshot.total:,} steps.\n"
                )
            return self._operation_result(result)
        if command_type == "training.stop":
            result = self._training.stop()
            if result.accepted:
                self._ai_log("⏹️ Stopping training…\n")
            return self._operation_result(result)
        if command_type == "training.output.open":
            return self._operation_result(self._training.open_output())
        if command_type == "checkpoint.select":
            path = self._datasets.selected_path if self._datasets is not None else None
            result = self._training.select_trained_run(
                str(payload.get("label", "")), str(path or "")
            )
        else:
            result = self._training.select_checkpoint_path(
                str(payload.get("path", ""))
            )
        if result.accepted:
            self._policy_task_instruction = None
        return self._operation_result(result)

    def _execute_policy_command(self, command_type: str, payload: object) -> Mapping[str, Any]:
        assert self._policy_pose is not None and self._policy_readiness is not None
        readiness = self._policy_readiness()
        readiness = replace(
            readiness,
            task_instruction=(
                self._policy_task_instruction
                if self._policy_task_instruction is not None
                else readiness.task_instruction
            ),
            action_smoothing=self._policy_action_smoothing,
        )
        acknowledged = isinstance(payload, Mapping) and payload.get("pose_notice_acknowledged") is True
        if command_type == "policy.start":
            result = self._policy_pose.request_policy_start(readiness, pose_notice_acknowledged=acknowledged)
        elif command_type == "policy.stop":
            result = self._policy_pose.request_policy_stop()
        elif command_type == "policy.pose":
            result = self._policy_pose.request_dataset_pose(readiness, pose_notice_acknowledged=acknowledged)
        else:
            result = self._policy_pose.request_server_reset(readiness, pose_notice_acknowledged=acknowledged)
        return self._operation_result(result)

    def _set_policy_config(self, payload: object) -> Mapping[str, Any]:
        if self._policy_pose is None:
            return {"status": "rejected", "reason_code": "unsupported_headless_command"}
        if self._policy_pose.snapshot().policy_state != "idle":
            return {"status": "rejected", "reason_code": "policy_active"}
        if not isinstance(payload, Mapping):
            return {"status": "rejected", "reason_code": "invalid_payload"}
        task_text = str(payload.get("task_instruction", "")).strip()
        task = normalize_task_instruction(task_text) if task_text else None
        smoothing = payload.get("action_smoothing")
        if (task_text and task is None) or smoothing not in {"off", "light", "balanced"}:
            return {"status": "rejected", "reason_code": "invalid_policy_config"}
        if smoothing != "off":
            try:
                from .training_configuration import get_policy_spec
                policy_type = self._training.snapshot().checkpoint_policy_type
                if not get_policy_spec(policy_type).inference_smoothing_supported:
                    raise ValueError("unsupported")
            except (AttributeError, ValueError):
                return {"status": "rejected", "reason_code": "unsupported_policy_config"}
        self._policy_task_instruction = task
        self._policy_action_smoothing = str(smoothing)
        return {"status": "succeeded"}

    def _execute_optional_environment_command(
        self, command_type: str, payload: object
    ) -> Mapping[str, Any]:
        assert self._optional_policy_environments is not None
        if not isinstance(payload, Mapping) or not isinstance(payload.get("policy"), str):
            return {"status": "rejected", "reason_code": "invalid_payload"}
        try:
            from .training_configuration import get_policy_spec
            spec = get_policy_spec(payload["policy"])
            family = spec.optional_environment
            if family is None:
                return {"status": "rejected", "reason_code": "policy_environment_not_optional"}
            family_name = family.family
            if command_type.endswith("install"):
                # Resolve the pretrained checkpoint id from the same spec that
                # owns the family, so the supervisor stays the single source of
                # truth for which weights id to pre-download.
                download_weights = bool(payload.get("download_weights", False))
                pretrained_id = spec.pretrained_id if download_weights else None
                result = self._optional_policy_environments.install(
                    family_name, pretrained_id=pretrained_id, download_weights=download_weights,
                )
            else:
                result = self._optional_policy_environments.uninstall(
                    family_name, active_use=self._optional_family_active
                )
            return self._operation_result(result)
        except ValueError:
            return {"status": "rejected", "reason_code": "unsupported_policy"}

    def _optional_family_active(self, family: str) -> bool:
        if self._training is not None and self._training.active:
            try:
                from .training_configuration import get_policy_spec
                selected = get_policy_spec(self._training.snapshot().policy_type).optional_environment
                if selected is not None and selected.family == family:
                    return True
            except ValueError:
                return True
        if self._policy_readiness is not None:
            try:
                readiness = self._policy_readiness()
            except Exception:
                return True
            try:
                from .training_configuration import get_policy_spec
                selected = get_policy_spec(readiness.policy_type).optional_environment
                if selected is not None and selected.family == family:
                    return bool(readiness.operation_busy)
            except ValueError:
                return True
        return False

    def _execute_calibration_command(self, command_type: str, payload: object) -> Mapping[str, Any]:
        assert self._calibration is not None
        if self.backend.lifecycle.snapshot()["status"] != "idle":
            return {"status": "rejected", "reason_code": "server_must_be_stopped"}
        try:
            if command_type == "calibration.import":
                payload = payload if isinstance(payload, Mapping) else {}
                self._calibration.import_document(payload.get("filename"), payload.get("content"))
            else:
                self._calibration.delete()
            return {"status": "succeeded"}
        except Exception as exc:
            return {"status": "failed", "reason_code": type(exc).__name__}

    def _execute_health_command(self, command_type: str) -> Mapping[str, Any]:
        assert self._health is not None
        if command_type != "health.refresh" and mutation_rejection(
            self.backend.lifecycle.snapshot()["status"] != "idle"
        ):
            return {"status": "rejected", "reason_code": "server_must_be_stopped"}
        if command_type == "health.refresh":
            self._health.refresh()
            return {"status": "succeeded"}
        result = self._health.repair_install() if command_type == "health.repair" else self._health.ensure_certificates()
        return {"status": "succeeded" if result.succeeded else "failed", **({} if result.succeeded else {"reason_code": "health_operation_failed"})}

    def _fusion_conflict_reason(self) -> str | None:
        """Return an existing lifecycle conflict before starting any fusion helper."""
        if self.backend.lifecycle.snapshot()["status"] != "idle":
            return "server_must_be_stopped"
        if self._validation is not None and self._validation.active:
            return "validation_active"
        if self._training is not None and self._training.active:
            return "training_active"
        if self.recording_active:
            return "recording_active"
        return None

    def _execute_dataset_command(
        self, command_type: str, payload: object
    ) -> Mapping[str, Any]:
        assert self._datasets is not None and self._validation is not None
        if command_type.startswith("dataset.fusion."):
            if self._fusion is None:
                return {"status": "rejected", "reason_code": "unsupported_headless_command"}
            payload = payload if isinstance(payload, Mapping) else {}
            # The browser mints one operation id per submission and sends it
            # here as well as in its envelope's command_id, so the queued
            # command's admission response, this handler's result, and every
            # controller snapshot for the attempt name the same operation
            # (supervisor_api validates the shape).  Non-browser callers leave
            # it None and the controller keeps minting its own ids.
            client_operation = payload.get("operation_id")
            client_operation = (
                client_operation
                if isinstance(client_operation, str) and client_operation
                else None
            )
            if command_type == "dataset.fusion.cancel":
                # Cancellation is scoped: with an expected id the controller
                # refuses to touch any other operation, so a stale tab can
                # never kill another tab's live fusion.
                return (
                    {"status": "succeeded"}
                    if self._fusion.cancel(client_operation)
                    else {"status": "rejected", "reason_code": "fusion_not_active"}
                )
            sources = payload.get("sources", [])
            if command_type == "dataset.fusion.review":
                conflict = self._fusion_conflict_reason()
                if conflict is not None:
                    self._fusion.fail(conflict, client_operation)
                    return {"status": "rejected", "reason_code": conflict}
                if self._fusion.start_review(sources, client_operation):
                    return {
                        "status": "succeeded",
                        "operation_id": client_operation or self._fusion.snapshot().operation_id,
                    }
                # ``start_review`` returned False either because a fusion op is
                # live (its snapshot carries no error worth showing here) or
                # because cheap admission validation rejected this review.
                if self._fusion.active:
                    return {"status": "rejected", "reason_code": "fusion_active"}
                return {
                    "status": "rejected", "reason_code": "fusion_review_unavailable",
                    "message": self._fusion.snapshot().error or "fusion review unavailable",
                }
            conflict = self._fusion_conflict_reason()
            if conflict is not None:
                self._fusion.fail(conflict, client_operation)
                return {"status": "rejected", "reason_code": conflict}
            if self._fusion.active:
                return {"status": "rejected", "reason_code": "fusion_active"}
            try:
                request = FusionRequest(
                    tuple(Path(value) for value in sources),
                    str(payload.get("name", "")),
                    str(payload.get("mode", "all")),
                    int(payload.get("seed", 0)),
                )
            except (TypeError, ValueError):
                return {"status": "rejected", "reason_code": "invalid_payload"}
            if not self._fusion.start(request, client_operation):
                if self._fusion.active:
                    return {"status": "rejected", "reason_code": "fusion_active"}
                error = self._fusion.snapshot().error or "fusion_start_failed"
                return {
                    "status": "rejected",
                    "reason_code": "fusion_start_failed",
                    "message": error,
                }
            return {
                "status": "succeeded",
                "operation_id": client_operation or self._fusion.snapshot().operation_id,
            }
        if command_type == "validation.deep.cancel":
            return (
                {"status": "succeeded"}
                if self._validation.cancel_deep()
                else {"status": "rejected", "reason_code": "validation_not_active"}
            )
        if self._validation.active:
            return {"status": "rejected", "reason_code": "validation_active"}
        if command_type == "validation.deep.start":
            # Symmetric with ``_fusion_conflict_reason``: a deep validation
            # loads the same volumes a running fusion is copying and
            # space-reserving, so it must wait for the fusion to finish.
            if self._fusion is not None and self._fusion.active:
                return {"status": "rejected", "reason_code": "dataset_fusion_active"}
            path = self._datasets.selected_path
            if path is None or not path.is_dir():
                return {"status": "rejected", "reason_code": "dataset_not_found"}
            return (
                {"status": "succeeded"}
                if self._validation.start_deep(path)
                else {"status": "rejected", "reason_code": "validation_active"}
            )
        path = payload.get("path") if isinstance(payload, Mapping) else None
        result = (
            self._datasets.select(path)
            if command_type == "dataset.select"
            else self._datasets.import_path(path)
        )
        if not result.accepted:
            return {"status": "rejected", "reason_code": result.reason_code}
        assert result.path is not None
        if not self._validation.start_quick(result.path):
            return {"status": "failed", "reason_code": "validation_start_failed"}
        # Dataset selection is training/policy context, so keep it in the AI
        # channel.  Runtime teleoperation and recording output remains in the
        # control/teleop channel.
        if self._training is not None:
            self._training.clear_checkpoint_selection()
        self._policy_task_instruction = None
        self._ai_log(
            ("Imported and selected" if result.imported else "Selected")
            + f" dataset: {result.path}\n"
        )
        return {"status": "succeeded"}

    def _settings_change_interlock(self) -> str | None:
        """Keep persisted launch settings stable across active transitions."""
        if self._camera is not None and self._camera.state.pending_start is not None:
            return "camera_assignment_active"
        if self.backend.lifecycle.snapshot()["status"] != "idle":
            return "server_must_be_stopped"
        return None

    def _set_camera_profile(self, payload: object) -> Mapping[str, Any]:
        if not isinstance(payload, Mapping):
            return {"status": "rejected", "reason_code": "unsupported_camera_profile"}
        resolution = payload.get("resolution")
        fps = payload.get("fps")
        if (
            resolution not in CAMERA_RESOLUTION_PRESETS
            or str(fps) not in CAMERA_FPS_PRESETS
        ):
            return {"status": "rejected", "reason_code": "unsupported_camera_profile"}
        self._persist_settings(camera_resolution=resolution, camera_fps=str(fps))
        return {"status": "succeeded"}

    def _set_launcher_toggles(self, payload: object) -> Mapping[str, Any]:
        expected = {"dummy_mode", "no_cameras_mode", "debug_logs"}
        if (
            not isinstance(payload, Mapping)
            or set(payload) != expected
            or any(not isinstance(value, bool) for value in payload.values())
        ):
            return {"status": "rejected", "reason_code": "invalid_payload"}
        self._persist_settings(**dict(payload))
        return {"status": "succeeded"}

    def _set_teleop_settings(self, payload: object) -> Mapping[str, Any]:
        if not is_valid_teleop_settings_payload(payload):
            return {"status": "rejected", "reason_code": "unsupported_teleop_setting"}
        # The control loop reads ``cfg.fps`` once at backend startup.  A live
        # dashboard edit cannot change that loop safely, so do not persist a
        # different target or publish misleading telemetry while the backend
        # owns the runtime.  The stopped path remains the durable one-shot
        # configuration for the next launch.
        lifecycle_status = self.backend.lifecycle.snapshot()["status"]
        if (
            lifecycle_status not in _TELEOP_SETTINGS_STOPPED_STATUSES
            and payload["teleop_frequency"] != self._settings.teleop_frequency
        ):
            return {
                "status": "rejected",
                "reason_code": "teleop_frequency_restart_required",
            }
        requested_clamp = payload.get(
            "joint_movement_clamp", self._settings.joint_movement_clamp
        )
        requested_ee_clamp = payload.get(
            "end_effector_movement_clamp", self._settings.end_effector_movement_clamp
        )
        requested_custom_cm = float(payload.get(
            "end_effector_movement_clamp_custom_cm",
            self._settings.end_effector_movement_clamp_custom_cm,
        ))
        requested_joint_custom_deg = float(payload.get(
            "joint_movement_clamp_custom_deg",
            self._settings.joint_movement_clamp_custom_deg,
        ))
        # The legacy dashboard validates the exact key set at its HTTP edge.
        # Preserve its owner-side option validation here. Clamp changes are
        # durable and are also published to the running backend's atomic live
        # settings channel; frequency remains desktop-restart-only above.
        changes = {
            key: payload[key]
            for key in TELEOP_SETTING_OPTIONS
        }
        # Shelved reduced keys and the abandoned pivot key in old payloads
        # are ignored, not applied (the contract already drops them).
        changes["natural_wrist_arc"] = payload.get(
            "natural_wrist_arc",
            getattr(self._settings, "natural_wrist_arc", "Off"),
        )
        # B7 control mapping.  The payload passed contract validation, so the
        # scheme is a known option and bindings (when present) are a Mapping
        # with known input keys and string values.  An invalid Custom DRAFT
        # is stored verbatim; the runtime EFFECTIVE config falls back to
        # Standard at apply/display time.  Unknown stored schemes stay
        # conservative (-> Standard).
        changes["control_scheme"] = normalize_control_scheme(
            payload.get(
                "control_scheme",
                getattr(self._settings, "control_scheme", "Standard"),
            )
        )
        if "control_bindings" in payload:
            stored = normalize_control_bindings(payload["control_bindings"])
            changes["control_bindings"] = (
                dict(stored)
                if stored is not None
                else _teleop_field_value(self._settings, "control_bindings")
            )
        else:
            changes["control_bindings"] = _teleop_field_value(
                self._settings, "control_bindings"
            )
        changes["teleop_frequency"] = payload["teleop_frequency"]
        changes["joint_movement_clamp"] = requested_clamp
        changes["joint_movement_clamp_custom_deg"] = requested_joint_custom_deg
        changes["end_effector_movement_clamp"] = requested_ee_clamp
        changes["end_effector_movement_clamp_custom_cm"] = requested_custom_cm
        if lifecycle_status not in _TELEOP_SETTINGS_STOPPED_STATUSES:
            if self._runtime_settings_pending is not None:
                return {"status": "rejected", "reason_code": "teleop_apply_pending"}
            previous = self._settings
            self._settings = self._settings.updated(**changes)
            generation = self._runtime_settings_generation + 1
            self._runtime_settings_pending = {
                "generation": generation,
                "previous": previous,
                "desired": dict(self._applied_teleop_settings) | {
                    key: _teleop_field_value(self._settings, key)
                    for key in (*_SESSION_TELEOP_FIELDS, *_RUNTIME_CLAMP_FIELDS)
                },
            }
            self._runtime_settings_apply_state = "pending"
            self._runtime_settings_apply_error = None
            self._write_runtime_settings_file()
            self._runtime_telemetry.control_target_hz = payload["teleop_frequency"]
            return {
                "status": "succeeded",
                "apply_status": "pending",
                "generation": generation,
            }
        self._persist_settings(**changes)
        self._applied_teleop_settings = {
            key: _teleop_field_value(self._settings, key)
            for key in (*_SESSION_TELEOP_FIELDS, *_RUNTIME_CLAMP_FIELDS)
        }
        self._runtime_settings_apply_state = "applied"
        self._runtime_settings_apply_error = None
        self._runtime_telemetry.control_target_hz = payload["teleop_frequency"]
        return {"status": "succeeded"}

    def _set_teleop_capture(self, payload: object) -> Mapping[str, Any]:
        if (
            not isinstance(payload, Mapping)
            or set(payload) != {"enabled"}
            or not isinstance(payload["enabled"], bool)
        ):
            return {"status": "rejected", "reason_code": "invalid_payload"}
        if self.backend.lifecycle.snapshot()["status"] != "running":
            return {"status": "rejected", "reason_code": "server_must_be_running"}
        command = {
            "enabled": payload["enabled"],
            "requested_at": time.time(),
        }
        temporary = self._quest_capture_command_path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(command), encoding="utf-8")
            temporary.replace(self._quest_capture_command_path)
        except OSError as exc:
            self._log(f"Quest capture command failed: {exc}")
            return {"status": "failed", "reason_code": "capture_command_failed"}
        return {"status": "succeeded"}

    def _set_teleop_trace(self, payload: object) -> Mapping[str, Any]:
        """Request one server-side D1B trace transition via the CLI handoff.

        The desktop dashboard drives the backend's existing D1B session
        rings only; nothing here touches the browser-local headset capture.
        """
        if (
            not isinstance(payload, Mapping)
            or set(payload) != {"action"}
            or payload["action"] not in _TELEOP_TRACE_ACTIONS
        ):
            return {"status": "rejected", "reason_code": "invalid_payload"}
        if self.backend.lifecycle.snapshot()["status"] != "running":
            return {"status": "rejected", "reason_code": "server_must_be_running"}
        if not self._settings.debug_logs:
            return {"status": "rejected", "reason_code": "trace_unavailable"}
        command = {
            "action": payload["action"],
            "requested_at": time.time(),
            "request_id": f"{time.time_ns():x}",
        }
        temporary = self._teleop_trace_command_path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(command), encoding="utf-8")
            temporary.replace(self._teleop_trace_command_path)
        except OSError as exc:
            self._log(f"Teleop trace command failed: {exc}")
            return {"status": "failed", "reason_code": "trace_command_failed"}
        return {"status": "succeeded"}

    def _teleop_trace_runtime_dir(self) -> Path:
        """Return the `_runtime` dir shared with the backend process.

        The WSL backend starts with its checkout as cwd and writes relative
        ``_runtime/teleop_trace_*.json`` dumps; the config file lives at the
        checkout root, so ``config.parent/_runtime`` is the same directory
        the supervisor sees natively on Windows.
        """
        return self.recording_target.config_path.resolve().parent / "_runtime"

    def _read_teleop_trace_status(self) -> Mapping[str, Any]:
        try:
            document = json.loads(
                self._teleop_trace_status_path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return {}
        return document if isinstance(document, Mapping) else {}

    def _teleop_trace_snapshot(self) -> Mapping[str, Any]:
        """Describe the server-side D1B session trace without copying records.

        Records stay in the backend rings (the headset panel's cheap
        ``count()`` rule applies); the snapshot carries only the status
        sidecar plus the genuine artifact listing.
        """
        status = self._read_teleop_trace_status()
        files: list[dict[str, Any]] = []
        try:
            runtime_dir = self._teleop_trace_runtime_dir()
            candidates = [
                path
                for path in runtime_dir.glob("teleop_trace_*.json")
                if path.is_file()
                and _TELEOP_TRACE_FILE_PATTERN.fullmatch(path.name) is not None
            ]
            candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
            for path in candidates[:_TELEOP_TRACE_MAX_FILES]:
                try:
                    stat = path.stat()
                except OSError:
                    continue
                try:
                    modified = datetime.fromtimestamp(
                        stat.st_mtime, tz=timezone.utc
                    ).isoformat().replace("+00:00", "Z")
                except (OSError, OverflowError, ValueError):
                    modified = None
                files.append(
                    {
                        "name": path.name,
                        "size_bytes": stat.st_size,
                        "modified_at": modified,
                    }
                )
        except OSError:
            files = []
        recording = status.get("recording")
        records = status.get("records")
        session = status.get("session")
        return {
            "origin": "server_d1b_session",
            "available": bool(self._settings.debug_logs),
            "session": session if session in _TELEOP_TRACE_SESSIONS else "idle",
            "recording": recording if isinstance(recording, bool) else False,
            "records": records if isinstance(records, int) and records >= 0 else 0,
            "last_path": (
                status.get("last_path")
                if isinstance(status.get("last_path"), str)
                else None
            ),
            "updated_at": (
                status.get("updated_at")
                if isinstance(status.get("updated_at"), str)
                else None
            ),
            "files": files,
        }

    def read_teleop_trace_file(self, name: object) -> Path | None:
        """Resolve one allowlisted trace artifact for download, or None.

        Serves only genuine ``teleop_trace_*.json`` names; the resolved
        path must stay contained inside the shared runtime dir.
        """
        if (
            not isinstance(name, str)
            or _TELEOP_TRACE_FILE_PATTERN.fullmatch(name) is None
        ):
            return None
        try:
            runtime_dir = self._teleop_trace_runtime_dir().resolve()
            candidate = (runtime_dir / name).resolve()
        except (OSError, ValueError):
            return None
        if candidate != runtime_dir and runtime_dir not in candidate.parents:
            return None
        try:
            return candidate if candidate.is_file() else None
        except OSError:
            return None

    def _set_recording_config(self, payload: object) -> Mapping[str, Any]:
        required = {
            "enabled",
            "dataset_name",
            "repository_id",
            "push_to_hub",
        }
        if (
            not isinstance(payload, Mapping)
            or set(payload) not in (required, required | {"reset_after_recording"})
            or not isinstance(payload["enabled"], bool)
            or not isinstance(payload["dataset_name"], str)
            or not 1 <= len(payload["dataset_name"].strip()) <= 120
            or not isinstance(payload["repository_id"], str)
            or len(payload["repository_id"].strip()) > 255
            or not isinstance(payload["push_to_hub"], bool)
            or (
                "reset_after_recording" in payload
                and not isinstance(payload["reset_after_recording"], bool)
            )
            or (payload["push_to_hub"] and not payload["repository_id"].strip())
        ):
            return {"status": "rejected", "reason_code": "invalid_payload"}
        requested_name = payload["dataset_name"].strip()
        normalized_name = recording_dataset_dirname(requested_name)
        if normalized_name != requested_name:
            return {"status": "rejected", "reason_code": "invalid_dataset_name"}
        self._persist_settings(
            recording_enabled=payload["enabled"],
            dataset_name=normalized_name,
            repository_id=payload["repository_id"].strip(),
            push_to_hub=payload["push_to_hub"],
            reset_after_recording=payload.get(
                "reset_after_recording", self._settings.reset_after_recording
            ),
        )
        return {"status": "succeeded"}

    def _persist_settings(self, **changes: Any) -> LauncherSettings:
        self._settings = self._settings.updated(**changes)
        if (_SESSION_TELEOP_FIELDS | _RUNTIME_CLAMP_FIELDS).intersection(changes):
            self._write_runtime_settings_file()
        self.settings_repository.save(self._settings)
        return self._settings

    def _write_runtime_settings_file(self) -> None:
        """Publish live teleop controls (session choices plus durable speeds)."""
        path = self.recording_target.config_path.resolve().parent / "runtime_settings.yaml"
        self._runtime_settings_generation += 1
        # Canonical output only (Off/On):
        # LauncherSettings.__post_init__ already canonicalizes, but stale
        # input must never reach the persisted runtime file.
        arc = normalize_natural_wrist_arc(self._settings.natural_wrist_arc)
        content = (
            "# Runtime teleop settings generated by the dashboard supervisor\n"
            f"runtime_settings_schema: {SETTINGS_SCHEMA_VERSION}\n"
            f"runtime_settings_generation: {self._runtime_settings_generation}\n"
            "runtime_settings_source: desktop\n"
            f'workspace_scale: "{self._settings.workspace_scale}"\n'
            f'gripper_trigger_mode: "{self._settings.gripper_trigger_mode}"\n'
            f'motion_smoothing: "{self._settings.motion_smoothing}"\n'
            f'gripper_speed_mode: "{_teleop_field_value(self._settings, "gripper_speed_mode")}"\n'
            f'wrist_roll_speed_mode: "{_teleop_field_value(self._settings, "wrist_roll_speed_mode")}"\n'
            f'natural_wrist_arc: "{arc}"\n'
            f'control_scheme: "{_teleop_field_value(self._settings, "control_scheme")}"\n'
            f'control_bindings: {_control_bindings_yaml(_teleop_field_value(self._settings, "control_bindings"))}\n'
            f'joint_movement_clamp: "{self._settings.joint_movement_clamp}"\n'
            f'joint_movement_clamp_custom_deg: {self._settings.joint_movement_clamp_custom_deg}\n'
            f'end_effector_movement_clamp: "{self._settings.end_effector_movement_clamp}"\n'
            f'end_effector_movement_clamp_custom_cm: {self._settings.end_effector_movement_clamp_custom_cm}\n'
        )
        temporary = path.with_suffix(".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(content, encoding="utf-8")
            temporary.replace(path)
        except OSError as exc:
            self._log(f"Failed to write runtime teleop settings: {exc}")
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _reset_session_teleop_settings(self) -> None:
        """Start the next backend session from clean live-control defaults."""
        defaults = LauncherSettings()
        self._settings = self._settings.updated(
            **{
                field: getattr(defaults, field)
                for field in _SESSION_TELEOP_FIELDS
                if field not in _DURABLE_TELEOP_FIELDS
            }
        )
        self._write_runtime_settings_file()

    def _start(self, command: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = command.get("payload", {})
        if not isinstance(payload, Mapping):
            return {"status": "rejected", "reason_code": "invalid_command"}
        if self._settings.recording_enabled:
            validation = self.recording_target.validate(
                self._settings,
                payload,
                profile_requires_new_dataset=self._profile_requires_new_dataset,
            )
            if not validation.accepted:
                return {"status": "rejected", "reason_code": validation.reason_code}
        if not self._settings.no_cameras_mode:
            if self._camera is None:
                return {"status": "rejected", "reason_code": "camera_workflow_unavailable"}
            return (
                {"status": "succeeded", "reason_code": "camera_role_assignment_required"}
                if self._camera.queue_start(payload)
                else {"status": "failed", "reason_code": "camera_scan_failed"}
            )
        return self._start_backend(payload, ())

    def _stop_command(self, command: Mapping[str, Any]) -> Mapping[str, Any]:
        if self._camera is not None and self._camera.state.pending_start is not None:
            self._camera.cancel(stop_scan=True)
            # Consume a pre-launch cancellation latch that was set by the host.
            self.backend.execute_command(command)
            self._log("Paused camera-role launch cancelled.\n")
            return {"status": "succeeded"}
        return self.backend.execute_command(command)

    def _scan_cameras(self) -> Mapping[str, Any]:
        assert self._camera is not None
        if self._camera.state.scan_status == "running":
            return {"status": "rejected", "reason_code": "camera_scan_active"}
        self._camera.state.scan_status = "running"
        self._camera.state.candidates = []
        if self._camera.start_scan():
            return {"status": "succeeded"}
        self._camera.state.scan_status = "failed"
        return {"status": "failed", "reason_code": "camera_scan_failed"}

    def _resume_camera_start(
        self, recording_decision: Mapping[str, object], assignments: list[dict]
    ) -> bool:
        return self._start_backend(recording_decision, assignments).get("status") == "succeeded"

    def _start_backend(
        self,
        decision: Mapping[str, object],
        assignments: Sequence[Mapping[str, object]],
    ) -> Mapping[str, Any]:
        # A disabled recorder has no dataset target to resolve.  Ignore any
        # stale browser decision left over from an earlier enabled session.
        if self._settings.recording_enabled:
            prepared = self.recording_target.prepare(
                self._settings,
                decision,
                profile_requires_new_dataset=self._profile_requires_new_dataset,
            )
            if not prepared.accepted:
                self.backend.reject_admitted_start(
                    str(prepared.reason_code or "recording_target_rejected")
                )
                return {"status": "rejected", "reason_code": prepared.reason_code}
            self._settings = prepared.settings
            self._profile_requires_new_dataset = prepared.profile_requires_new_dataset
            self.settings_repository.save(self._settings)
            if prepared.log_message:
                self._log(prepared.log_message)
        else:
            decision = {}
        self._normal_log_compactor.reset()
        self._runtime_telemetry.begin_session(
            recording_enabled=self._settings.recording_enabled
        )
        payload = {**dict(decision), "camera_assignments": [dict(item) for item in assignments]}
        result = self.backend.execute_command({"type": "server.start", "payload": payload})
        if result.get("status") != "succeeded":
            self._runtime_telemetry.end_session(failed=True)
            self._reset_session_teleop_settings()
        return result

    def _launch_after_preflight(
        self, settings: LauncherSettings, cancel_event: object, payload: Mapping[str, Any]
    ) -> bool:
        assignments = payload.get("camera_assignments", [])
        if not isinstance(assignments, list):
            raise ValueError("camera_assignments must be a list")
        return bool(self._launch_server(settings, cancel_event, payload, assignments))

    def _apply_event(self, event: Mapping[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "camera_scan_finished" and self._camera is not None:
            pending = self._camera.state.pending_start
            result = self._camera.apply_scan_event(event)
            if result == "awaiting_roles" and pending is not None:
                self._log(
                    "⚠️ Windows camera roles require confirmation before "
                    "server launch.\n"
                )
            elif result == "failed" and pending is not None:
                self.backend.reject_admitted_start("camera_scan_failed")
                if event.get("timed_out") or event.get("exit_code") not in (None, 0):
                    message = "Windows camera scan failed."
                else:
                    message = "No connected Windows cameras were found."
                self._log(message + " Server launch was cancelled; scan again to retry.\n")
        elif event_type == "camera_probe_finished" and self._camera is not None:
            pending = self._camera.state.pending_start
            result = self._camera.apply_probe_event(event)
            if result == "failed" and pending is not None:
                self.backend.reject_admitted_start("camera_probe_failed")
                self._log(
                    "Windows camera identification failed. Server launch was "
                    "cancelled; scan again to retry.\n"
                )
        elif event_type == "backend_output":
            line = str(event.get("line", ""))
            self._runtime_telemetry.consume(line)
            clean = line.strip("\r\n")
            for display_line in self._normal_log_compactor.feed(
                clean, debug_enabled=self._settings.debug_logs
            ):
                self._log(display_line + "\n")
        elif event_type == "backend_ready":
            self.backend.lifecycle.mark_ready(event["identity"])
        elif event_type == "backend_exited":
            compacted_lines, _compacted_robot_failure = (
                self._normal_log_compactor.flush(
                    debug_enabled=self._settings.debug_logs
                )
            )
            for display_line in compacted_lines:
                self._log(display_line + "\n")
            process = event["identity"]
            exit_code = getattr(event.get("process"), "returncode", None)
            exited = self.backend.lifecycle.backend_exited(process, exit_code)
            # An explicit stop owns its cleanup worker.  For an unplanned exit,
            # the backend can no longer request shutdown, so release Windows
            # camera bridges and handles from this single lifecycle transition.
            if exited and self._backend_exit_cleanup is not None:
                try:
                    self._backend_exit_cleanup()
                except Exception:
                    # Keep technical cleanup details out of the user log; the
                    # existing debug/error routing may retain the exception.
                    self._last_error = "backend_exit_cleanup_failed"
                    self._log("Server connection ended; Windows camera cleanup needs attention.\n")
                else:
                    self._log("Server connection ended; Windows cameras were released.\n")
            self._runtime_telemetry.end_session(failed=exit_code not in (None, 0))
            self._reset_session_teleop_settings()
            # The long-lived host buffer outlives this backend; drop only the
            # replaceable live status line so the next launch (and new headset
            # terminals reading from cursor 0) never replay the previous
            # session's final sample.  Durable history stays in place.
            self.host.log_buffer.drop_live_telemetry()
        elif event_type == "shutdown_finished":
            self.backend.lifecycle.finish_shutdown(
                int(event["generation"]),
                errors=event.get("errors", ()),
                exit_code=event.get("exit_code"),
            )
            self._reset_session_teleop_settings()
            restart = getattr(self, "_restart_coordinator", None)
            if restart is not None:
                result = restart.finish_backend_shutdown(event.get("errors", ()))
                if result.status == "succeeded":
                    profile = restart.claim_camera_relaunch()
                    if profile is not None:
                        launched = self._start(
                            {"type": "server.start", "payload": {}}
                        ).get("status") == "succeeded"
                        restart.finish_camera_relaunch(launched)
        elif event_type == "dataset_validation_finished" and self._validation is not None:
            self._validation.apply_event(event)
        elif event_type == "dataset_fusion_finished" and self._fusion is not None:
            status = str(event.get("status", "failed"))
            if status == "succeeded":
                result = event.get("result", {})
                output_path = str(event.get("output_path") or (result.get("output_path", "") if isinstance(result, Mapping) else ""))
                if output_path and self._datasets is not None:
                    self._datasets.invalidate_cache()
                    selected = self._datasets.select(output_path)
                    if selected.accepted and self._validation is not None:
                        self._validation.start_quick(output_path)
                        if self._training is not None:
                            self._training.clear_checkpoint_selection()
                self._ai_log("✅ Dataset fusion completed and was added to the library.\n")
            elif status == "cancelled":
                self._ai_log("⏹️ Dataset fusion cancelled; no dataset was published.\n")
            else:
                self._ai_log(f"❌ Dataset fusion failed: {event.get('error') or 'unknown error'}\n")
        elif event_type == "dataset_fusion_review_finished" and self._fusion is not None:
            if event.get("status") == "succeeded":
                self._ai_log("✅ Dataset compatibility review completed.\n")
            elif event.get("status") == "cancelled":
                self._ai_log("⏹️ Dataset compatibility review cancelled.\n")
            else:
                self._ai_log(f"❌ Dataset compatibility review failed: {event.get('error') or 'unknown error'}\n")
        elif event_type == "dataset_fusion_staging_reclaimed" and self._fusion is not None:
            reclaimed = event.get("reclaimed", ())
            self._ai_log(
                f"🧹 Reclaimed {len(reclaimed)} stale dataset-fusion staging "
                f"{'item' if len(reclaimed) == 1 else 'items'} left by dead runs.\n"
            )
        elif event_type in {"training_progress", "training_finished"} and self._training is not None:
            if self._training.apply_event(event):
                snapshot = self._training.snapshot()
                if event_type == "training_progress":
                    total = max(0, int(snapshot.total))
                    step = max(0, int(snapshot.step))
                    percent = (100.0 * step / total) if total else 0.0
                    loss = "waiting" if snapshot.loss is None else f"{snapshot.loss:.4g}"
                    speed = f" · {snapshot.steps_per_second}" if snapshot.steps_per_second else ""
                    self._ai_log(
                        f"⏳ Training {snapshot.policy_type.upper()}: "
                        f"step {step:,} / {total:,} · {percent:.1f}% · loss {loss}{speed}\n"
                    )
                elif snapshot.status == "succeeded":
                    checkpoint_name = snapshot.checkpoint_path.rstrip("/").rsplit("/", 1)[-1]
                    suffix = f" — checkpoint {checkpoint_name} saved" if checkpoint_name else ""
                    self._ai_log(f"✅ Training completed{suffix}.\n")
                elif snapshot.status == "stopped":
                    self._ai_log(f"⏹️ Training stopped at step {snapshot.step:,} / {snapshot.total:,}.\n")
                else:
                    self._ai_log(f"❌ {snapshot.message}\n")
        elif event_type == "policy_pose_finished" and self._policy_pose is not None:
            readiness = event["readiness"]
            error = event.get("error")
            if event.get("operation") == "dataset_pose":
                self._policy_pose.complete_dataset_pose(
                    readiness, verified=bool(event.get("verified")), error=error
                )
            elif event.get("operation") == "reset":
                self._policy_pose.complete_server_reset(
                    readiness, verified=bool(event.get("verified")), error=error
                )
            elif event.get("operation") == "policy":
                self._policy_pose.complete_policy(
                    error=None if event.get("verified") else str(error or "policy_failed")
                )
            else:
                raise ValueError("Unknown policy operation")
        elif event_type == "policy_pose_progress" and self._policy_pose is not None:
            self._log(str(event.get("line", "")) + "\n")
        else:
            raise ValueError(f"Unknown supervisor event: {event_type}")

    def _build_observation(self) -> Mapping[str, Any]:
        lifecycle = self.backend.lifecycle.snapshot()
        recording = self.recording_target.describe(
            self._settings,
            profile_requires_new_dataset=self._profile_requires_new_dataset,
        )
        assignment = self._camera.state if self._camera is not None else None
        validation = (
            self._validation.snapshot().as_dict()
            if self._validation is not None
            else {"status": "idle", "mode": "", "progress": {}, "summary": {}}
        )
        selected_dataset = (
            self._datasets.selected_path if self._datasets is not None else None
        )
        training_snapshot = (
            self._training.snapshot() if self._training is not None else None
        )
        policy_snapshot = (
            self._policy_pose.snapshot() if self._policy_pose is not None else None
        )
        trained_runs = (
            self._training.trained_run_choices(str(selected_dataset))
            if self._training is not None and selected_dataset
            else {}
        )
        observation = dict(
            project_supervisor_observation(
                lifecycle=lifecycle,
                settings=self._settings,
                recording=recording,
                runtime_telemetry=self._runtime_telemetry,
                assignment=assignment,
                supported_commands=self.supported_commands,
                supported_reads=self.supported_reads,
                profile_requires_new_dataset=self._profile_requires_new_dataset,
            validation=validation,
            dataset_fusion=(
                self._fusion.snapshot().as_dict() if self._fusion is not None else None
            ),
            selected_dataset=selected_dataset,
            dataset_library=(
                self._datasets.library() if self._datasets is not None else []
            ),
            training_snapshot=training_snapshot,
            trained_runs=trained_runs,
            training_resume_available=(
                self._training.resume_available(str(selected_dataset))
                if self._training is not None and selected_dataset else False
            ),
            system_health=(
                dict(self._health.status) if self._health is not None else None
            ),
            calibration=(
                self._calibration.state.as_dict()
                if self._calibration is not None
                else None
            ),
            policy_snapshot=policy_snapshot,
            cameras=(
                self._camera_snapshot() if self._camera_snapshot is not None else []
            ),
            last_error=self._last_error,
            policy_environments=(
                (
                    self._optional_policy_environments.snapshot_cached()
                    if callable(getattr(self._optional_policy_environments, "snapshot_cached", None))
                    else self._optional_policy_environments.snapshot()
                )
                if self._optional_policy_environments is not None else None
            ),
            runtime_settings_state={
                "applied": dict(self._applied_teleop_settings),
                "revisions": {
                    "teleop": {
                        "desired_generation": (
                            self._runtime_settings_pending["generation"]
                            if self._runtime_settings_pending is not None
                            else self._runtime_settings_generation
                        ),
                        "applied_generation": self._runtime_settings_applied_generation,
                        "status": self._runtime_settings_apply_state,
                        "error": self._runtime_settings_apply_error,
                    }
                },
            },
            inference_config={
                "task_instruction": self._policy_task_instruction,
                "action_smoothing": self._policy_action_smoothing,
                "dataset_task": (
                    extract_dataset_task({}, selected_dataset)
                    if selected_dataset is not None else ""
                ),
                "tasks": (
                    validation.get("summary", {}).get("tasks", [])
                    if isinstance(validation.get("summary", {}), Mapping) else []
                ),
                "tasks_present": bool(
                    validation.get("summary", {}).get("tasks_present", False)
                    if isinstance(validation.get("summary", {}), Mapping) else False
                ),
            },
            )
        )
        # Sibling key: existing snapshot consumers tolerate unknown top-level
        # keys, and the trace projection never mutates supervisor state.
        try:
            observation["trace"] = dict(self._teleop_trace_snapshot())
        except Exception:
            observation["trace"] = {
                "origin": "server_d1b_session",
                "available": bool(self._settings.debug_logs),
                "session": "idle",
                "recording": False,
                "records": 0,
                "last_path": None,
                "updated_at": None,
                "files": [],
            }
        return observation

    def _recover(self, exc: Exception) -> None:
        self._last_error = type(exc).__name__
        self._log(f"Headless supervisor event failed: {type(exc).__name__}: {exc}\n")

    def _log(self, line: str) -> None:
        self.host.log_buffer.append(line)
        if self._external_log is not None:
            self._external_log(line)

    def _ai_log(self, line: str) -> None:
        self.host.ai_log_buffer.append(line)
        if self._external_log is not None:
            self._external_log(line)

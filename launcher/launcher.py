# TRAINING_LOG_FIX_V2: training progress uses the regular AI System Log textbox
import customtkinter as ctk
import subprocess
import json
import os
import shutil
import sys
import threading
import time
import re
import queue
import copy
import hashlib
import hmac
import ipaddress
import math
import secrets
import uuid
import webbrowser
import socket
import ssl
import urllib.parse
import urllib.request
import tkinter
from pathlib import Path
from tkinter import filedialog
from camera_prompt import prompt_camera_assignment_window
from usb import (
    ensure_usbipd_buses_shared,
    attach_usbipd_device_to_wsl,
    find_wsl_serial_port,
    release_usbipd_devices_to_windows,
    is_usbipd_busid,
)

# Tcl_DoOneEvent's stable DONT_WAIT bit.  Keep this local so launcher tests and
# future headless environments do not require Python's optional _tkinter module.
_TK_DONT_WAIT = 2
from log_filters import (
    NormalModeLogCompactor,
    is_live_telemetry_line,
    should_hide_log_line,
)
from path_utils import to_wsl_path
from camera_candidates import (
    clean_camera_friendly_name,
    camera_role_key,
    build_windows_camera_candidates,
)
from windows_camera_indices import (
    MAX_WINDOWS_CAMERA_INDICES,
    require_windows_index,
    parse_available_windows_indices,
    saved_windows_role_assignments,
    windows_camera_preview_id,
    windows_index_candidates,
)
from config_writer import (
    save_launcher_config,
    config_snapshot_from_settings,
    camera_config_index,
    next_available_recording_name,
    recording_dataset_dirname,
    recording_dataset_root,
)
from launcher_settings import LauncherSettings
from training_configuration import (
    TRAINING_BATCH_SIZES,
    TRAINING_POLICIES,
    TRAINING_PRESETS,
    build_lerobot_training_arguments,
    resolve_training_configuration,
)
from dataset_validation import (
    extract_marked_text,
    format_deep_dataset_summary,
    format_quick_dataset_summary,
    summarize_dataset_validation,
)
from training_runs import (
    completed_checkpoint_candidate,
    load_training_run_links,
    normalize_checkpoint_path,
    training_runs_for_dataset,
)
from training_runtime import (
    build_resume_inspector_command,
    build_training_wsl_command,
    parse_resume_inspector_result,
    parse_training_progress_line,
)
from policy_runtime import (
    build_dataset_pose_helper_argv,
    evaluate_offline_compatibility,
    is_policy_rollout_progress_line,
    parse_dataset_pose_output,
    policy_rollout_final_status,
)
from process_runtime import (
    collect_process_output,
    register_process,
    taskkill_argv,
    unregister_process,
    wsl_termination_argv,
)
from supervisor_api import FilteredLogBuffer, SupervisorAPIServer
from supervisor_runtime import LauncherStateBridge, SupervisorCommandQueue
from supervisor_state import SupervisorStateStore
from instance_guard import acquire_launcher_instance
from restart_handoff import (
    consume_restart_handoff,
    create_restart_handoff,
    discard_restart_handoff,
)

# Paths
LAUNCHER_DIR = Path(__file__).resolve().parent
ROOT_DIR = LAUNCHER_DIR.parent
CONFIG_PATH = ROOT_DIR / "config.yaml"
RUNTIME_SETTINGS_PATH = ROOT_DIR / "runtime_settings.yaml"
RUNTIME_DIR = ROOT_DIR / "_runtime"
RUNTIME_DIR.mkdir(exist_ok=True)
TRAINING_RUN_LINKS_PATH = RUNTIME_DIR / "training_run_links.json"
CAMERA_ROLES_PATH = RUNTIME_DIR / "camera_roles.json"
CAMERA_ASSIGNMENT_TTL_SECONDS = 5 * 60
_launcher_instance_guard = None


def _release_launcher_instance_guard():
    """Release the process-wide guard, including for an intentional restart."""
    global _launcher_instance_guard
    guard, _launcher_instance_guard = _launcher_instance_guard, None
    if guard is not None:
        guard.close()


def _show_existing_launcher_message():
    """Show feedback even when Run_UI.bat launched Python without a console."""
    message = (
        "TeLeRobot is already running. Close the existing launcher before "
        "starting another one."
    )
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, message, "TeLeRobot already running", 0x10)
    except Exception:
        # This is primarily a test/non-Windows fallback; pyw users receive the
        # native dialog above.
        print(message, file=sys.stderr)


def _detect_wsl_home():
    configured = os.environ.get("TELEROBOT_WSL_HOME", "").strip()
    if re.fullmatch(r"/[A-Za-z0-9_./-]+", configured):
        return configured.rstrip("/")
    try:
        result = subprocess.run(
            ["wsl.exe", "--", "bash", "-lc", 'printf %s "$HOME"'],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        detected = result.stdout.strip()
        if result.returncode == 0 and re.fullmatch(r"/[A-Za-z0-9_./-]+", detected):
            return detected.rstrip("/")
    except Exception:
        pass
    return "/home/pavlo"


WSL_HOME = _detect_wsl_home()
WSL_VENV_PATH = f"{WSL_HOME}/telerobot-venv-0.6"
WSL_OUTPUT_ROOT = f"{WSL_HOME}/telerobot_outputs"
GRIPPER_JOINT_ORDER = (
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
)
CALIBRATION_JOINT_ORDER = (
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
    "gripper",
)
CALIBRATION_FIELDS = {
    "id",
    "drive_mode",
    "homing_offset",
    "range_min",
    "range_max",
}
DEFAULT_BRIDGE_RESOLUTION = "640x480"
BRIDGE_JPEG_QUALITY = 50
CAMERA_PREVIEW_RELEASE_SETTLE_SECONDS = 1.5
CAMERA_BRIDGE_RELEASE_SETTLE_SECONDS = 1.5
CAMERA_BRIDGE_HANDOFF_RETRY_DELAY_SECONDS = 1.5
CAMERA_BRIDGE_HANDOFF_MAX_ATTEMPTS = 2
CAMERA_RESOLUTION_PRESETS = ("640x480", "960x720", "1280x960")
CAMERA_FPS_PRESETS = ("15", "20", "30", "60")
CAMERA_ROLE_PRESETS = (
    "disabled",
    "right_wrist",
    "left_wrist",
    "workspace",
    "side",
    "overhead",
)
TELEOP_SETTING_OPTIONS = {
    "workspace_scale": ("1:1 (Normal)", "2:1 (Delicate)"),
    "gripper_trigger_mode": (
        "Press Trigger to Close",
        "Press Trigger to Open",
    ),
    "motion_smoothing": ("Off", "Light", "Balanced", "Smooth", "Very Smooth"),
    "gripper_speed_mode": ("Normal", "Slow"),
}


def windows_camera_source_ready(info, required_fps=30):
    """Accept an active MSMF stream without inventing a content rate.

    A full one-second measurement is valuable telemetry, but it is not a
    startup prerequisite: a bridge with recent camera callbacks is usable;
    its distinct visual-content FPS is measured at runtime.
    Older bridge payloads retain the previous conservative rate check.
    """
    frames = int(info.get("frames", 0) or 0)
    try:
        last_frame_age = info.get("last_frame_age_seconds")
        if last_frame_age is not None and float(last_frame_age) > 0.5:
            return False
    except (TypeError, ValueError):
        return False

    if "stream_active" in info:
        return bool(info.get("stream_active")) and bool(info.get("ok")) and frames > 0

    source_fps = float(info.get("capture_fps", 0.0) or 0.0)
    minimum_fps = max(1.0, float(required_fps) - 1.0)
    return bool(info.get("ok") or frames > 0) and source_fps >= minimum_fps


def format_windows_camera_health(info, required_fps):
    """Return token-free negotiated camera details for a startup failure."""
    info = info if isinstance(info, dict) else {}

    def integer(key, default=0):
        try:
            return int(info.get(key, default) or default)
        except (TypeError, ValueError):
            return default

    def number(key, default=0.0):
        try:
            return float(info.get(key, default) or default)
        except (TypeError, ValueError):
            return default

    def safe_text(key, default="unknown"):
        value = str(info.get(key) or default).strip() or default
        return re.sub(r"\btoken=[^\s;,&]+", "token=REDACTED", value, flags=re.I)

    backend = safe_text("backend")
    fourcc = str(info.get("actual_fourcc") or "unknown").strip() or "unknown"
    frames = integer("frames")
    detail = (
        f"frames={frames}; backend={backend}; requested={integer('width')}x{integer('height')}"
        f"@{integer('fps_target')} FPS; capture target="
        f"{integer('capture_fps_target')} FPS; actual="
        f"{integer('actual_width')}x{integer('actual_height')}"
        f"@{number('actual_fps'):.1f} FPS {fourcc}; distinct visual rate="
        f"{number('capture_fps'):.1f} FPS; recent camera callbacks required"
    )
    if "capture_measurement_ready" in info:
        measurement_seconds = number("capture_measurement_seconds")
        age = info.get("last_frame_age_seconds")
        if not bool(info.get("capture_measurement_ready")):
            detail += f"; rate verification pending ({measurement_seconds:.1f}s sampled)"
        if age is not None:
            detail += f"; last frame age={number('last_frame_age_seconds'):.2f}s"
    if frames <= 0:
        detail += f"; capture status={safe_text('error', 'no frame received')}"
        attempts = integer("open_attempts")
        if attempts:
            detail += f"; open attempts={attempts}"
    return detail


ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")


class TelerobotLauncher(ctk.CTk):
    def __init__(self, browser_only=False, supervisor_command_token=None):
        super().__init__()
        self._browser_only = bool(browser_only)
        self.title("Telerobot VR Control Center")
        self.geometry("750x900")
        self.server_process = None
        self.last_line_is_progress = False
        self.detected_port = "/dev/ttyACM0"
        self.detected_cameras = []
        self.runtime_dir = RUNTIME_DIR
        self.last_camera_buses = []
        self.wsl_keepalive_process = None
        self.camera_bridge_processes = {}
        self.camera_bridge_tokens = {}
        self.camera_bridge_ports = {}
        self.health_rows = {}
        self._supervisor_calibration_state = {
            "status": "idle",
            "message": "Calibration maintenance is ready.",
        }
        self.show_health = False
        self._validate_thread = None
        self.btn_deep_validate = None
        self._deep_process = None
        self._deep_cancel = False
        self._deep_validation_active = False
        self._motion_audit_process = None
        self._pending_quick_validation_summary = None
        self._latest_motion_audit_report = None
        self.deep_progress_label = None
        self._last_heartbeat_log = 0
        self._raw_log_path = None
        self._buffering_json = False
        self._dataset_validation_state = "not_validated"
        self.datasets_root = None
        self._ckpt_valid = False
        self._policy_process = None
        self._policy_stop_requested = False
        self._policy_start_after_pose = False
        self._policy_return_pose_after_stop = False
        self._policy_start_after_backend = False
        self._inference_launch_recording_value = None
        self._policy_stop_server_visible = False
        self._inference_pose_notice_acknowledged = False
        self._manual_pose_notice_acknowledged = False
        self._policy_progress_active = False
        self._reset_executing = False
        self._reset_auto_confirm = False
        self._reset_preview_data = None
        self._dataset_pose_executing = False
        self._dataset_pose_preview_data = None
        self._dataset_pose_verified_context = None
        self._backend_session_id = None
        self._action_secret = None
        self._action_secret_path = None
        self._webxr_log_active = False
        self._webxr_log_queue = queue.Queue(maxsize=2000)
        self._webxr_log_stop = threading.Event()
        self._ai_log_queue = queue.Queue(maxsize=5000)
        self._shutdown_in_progress = False
        self._supervisor_shutdown_generation = 0
        # Launch preparation can take several seconds before the backend process
        # exists (camera probing, Media Foundation warmup, WSL attach).  Keep a
        # thread-safe cancellation latch so the web dashboard can stop that
        # preparation immediately instead of waiting for a backend PID.
        self._startup_in_progress = False
        self._startup_stop_event = threading.Event()
        self._close_after_shutdown = False
        self._root_destroy_expected = False
        self._ai_process_lock = threading.RLock()
        self._ai_helper_processes = {}
        self._train_run_id = None
        self._checkpoint_inspection_after_id = None
        self._checkpoint_last_inspected = None
        self._restart_after_shutdown = False
        self._inference_camera_dialog = None
        self._active_camera_profile = None
        self._backend_launch_camera_profile = None
        self._camera_profile_restart_pending = False
        self._camera_profile_relaunching = False
        self._camera_profile_requires_new_dataset = False
        self._terminal_log_compactor = NormalModeLogCompactor()
        self._robot_no_response_compacted = False
        self._supervisor_backend_ready = False
        self._supervisor_server_started_at = None
        self._supervisor_server_stopped_at = None
        self._supervisor_last_exit_code = None
        self._supervisor_last_error_code = None
        self._supervisor_state = SupervisorStateStore()
        self._supervisor_logs = FilteredLogBuffer(capacity=2000)
        self._supervisor_ai_logs = FilteredLogBuffer(capacity=2000)
        self._supervisor_debug_logs_enabled = False
        self._supervisor_bridge = LauncherStateBridge(self._supervisor_state)
        self._supervisor_commands = SupervisorCommandQueue(
            self._supervisor_state.instance_id
        )
        # Workers publish plain completion events; the current owner loop drains
        # them. This queue has no Tk dependency and can move to a headless host.
        self._supervisor_events = queue.Queue()
        self._supervisor_api = None
        self._supervisor_url = None
        # A normal launch receives a fresh token.  The sole exception is a
        # validated one-time handoff from the immediately preceding launcher,
        # which lets the already-open dashboard retain its HttpOnly session.
        self._supervisor_command_token = (
            supervisor_command_token or secrets.token_urlsafe(32)
        )
        self._supervisor_camera_candidates = []
        self._supervisor_camera_scan_status = "idle"
        self._supervisor_camera_preview_process = None
        self._supervisor_camera_preview_released_at = None
        self._supervisor_camera_scan_generation = 0
        self._supervisor_camera_scan_completed_generation = None
        self._supervisor_camera_scan_completed_at = None
        # A browser Start may need a one-time camera-role decision before any
        # WSL/USB/robot work begins.  Keep the already-authorized start intent
        # in launcher-owned state; the browser must never replay it itself.
        self._supervisor_pending_camera_start = None
        self._supervisor_camera_assignment_workflow = "idle"
        self._supervisor_camera_assignment_launch_id = None
        self._supervisor_dataset_library_cache = []
        self._supervisor_dataset_library_refresh_at = 0.0

        self.protocol("WM_DELETE_WINDOW", self.on_closing)

        # --- TABS ---
        self.tabs = ctk.CTkTabview(self)
        self.tabs.pack(fill="both", expand=True, padx=20, pady=(20, 10))
        self.btn_restart_program = ctk.CTkButton(
            self,
            text="Restart Program",
            width=120,
            command=self.restart_program,
        )
        self.btn_restart_program.place(relx=1.0, x=-28, y=24, anchor="ne")
        self.btn_web_dashboard = ctk.CTkButton(
            self,
            text="Open Web Dashboard",
            width=150,
            command=self.open_web_dashboard,
        )
        self.btn_web_dashboard.place(relx=1.0, x=-158, y=24, anchor="ne")

        self.tab_control = self.tabs.add("Control Center")
        self.tab_training = self.tabs.add("Training & AI")

        self.build_control_center()
        self.build_training_center()
        self._launcher_settings = self._settings_from_controls()
        for control_name in self._settings_control_map().values():
            control = getattr(self, control_name, None)
            if control is not None:
                control.trace_add("write", self._sync_settings_from_controls)
        self.dataset_path_var.trace_add("write", self._on_dataset_runtime_context_changed)
        self.ckpt_path_var.trace_add("write", self._on_checkpoint_path_changed)
        self.camera_bridge_var.trace_add(
            "write", self._on_policy_runtime_context_changed
        )

        # Reset training progress display to idle
        self._train_step = 0
        self._train_total = 0
        self._train_loss = None
        self._train_sps = None
        if hasattr(self, "train_progress_label") and self.train_progress_label:
            self.train_progress_label.configure(text="", text_color="gray")

        self._ensure_datasets_folders()
        if not getattr(self, "_browser_only", False):
            self.after(50, self._flush_ai_log_queue)
        self._start_supervisor_web_ui()



    def _on_checkpoint_path_changed(self, *_args):
        """Invalidate motion context and inspect a settled checkpoint path."""
        self._stop_policy_rollout(announce=False)
        self._ckpt_valid = False
        pending = getattr(self, "_checkpoint_inspection_after_id", None)
        if pending is not None:
            try:
                self.after_cancel(pending)
            except Exception:
                pass
        checkpoint = self.ckpt_path_var.get().strip()
        if not checkpoint:
            self._checkpoint_inspection_after_id = None
            self._checkpoint_last_inspected = None
            return
        self._checkpoint_inspection_after_id = self.after(
            400,
            lambda expected=checkpoint: self._inspect_checkpoint_if_unchanged(
                expected
            ),
        )

    def _inspect_checkpoint_if_unchanged(self, expected_path):
        self._checkpoint_inspection_after_id = None
        current = self.ckpt_path_var.get().strip()
        if current != expected_path or current == self._checkpoint_last_inspected:
            return
        self.inspect_checkpoint_basic()

    def _on_policy_runtime_context_changed(self, *_args):
        self._stop_policy_rollout(announce=False)

    def _on_dataset_runtime_context_changed(self, *_args):
        self._on_policy_runtime_context_changed()
        self._policy_start_after_pose = False
        self._latest_motion_audit_report = None
        self._dataset_pose_verified_context = None
        self._refresh_trained_run_choices()
        if hasattr(self, "dataset_pose_status_label"):
            self.dataset_pose_status_label.configure(
                text="Dataset start pose: not prepared", text_color="gray"
            )

    def _dataset_pose_target(self):
        start_pose = (getattr(self, "_latest_motion_audit_report", None) or {}).get(
            "inference_start_pose"
        ) or {}
        target = start_pose.get("target")
        if (
            not isinstance(target, list)
            or len(target) != 6
            or not all(
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
                for value in target
            )
        ):
            raise ValueError("Validated dataset start pose is unavailable")
        return [float(value) for value in target]

    def _dataset_pose_digest(self, target):
        payload = {
            "dataset": self.dataset_path_var.get().strip(),
            "joint_order": list(GRIPPER_JOINT_ORDER),
            "target": target,
        }
        canonical = json.dumps(
            payload, allow_nan=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def _clear_action_secret(self):
        """Forget the session secret and remove any unconsumed handoff file."""
        self._webxr_log_active = False
        self._webxr_log_stop.set()
        path = self._action_secret_path
        self._action_secret = None
        self._action_secret_path = None
        self._dataset_pose_verified_context = None
        if path is not None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _create_signed_reset_request(self, preview):
        if not self._action_secret or not self._backend_session_id:
            raise RuntimeError("Backend action authorization is not active")
        prepared = [float(value) for value in preview["current_state"]]
        target = [float(value) for value in preview["target_state"]]
        if (
            len(prepared) != 6
            or len(target) != 6
            or not all(math.isfinite(value) for value in prepared + target)
        ):
            raise ValueError("Reset preview contains invalid state values")
        request_id = secrets.token_hex(16)
        issued_at = time.time()
        payload = {
            "issued_at": issued_at,
            "prepared_state": prepared,
            "request_id": request_id,
            "target_state": target,
        }
        canonical = json.dumps(
            payload,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        signature = hmac.new(
            self._action_secret.encode("utf-8"), canonical, hashlib.sha256
        ).hexdigest()
        return {"type": "execute_reset", **payload, "signature": signature}

    def _create_signed_dataset_pose_request(self, preview):
        if not self._action_secret or not self._backend_session_id:
            raise RuntimeError("Backend action authorization is not active")
        prepared = [float(value) for value in preview["current_state"]]
        target = [float(value) for value in preview["target_state"]]
        digest = preview.get("dataset_digest")
        if (
            len(prepared) != 6
            or len(target) != 6
            or not all(math.isfinite(value) for value in prepared + target)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ValueError("Dataset-pose preview contains invalid values")
        request_id = secrets.token_hex(16)
        issued_at = time.time()
        payload = {
            "dataset_digest": digest,
            "issued_at": issued_at,
            "prepared_state": prepared,
            "request_id": request_id,
            "target_state": target,
        }
        canonical = json.dumps(
            payload, allow_nan=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        signature = hmac.new(
            self._action_secret.encode("utf-8"), canonical, hashlib.sha256
        ).hexdigest()
        return {
            "type": "execute_dataset_pose",
            **payload,
            "signature": signature,
        }

    def is_usbipd_busid(self, value):
        """Return True only for real usbipd BUSIDs like '1-4' or '2-2'.

        usbipd list may also contain persisted device GUIDs. Those are not valid
        for --busid attach and must be ignored.
        """
        return is_usbipd_busid(value)

    def abort_launch(self, message):
        """Abort server launch cleanly and restore launcher buttons."""
        self._startup_in_progress = False
        stop_event = getattr(self, "_startup_stop_event", None)
        if stop_event is not None:
            stop_event.clear()
        self._cancel_pending_policy_launch()
        self._clear_action_secret()
        self._backend_session_id = None
        self._supervisor_backend_ready = False
        self._supervisor_server_stopped_at = self._supervisor_timestamp()
        self._supervisor_last_error_code = "launch_aborted"
        self.stop_wsl_keepalive()
        self.log_to_terminal(message + "\n")
        self._show_server_idle_controls()
        self.server_process = None
        self._backend_launch_camera_profile = None
        self._camera_profile_relaunching = False
        self._refresh_camera_profile_controls()

    def _show_server_idle_controls(self):
        """Render the desktop controls for an idle backend."""
        self.btn_launch.configure(
            state="normal",
            text="LAUNCH SERVER",
            fg_color="green",
            hover_color="darkgreen",
        )
        if hasattr(self, "btn_estop"):
            self.btn_estop.configure(state="disabled")
        if hasattr(self, "btn_return_start"):
            self.btn_return_start.configure(state="disabled")

    def _show_server_starting_controls(self):
        """Render the desktop controls while synchronous startup is active."""
        self.btn_launch.configure(
            state="normal",
            text="STOP SERVER",
            fg_color="#b52a2a",
            hover_color="#8f2020",
        )
        try:
            self.update_idletasks()
        except Exception:
            pass
        if hasattr(self, "btn_estop"):
            self.btn_estop.configure(state="normal")
        if hasattr(self, "btn_return_start"):
            self.btn_return_start.configure(state="disabled")

    def _show_server_running_controls(self):
        """Render the desktop controls after the backend process starts."""
        self.btn_launch.configure(
            state="normal",
            text="STOP SERVER",
            fg_color="#b52a2a",
            hover_color="#8f2020",
        )

    def _show_server_stopping_controls(self):
        """Render the desktop controls while shutdown owns the backend."""
        if hasattr(self, "btn_estop"):
            self.btn_estop.configure(state="disabled")
        if hasattr(self, "btn_return_start"):
            self.btn_return_start.configure(state="disabled")
        self.btn_launch.configure(state="disabled", text="SHUTTING DOWN WSL...")

    def camera_config_index(self, cam):
        """Return a numeric OpenCV camera index for config.yaml."""
        return camera_config_index(cam)

    def current_runtime_settings(self):
        """Return launcher-controlled live teleop settings."""
        return {
            "workspace_scale": self._setting("workspace_scale"),
            "gripper_trigger_mode": self._setting("gripper_trigger_mode"),
            "motion_smoothing": self._setting("motion_smoothing"),
            "gripper_speed_mode": self._setting("gripper_speed_mode"),
        }

    @staticmethod
    def _settings_control_map():
        return {
            "workspace_scale": "precision_var",
            "gripper_trigger_mode": "gripper_trigger_mode_var",
            "motion_smoothing": "motion_smoothing_var",
            "gripper_speed_mode": "gripper_speed_mode_var",
            "dummy_mode": "dummy_var",
            "no_cameras_mode": "no_cameras_var",
            "debug_logs": "debug_logs_var",
            "camera_resolution": "camera_resolution_var",
            "camera_fps": "camera_fps_var",
            "recording_enabled": "enable_dataset_var",
            "repository_id": "repo_var",
            "dataset_name": "dataset_name_var",
            "task": "task_var",
            "push_to_hub": "push_hub_var",
        }

    def _settings_from_controls(self):
        defaults = LauncherSettings()
        values = {}
        for field, control_name in self._settings_control_map().items():
            control = getattr(self, control_name, None)
            values[field] = (
                control.get() if control is not None else getattr(defaults, field)
            )
        return LauncherSettings(**values)

    def _sync_settings_from_controls(self, *_args):
        self._launcher_settings = self._settings_from_controls()

    def _setting(self, name):
        settings = getattr(self, "_launcher_settings", None)
        if settings is not None:
            return getattr(settings, name)
        control_name = self._settings_control_map()[name]
        control = getattr(self, control_name, None)
        return control.get() if control is not None else getattr(LauncherSettings(), name)

    def _set_launcher_settings(self, **changes):
        settings = getattr(self, "_launcher_settings", None) or self._settings_from_controls()
        self._launcher_settings = settings.updated(**changes)
        controls = self._settings_control_map()
        for field, value in changes.items():
            control = getattr(self, controls[field], None)
            if control is not None and control.get() != value:
                control.set(value)

    def _start_supervisor_web_ui(self):
        """Start the authenticated HTTPS management dashboard without hardware."""
        try:
            cert_path = ROOT_DIR / "ssl_cert" / "server.crt"
            key_path = ROOT_DIR / "ssl_cert" / "server.key"
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            lan_ip = self._local_lan_ip()
            public_base_url = f"https://{lan_ip}:8770"
            self._supervisor_api = SupervisorAPIServer(
                self._supervisor_state,
                log_buffer=self._supervisor_logs,
                ai_log_buffer=self._supervisor_ai_logs,
                host="0.0.0.0",
                port=8770,
                command_token=self._supervisor_command_token,
                command_dispatch=self._dispatch_supervisor_command,
                camera_preview_provider=self._read_supervisor_camera_preview,
                calibration_export_provider=self._read_supervisor_calibration,
                secure_cookie=False,
                authentication_required=False,
                ssl_context=tls,
                public_base_url=public_base_url,
            )
            _host, port = self._supervisor_api.start()
            self.log_to_terminal(f"Web dashboard: https://127.0.0.1:{port}\n")
            self.log_to_terminal(
                f"Remote dashboard: https://{lan_ip}:{port} "
                "(open this address on another device)\n"
            )
            self._supervisor_url = f"https://127.0.0.1:{port}/"
            if not self._browser_only:
                self.after(100, self._poll_supervisor_runtime)
        except Exception as exc:
            self._supervisor_api = None
            self._supervisor_url = None
            self.log_to_terminal(
                f"Web dashboard unavailable: {type(exc).__name__}: {exc}\n"
            )

    @staticmethod
    def _local_lan_ip():
        probe = None
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(("10.255.255.255", 1))
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"
        finally:
            try:
                if probe is not None:
                    probe.close()
            except Exception:
                pass

    def open_web_dashboard(self):
        url = getattr(self, "_supervisor_url", None)
        if not url:
            self.log_to_terminal("Web dashboard is not available.\n")
            if self._browser_only:
                self.deiconify()
                self.lift()
            return
        # Windows' default-browser handoff can occasionally wait on the shell.
        # Never let it occupy Tk's event thread, which also executes remote
        # dashboard commands.
        threading.Thread(
            target=webbrowser.open,
            args=(url,),
            name="telerobot-dashboard-opener",
            daemon=True,
        ).start()

    def _read_supervisor_camera_preview(self, preview_id):
        if re.fullmatch(r"[0-9a-f]{16}", str(preview_id or "")) is None:
            return None
        path = RUNTIME_DIR / "camera_previews" / f"{preview_id}.jpg"
        try:
            body = path.read_bytes()
        except OSError:
            return None
        return body if 0 < len(body) <= 5_000_000 else None

    @staticmethod
    def _validate_calibration_document(content):
        if not isinstance(content, dict) or set(content) != set(
            CALIBRATION_JOINT_ORDER
        ):
            raise ValueError("Calibration must contain the six SO-101 joints")
        normalized = {}
        for expected_id, joint in enumerate(CALIBRATION_JOINT_ORDER, start=1):
            values = content.get(joint)
            if not isinstance(values, dict) or set(values) != CALIBRATION_FIELDS:
                raise ValueError(f"Calibration fields are invalid for {joint}")
            if any(
                isinstance(value, bool) or not isinstance(value, int)
                for value in values.values()
            ):
                raise ValueError(f"Calibration values must be integers for {joint}")
            if values["id"] != expected_id or values["drive_mode"] not in {0, 1}:
                raise ValueError(f"Calibration motor identity is invalid for {joint}")
            if not 0 <= values["range_min"] < values["range_max"] <= 4095:
                raise ValueError(f"Calibration range is invalid for {joint}")
            if not -8192 <= values["homing_offset"] <= 8192:
                raise ValueError(f"Calibration homing offset is invalid for {joint}")
            normalized[joint] = {field: values[field] for field in CALIBRATION_FIELDS}
        return normalized

    def _read_supervisor_calibration(self):
        calibration_root = (
            f"{WSL_HOME}/.cache/huggingface/lerobot/calibration/robots/so_follower"
        )
        try:
            found = subprocess.run(
                [
                    "wsl.exe",
                    "--",
                    "bash",
                    "-lc",
                    "find ~/.cache/huggingface/lerobot/calibration/robots/so_follower "
                    "-maxdepth 1 -type f -name '*.json' -print -quit 2>/dev/null",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            path = (found.stdout or "").strip()
            if (
                found.returncode != 0
                or not path.startswith(calibration_root + "/")
                or re.fullmatch(r"/[A-Za-z0-9_./-]+\.json", path) is None
            ):
                return None
            filename = path.rsplit("/", 1)[-1]
            loaded = subprocess.run(
                ["wsl.exe", "--", "cat", "--", path],
                capture_output=True,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if loaded.returncode != 0 or not 1 <= len(loaded.stdout) <= 4096:
                return None
            content = json.loads(loaded.stdout.decode("utf-8"))
            return {
                "filename": filename,
                "content": self._validate_calibration_document(content),
            }
        except Exception as exc:
            self.log_to_terminal(
                f"Calibration export failed: {type(exc).__name__}: {exc}\n"
            )
            return None

    def _import_supervisor_calibration(self, filename, content):
        normalized = self._validate_calibration_document(content)
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.json", filename) is None:
            raise ValueError("Calibration filename is invalid")
        temporary = RUNTIME_DIR / f"calibration_import_{uuid.uuid4().hex}.json"
        temporary.write_text(
            json.dumps(normalized, indent=4, allow_nan=False), encoding="utf-8"
        )
        source_wsl = self._to_wsl_path(str(temporary))
        try:
            command = (
                "set -e; "
                "mkdir -p ~/.cache/huggingface/lerobot/calibration/robots/so_follower; "
                f"install -m 600 '{source_wsl}' "
                f"~/.cache/huggingface/lerobot/calibration/robots/so_follower/'{filename}'; "
                "echo CALIBRATION_IMPORTED"
            )
            completed = subprocess.run(
                ["wsl.exe", "--", "bash", "-lc", command],
                capture_output=True,
                text=True,
                timeout=20,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            output = ((completed.stdout or "") + "\n" + (completed.stderr or "")).strip()
            if completed.returncode != 0 or "CALIBRATION_IMPORTED" not in output:
                raise RuntimeError(output or "WSL calibration import failed")
            subprocess.run(
                ["wsl.exe", "--shutdown"],
                timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._supervisor_calibration_state = {
                "status": "succeeded",
                "message": f"Imported {filename}. WSL was restarted.",
                "filename": filename,
            }
            self.log_to_terminal(
                f"Calibration imported from Web UI: {filename}. WSL shut down.\n"
            )
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _delete_supervisor_calibration(self):
        completed = subprocess.run(
            [
                "wsl.exe",
                "--",
                "bash",
                "-lc",
                "set -e; rm -rf ~/.cache/huggingface/lerobot/calibration; "
                "mkdir -p ~/.cache/huggingface/lerobot/calibration; "
                "echo CALIBRATION_DELETED",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        output = ((completed.stdout or "") + "\n" + (completed.stderr or "")).strip()
        if completed.returncode != 0 or "CALIBRATION_DELETED" not in output:
            raise RuntimeError(output or "WSL calibration deletion failed")
        subprocess.run(
            ["wsl.exe", "--shutdown"],
            timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self._supervisor_calibration_state = {
            "status": "succeeded",
            "message": "Calibration deleted. The next robot launch will recalibrate.",
        }
        self.log_to_terminal(
            "Calibration deleted from Web UI. The next launch will recalibrate.\n"
        )

    def _stop_supervisor_camera_preview(self):
        process = getattr(self, "_supervisor_camera_preview_process", None)
        self._supervisor_camera_preview_process = None
        if self._process_is_live(process):
            try:
                process.terminate()
                process.wait(timeout=2)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
        if process is not None:
            # ``VideoCapture.release`` runs in the preview worker before it
            # exits.  Record the completed process handoff, so native capture
            # can give Media Foundation a short, bounded time to relinquish
            # the device before a bridge opens the same index.
            self._supervisor_camera_preview_released_at = time.monotonic()

    def _finish_supervisor_camera_scan(self, event):
        process = event["process"]
        scan_generation = event["generation"]
        if (
            self._supervisor_camera_preview_process is not process
            or self._supervisor_camera_scan_generation != scan_generation
        ):
            return
        self._supervisor_camera_preview_process = None
        self._supervisor_camera_preview_released_at = time.monotonic()
        self._supervisor_camera_scan_completed_generation = scan_generation
        self._supervisor_camera_scan_completed_at = time.monotonic()
        preview_dir = event["preview_dir"]
        available = [
            index
            for index in range(MAX_WINDOWS_CAMERA_INDICES)
            if (preview_dir / f"{windows_camera_preview_id(index)}.jpg").is_file()
        ]
        saved_roles = self._load_camera_roles()
        self._supervisor_camera_candidates = []
        for camera in windows_index_candidates(available):
            key = self._camera_role_key(camera)
            self._supervisor_camera_candidates.append(
                {
                    **camera,
                    "key": key,
                    "role": saved_roles.get(key, "disabled"),
                    "recognized": key in saved_roles,
                    "preview_status": "ready",
                }
            )
        if not self._supervisor_camera_candidates:
            self._supervisor_camera_scan_status = "failed"
            if getattr(self, "_supervisor_pending_camera_start", None):
                self._supervisor_camera_assignment_workflow = "failed"
            self.log_to_terminal(
                "No Windows camera previews were captured. Server launch "
                "remains paused; retry the camera scan or cancel it.\n"
            )
        else:
            self._supervisor_camera_scan_status = "succeeded"
            pending = getattr(self, "_supervisor_pending_camera_start", None)
            pending_matches = bool(
                pending and pending.get("scan_generation") == scan_generation
            )
            if pending_matches and self._browser_camera_roles_are_complete(
                self._supervisor_camera_candidates
            ):
                self.pending_camera_roles = self._browser_pending_roles_from_candidates()
                self.camera_roles_prompted_before_attach = True
                self.last_camera_buses = []
                self.log_to_terminal(
                    "Saved camera roles match the scanned cameras. "
                    "Resuming server launch.\n"
                )
                self._resume_browser_camera_start(pending["launch_id"])
            elif pending_matches:
                self._supervisor_camera_assignment_workflow = "awaiting_roles"
                self.log_to_terminal(
                    "Camera roles need confirmation. Assign roles in the "
                    "browser prompt, then select Continue.\n"
                )
        self._publish_supervisor_observation()

    def _finish_supervisor_camera_probe(self, event):
        process = event["process"]
        probe_generation = event["generation"]
        if (
            self._supervisor_camera_preview_process is not process
            or self._supervisor_camera_scan_generation != probe_generation
        ):
            return
        self._supervisor_camera_preview_process = None
        self._supervisor_camera_preview_released_at = time.monotonic()
        available = parse_available_windows_indices(event["output"])
        expected = list(event["expected"])
        assignments = list(event["assignments"])
        if available == expected:
            saved_roles = {
                require_windows_index(item): item["role"] for item in assignments
            }
            self._supervisor_camera_candidates = [
                {
                    **camera,
                    "key": self._camera_role_key(camera),
                    "role": saved_roles[camera["windows_index"]],
                    "recognized": True,
                    "preview_status": "not_required",
                }
                for camera in windows_index_candidates(available)
            ]
            self._supervisor_camera_scan_status = "succeeded"
            self._supervisor_camera_scan_completed_generation = probe_generation
            self._supervisor_camera_scan_completed_at = time.monotonic()
            pending = getattr(self, "_supervisor_pending_camera_start", None)
            if pending and pending.get("scan_generation") == probe_generation:
                self.pending_camera_roles = assignments
                self.camera_roles_prompted_before_attach = True
                self.last_camera_buses = []
                self.log_to_terminal(
                    "Saved camera roles match the available Windows camera "
                    "indexes. Skipping previews and resuming server launch.\n"
                )
                self._resume_browser_camera_start(pending["launch_id"])
        else:
            self.log_to_terminal(
                "Windows camera availability changed. Capturing previews "
                "for role confirmation.\n"
            )
            if not self._start_supervisor_windows_camera_scan():
                self._supervisor_camera_scan_status = "failed"
                self._supervisor_camera_assignment_workflow = "failed"
        self._publish_supervisor_observation()

    def _start_supervisor_windows_camera_scan(self):
        """Capture bounded previews for actual Windows OpenCV indexes in a worker.

        usbipd BUSID ordering is unrelated to OpenCV index ordering.  Browser
        role assignment therefore operates directly on the indexes that
        successfully deliver a frame, rather than relabeling USB candidates.
        """
        self._stop_supervisor_camera_preview()
        self._supervisor_camera_scan_generation = (
            getattr(self, "_supervisor_camera_scan_generation", 0) + 1
        )
        scan_generation = self._supervisor_camera_scan_generation
        self._supervisor_camera_scan_completed_generation = None
        self._supervisor_camera_scan_completed_at = None
        pending_start = getattr(self, "_supervisor_pending_camera_start", None)
        if pending_start is not None:
            pending_start["scan_generation"] = scan_generation
        preview_dir = RUNTIME_DIR / "camera_previews"
        preview_dir.mkdir(exist_ok=True)
        for path in preview_dir.glob("*.jpg"):
            try:
                path.unlink()
            except OSError:
                pass
        width, height, _fps = self._selected_camera_profile()
        command = [
            sys.executable,
            str(LAUNCHER_DIR / "camera_snapshot_windows.py"),
            "--output-dir",
            str(preview_dir),
            "--width",
            str(width),
            "--height",
            str(height),
            "--scan-indices",
            str(MAX_WINDOWS_CAMERA_INDICES),
        ]
        try:
            process = subprocess.Popen(
                command,
                cwd=str(ROOT_DIR),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            self._supervisor_camera_scan_status = "failed"
            return False
        self._supervisor_camera_preview_process = process

        def wait_for_scan():
            try:
                process.wait(timeout=45)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
            self._queue_supervisor_event(
                {
                    "type": "camera_scan_finished",
                    "process": process,
                    "generation": scan_generation,
                    "preview_dir": preview_dir,
                }
            )

        threading.Thread(target=wait_for_scan, daemon=True).start()
        return True

    def _start_supervisor_windows_camera_index_probe(self, assignments):
        """Check a remembered index set before taking expensive snapshots.

        Windows/OpenCV does not expose a stable hardware identity for a numeric
        index.  The persisted role key is therefore intentionally index based.
        We only reuse it when a fresh, no-frame probe finds the *exact* same
        index set.  A missing or new index falls through to the existing
        snapshot workflow, where the operator can verify the cameras visually.
        """
        try:
            expected = sorted({require_windows_index(item) for item in assignments})
        except (AttributeError, ValueError):
            return False
        if not expected:
            return False

        self._stop_supervisor_camera_preview()
        self._supervisor_camera_scan_generation = (
            getattr(self, "_supervisor_camera_scan_generation", 0) + 1
        )
        probe_generation = self._supervisor_camera_scan_generation
        self._supervisor_camera_scan_completed_generation = None
        self._supervisor_camera_scan_completed_at = None
        pending_start = getattr(self, "_supervisor_pending_camera_start", None)
        if pending_start is not None:
            pending_start["scan_generation"] = probe_generation
        command = [
            sys.executable,
            str(LAUNCHER_DIR / "camera_snapshot_windows.py"),
            "--output-dir",
            str(RUNTIME_DIR / "camera_previews"),
            "--width",
            "160",
            "--height",
            "120",
            "--probe-indices",
            str(MAX_WINDOWS_CAMERA_INDICES),
        ]
        try:
            process = subprocess.Popen(
                command,
                cwd=str(ROOT_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            return False
        self._supervisor_camera_preview_process = process

        def wait_for_probe():
            output = ""
            try:
                output, _unused_stderr = process.communicate(timeout=20)
            except Exception:
                try:
                    process.kill()
                    output, _unused_stderr = process.communicate(timeout=2)
                except Exception:
                    pass
            self._queue_supervisor_event(
                {
                    "type": "camera_probe_finished",
                    "process": process,
                    "generation": probe_generation,
                    "output": output,
                    "expected": tuple(expected),
                    "assignments": tuple(dict(item) for item in assignments),
                }
            )

        threading.Thread(target=wait_for_probe, daemon=True).start()
        return True

    def _queue_browser_camera_start_for_assignment(self, recording_decision):
        """Begin the browser camera prompt flow without touching WSL or USB.

        This is called only after the Start command's recording choice has
        already been validated.  Saving a fresh role assignment consumes this
        intent exactly once and resumes the original launch on the supervisor owner.
        """
        if getattr(self, "_supervisor_pending_camera_start", None) is not None:
            return False
        self._supervisor_pending_camera_start = {
            "recording_decision": copy.deepcopy(recording_decision),
            "launch_id": uuid.uuid4().hex,
        }
        self._supervisor_camera_assignment_launch_id = (
            self._supervisor_pending_camera_start["launch_id"]
        )
        self._supervisor_camera_assignment_workflow = "scanning"
        self._supervisor_camera_scan_status = "running"
        self._supervisor_camera_candidates = []
        saved_assignments = saved_windows_role_assignments(
            self._load_camera_roles(), CAMERA_ROLE_PRESETS
        )
        if saved_assignments and self._start_supervisor_windows_camera_index_probe(
            saved_assignments
        ):
            self.log_to_terminal(
                "Checking saved Windows camera roles before preview capture.\n"
            )
            return True
        if self._start_supervisor_windows_camera_scan():
            self.log_to_terminal(
                "Camera roles need confirmation. Capturing Windows camera "
                "previews before server launch.\n"
            )
            return True
        self._supervisor_camera_scan_status = "failed"
        self._supervisor_camera_assignment_workflow = "failed"
        self.log_to_terminal(
            "Camera identification could not start. No robot, WSL, or USB "
            "setup was attempted. Try scanning cameras again.\n"
        )
        return False

    def _browser_camera_scan_is_fresh(self, pending_start):
        """Require Continue to use previews from the current recent scan."""
        completed_at = getattr(self, "_supervisor_camera_scan_completed_at", None)
        return bool(
            completed_at is not None
            and getattr(self, "_supervisor_camera_scan_completed_generation", None)
            == pending_start.get("scan_generation")
            and time.monotonic() - completed_at <= CAMERA_ASSIGNMENT_TTL_SECONDS
        )

    def _cancel_browser_camera_start(self, *, stop_scan=False):
        """Cancel a paused browser launch; safe because hardware is untouched."""
        self._startup_in_progress = False
        stop_event = getattr(self, "_startup_stop_event", None)
        if stop_event is not None:
            stop_event.clear()
        self._supervisor_pending_camera_start = None
        self._supervisor_camera_assignment_workflow = "cancelled"
        self._supervisor_camera_assignment_launch_id = None
        if stop_scan:
            self._stop_supervisor_camera_preview()
            self._supervisor_camera_scan_status = "idle"
            self._supervisor_camera_candidates = []

    @staticmethod
    def _browser_camera_roles_are_complete(candidates):
        """Return whether every just-scanned camera has a reusable saved role."""
        enabled = [item for item in candidates if item.get("role") != "disabled"]
        return (
            bool(enabled)
            and all(item.get("recognized") for item in candidates)
            and all(item.get("role") in CAMERA_ROLE_PRESETS for item in candidates)
            and len({item.get("role") for item in enabled}) == len(enabled)
        )

    def _browser_pending_roles_from_candidates(self):
        return [
            {
                "role": camera.get("role"),
                "busid": camera.get("busid"),
                "vidpid": camera.get("vidpid", ""),
                "usb_name": camera.get("usb_name", ""),
                "windows_index": camera.get("windows_index"),
            }
            for camera in self._supervisor_camera_candidates
        ]

    def _resume_browser_camera_start(self, launch_id):
        """Consume one paused start only after matching camera confirmation."""
        pending = getattr(self, "_supervisor_pending_camera_start", None)
        if not pending or pending.get("launch_id") != launch_id:
            return False
        # Clear before launching so duplicated browser commands and delayed UI
        # events cannot start a second process.
        self._supervisor_pending_camera_start = None
        self._supervisor_camera_assignment_launch_id = None
        self._supervisor_camera_assignment_workflow = "resuming"
        # The actual launch performs synchronous setup. Publish the consumed
        # assignment state first so a browser is not left displaying a stale
        # scan dialog while that setup is in progress.
        self._publish_supervisor_observation()
        if self._setting(
            "recording_enabled"
        ) and not self._prepare_browser_recording_target(
            pending.get("recording_decision", {})
        ):
            self._supervisor_camera_assignment_workflow = "failed"
            self.log_to_terminal(
                "Camera roles were saved, but the original recording choice is "
                "no longer valid. Server launch was not resumed.\n"
            )
            return False
        launched = bool(self.launch_server(recording_target_confirmed=True))
        self._supervisor_camera_assignment_workflow = "idle" if launched else "failed"
        return launched

    def _dispatch_supervisor_command(self, action, envelope):
        """Queue one authenticated browser command for Tk-thread execution."""
        # The launcher executes its pre-backend setup on the Tk thread.  A
        # normal queued stop could not be read until that work finishes, so
        # latch a stop request here (the HTTPS worker) as well.  The launch
        # path checks it at every bounded startup stage and performs the normal
        # shutdown from the Tk thread.
        if action == "stop" and self._startup_transition_active():
            stop_event = getattr(self, "_startup_stop_event", None)
            if stop_event is not None:
                stop_event.set()
        command = {
            "command_id": envelope["command_id"],
            "type": (
                f"server.{action}" if action in {"start", "stop"} else action
            ),
            "supervisor_instance_id": self._supervisor_state.instance_id,
            "payload": envelope.get("payload", {}),
        }
        result = self._supervisor_commands.submit(command)
        if (
            result.get("status") == "accepted"
            and getattr(self, "_supervisor_debug_logs_enabled", False)
            and command["type"] in {
            "server.start",
            "server.stop",
            "camera.roles",
            }
        ):
            # This buffer is thread-safe and is read directly by the HTTPS
            # endpoint, so the marker remains visible even if Tk has not yet
            # consumed the accepted command.
            self._supervisor_logs.append(
                f"Remote dashboard queued: {command['type']}"
            )
        # Mark an accepted browser Start as transitional immediately.  This
        # lets a following Stop request cancel it even if the Tk thread has
        # not yet dequeued the Start command.
        if action == "start" and result.get("status") == "accepted":
            self._startup_in_progress = True
        # This method runs on the HTTPS worker thread. Never call Tk methods
        # (including ``after``) here: cross-thread Tcl calls can stall the
        # desktop mainloop and leave this accepted command queued forever.
        # The main-thread supervisor poll drains the queue within 200 ms.
        response = {
            "status": result["status"],
            "operation_id": envelope["command_id"],
        }
        if result.get("reason_code"):
            response["reason_code"] = result["reason_code"]
        return response

    def _startup_transition_active(self):
        """Whether a start has been accepted but is not yet backend-running."""
        return bool(
            getattr(self, "_startup_in_progress", False)
            or getattr(self, "_supervisor_pending_camera_start", None) is not None
            or getattr(self, "_supervisor_camera_scan_status", "idle") == "running"
        )

    def _cancel_startup_if_requested(self):
        """Perform a normal shutdown at a safe boundary after an early Stop."""
        stop_event = getattr(self, "_startup_stop_event", None)
        if stop_event is None or not stop_event.is_set():
            return False
        stop_event.clear()
        self._startup_in_progress = False
        self._cancel_browser_camera_start(stop_scan=True)
        self.log_to_terminal(">> Server launch cancelled before backend startup.\n")
        # This also closes any Windows-native bridge already warming up and
        # releases WSL if an arm attach had already started.
        self._request_shutdown(close_after=False)
        return True

    def _poll_supervisor_runtime(self):
        """Schedule the next desktop tick and run one supervisor cycle."""
        # Arm the next tick before touching events, observations, or commands.
        # Browser camera-role completion can perform file and launch work; if
        # anything in that cycle leaves the callback early,
        # a timer registered only in ``finally`` can disappear and the HTTPS
        # API will keep accepting commands that nobody consumes.  Pre-arming
        # makes the pump self-healing as soon as Tk returns to its event loop.
        try:
            self.after(200, self._poll_supervisor_runtime)
        except Exception as exc:
            try:
                self.log_to_terminal(
                    "Remote dashboard command pump could not reschedule: "
                    f"{type(exc).__name__}: {exc}\n"
                )
            except Exception:
                pass

        self._run_supervisor_cycle()

    def _run_supervisor_cycle(self):
        """Apply one bounded supervisor cycle without scheduling another."""
        try:
            self._drain_supervisor_events()
            # A malformed/transient observation must never prevent an already
            # accepted dashboard command from reaching the desktop UI.
            self._publish_supervisor_observation_safe()
            self._drain_supervisor_commands()
        except Exception as exc:
            try:
                self.log_to_terminal(
                    "Remote dashboard command pump recovered from: "
                    f"{type(exc).__name__}: {exc}\n"
                )
            except Exception:
                pass

    def _queue_supervisor_event(self, event):
        """Publish one internal worker event without invoking any UI API."""
        events = getattr(self, "_supervisor_events", None)
        if events is not None:
            events.put(dict(event))

    def _drain_supervisor_events(self):
        """Apply a bounded batch of worker events on the supervisor owner."""
        events = getattr(self, "_supervisor_events", None)
        if events is None:
            return
        for _index in range(8):
            try:
                event = events.get_nowait()
            except queue.Empty:
                break
            try:
                event_type = event.get("type")
                if event_type == "camera_scan_finished":
                    self._finish_supervisor_camera_scan(event)
                elif event_type == "camera_probe_finished":
                    self._finish_supervisor_camera_probe(event)
                elif event_type == "backend_output":
                    self._finish_supervisor_backend_output(event)
                elif event_type == "backend_ready":
                    self._finish_supervisor_backend_ready(event)
                elif event_type == "backend_exited":
                    self._finish_supervisor_backend_exit(event)
                elif event_type == "shutdown_finished":
                    self._finish_supervisor_shutdown(event)
                else:
                    raise ValueError(f"Unknown supervisor event: {event_type}")
            except Exception as exc:
                try:
                    self.log_to_terminal(
                        "Supervisor event failed: "
                        f"{type(exc).__name__}: {exc}\n"
                    )
                except Exception:
                    pass

    def _drain_supervisor_commands(self):
        """Execute a bounded batch of accepted commands on Tk's thread."""
        for _index in range(4):
            command = self._supervisor_commands.take()
            if command is None:
                break
            self._execute_supervisor_command(command)

    def _execute_supervisor_command(self, command):
        command_id = command["command_id"]
        command_type = command["type"]
        if command_type in {"server.start", "server.stop", "camera.roles"}:
            self.log_to_terminal(f"Remote dashboard executing: {command_type}\n")
        try:
            if command_type == "server.start":
                transition_active = (
                    self._camera_server_running()
                    or self._shutdown_in_progress
                    or getattr(self, "_supervisor_pending_camera_start", None) is not None
                    or getattr(self, "_supervisor_camera_scan_status", "idle") == "running"
                )
                if transition_active:
                    result = {
                        "status": "rejected",
                        "reason_code": "server_transition_active",
                    }
                else:
                    recording_decision = command.get("payload", {})
                    recording_enabled = bool(self._setting("recording_enabled"))
                    recording_target_valid = True
                    if recording_enabled:
                        recording_target_valid = self._validate_browser_recording_target(
                            recording_decision
                        )
                    if recording_enabled and not recording_target_valid:
                        result = {
                            "status": "rejected",
                            "reason_code": getattr(
                                self,
                                "_browser_recording_start_error",
                                "recording_target_confirmation_required",
                            ),
                        }
                    elif (
                        getattr(self, "_browser_only", False)
                        and not self._setting("no_cameras_mode")
                    ):
                        result = {
                            "status": (
                                "succeeded"
                                if self._queue_browser_camera_start_for_assignment(
                                    recording_decision
                                )
                                else "failed"
                            ),
                            "reason_code": "camera_role_assignment_required",
                        }
                    else:
                        if recording_enabled:
                            # Camera-free starts have no assignment pause, so
                            # the validated browser decision can be committed
                            # immediately before launch.
                            self._prepare_browser_recording_target(recording_decision)
                        if recording_enabled:
                            self.launch_server(recording_target_confirmed=True)
                        else:
                            self.launch_server()
                        result = {
                            "status": (
                                "succeeded"
                                if self._camera_server_running()
                                else "failed"
                            )
                        }
            elif command_type == "server.stop":
                if getattr(self, "_supervisor_pending_camera_start", None) is not None:
                    self._cancel_browser_camera_start(stop_scan=True)
                    self.log_to_terminal("Paused camera-role launch cancelled.\n")
                    result = {"status": "succeeded"}
                elif not self._camera_server_running() and not self._shutdown_in_progress:
                    result = {
                        "status": "rejected",
                        "reason_code": "server_not_running",
                    }
                else:
                    self.stop_server()
                    result = {"status": "succeeded"}
            elif command_type == "camera.profile":
                payload = command.get("payload", {})
                resolution = payload.get("resolution")
                fps = payload.get("fps")
                if getattr(self, "_supervisor_pending_camera_start", None):
                    result = {"status": "rejected", "reason_code": "camera_assignment_active"}
                elif self._camera_server_running() or self._camera_profile_transition_active():
                    result = {
                        "status": "rejected",
                        "reason_code": "server_must_be_stopped",
                    }
                elif (
                    resolution not in CAMERA_RESOLUTION_PRESETS
                    or str(fps) not in CAMERA_FPS_PRESETS
                ):
                    result = {
                        "status": "rejected",
                        "reason_code": "unsupported_camera_profile",
                    }
                else:
                    self._set_launcher_settings(
                        camera_resolution=resolution, camera_fps=str(fps)
                    )
                    self.save_config()
                    self._refresh_camera_profile_controls()
                    result = {"status": "succeeded"}
            elif command_type == "camera.profile.restart":
                payload = command.get("payload", {})
                resolution = payload.get("resolution")
                fps = payload.get("fps")
                if getattr(self, "_supervisor_pending_camera_start", None):
                    result = {"status": "rejected", "reason_code": "camera_assignment_active"}
                elif not self._camera_server_running():
                    result = {
                        "status": "rejected",
                        "reason_code": "server_not_running",
                    }
                elif self._camera_profile_transition_active():
                    result = {
                        "status": "rejected",
                        "reason_code": "server_transition_active",
                    }
                elif (
                    resolution not in CAMERA_RESOLUTION_PRESETS
                    or str(fps) not in CAMERA_FPS_PRESETS
                    or payload.get("confirmed") is not True
                ):
                    result = {
                        "status": "rejected",
                        "reason_code": "unsupported_camera_profile",
                    }
                elif (busy := self._camera_profile_busy_reason()):
                    result = {
                        "status": "rejected",
                        "reason_code": "launcher_busy",
                        "message": busy,
                    }
                else:
                    backend_state = self._query_backend_dataset_state()
                    if backend_state["recording"]:
                        result = {
                            "status": "rejected",
                            "reason_code": "recording_active",
                        }
                    else:
                        self._set_launcher_settings(
                            camera_resolution=resolution, camera_fps=str(fps)
                        )
                        selected = self._selected_camera_profile()
                        if selected == self._active_camera_profile:
                            result = {
                                "status": "rejected",
                                "reason_code": "profile_unchanged",
                            }
                        else:
                            self.save_config()
                            self._camera_profile_requires_new_dataset = bool(
                                backend_state["configured"]
                            )
                            self._camera_profile_restart_pending = True
                            self._camera_profile_relaunching = False
                            self._refresh_camera_profile_controls()
                            self._request_shutdown(close_after=False)
                            result = {"status": "succeeded"}
            elif command_type == "camera.scan":
                if getattr(self, "_supervisor_camera_scan_status", "idle") == "running":
                    result = {
                        "status": "rejected",
                        "reason_code": "camera_scan_active",
                    }
                elif self._camera_server_running() or self._shutdown_in_progress:
                    result = {
                        "status": "rejected",
                        "reason_code": "server_must_be_stopped",
                    }
                else:
                    self._supervisor_camera_scan_status = "running"
                    if getattr(self, "_supervisor_pending_camera_start", None):
                        self._supervisor_camera_assignment_workflow = "scanning"
                    self._supervisor_camera_candidates = []
                    if self._start_supervisor_windows_camera_scan():
                        result = {"status": "succeeded"}
                    else:
                        self._supervisor_camera_scan_status = "failed"
                        self._supervisor_camera_assignment_workflow = "failed"
                        result = {
                            "status": "failed",
                            "reason_code": "camera_scan_failed",
                        }
            elif command_type == "camera.assignment.cancel":
                pending = getattr(self, "_supervisor_pending_camera_start", None)
                requested_launch_id = command.get("payload", {}).get("launch_id")
                if not pending or requested_launch_id != pending.get("launch_id"):
                    result = {
                        "status": "rejected",
                        "reason_code": "stale_camera_assignment",
                    }
                else:
                    self._cancel_browser_camera_start(stop_scan=True)
                    self.log_to_terminal("Paused camera-role launch cancelled.\n")
                    result = {"status": "succeeded"}
            elif command_type == "camera.roles":
                if (
                    self._camera_server_running()
                    or self._shutdown_in_progress
                    or getattr(self, "_supervisor_camera_scan_status", "idle")
                    == "running"
                ):
                    result = {
                        "status": "rejected",
                        "reason_code": "server_must_be_stopped",
                    }
                else:
                    pending_start = getattr(
                        self, "_supervisor_pending_camera_start", None
                    )
                    requested_launch_id = command.get("payload", {}).get("launch_id")
                    if pending_start is not None and requested_launch_id != pending_start.get(
                        "launch_id"
                    ):
                        result = {
                            "status": "rejected",
                            "reason_code": "stale_camera_assignment",
                        }
                        self._publish_supervisor_observation()
                        self._supervisor_commands.complete(command_id, result)
                        return
                    if pending_start is not None and not self._browser_camera_scan_is_fresh(
                        pending_start
                    ):
                        self._supervisor_camera_assignment_workflow = "awaiting_roles"
                        result = {
                            "status": "rejected",
                            "reason_code": "camera_scan_expired",
                        }
                        self._publish_supervisor_observation()
                        self._supervisor_commands.complete(command_id, result)
                        return
                    if pending_start is None and requested_launch_id is not None:
                        result = {
                            "status": "rejected",
                            "reason_code": "stale_camera_assignment",
                        }
                        self._publish_supervisor_observation()
                        self._supervisor_commands.complete(command_id, result)
                        return
                    requested = {
                        item["key"]: item["role"]
                        for item in command.get("payload", {}).get(
                            "assignments", []
                        )
                    }
                    candidates = list(self._supervisor_camera_candidates)
                    candidate_keys = {item["key"] for item in candidates}
                    if set(requested) != candidate_keys or not candidate_keys:
                        result = {
                            "status": "rejected",
                            "reason_code": "camera_scan_stale",
                        }
                    else:
                        pending = []
                        for camera in candidates:
                            role = requested[camera["key"]]
                            camera["role"] = role
                            pending.append(
                                {
                                    "role": role,
                                    "busid": camera.get("busid"),
                                    "vidpid": camera.get("vidpid", ""),
                                    "usb_name": camera.get("usb_name", ""),
                                    "windows_index": camera.get("windows_index"),
                                }
                            )
                        self._save_camera_roles(pending)
                        self.pending_camera_roles = pending
                        self.camera_roles_prompted_before_attach = True
                        self.last_camera_buses = [
                            item.get("busid")
                            for item in pending
                            if item.get("busid")
                            and item.get("role") != "disabled"
                        ]
                        if pending_start is None:
                            result = {"status": "succeeded"}
                        else:
                            # Consume first: a replayed role command cannot
                            # launch a second backend after this point.
                            self.log_to_terminal(
                                "Camera roles saved. Resuming the requested "
                                "server launch.\n"
                            )
                            launched = self._resume_browser_camera_start(
                                pending_start["launch_id"]
                            )
                            result = {
                                "status": "succeeded" if launched else "failed",
                                "reason_code": (
                                    None if launched else "camera_role_resume_failed"
                                ),
                            }
            elif command_type == "teleop.settings":
                payload = command.get("payload", {})
                if any(
                    payload.get(key) not in values
                    for key, values in TELEOP_SETTING_OPTIONS.items()
                ):
                    result = {
                        "status": "rejected",
                        "reason_code": "unsupported_teleop_setting",
                    }
                else:
                    self._set_launcher_settings(
                        workspace_scale=payload["workspace_scale"],
                        gripper_trigger_mode=payload["gripper_trigger_mode"],
                        motion_smoothing=payload["motion_smoothing"],
                        gripper_speed_mode=payload["gripper_speed_mode"],
                    )
                    self.write_runtime_settings(quiet=False)
                    result = {"status": "succeeded"}
            elif command_type == "launcher.toggles":
                payload = command.get("payload", {})
                if getattr(self, "_supervisor_pending_camera_start", None):
                    result = {"status": "rejected", "reason_code": "camera_assignment_active"}
                elif self._camera_server_running() or self._shutdown_in_progress:
                    result = {
                        "status": "rejected",
                        "reason_code": "server_must_be_stopped",
                    }
                else:
                    self._set_launcher_settings(
                        dummy_mode=payload["dummy_mode"],
                        no_cameras_mode=payload["no_cameras_mode"],
                        debug_logs=payload["debug_logs"],
                    )
                    self._supervisor_debug_logs_enabled = payload["debug_logs"]
                    result = {"status": "succeeded"}
            elif command_type == "recording.config":
                payload = command.get("payload", {})
                if getattr(self, "_supervisor_pending_camera_start", None):
                    result = {"status": "rejected", "reason_code": "camera_assignment_active"}
                elif self._camera_server_running() or self._shutdown_in_progress:
                    result = {
                        "status": "rejected",
                        "reason_code": "server_must_be_stopped",
                    }
                else:
                    requested_name = payload["dataset_name"].strip()
                    normalized_name = recording_dataset_dirname(requested_name)
                    if normalized_name != requested_name:
                        result = {
                            "status": "rejected",
                            "reason_code": "invalid_dataset_name",
                        }
                    else:
                        self._set_launcher_settings(
                            recording_enabled=payload["enabled"],
                            dataset_name=normalized_name,
                            repository_id=payload["repository_id"].strip(),
                            push_to_hub=payload["push_to_hub"],
                        )
                        self.save_config()
                        result = {"status": "succeeded"}
            elif command_type == "dataset.select":
                requested_path = Path(command.get("payload", {}).get("path", ""))
                try:
                    root = self._ensure_datasets_folders().resolve()
                    selected = requested_path.resolve()
                    selected.relative_to(root)
                except (OSError, ValueError):
                    result = {
                        "status": "rejected",
                        "reason_code": "dataset_not_in_library",
                    }
                else:
                    library_paths = {
                        Path(item["path"]).resolve()
                        for item in self._supervisor_dataset_library()
                    }
                    if selected not in library_paths:
                        result = {
                            "status": "rejected",
                            "reason_code": "dataset_not_in_library",
                        }
                    elif not selected.is_dir():
                        result = {
                            "status": "rejected",
                            "reason_code": "dataset_not_found",
                        }
                    elif getattr(self, "_deep_validation_active", False) or (
                        getattr(self, "_validate_thread", None) is not None
                        and self._validate_thread.is_alive()
                    ):
                        result = {
                            "status": "rejected",
                            "reason_code": "validation_active",
                        }
                    else:
                        self.dataset_path_var.set(str(selected))
                        self._select_latest_trained_run_for_current_dataset()
                        self._dataset_validation_state = "not_validated"
                        self.validate_selected_dataset()
                        result = {"status": "succeeded"}
            elif command_type == "dataset.import_path":
                requested = Path(command.get("payload", {}).get("path", "")).expanduser()
                if not requested.is_absolute() or not requested.is_dir():
                    result = {"status": "rejected", "reason_code": "dataset_not_found"}
                elif getattr(self, "_deep_validation_active", False) or (
                    getattr(self, "_validate_thread", None) is not None
                    and self._validate_thread.is_alive()
                ):
                    result = {"status": "rejected", "reason_code": "validation_active"}
                else:
                    destination_root = self._ensure_datasets_folders().resolve() / "imported"
                    source = requested.resolve()
                    try:
                        source.relative_to(destination_root)
                        source_inside_destination = True
                    except ValueError:
                        source_inside_destination = False
                    if source_inside_destination:
                        result = {"status": "rejected", "reason_code": "dataset_already_imported"}
                    else:
                        destination = destination_root / source.name
                        if destination.exists():
                            destination = destination_root / f"{source.name}_{time.strftime('%Y%m%d_%H%M%S')}"
                        shutil.copytree(source, destination)
                        self._supervisor_dataset_library_refresh_at = 0.0
                        self.dataset_path_var.set(str(destination))
                        self._select_latest_trained_run_for_current_dataset()
                        self._dataset_validation_state = "not_validated"
                        self.log_ai(f"Imported dataset to: {destination}\n")
                        self.validate_selected_dataset()
                        result = {"status": "succeeded"}
            elif command_type == "validation.deep.start":
                if getattr(self, "_deep_validation_active", False) or (
                    getattr(self, "_validate_thread", None) is not None
                    and self._validate_thread.is_alive()
                ):
                    result = {
                        "status": "rejected",
                        "reason_code": "validation_active",
                    }
                elif not self.dataset_path_var.get().strip():
                    result = {
                        "status": "rejected",
                        "reason_code": "dataset_not_selected",
                    }
                else:
                    self.deep_validate_dataset()
                    result = {"status": "succeeded"}
            elif command_type == "validation.deep.cancel":
                if not getattr(self, "_deep_validation_active", False):
                    result = {
                        "status": "rejected",
                        "reason_code": "deep_validation_not_running",
                    }
                else:
                    self.cancel_deep_validation()
                    result = {"status": "succeeded"}
            elif command_type == "training.config":
                payload = command.get("payload", {})
                expected = {"policy", "batch_size", "preset", "resume", "output_name"}
                output_name = str(payload.get("output_name", "")).strip()
                if set(payload) != expected or (
                    payload.get("policy") not in TRAINING_POLICIES
                    or str(payload.get("batch_size")) not in TRAINING_BATCH_SIZES
                    or payload.get("preset") not in TRAINING_PRESETS
                    or not isinstance(payload.get("resume"), bool)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", output_name)
                ):
                    result = {"status": "rejected", "reason_code": "invalid_training_config"}
                elif self._process_is_live(getattr(self, "_train_process", None)):
                    result = {"status": "rejected", "reason_code": "training_active"}
                else:
                    self.train_policy_var.set(payload["policy"])
                    self.train_batch_var.set(str(payload["batch_size"]))
                    self.train_preset_var.set(payload["preset"])
                    self.train_resume_var.set(payload["resume"])
                    self.train_output_var.set(output_name)
                    result = {"status": "succeeded"}
            elif command_type == "training.start":
                if self._process_is_live(getattr(self, "_train_process", None)):
                    result = {"status": "rejected", "reason_code": "training_active"}
                else:
                    self._browser_resume_batch_confirmed = bool(
                        command.get("payload", {}).get("confirm_batch_change", False)
                    )
                    self.start_training()
                    result = {
                        "status": "succeeded"
                        if self._process_is_live(getattr(self, "_train_process", None))
                        else "failed"
                    }
            elif command_type == "training.stop":
                if not self._process_is_live(getattr(self, "_train_process", None)):
                    result = {"status": "rejected", "reason_code": "training_not_running"}
                else:
                    self.stop_training()
                    result = {"status": "succeeded"}
            elif command_type == "training.output.open":
                self.open_training_output_folder()
                result = {"status": "succeeded"}
            elif command_type == "checkpoint.select":
                label = command.get("payload", {}).get("label")
                if label not in getattr(self, "_trained_run_choices", {}):
                    result = {"status": "rejected", "reason_code": "unknown_trained_run"}
                else:
                    self._select_trained_run(label)
                    result = {"status": "succeeded"}
            elif command_type == "checkpoint.select_path":
                requested = command.get("payload", {}).get("path", "").strip()
                self.ckpt_path_var.set(self._to_wsl_path(requested))
                self._checkpoint_last_inspected = None
                self.inspect_checkpoint_basic()
                result = {
                    "status": "succeeded" if self._ckpt_valid else "rejected",
                    "reason_code": None if self._ckpt_valid else "checkpoint_not_valid",
                }
            elif command_type == "policy.start":
                if (
                    self._process_is_live(getattr(self, "_policy_process", None))
                    or getattr(self, "_policy_start_after_backend", False)
                    or getattr(self, "_policy_start_after_pose", False)
                    or getattr(self, "_dataset_pose_executing", False)
                ):
                    result = {"status": "rejected", "reason_code": "policy_active"}
                elif not self._ckpt_valid:
                    result = {"status": "rejected", "reason_code": "checkpoint_not_valid"}
                elif self._dataset_validation_state != "valid":
                    result = {"status": "rejected", "reason_code": "dataset_not_valid"}
                else:
                    self._inference_pose_notice_acknowledged = True
                    self.start_policy_rollout()
                    result = {"status": "succeeded"}
            elif command_type == "policy.stop":
                if getattr(self, "_policy_start_after_pose", False):
                    self._policy_start_after_pose = False
                    self.log_ai("Policy Rollout: cancelled before rollout.\n")
                    result = {"status": "succeeded"}
                elif getattr(self, "_policy_start_after_backend", False):
                    self._cancel_pending_policy_launch()
                    self.log_ai("Policy Rollout: cancelled before rollout.\n")
                    result = {"status": "succeeded"}
                elif self._process_is_live(getattr(self, "_policy_process", None)):
                    self._stop_policy_rollout(announce=True)
                    result = {"status": "succeeded"}
                else:
                    result = {"status": "rejected", "reason_code": "policy_not_running"}
            elif command_type == "policy.pose":
                if (
                    self._process_is_live(getattr(self, "_policy_process", None))
                    or getattr(self, "_policy_start_after_backend", False)
                    or getattr(self, "_policy_start_after_pose", False)
                    or getattr(self, "_dataset_pose_executing", False)
                ):
                    result = {"status": "rejected", "reason_code": "robot_operation_active"}
                else:
                    self._manual_pose_notice_acknowledged = True
                    if self.move_to_dataset_start_pose(auto_confirm=True):
                        result = {"status": "succeeded"}
                    else:
                        result = {
                            "status": "rejected",
                            "reason_code": "dataset_pose_not_started",
                        }
            elif command_type == "server.reset_pose":
                if not self._camera_server_running() or self._backend_session_id is None:
                    result = {"status": "rejected", "reason_code": "server_not_running"}
                elif self._camera_profile_busy_reason():
                    result = {"status": "rejected", "reason_code": "robot_operation_active"}
                else:
                    self.return_to_server_start_pose(auto_confirm=True)
                    result = {
                        "status": "succeeded" if self._reset_executing else "rejected",
                        "reason_code": None if self._reset_executing else "reset_not_started",
                    }
            elif command_type == "calibration.import":
                if self._camera_server_running() or self._shutdown_in_progress:
                    result = {
                        "status": "rejected",
                        "reason_code": "server_must_be_stopped",
                    }
                else:
                    payload = command.get("payload", {})
                    self._supervisor_calibration_state = {
                        "status": "running",
                        "message": "Importing calibration...",
                    }
                    try:
                        self._import_supervisor_calibration(
                            payload.get("filename", ""), payload.get("content")
                        )
                        result = {"status": "succeeded"}
                    except Exception as exc:
                        self._supervisor_calibration_state = {
                            "status": "failed",
                            "message": f"Import failed: {type(exc).__name__}: {exc}",
                        }
                        raise
            elif command_type == "calibration.delete":
                if self._camera_server_running() or self._shutdown_in_progress:
                    result = {
                        "status": "rejected",
                        "reason_code": "server_must_be_stopped",
                    }
                else:
                    self._supervisor_calibration_state = {
                        "status": "running",
                        "message": "Deleting calibration...",
                    }
                    try:
                        self._delete_supervisor_calibration()
                        result = {"status": "succeeded"}
                    except Exception as exc:
                        self._supervisor_calibration_state = {
                            "status": "failed",
                            "message": f"Delete failed: {type(exc).__name__}: {exc}",
                        }
                        raise
            elif command_type == "health.refresh":
                self.refresh_health_status()
                result = {"status": "succeeded"}
            elif command_type in {"health.repair", "health.certificates"}:
                if self._camera_server_running() or self._shutdown_in_progress:
                    result = {"status": "rejected", "reason_code": "server_must_be_stopped"}
                elif command_type == "health.repair":
                    self.repair_current_folder_install()
                    result = {"status": "succeeded"}
                else:
                    self.generate_ssl_certificates()
                    result = {"status": "succeeded"}
            elif command_type == "launcher.restart":
                self.after(200, self.restart_program)
                result = {"status": "succeeded"}
            elif command_type == "launcher.exit":
                self.after(200, self.on_closing)
                result = {"status": "succeeded"}
            else:
                result = {"status": "rejected", "reason_code": "unknown_command"}
        except Exception as exc:
            result = {
                "status": "failed",
                "reason_code": type(exc).__name__,
            }
            self.log_to_terminal(
                f"Web server command failed: {type(exc).__name__}: {exc}\n"
            )
        if command_type == "server.start" and result.get("status") != "succeeded":
            self._startup_in_progress = False
            reason = result.get("reason_code") or "server_start_rejected"
            self._supervisor_last_error_code = reason
            supervisor_logs = getattr(self, "_supervisor_logs", None)
            if supervisor_logs is not None:
                supervisor_logs.append(
                    f"Remote dashboard start rejected: {reason}"
                )
        elif command_type == "server.start":
            self._supervisor_last_error_code = None
        # Complete first so a state-rendering problem cannot leave a command
        # permanently shown as merely accepted in the browser.
        self._supervisor_commands.complete(command_id, result)
        self._publish_supervisor_observation_safe()

    def _supervisor_dataset_library(self):
        """Return a bounded, short-lived project dataset-library snapshot."""
        now = time.monotonic()
        if now < getattr(self, "_supervisor_dataset_library_refresh_at", 0.0):
            return list(getattr(self, "_supervisor_dataset_library_cache", []))

        library = []
        try:
            root = getattr(self, "datasets_root", None) or self._ensure_datasets_folders()
            for category in ("recorded", "imported"):
                category_root = root / category
                if not category_root.is_dir():
                    continue
                for item in sorted(
                    category_root.iterdir(), key=lambda entry: entry.name.lower()
                ):
                    if item.is_dir():
                        library.append(
                            {
                                "name": item.name,
                                "category": category,
                                "path": str(item.resolve()),
                            }
                        )
                        if len(library) >= 100:
                            break
                if len(library) >= 100:
                    break
        except OSError:
            library = []
        self._supervisor_dataset_library_cache = library
        self._supervisor_dataset_library_refresh_at = now + 2.0
        return list(library)

    def _publish_supervisor_observation_safe(self):
        """Publish dashboard state without stalling its command queue."""
        try:
            self._publish_supervisor_observation()
        except Exception as exc:
            signature = f"{type(exc).__name__}: {exc}"
            if signature != getattr(self, "_supervisor_publish_error", None):
                self._supervisor_publish_error = signature
                self.log_to_terminal(
                    f"Remote dashboard state update failed: {signature}\n"
                )
            return False
        self._supervisor_publish_error = None
        return True

    def _publish_supervisor_observation(self):
        """Map current launcher-owned state into the read-only web snapshot."""
        process = getattr(self, "server_process", None)
        process_live = self._process_is_live(process)
        stop_event = getattr(self, "_startup_stop_event", None)
        if self._shutdown_in_progress or (stop_event is not None and stop_event.is_set()):
            server_status = "stopping"
        elif process_live:
            server_status = (
                "running" if self._supervisor_backend_ready else "starting"
            )
        elif self._startup_transition_active():
            server_status = "starting"
        else:
            server_status = "idle"

        desired_width, desired_height, desired_fps = self._selected_camera_profile()
        desired_resolution = f"{desired_width}x{desired_height}"
        active = self._active_camera_profile
        cameras = []
        for camera in getattr(self, "detected_cameras", []):
            role = camera.get("role") or camera.get("name") or "unknown"
            camera_process = getattr(self, "camera_bridge_processes", {}).get(role)
            cameras.append(
                {
                    "role": role,
                    "friendly_name": camera.get("name") or role,
                    "desired": {
                        "width": desired_width,
                        "height": desired_height,
                        "fps": desired_fps,
                    },
                    "active": (
                        {"width": active[0], "height": active[1], "fps": active[2]}
                        if active is not None
                        else None
                    ),
                    "process_status": (
                        "running" if self._process_is_live(camera_process) else "idle"
                    ),
                    "health_status": "unknown",
                    "capture_fps": None,
                }
            )

        dataset_path = (
            self.dataset_path_var.get().strip()
            if hasattr(self, "dataset_path_var")
            else ""
        )
        validation_raw = getattr(self, "_dataset_validation_state", "not_validated")
        validation_status = {
            "valid": "succeeded",
            "invalid": "failed",
            "validating": "running",
        }.get(validation_raw, "idle")
        if getattr(self, "_deep_validation_active", False):
            validation_status = "running"
        deep_progress = None
        if getattr(self, "_deep_validation_active", False):
            try:
                deep_progress = self.deep_progress_label.cget("text")
            except Exception:
                deep_progress = "Deep validation is running"
        training_live = self._process_is_live(getattr(self, "_train_process", None))
        policy_live = self._process_is_live(getattr(self, "_policy_process", None))
        training_status = (
            "stopping"
            if training_live and getattr(self, "_train_stop_requested", False)
            else ("running" if training_live else "idle")
        )
        policy_pending_backend = bool(
            getattr(self, "_policy_start_after_backend", False)
        )
        policy_pending_pose = bool(
            getattr(self, "_policy_start_after_pose", False)
        )
        dataset_pose_executing = bool(
            getattr(self, "_dataset_pose_executing", False)
        )
        policy_pending = (
            policy_pending_backend or policy_pending_pose or dataset_pose_executing
        )
        policy_status = (
            "stopping"
            if policy_live and getattr(self, "_policy_stop_requested", False)
            else ("running" if policy_live else ("starting" if policy_pending else "idle"))
        )
        recording_enabled = bool(self._setting("recording_enabled"))
        interlocks = []
        busy_reason = self._camera_profile_busy_reason()
        if busy_reason:
            interlocks.append(
                {
                    "code": "launcher_busy",
                    "reason": busy_reason,
                    "owner": "windows_supervisor",
                    "severity": "warning",
                    "blocked_commands": ["server.start"],
                }
            )
        if (
            getattr(self, "_supervisor_camera_scan_status", "idle")
            == "running"
        ):
            interlocks.append(
                {
                    "code": "camera_preview_active",
                    "reason": "Camera identification previews are being captured.",
                    "owner": "windows_supervisor",
                    "severity": "info",
                    "blocked_commands": ["server.start"],
                }
            )
        dataset_library = self._supervisor_dataset_library()
        try:
            dataset_status_text = self.ds_status_label.cget("text")
        except Exception:
            dataset_status_text = "Dataset Status: Not selected"
        summary_text = getattr(self, "_supervisor_dataset_summary", None)
        if summary_text is None:
            try:
                summary_text = self.ds_summary_label.cget("text")
            except Exception:
                summary_text = "None selected"

        observation = {
            "server": {
                "status": server_status,
                "ready": bool(process_live and self._supervisor_backend_ready),
                "session_id": self._backend_session_id,
                "started_at": self._supervisor_server_started_at,
                "stopped_at": self._supervisor_server_stopped_at,
                "last_exit_code": self._supervisor_last_exit_code,
                "last_error_code": self._supervisor_last_error_code,
                "restart_pending": bool(self._camera_profile_restart_pending),
            },
            "robot": {
                "status": (
                    "ready"
                    if process_live and self._supervisor_backend_ready
                    else (
                        "connecting"
                        if (process_live or self._startup_transition_active())
                        else "disconnected"
                    )
                ),
                "backend_session_id": self._backend_session_id,
                "active_operation": (
                    "policy" if (policy_live or policy_pending) else ("reset" if self._reset_executing else None)
                ),
            },
            "cameras": cameras,
            "recording": {
                "status": (
                    "configured" if recording_enabled else "disabled"
                ),
                "dataset_id": (
                    self._setting("dataset_name").strip()
                ),
            },
            "dataset": {
                "status": validation_status,
                "identity": dataset_path or None,
                "path": dataset_path or None,
                "exists": bool(dataset_path and Path(dataset_path).is_dir()),
                "fresh_target_required": bool(
                    self._camera_profile_requires_new_dataset
                ),
            },
            "validation": {
                "status": validation_status,
                "mode": (
                    "deep" if self._deep_validation_active else "quick"
                ),
                "progress": deep_progress,
                "summary": {
                    "lines": str(summary_text).splitlines(),
                    "status_text": str(dataset_status_text),
                },
                "dataset_id": dataset_path or None,
            },
            "training": {
                "status": training_status,
                "run_id": self._train_run_id,
                "policy_type": (
                    self.train_policy_var.get()
                    if hasattr(self, "train_policy_var")
                    else None
                ),
                "progress": {
                    "step": getattr(self, "_train_step", 0),
                    "total": getattr(self, "_train_total", 0),
                    "loss": getattr(self, "_train_loss", None),
                },
                "stop_requested": bool(
                    getattr(self, "_train_stop_requested", False)
                ),
            },
            "checkpoint": {
                "status": "succeeded" if self._ckpt_valid else "idle",
                "selection": (
                    self.ckpt_path_var.get().strip()
                    if hasattr(self, "ckpt_path_var")
                    else None
                ),
            },
            "policy": {
                "status": policy_status,
                "phase": (
                    "rollout"
                    if policy_live
                    else (
                        "backend_start"
                        if policy_pending_backend
                        else (
                            "dataset_start_pose"
                            if (policy_pending_pose or dataset_pose_executing)
                            else None
                        )
                    )
                ),
                "stop_available": bool(
                    policy_live or policy_pending_backend or policy_pending_pose
                ),
            },
            "settings": {
                "desired": {
                    **self.current_runtime_settings(),
                    "launcher_toggles": {
                        "dummy_mode": bool(self._setting("dummy_mode")),
                        "no_cameras_mode": bool(self._setting("no_cameras_mode")),
                        "debug_logs": bool(self._setting("debug_logs")),
                    },
                    "recording_config": {
                        "enabled": recording_enabled,
                        "dataset_name": self._setting("dataset_name").strip(),
                        "repository_id": self._setting("repository_id").strip(),
                        "push_to_hub": bool(self._setting("push_to_hub")),
                    },
                    "recording_target": self._browser_recording_target(),
                    "dataset_library": dataset_library,
                    "training_config": {
                        "policy": (
                            self.train_policy_var.get()
                            if hasattr(self, "train_policy_var")
                            else "ACT (Recommended)"
                        ),
                        "policy_options": list(TRAINING_POLICIES),
                        "batch_size": (
                            self.train_batch_var.get()
                            if hasattr(self, "train_batch_var")
                            else "8"
                        ),
                        "batch_size_options": list(TRAINING_BATCH_SIZES),
                        "preset": (
                            self.train_preset_var.get()
                            if hasattr(self, "train_preset_var")
                            else "Quick Test: 200 steps"
                        ),
                        "preset_options": list(TRAINING_PRESETS),
                        "resume": bool(
                            hasattr(self, "train_resume_var")
                            and self.train_resume_var.get()
                        ),
                        "output_name": (
                            self.train_output_var.get().strip()
                            if hasattr(self, "train_output_var")
                            else "telerobot_training_run"
                        ),
                        "output_available": bool(getattr(self, "_actual_output_dir", None)),
                    },
                    "trained_runs": {
                        "selected": (
                            self.trained_run_var.get()
                            if hasattr(self, "trained_run_var")
                            else ""
                        ),
                        "choices": [
                            {"label": label, "checkpoint": checkpoint}
                            for label, checkpoint in getattr(
                                self, "_trained_run_choices", {}
                            ).items()
                        ],
                        "checkpoint_details": (
                            self.ckpt_status_label.cget("text")
                            if hasattr(self, "ckpt_status_label")
                            else "Checkpoint Status: Not selected"
                        ),
                        "start_pose_status": (
                            self.dataset_pose_status_label.cget("text")
                            if hasattr(self, "dataset_pose_status_label")
                            else "Dataset start pose: not prepared"
                        ),
                    },
                    "system_health": {
                        label: widget.cget("text")
                        for label, widget in getattr(self, "health_rows", {}).items()
                    },
                    "calibration": dict(
                        getattr(
                            self,
                            "_supervisor_calibration_state",
                            {
                                "status": "idle",
                                "message": "Calibration maintenance is ready.",
                            },
                        )
                    ),
                    "camera_profile": {
                        "resolution": desired_resolution,
                        "fps": desired_fps,
                        "resolution_options": list(CAMERA_RESOLUTION_PRESETS),
                        "fps_options": [
                            int(value) for value in CAMERA_FPS_PRESETS
                        ],
                    },
                    "camera_assignment": {
                        "scan_status": getattr(
                            self, "_supervisor_camera_scan_status", "idle"
                        ),
                        "resume_pending": bool(
                            getattr(self, "_supervisor_pending_camera_start", None)
                        ),
                        "workflow_state": getattr(
                            self, "_supervisor_camera_assignment_workflow", "idle"
                        ),
                        "launch_id": getattr(
                            self, "_supervisor_camera_assignment_launch_id", None
                        ),
                        "role_options": list(CAMERA_ROLE_PRESETS),
                        "candidates": [
                            {
                                "key": item.get("key"),
                                "name": item.get("usb_name")
                                or item.get("busid")
                                or "Camera",
                                "busid": item.get("busid"),
                                "role": item.get("role", "disabled"),
                                "preview_url": (
                                    "/api/v1/cameras/previews/"
                                    f"{item.get('preview_id')}.jpg"
                                    if item.get("preview_status") == "ready"
                                    else None
                                ),
                                "preview_status": item.get(
                                    "preview_status", "unavailable"
                                ),
                            }
                            for item in getattr(
                                self, "_supervisor_camera_candidates", []
                            )
                        ],
                    },
                    "teleop_options": {
                        key: list(values)
                        for key, values in TELEOP_SETTING_OPTIONS.items()
                    },
                },
                "applied": {},
                "revisions": {},
            },
            "interlocks": interlocks,
            "log_cursor": self._supervisor_logs.read(after=0, limit=1)[
                "latest_cursor"
            ],
        }
        self._supervisor_bridge.publish(observation)

    def write_runtime_settings(self, quiet=False):
        """Write runtime_settings.yaml for the running server to poll."""
        try:
            settings = self.current_runtime_settings()
            content = (
                "# Runtime teleop settings generated by launcher\n"
                f'workspace_scale: "{settings["workspace_scale"]}"\n'
                f'gripper_trigger_mode: "{settings["gripper_trigger_mode"]}"\n'
                f'motion_smoothing: "{settings["motion_smoothing"]}"\n'
                f'gripper_speed_mode: "{settings["gripper_speed_mode"]}"\n'
            )
            RUNTIME_SETTINGS_PATH.write_text(content, encoding="utf-8")

            if not quiet and self.server_process is not None:
                self.log_to_terminal(
                    f"⚙️\u200f Runtime settings sent: {settings['workspace_scale']}, {settings['gripper_trigger_mode']}, gripper_speed={settings['gripper_speed_mode']}\n"
                )
        except Exception as e:
            self.log_to_terminal(f"⚠️ Failed to write runtime settings: {e}\n")

    def _stop_supervisor_web_ui(self):
        self._stop_supervisor_camera_preview()
        api = getattr(self, "_supervisor_api", None)
        self._supervisor_api = None
        self._supervisor_url = None
        if api is not None:
            try:
                api.stop()
            except Exception:
                pass

    def on_runtime_setting_changed(self, *_args):
        """Callback for dropdown changes."""
        self.write_runtime_settings(quiet=False)

    def save_config(self):
        """Write config.yaml from the current launcher state."""
        settings = getattr(self, "_launcher_settings", None)
        if settings is None:
            settings = self._settings_from_controls()
        save_launcher_config(
            config_snapshot_from_settings(
                settings,
                self.detected_port,
                self.detected_cameras,
            ),
            CONFIG_PATH,
        )

    def get_bridge_ui_settings(self):
        """Return the selected next-launch camera profile, failing closed safely."""
        resolution = (
            self._setting("camera_resolution")
        )
        fps_text = (
            self._setting("camera_fps")
        )
        if resolution not in CAMERA_RESOLUTION_PRESETS:
            resolution = DEFAULT_BRIDGE_RESOLUTION
        if str(fps_text) not in CAMERA_FPS_PRESETS:
            fps_text = "30"
        width_text, height_text = resolution.split("x", 1)
        return int(width_text), int(height_text), int(fps_text), BRIDGE_JPEG_QUALITY

    def _selected_camera_profile(self):
        width, height, fps, _quality = self.get_bridge_ui_settings()
        return width, height, fps

    @staticmethod
    def _format_camera_profile(profile):
        width, height, fps = profile
        return f"{width}x{height} @ {fps} FPS"

    def _camera_server_running(self):
        process = getattr(self, "server_process", None)
        if process is None or not callable(getattr(process, "poll", None)):
            return False
        try:
            return process.poll() is None
        except Exception:
            return False

    @staticmethod
    def _supervisor_timestamp():
        """Return a compact UTC timestamp for the public lifecycle snapshot."""
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def _camera_profile_transition_active(self):
        return bool(
            getattr(self, "_shutdown_in_progress", False)
            or getattr(self, "_camera_profile_restart_pending", False)
            or getattr(self, "_camera_profile_relaunching", False)
        )

    def _refresh_camera_profile_controls(self):
        selected = self._selected_camera_profile()
        transitioning = self._camera_profile_transition_active()
        running = self._camera_server_running()
        active = getattr(self, "_active_camera_profile", None)

        menu_state = "disabled" if transitioning else "normal"
        for name in ("camera_resolution_menu", "camera_fps_menu"):
            control = getattr(self, name, None)
            if control is not None:
                control.configure(state=menu_state)

        button = getattr(self, "btn_apply_camera_profile", None)
        status = getattr(self, "camera_profile_status_label", None)
        if transitioning:
            text = f"Restarting server with {self._format_camera_profile(selected)}..."
            button_state = "disabled"
        elif running and active is not None:
            changed = selected != active
            if changed:
                text = (
                    f"Active: {self._format_camera_profile(active)} | "
                    f"Selected: {self._format_camera_profile(selected)}"
                )
            else:
                text = f"Active: {self._format_camera_profile(active)}"
            button_state = "normal" if changed else "disabled"
        elif running:
            text = f"Server starting with {self._format_camera_profile(selected)}..."
            button_state = "disabled"
        else:
            text = (
                f"Selected: {self._format_camera_profile(selected)} "
                "(applies on next server launch)"
            )
            button_state = "disabled"
        if button is not None:
            button.configure(state=button_state)
        if status is not None:
            status.configure(text=text)

    def _on_camera_profile_changed(self, *_args):
        self._refresh_camera_profile_controls()

    @staticmethod
    def _process_is_live(process):
        if process is None or process == "starting":
            return process == "starting"
        poll = getattr(process, "poll", None)
        if not callable(poll):
            return False
        try:
            return poll() is None
        except Exception:
            return True

    def _camera_profile_busy_reason(self):
        if getattr(self, "_shutdown_in_progress", False):
            return "Server shutdown is already in progress."
        if (
            getattr(self, "_policy_start_after_backend", False)
            or getattr(self, "_policy_start_after_pose", False)
            or self._process_is_live(getattr(self, "_policy_process", None))
        ):
            return "Autonomous policy startup or rollout is active."
        if getattr(self, "_dataset_pose_executing", False):
            return "A dataset-pose transition is active."
        if getattr(self, "_reset_executing", False):
            return "A robot reset is active."
        if self._process_is_live(getattr(self, "_train_process", None)):
            return "Training is starting or active."
        validation = getattr(self, "_validate_thread", None)
        if validation is not None:
            try:
                if validation.is_alive():
                    return "Dataset validation or motion audit is active."
            except Exception:
                return "Dataset validation state is uncertain."
        if (
            getattr(self, "_deep_validation_active", False)
            or self._process_is_live(getattr(self, "_deep_process", None))
        ):
            return "Deep dataset validation is active."

        lock = getattr(self, "_ai_process_lock", None)
        helpers = getattr(self, "_ai_helper_processes", {})
        try:
            if lock is None:
                tracked = list(helpers.values())
            else:
                with lock:
                    tracked = list(helpers.values())
        except Exception:
            return "AI helper process state is uncertain."
        if any(self._process_is_live(process) for _label, process in tracked):
            return "A tracked AI helper is active."
        return None

    def _query_backend_dataset_state(self):
        """Read authoritative recording state from the localhost backend."""
        helper = ROOT_DIR / "scripts" / "_query_backend_state.py"
        result = subprocess.run(
            [
                "wsl.exe",
                f"{WSL_VENV_PATH}/bin/python",
                self._to_wsl_path(str(helper)),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=(
                subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            ),
        )
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if result.returncode != 0 or not lines:
            detail = (result.stderr or result.stdout or "no response").strip()
            raise RuntimeError(detail[-500:])
        try:
            state = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise RuntimeError("Backend returned an invalid dataset-state report.") from exc
        if (
            state.get("type") != "dataset_state"
            or not isinstance(state.get("configured"), bool)
            or not isinstance(state.get("recording"), bool)
        ):
            raise RuntimeError("Backend returned an incomplete dataset-state report.")
        return state

    def apply_camera_profile_restart(self):
        """Confirm and request a controlled full backend/camera restart."""
        from tkinter import messagebox

        if not self._camera_server_running():
            self._refresh_camera_profile_controls()
            return
        selected = self._selected_camera_profile()
        active = getattr(self, "_active_camera_profile", None)
        if active is None or selected == active:
            self._refresh_camera_profile_controls()
            return

        busy = self._camera_profile_busy_reason()
        if busy:
            messagebox.showwarning("Camera restart blocked", busy)
            return
        try:
            state = self._query_backend_dataset_state()
        except Exception as exc:
            self.log_to_terminal(
                f">> Camera profile restart blocked: dataset state query failed: {exc}\n"
            )
            messagebox.showerror(
                "Camera restart blocked",
                "Could not confirm the backend recording state. The server was not stopped.",
            )
            return
        if state["recording"]:
            messagebox.showwarning(
                "Camera restart blocked",
                "Dataset recording is active. Stop recording before restarting cameras.",
            )
            return

        active_text = self._format_camera_profile(active)
        selected_text = self._format_camera_profile(selected)
        dataset_warning = ""
        if state["configured"]:
            dataset_warning = (
                "\n\nThe configured dataset cannot be resumed with changed camera "
                "dimensions or FPS. Choose a new dataset name on relaunch or disable "
                "recording."
            )
        confirmed = messagebox.askokcancel(
            "Apply camera profile and restart server?",
            f"{active_text} \u2192 {selected_text}\n\n"
            "The headset will disconnect, camera feeds will pause, and you must "
            "reconnect after the server is ready."
            f"{dataset_warning}",
            default="cancel",
        )
        if not confirmed:
            return

        busy = self._camera_profile_busy_reason()
        if busy:
            messagebox.showwarning("Camera restart blocked", busy)
            return
        try:
            latest_state = self._query_backend_dataset_state()
        except Exception as exc:
            self.log_to_terminal(
                f">> Camera profile restart blocked: final dataset state query failed: {exc}\n"
            )
            messagebox.showerror(
                "Camera restart blocked",
                "Could not re-confirm the backend recording state. The server was not stopped.",
            )
            return
        if latest_state["recording"]:
            messagebox.showwarning(
                "Camera restart blocked",
                "Dataset recording started before restart. Stop recording and try again.",
            )
            return

        self._camera_profile_requires_new_dataset = bool(latest_state["configured"])
        self._camera_profile_restart_pending = True
        self._camera_profile_relaunching = False
        self._refresh_camera_profile_controls()
        self._request_shutdown(close_after=False)

    def update_bridge_controls_visibility(self):
        """Keep the Windows launcher on its single native camera backend."""
        self.camera_bridge_var.set(True)

    def build_control_center(self):
        self.top_wrap = ctk.CTkScrollableFrame(self.tab_control, fg_color="transparent")
        self.top_wrap.pack(fill="both", expand=True)

        toggles_frame = ctk.CTkFrame(self.top_wrap)
        toggles_frame.pack(fill="x", pady=10, padx=10)

        ctk.CTkLabel(
            toggles_frame, text="System Toggles", font=("Arial", 16, "bold")
        ).pack(anchor="w", padx=10, pady=(10, 5))

        self.dummy_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            toggles_frame,
            text="Dummy Mode (Test without physical Robot Arm)",
            variable=self.dummy_var,
        ).pack(anchor="w", padx=10, pady=5)

        self.no_cameras_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            toggles_frame,
            text="No Cameras Mode (Disable physical cameras)",
            variable=self.no_cameras_var,
        ).pack(anchor="w", padx=10, pady=(5, 5))

        self.mock_cameras_var = ctk.BooleanVar(value=False)

        self.debug_logs_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            toggles_frame, text="Debug Logs", variable=self.debug_logs_var
        ).pack(anchor="w", padx=10, pady=(5, 10))

        self.camera_bridge_var = ctk.BooleanVar(value=True)

        bridge_row_frame = ctk.CTkFrame(toggles_frame, fg_color="transparent")
        bridge_row_frame.pack(fill="x", padx=10, pady=(5, 5))

        ctk.CTkLabel(
            bridge_row_frame,
            text="Windows Native Cameras:",
        ).pack(side="left", padx=(0, 18))

        self.camera_resolution_var = ctk.StringVar(value=DEFAULT_BRIDGE_RESOLUTION)
        self.camera_resolution_menu = ctk.CTkOptionMenu(
            bridge_row_frame,
            variable=self.camera_resolution_var,
            values=list(CAMERA_RESOLUTION_PRESETS),
            width=110,
            command=self._on_camera_profile_changed,
        )
        self.camera_resolution_menu.pack(side="left", padx=(0, 6))
        self.camera_fps_var = ctk.StringVar(value="30")
        self.camera_fps_menu = ctk.CTkOptionMenu(
            bridge_row_frame,
            variable=self.camera_fps_var,
            values=list(CAMERA_FPS_PRESETS),
            width=75,
            command=self._on_camera_profile_changed,
        )
        self.camera_fps_menu.pack(side="left", padx=(0, 8))
        ctk.CTkLabel(bridge_row_frame, text="FPS").pack(side="left")

        profile_action_frame = ctk.CTkFrame(toggles_frame, fg_color="transparent")
        profile_action_frame.pack(fill="x", padx=10, pady=(0, 5))
        self.btn_apply_camera_profile = ctk.CTkButton(
            profile_action_frame,
            text="Apply & Restart Server",
            width=170,
            state="disabled",
            command=self.apply_camera_profile_restart,
        )
        self.btn_apply_camera_profile.pack(side="left", padx=(0, 10))
        self.camera_profile_status_label = ctk.CTkLabel(
            profile_action_frame,
            text="",
            anchor="w",
        )
        self.camera_profile_status_label.pack(side="left", fill="x", expand=True)
        self._refresh_camera_profile_controls()

        self.update_bridge_controls_visibility()

        # Control precision collapsible panel.
        self.show_motion = False
        self.btn_toggle_motion = ctk.CTkButton(
            self.top_wrap,
            text="⚙️ Show Control Precision Settings",
            fg_color="gray30",
            hover_color="gray40",
            command=self.toggle_motion,
        )
        self.btn_toggle_motion.pack(fill="x", pady=(0, 10), padx=10)

        self.frame_motion = ctk.CTkFrame(self.top_wrap)

        row_prec = ctk.CTkFrame(self.frame_motion, fg_color="transparent")
        row_prec.pack(fill="x", padx=10, pady=10)

        ctk.CTkLabel(row_prec, text="Workspace Scale:").pack(side="left")

        self.precision_var = ctk.StringVar(value="1:1 (Normal)")
        ctk.CTkOptionMenu(
            row_prec,
            variable=self.precision_var,
            values=["1:1 (Normal)", "2:1 (Delicate)"],
            command=self.on_runtime_setting_changed,
        ).pack(side="left", padx=10)

        row_gripper = ctk.CTkFrame(self.frame_motion, fg_color="transparent")
        row_gripper.pack(fill="x", padx=10, pady=(0, 10))

        ctk.CTkLabel(row_gripper, text="Gripper Trigger Mode:").pack(side="left")

        self.gripper_trigger_mode_var = ctk.StringVar(value="Press Trigger to Open")
        ctk.CTkOptionMenu(
            row_gripper,
            variable=self.gripper_trigger_mode_var,
            values=["Press Trigger to Close", "Press Trigger to Open"],
            command=self.on_runtime_setting_changed,
        ).pack(side="left", padx=10)

        row_smoothing = ctk.CTkFrame(self.frame_motion, fg_color="transparent")
        row_smoothing.pack(fill="x", padx=10, pady=(0, 10))

        ctk.CTkLabel(row_smoothing, text="Motion Smoothing:").pack(side="left")

        self.motion_smoothing_var = ctk.StringVar(value="Balanced")
        ctk.CTkOptionMenu(
            row_smoothing,
            variable=self.motion_smoothing_var,
            values=["Off", "Light", "Balanced", "Smooth", "Very Smooth"],
            command=self.on_runtime_setting_changed,
        ).pack(side="left", padx=10)

        row_gripper_speed = ctk.CTkFrame(self.frame_motion, fg_color="transparent")
        row_gripper_speed.pack(fill="x", padx=10, pady=(0, 10))

        ctk.CTkLabel(row_gripper_speed, text="Gripper Speed:").pack(side="left")

        self.gripper_speed_mode_var = ctk.StringVar(value="Normal")
        ctk.CTkOptionMenu(
            row_gripper_speed,
            variable=self.gripper_speed_mode_var,
            values=["Normal", "Slow"],
            command=self.on_runtime_setting_changed,
        ).pack(side="left", padx=10)

        # Calibration collapsible panel.
        self.show_calibration = False
        self.btn_toggle_calibration = ctk.CTkButton(
            self.top_wrap,
            text="🛠️ Show Calibration Settings",
            fg_color="gray30",
            hover_color="gray40",
            command=self.toggle_calibration,
        )
        self.btn_toggle_calibration.pack(fill="x", pady=(0, 10), padx=10)

        self.frame_calibration = ctk.CTkFrame(self.top_wrap)

        row_calibration = ctk.CTkFrame(self.frame_calibration, fg_color="transparent")
        row_calibration.pack(fill="x", padx=10, pady=10)

        ctk.CTkLabel(row_calibration, text="Calibration Action:").pack(side="left")

        self.calibration_menu = ctk.CTkOptionMenu(
            row_calibration,
            values=[
                "Select action",
                "Delete Calibration",
                "Export Calibration",
                "Import Calibration",
            ],
            command=self.handle_calibration_menu,
        )
        self.calibration_menu.set("Select action")
        self.calibration_menu.pack(side="left", padx=10)

        # System Health collapsible panel.
        # Hidden by default; useful when setup, launch, certificates, calibration,
        # WSL, firewall, or USB connection seems broken.
        self.btn_toggle_health = ctk.CTkButton(
            self.top_wrap,
            text="Show System Health / Repair",
            fg_color="gray30",
            hover_color="gray40",
            command=self.toggle_health,
        )
        self.btn_toggle_health.pack(fill="x", pady=(0, 10), padx=10)

        self.frame_health = ctk.CTkFrame(self.top_wrap)

        ctk.CTkLabel(
            self.frame_health,
            text="System Health / Repair",
            font=("Arial", 15, "bold"),
        ).pack(anchor="w", padx=10, pady=(10, 4))

        ctk.CTkLabel(
            self.frame_health,
            text="Use this only when setup, launch, certificates, calibration, WSL, firewall, or USB seems broken.",
            wraplength=660,
            justify="left",
        ).pack(anchor="w", padx=10, pady=(0, 8))

        self.health_status_frame = ctk.CTkFrame(
            self.frame_health, fg_color="transparent"
        )
        self.health_status_frame.pack(fill="x", padx=10, pady=(0, 8))

        for label in [
            "Project Folder",
            "WSL",
            "WSL venv",
            "Current package install",
            "SSL certificates",
            "Calibration",
            "Firewall 8080",
            "Firewall 8765",
            "Firewall 8770",
            "usbipd",
            "Robot arm USB",
            "WSL serial port",
        ]:
            row = ctk.CTkFrame(self.health_status_frame, fg_color="transparent")
            row.pack(fill="x", pady=2)
            ctk.CTkLabel(row, text=f"{label}:", width=190, anchor="w").pack(side="left")
            value_label = ctk.CTkLabel(row, text="Not checked", anchor="w")
            value_label.pack(side="left", fill="x", expand=True)
            self.health_rows[label] = value_label

        health_buttons = ctk.CTkFrame(self.frame_health, fg_color="transparent")
        health_buttons.pack(fill="x", padx=10, pady=(0, 10))

        ctk.CTkButton(
            health_buttons,
            text="Refresh Status",
            height=36,
            width=150,
            command=self.refresh_health_status,
        ).pack(side="left", padx=(0, 8), pady=4)

        ctk.CTkButton(
            health_buttons,
            text="Manage Camera Roles",
            height=36,
            width=170,
            command=self.manage_camera_roles,
        ).pack(side="left", padx=8, pady=4)

        ctk.CTkButton(
            health_buttons,
            text="Repair Current Folder Install",
            height=36,
            width=220,
            command=self.repair_current_folder_install,
        ).pack(side="left", padx=8, pady=4)

        ctk.CTkButton(
            health_buttons,
            text="Generate SSL Certificates",
            height=36,
            width=220,
            command=self.generate_ssl_certificates,
        ).pack(side="left", padx=8, pady=4)

        action_frame = ctk.CTkFrame(self.tab_control, fg_color="transparent")
        action_frame.pack(fill="x", pady=10)

        self.btn_launch = ctk.CTkButton(
            action_frame,
            text="LAUNCH SERVER",
            fg_color="green",
            hover_color="darkgreen",
            height=50,
            command=self.toggle_server,
        )
        self.btn_launch.pack(side="left", fill="x", expand=True, padx=5)

        self.btn_return_start = ctk.CTkButton(
            action_frame,
            text="RETURN TO SERVER START POSE",
            fg_color="#8a5000",
            hover_color="#6a3d00",
            width=220,
            height=50,
            command=self.return_to_server_start_pose,
            state="disabled",
        )
        self.btn_return_start.pack(side="left", padx=5)

        # System Log (pinned at bottom of Control Center)
        self.control_log_container = ctk.CTkFrame(
            self.tab_control, fg_color="transparent"
        )
        self.control_log_container.pack(side="bottom", fill="x", padx=20, pady=(0, 10))
        control_log_header = ctk.CTkFrame(
            self.control_log_container, fg_color="transparent"
        )
        control_log_header.pack(fill="x")
        ctk.CTkLabel(control_log_header, text="System Log").pack(side="left")
        self.btn_control_log_toggle = ctk.CTkButton(
            control_log_header,
            text="Hide System Log",
            width=100,
            command=self._toggle_control_log,
        )
        self.btn_control_log_toggle.pack(side="right")
        self.control_log_body = ctk.CTkFrame(
            self.control_log_container, fg_color="transparent"
        )
        self.control_log_body.pack(fill="x")
        self.terminal = ctk.CTkTextbox(
            self.control_log_body, height=270, font=("Consolas", 12)
        )
        self.terminal.pack(fill="x")
        self.terminal_live_status = ctk.CTkLabel(
            self.control_log_body,
            text="Live telemetry: waiting for server",
            anchor="w",
            font=("Consolas", 12),
        )
        self.terminal_live_status.pack(fill="x", pady=(4, 0))
        self._control_log_visible = True
        self.log_to_terminal("System Ready.\n")

    def _toggle_control_log(self):
        if self._control_log_visible:
            self.control_log_body.pack_forget()
            self.btn_control_log_toggle.configure(text="Show System Log")
            self._control_log_visible = False
        else:
            self.control_log_body.pack(fill="x")
            self.btn_control_log_toggle.configure(text="Hide System Log")
            self._control_log_visible = True

    def toggle_motion(self):
        self.show_motion = not self.show_motion
        if self.show_motion:
            self.frame_motion.pack(
                fill="x", pady=0, padx=10, after=self.btn_toggle_motion
            )
            self.btn_toggle_motion.configure(text="⚙️ Hide Control Precision Settings")
        else:
            self.frame_motion.pack_forget()
            self.btn_toggle_motion.configure(text="⚙️ Show Control Precision Settings")

    def toggle_calibration(self):
        self.show_calibration = not self.show_calibration
        if self.show_calibration:
            self.frame_calibration.pack(
                fill="x", pady=0, padx=10, after=self.btn_toggle_calibration
            )
            self.btn_toggle_calibration.configure(text="🛠️ Hide Calibration Settings")
        else:
            self.frame_calibration.pack_forget()
            self.btn_toggle_calibration.configure(text="🛠️ Show Calibration Settings")

    def toggle_health(self):
        self.show_health = not self.show_health

        if self.show_health:
            self.frame_health.pack(
                fill="x", pady=0, padx=10, after=self.btn_toggle_health
            )
            self.btn_toggle_health.configure(text="Hide System Health / Repair")
            self.refresh_health_status()
        else:
            self.frame_health.pack_forget()
            self.btn_toggle_health.configure(text="Show System Health / Repair")

    def set_health_status(self, label, value):
        row = getattr(self, "health_rows", {}).get(label)
        if row is not None:
            row.configure(text=str(value))

    def run_hidden_command(self, cmd, timeout=10):
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as e:
            return e

    def refresh_health_status(self):
        """Refresh hidden health/status checks for troubleshooting."""
        self.set_health_status("Project Folder", str(ROOT_DIR))

        # WSL installed/working
        wsl_res = self.run_hidden_command(["wsl", "--status"], timeout=8)
        if isinstance(wsl_res, Exception):
            self.set_health_status(
                "WSL", f"Problem: {type(wsl_res).__name__}: {wsl_res}"
            )
        else:
            self.set_health_status(
                "WSL", "Ready" if wsl_res.returncode == 0 else "Problem / not installed"
            )

        # WSL venv exists
        venv_res = self.run_hidden_command(
            ["wsl", "--", "bash", "-lc", f"test -f {WSL_VENV_PATH}/bin/activate"],
            timeout=8,
        )
        self.set_health_status(
            "WSL venv",
            "Found"
            if not isinstance(venv_res, Exception) and venv_res.returncode == 0
            else "Missing",
        )

        # Current project folder install
        try:
            project_wsl = self.wsl_project_path()
        except Exception:
            project_wsl = (
                str(ROOT_DIR)
                .replace("\\", "/")
                .replace("C:", "/mnt/c")
                .replace("c:", "/mnt/c")
            )

        pkg_cmd = (
            f"source {WSL_VENV_PATH}/bin/activate 2>/dev/null && "
            "python3 - <<'PY'\n"
            "import pathlib, telerobot\n"
            "print(pathlib.Path(telerobot.__file__).resolve())\n"
            "PY"
        )
        pkg_res = self.run_hidden_command(
            ["wsl", "--", "bash", "-lc", pkg_cmd], timeout=12
        )

        if isinstance(pkg_res, Exception) or pkg_res.returncode != 0:
            self.set_health_status("Current package install", "Missing or broken")
        else:
            package_path = (pkg_res.stdout or "").strip()
            if project_wsl.lower() in package_path.lower():
                self.set_health_status(
                    "Current package install", "Linked to this folder"
                )
            else:
                self.set_health_status(
                    "Current package install", f"Different folder: {package_path}"
                )

        # SSL certificates
        cert_path = ROOT_DIR / "ssl_cert" / "server.crt"
        key_path = ROOT_DIR / "ssl_cert" / "server.key"
        self.set_health_status(
            "SSL certificates",
            "Found" if cert_path.exists() and key_path.exists() else "Missing",
        )

        # Calibration
        calib_res = self.run_hidden_command(
            [
                "wsl",
                "--",
                "bash",
                "-lc",
                "find ~/.cache/huggingface/lerobot/calibration -type f -name '*.json' 2>/dev/null | head -1 | grep -q .",
            ],
            timeout=10,
        )
        self.set_health_status(
            "Calibration",
            "Found"
            if not isinstance(calib_res, Exception) and calib_res.returncode == 0
            else "Missing",
        )

        # Firewall rules
        self.set_health_status(
            "Firewall 8080",
            "OK" if self.firewall_rule_exists("TeLeRobot 8080") else "Missing",
        )
        self.set_health_status(
            "Firewall 8765",
            "OK" if self.firewall_rule_exists("TeLeRobot 8765") else "Missing",
        )
        self.set_health_status(
            "Firewall 8770",
            "OK"
            if self.firewall_rule_exists("TeLeRobot Dashboard 8770")
            else "Missing",
        )

        # usbipd + arm visibility
        usbipd_res = self.run_hidden_command(["usbipd", "list"], timeout=8)

        if isinstance(usbipd_res, Exception) or usbipd_res.returncode != 0:
            self.set_health_status("usbipd", "Missing or not working")
            self.set_health_status("Robot arm USB", "Not checked")
        else:
            out = usbipd_res.stdout or ""
            self.set_health_status("usbipd", "Ready")
            arm_found = any(
                ("1a86:55d3" in line or "CH34" in line) for line in out.splitlines()
            )
            self.set_health_status(
                "Robot arm USB", "Found" if arm_found else "Not found"
            )

        # WSL serial port
        serial_res = self.run_hidden_command(
            [
                "wsl",
                "--",
                "bash",
                "-lc",
                "ls /dev/ttyACM* /dev/ttyUSB* 2>/dev/null | head -n 1",
            ],
            timeout=8,
        )

        if (
            isinstance(serial_res, Exception)
            or serial_res.returncode != 0
            or not (serial_res.stdout or "").strip()
        ):
            self.set_health_status("WSL serial port", "Not connected yet")
        else:
            self.set_health_status("WSL serial port", (serial_res.stdout or "").strip())

        self.log_to_terminal("System health status refreshed.\n")

    def repair_current_folder_install(self):
        """Re-link the WSL venv editable install to this project folder."""
        try:
            project_wsl = self.wsl_project_path()
        except Exception:
            project_wsl = (
                str(ROOT_DIR)
                .replace("\\", "/")
                .replace("C:", "/mnt/c")
                .replace("c:", "/mnt/c")
            )

        self.log_to_terminal("Repairing WSL package link for current folder...\n")

        cmd = (
            f"source {WSL_VENV_PATH}/bin/activate && "
            f"cd '{project_wsl}' && "
            "python3 -m pip install -e . --no-deps"
        )

        res = self.run_hidden_command(["wsl", "--", "bash", "-lc", cmd], timeout=60)

        if isinstance(res, Exception):
            self.log_to_terminal(f"Repair failed: {type(res).__name__}: {res}\n")
        elif res.returncode == 0:
            self.log_to_terminal("Current folder install repaired successfully.\n")
            self.refresh_health_status()
        else:
            output = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            self.log_to_terminal(f"Repair failed: {output}\n")

    def generate_ssl_certificates(self):
        """Generate local SSL files for HTTPS/WSS if they are missing."""
        try:
            project_wsl = self.wsl_project_path()
        except Exception:
            project_wsl = (
                str(ROOT_DIR)
                .replace("\\", "/")
                .replace("C:", "/mnt/c")
                .replace("c:", "/mnt/c")
            )

        try:
            lan_ip = str(ipaddress.ip_address(self._local_lan_ip()))
        except ValueError:
            lan_ip = "127.0.0.1"
        subject_alt_names = f"DNS:localhost,IP:127.0.0.1,IP:{lan_ip}"

        self.log_to_terminal("Generating LAN-compatible SSL certificates if needed...\n")

        cmd = (
            f"cd '{project_wsl}' && "
            "mkdir -p ssl_cert && "
            "if [ ! -f ssl_cert/server.key ] || [ ! -f ssl_cert/server.crt ] || "
            f"! openssl x509 -in ssl_cert/server.crt -noout -checkip '{lan_ip}' >/dev/null 2>&1; then "
            "openssl req -x509 -newkey rsa:4096 -keyout ssl_cert/server.key.new -out ssl_cert/server.crt.new "
            f"-days 365 -nodes -subj '/CN=localhost' -addext 'subjectAltName={subject_alt_names}' && "
            "mv ssl_cert/server.key.new ssl_cert/server.key && "
            "mv ssl_cert/server.crt.new ssl_cert/server.crt; "
            "echo SSL_GENERATED; "
            "else echo SSL_EXISTS; fi"
        )

        res = self.run_hidden_command(["wsl", "--", "bash", "-lc", cmd], timeout=60)

        if isinstance(res, Exception):
            self.log_to_terminal(
                f"SSL generation failed: {type(res).__name__}: {res}\n"
            )
        elif res.returncode == 0:
            output = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            if "SSL_GENERATED" in output:
                self.log_to_terminal(
                    "SSL certificate check complete: generated new local certificates.\n"
                )
            elif "SSL_EXISTS" in output:
                self.log_to_terminal(
                    "SSL certificate check complete: certificates already exist.\n"
                )
            else:
                self.log_to_terminal("SSL certificate check complete.\n")
            self.refresh_health_status()
        else:
            output = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            self.log_to_terminal(f"SSL generation failed: {output}\n")

    def _ensure_datasets_folders(self):
        """Create project datasets/ folder structure on startup."""
        project_dir = Path(__file__).resolve().parent.parent  # telerobot-fork/
        datasets_root = project_dir / "datasets"
        for sub in ["recorded", "imported", "exports"]:
            (datasets_root / sub).mkdir(parents=True, exist_ok=True)
        self.datasets_root = datasets_root
        return datasets_root

    def build_training_center(self):
        self.tab_training.grid_columnconfigure(0, weight=1)
        self.tab_training.grid_rowconfigure(0, weight=1)

        scroll = ctk.CTkScrollableFrame(self.tab_training)
        scroll.pack(fill="both", expand=True, padx=10, pady=10)

        # Two-column layout
        cf = ctk.CTkFrame(scroll, fg_color="transparent")
        cf.pack(fill="both", expand=True)
        cf.grid_columnconfigure(0, weight=1, pad=10)
        cf.grid_columnconfigure(1, weight=1, pad=10)

        left = ctk.CTkFrame(cf, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew")
        right = ctk.CTkFrame(cf, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew")

        # ============ LEFT COLUMN: DATASETS ============
        recording_frame = ctk.CTkFrame(left)
        recording_frame.pack(fill="x", pady=(0, 10))
        ctk.CTkLabel(
            recording_frame, text="Dataset Recording", font=("", 16, "bold")
        ).pack(anchor="w", padx=12, pady=(10, 5))

        selection_frame = ctk.CTkFrame(left)
        selection_frame.pack(fill="x")
        ctk.CTkLabel(
            selection_frame,
            text="Dataset Selection & Validation",
            font=("", 16, "bold"),
        ).pack(anchor="w", padx=12, pady=(10, 5))

        self.enable_dataset_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            recording_frame,
            text="Enable Dataset Recording",
            variable=self.enable_dataset_var,
        ).pack(anchor="w", padx=12, pady=2)

        ctk.CTkLabel(recording_frame, text="Dataset Name:", font=("", 11)).pack(
            anchor="w", padx=12, pady=(5, 0)
        )
        self.dataset_name_var = ctk.StringVar(value="telerobot_data")
        ctk.CTkEntry(
            recording_frame,
            textvariable=self.dataset_name_var,
            width=260,
            placeholder_text="e.g. red_cube_pick_v1",
        ).pack(anchor="w", padx=12, pady=(2, 6))

        ds_path_frame = ctk.CTkFrame(selection_frame, fg_color="transparent")
        ds_path_frame.pack(fill="x", padx=12, pady=2)
        self.dataset_path_var = ctk.StringVar(value="")
        ctk.CTkEntry(
            ds_path_frame,
            textvariable=self.dataset_path_var,
            width=200,
            placeholder_text="Choose a dataset folder...",
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            ds_path_frame,
            text="Choose Dataset",
            width=110,
            command=self.choose_dataset,
        ).pack(side="left", padx=(0, 5))
        self.btn_import_dataset = ctk.CTkButton(
            ds_path_frame,
            text="Import Dataset",
            width=110,
            command=self.import_dataset,
        )
        # Hidden for now; imports use the same automatic validation flow.
        # self.btn_import_dataset.pack(side="left")
        # Kept as an internal control because validation callbacks use its
        # enabled state, but selection now starts validation automatically.
        self.btn_validate_dataset = ctk.CTkButton(
            selection_frame,
            text="Validate Dataset",
            command=self.validate_selected_dataset,
        )

        deep_validation_frame = ctk.CTkFrame(selection_frame, fg_color="transparent")
        deep_validation_frame.pack(fill="x", padx=12, pady=(6, 2))
        self.btn_deep_validate = ctk.CTkButton(
            deep_validation_frame,
            text="Run Deep Validation",
            command=self._toggle_deep_validation,
        )
        self.btn_deep_validate.pack(side="left", padx=(0, 5))
        self.deep_progress_label = ctk.CTkLabel(
            selection_frame,
            text="",
            font=("", 10),
            text_color="gray",
        )
        # Internal progress target only; routine motion-audit text stays out of the UI.

        # Dataset Summary
        ctk.CTkLabel(
            selection_frame, text="Dataset Summary", font=("", 12, "bold")
        ).pack(anchor="w", padx=12, pady=(10, 2))
        self.ds_summary_label = ctk.CTkLabel(
            selection_frame, text="None selected", font=("", 11), justify="left"
        )
        self.ds_summary_label.pack(anchor="w", padx=12)
        self.ds_status_label = ctk.CTkLabel(
            selection_frame,
            text="Dataset Status: Not selected",
            font=("", 11),
            text_color="gray",
        )
        self.ds_status_label.pack(anchor="w", padx=12, pady=(5, 12))

        # Hub settings are optional; local recording and training do not require
        # uploads. LeRobot still uses the repo ID as the dataset identity.
        if not hasattr(self, "task_var"):
            self.task_var = ctk.StringVar(value="Teleoperated robot demonstration")
        if not hasattr(self, "repo_var"):
            self.repo_var = ctk.StringVar(value="my_org/telerobot_data")
        if not hasattr(self, "push_hub_var"):
            self.push_hub_var = ctk.BooleanVar(value=False)
        ctk.CTkLabel(
            recording_frame, text="Hugging Face (Optional)", font=("", 12, "bold")
        ).pack(anchor="w", padx=12, pady=(8, 2))
        ctk.CTkLabel(recording_frame, text="Repository ID:", font=("", 11)).pack(
            anchor="w", padx=12
        )
        ctk.CTkEntry(recording_frame, textvariable=self.repo_var, width=260).pack(
            anchor="w", padx=12, pady=2
        )
        ctk.CTkCheckBox(
            recording_frame,
            text="Push to Hub when recording stops",
            variable=self.push_hub_var,
        ).pack(anchor="w", padx=12, pady=(2, 12))

        # ============ RIGHT COLUMN: TRAINING ============
        ctk.CTkLabel(right, text="Training", font=("", 16, "bold")).pack(
            anchor="w", pady=(0, 5)
        )

        ctk.CTkLabel(right, text="Policy:", font=("", 11)).pack(anchor="w")
        self.train_policy_var = ctk.StringVar(value="ACT (Recommended)")
        self.train_policy_menu = ctk.CTkOptionMenu(
            right,
            values=list(TRAINING_POLICIES),
            variable=self.train_policy_var,
            width=200,
            command=self._on_training_policy_changed,
        )
        self.train_policy_menu.pack(anchor="w", pady=2)

        ctk.CTkLabel(right, text="Batch Size:", font=("", 11)).pack(anchor="w")
        self.train_batch_var = ctk.StringVar(value="8")
        self.train_batch_menu = ctk.CTkOptionMenu(
            right,
            values=list(TRAINING_BATCH_SIZES),
            variable=self.train_batch_var,
            width=200,
        )
        self.train_batch_menu.pack(anchor="w", pady=2)

        ctk.CTkLabel(right, text="Preset:", font=("", 11)).pack(anchor="w")
        self.train_preset_var = ctk.StringVar(value="Quick Test: 200 steps")
        ctk.CTkOptionMenu(
            right,
            values=list(TRAINING_PRESETS),
            variable=self.train_preset_var,
            width=200,
        ).pack(anchor="w", pady=2)
        self.train_resume_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            right,
            text="Resume Selected Checkpoint",
            variable=self.train_resume_var,
        ).pack(anchor="w", pady=(4, 2))
        ctk.CTkLabel(
            right,
            text="Preset is the final total step; checkpoints save every 5,000 steps.",
            font=("", 10),
            text_color="gray",
        ).pack(anchor="w", pady=(0, 2))
        ctk.CTkLabel(right, text="Output Name:", font=("", 11)).pack(anchor="w")
        self.train_output_var = ctk.StringVar(value="telerobot_training_run")
        ctk.CTkEntry(right, textvariable=self.train_output_var, width=280).pack(
            anchor="w", pady=2
        )

        tr = ctk.CTkFrame(right, fg_color="transparent")
        tr.pack(fill="x", pady=5)
        self.btn_train_policy = ctk.CTkButton(
            tr,
            text="Train Policy",
            fg_color="#3a8e8e",
            state="disabled",
            command=self._toggle_training,
        )
        self.btn_train_policy.pack(side="left", padx=2)
        self.btn_open_output = ctk.CTkButton(
            tr,
            text="Open Output Folder",
            state="disabled",
            command=self.open_training_output_folder,
        )
        self.btn_open_output.pack(side="left", padx=2)

        self.train_progress_label = ctk.CTkLabel(
            right, text="", font=("", 11), text_color="gray"
        )
        self.train_progress_label.pack(anchor="w", pady=2)

        # ============ RIGHT COLUMN: POLICY EVALUATION ============
        ctk.CTkLabel(right, text="Policy Evaluation", font=("", 16, "bold")).pack(
            anchor="w", pady=(10, 5)
        )

        ctk.CTkLabel(right, text="Available Trained Runs:", font=("", 11)).pack(
            anchor="w"
        )
        self.trained_run_var = ctk.StringVar(value="Select a dataset first")
        self._trained_run_choices = {}
        self.trained_run_menu = ctk.CTkOptionMenu(
            right,
            variable=self.trained_run_var,
            values=["Select a dataset first"],
            width=320,
            state="disabled",
            command=self._select_trained_run,
        )
        self.trained_run_menu.pack(anchor="w", pady=(2, 6))

        self.ckpt_path_var = ctk.StringVar(value="")
        self.btn_manual_run_search = ctk.CTkButton(
            right,
            text="Manually Search Run",
            width=180,
            command=self.browse_checkpoint_path,
        )
        self.btn_manual_run_search.pack(anchor="w", pady=(0, 4))
        self.ckpt_path_frame = ctk.CTkFrame(right, fg_color="transparent")
        ctk.CTkLabel(
            self.ckpt_path_frame, text="Checkpoint Path:", font=("", 11)
        ).pack(anchor="w")
        ctk.CTkEntry(
            self.ckpt_path_frame,
            textvariable=self.ckpt_path_var,
            width=320,
            placeholder_text="/home/.../checkpoints/005000",
        ).pack(anchor="w")
        self.ckpt_status_label = ctk.CTkLabel(
            right,
            text="Checkpoint Status: Not selected",
            font=("", 11),
            text_color="gray",
        )
        self.ckpt_status_label.pack(anchor="w", pady=(5, 0))

        self.btn_move_dataset_pose = ctk.CTkButton(
            right,
            text="Move to Dataset Start Pose",
            width=180,
            fg_color="#8a5000",
            state="disabled",
            command=self._move_to_dataset_start_pose_manually,
        )
        # This remains available as a deliberate manual recovery/repositioning
        # action; autonomous inference also performs it before every start.
        self.dataset_pose_status_label = ctk.CTkLabel(
            right,
            text="Dataset start pose: not prepared",
            font=("", 10),
            text_color="gray",
        )

        pr = ctk.CTkFrame(right, fg_color="transparent")
        pr.pack(fill="x", pady=5)
        self.btn_start_policy = ctk.CTkButton(
            pr,
            text="Start Autonomous Policy",
            fg_color="#2a6e6e",
            state="disabled",
            command=self._toggle_policy_rollout,
        )
        self.btn_start_policy.pack(side="left", padx=2)
        self.btn_move_dataset_pose.pack(side="left", padx=2)
        self.btn_policy_stop_server = ctk.CTkButton(
            pr,
            text="Stop Server",
            fg_color="#b52a2a",
            hover_color="#8f2020",
            command=self.stop_server,
        )

        # --- Dedicated AI log (local to Training tab) ---
        self.ai_log_container = ctk.CTkFrame(scroll, fg_color="transparent")
        self.ai_log_container.pack(fill="x", pady=(10, 0))

        # Header with toggle (always visible)
        ai_log_header = ctk.CTkFrame(self.ai_log_container, fg_color="transparent")
        ai_log_header.pack(fill="x")
        ctk.CTkLabel(ai_log_header, text="System Log", font=("", 11)).pack(side="left")
        self.btn_ai_log_toggle = ctk.CTkButton(
            ai_log_header,
            text="Hide System Log",
            width=90,
            command=self._toggle_ai_log,
        )
        self.btn_ai_log_toggle.pack(side="right")

        # Body frame — single black terminal area
        self.ai_log_body = ctk.CTkFrame(
            self.ai_log_container,
            fg_color=("gray86", "gray17"),
            corner_radius=0,
            border_width=0,
        )
        self.ai_log_body.pack(fill="x", padx=0, pady=0)

        # Training progress is one mutable line in the regular System Log.
        self._ai_training_progress_active = False
        self._ai_training_progress_text = ""

        # Log textbox
        self.ai_log_textbox = ctk.CTkTextbox(
            self.ai_log_body,
            height=260,
            font=("Consolas", 11),
            state="disabled",
            corner_radius=0,
        )
        self.ai_log_textbox.pack(fill="x", padx=0, pady=0)
        self._ai_log_visible = True

        self.log_ai("System Log ready.\n")

        # Set initial button states
        self.update_ai_button_states()

    def _toggle_ai_log(self):
        """Toggle AI log visibility — hides/shows body frame."""
        if not getattr(self, "ai_log_body", None):
            return
        if self._ai_log_visible:
            self.ai_log_body.pack_forget()
            self.btn_ai_log_toggle.configure(text="Show System Log")
            self._ai_log_visible = False
        else:
            self.ai_log_body.pack(fill="x")
            self.btn_ai_log_toggle.configure(text="Hide System Log")
            self._ai_log_visible = True
        self.ai_log_container.update_idletasks()

    def _remove_ai_progress_line(self):
        """Remove the current mutable training line from the regular log."""
        if not getattr(self, "_ai_training_progress_active", False):
            return
        self.ai_log_textbox.delete("end-2c linestart", "end-1c")
        self._ai_training_progress_active = False

    def _append_ai_progress_line(self):
        """Append the current training line as the final regular log line."""
        text = getattr(self, "_ai_training_progress_text", "")
        if text:
            self.ai_log_textbox.insert("end", text + "\n")
            self._ai_training_progress_active = True

    def log_ai(self, message):
        """Queue Training & AI log text without flooding Tk's event queue."""
        if not getattr(self, "ai_log_textbox", None):
            return
        supervisor_logs = getattr(self, "_supervisor_ai_logs", None)
        if supervisor_logs is not None:
            for line in str(message).splitlines():
                supervisor_logs.append(line)
        try:
            self._ai_log_queue.put_nowait(str(message))
        except queue.Full:
            try:
                self._ai_log_queue.get_nowait()
                self._ai_log_queue.put_nowait(str(message))
            except (queue.Empty, queue.Full):
                pass

    def _drain_ai_log_queue(self):
        """Append currently queued AI log messages on the UI thread."""
        messages = []
        log_queue = getattr(self, "_ai_log_queue", None)
        if log_queue is not None:
            while len(messages) < 200:
                try:
                    messages.append(log_queue.get_nowait())
                except queue.Empty:
                    break

        if messages and getattr(self, "ai_log_textbox", None):
            self.ai_log_textbox.configure(state="normal")
            self._remove_ai_progress_line()
            self.ai_log_textbox.insert("end", "".join(messages))
            self._append_ai_progress_line()
            self.ai_log_textbox.see("end")
            self.ai_log_textbox.configure(state="disabled")

    def _flush_ai_log_queue(self):
        """Drain UI work and provide a fallback desktop command heartbeat.

        The supervisor has its own 200 ms observation timer, but remote
        control must not become inert if that individual Tk callback chain is
        lost.  This existing 50 ms UI heartbeat is independent and provides a
        bounded fallback drain for worker completions and accepted commands.
        ``SupervisorCommandQueue.take`` is exact-once, so either timer may win
        without executing a command twice.
        """
        # Pre-arm this independent heartbeat before touching any widgets.
        if not getattr(self, "_close_after_shutdown", False):
            try:
                self.after(50, self._flush_ai_log_queue)
            except Exception:
                pass
        if not getattr(self, "_browser_only", False):
            try:
                self._drain_supervisor_events()
                self._drain_supervisor_commands()
            except Exception as exc:
                try:
                    self.log_to_terminal(
                        "Remote dashboard fallback pump recovered from: "
                        f"{type(exc).__name__}: {exc}\n"
                    )
                except Exception:
                    pass
        self._drain_ai_log_queue()

    def _update_training_progress_display(self, text):
        """Update the status label and one replaceable line in the regular log."""
        if not text or getattr(self, "_training_finalized", False):
            return

        def _do():
            # Progress callbacks can already be queued when a run finishes/stops.
            if getattr(self, "_training_finalized", False):
                return
            if hasattr(self, "train_progress_label") and self.train_progress_label:
                self.train_progress_label.configure(text=text, text_color="white")
            if getattr(self, "ai_log_textbox", None):
                self.ai_log_textbox.configure(state="normal")
                self._remove_ai_progress_line()
                self._ai_training_progress_text = text
                self._append_ai_progress_line()
                self.ai_log_textbox.see("end")
                self.ai_log_textbox.configure(state="disabled")

        self.after(0, _do)

    def _update_policy_progress_display(self, text):
        """Replace the current rollout counter instead of appending log lines."""
        def _do():
            if not getattr(self, "_policy_progress_active", False):
                return
            if hasattr(self, "train_progress_label") and self.train_progress_label:
                self.train_progress_label.configure(text=text, text_color="white")
            if getattr(self, "ai_log_textbox", None):
                self.ai_log_textbox.configure(state="normal")
                self._remove_ai_progress_line()
                self._ai_training_progress_text = text
                self._append_ai_progress_line()
                self.ai_log_textbox.see("end")
                self.ai_log_textbox.configure(state="disabled")

        self.after(0, _do)

    def _finalize_policy_progress(self, text):
        """Remove mutable rollout progress and append one final status."""
        self._policy_progress_active = False

        def _do():
            self._drain_ai_log_queue()
            if getattr(self, "ai_log_textbox", None):
                self.ai_log_textbox.configure(state="normal")
                self._remove_ai_progress_line()
                self._ai_training_progress_text = ""
                self.ai_log_textbox.insert("end", text + "\n")
                self.ai_log_textbox.see("end")
                self.ai_log_textbox.configure(state="disabled")
            if hasattr(self, "train_progress_label") and self.train_progress_label:
                self.train_progress_label.configure(text=text, text_color="white")

        self.after(0, _do)

    def _finalize_training_progress(self, final_text, output_path=None):
        """Finalize a run once and block delayed progress from reappearing."""
        if getattr(self, "_training_finalized", False):
            return
        self._training_finalized = True

        def _do():
            self._drain_ai_log_queue()
            if getattr(self, "ai_log_textbox", None):
                self.ai_log_textbox.configure(state="normal")
                self._remove_ai_progress_line()
                self._ai_training_progress_text = ""
                self._ai_training_progress_active = False
                self.ai_log_textbox.insert("end", final_text + "\n")
                if output_path:
                    self.ai_log_textbox.insert("end", f"Output folder: {output_path}\n")
                self.ai_log_textbox.see("end")
                self.ai_log_textbox.configure(state="disabled")
            if hasattr(self, "train_progress_label") and self.train_progress_label:
                self.train_progress_label.configure(text=final_text, text_color="white")

        self.after(0, _do)

    def choose_dataset(self):
        """Open folder picker at project datasets/ and let user choose a dataset."""
        if self._validate_thread and self._validate_thread.is_alive():
            self.ds_status_label.configure(
                text="Dataset Status: Validation already running", text_color="gray"
            )
            return
        start_dir = (
            str(self.datasets_root)
            if self.datasets_root and self.datasets_root.exists()
            else "."
        )
        folder = filedialog.askdirectory(
            title="Choose Dataset Folder",
            initialdir=start_dir,
        )
        if folder:
            self.dataset_path_var.set(folder)
            self.ds_status_label.configure(
                text="Dataset Status: Selected, validating...", text_color="gray"
            )
            self._dataset_validation_state = "not_validated"
            self.update_ai_button_states()
            self.validate_selected_dataset()

    def import_dataset(self):
        """Open folder picker anywhere, copy selected folder into datasets/imported/,
        and set Dataset Path to the imported copy."""
        if self._validate_thread and self._validate_thread.is_alive():
            self.ds_status_label.configure(
                text="Dataset Status: Validation already running", text_color="gray"
            )
            return
        folder = filedialog.askdirectory(
            title="Select External Dataset Folder to Import"
        )
        if not folder:
            return

        src = Path(folder)
        if not src.exists() or not src.is_dir():
            self.log_ai(
                f"⚠️ Import: selected path does not exist or is not a folder: {folder}\n"
            )
            return

        dest_dir = self.datasets_root / "imported"
        dest_name = src.name
        dest = dest_dir / dest_name

        if dest.exists():
            # Append timestamp to avoid overwriting
            import time

            ts = time.strftime("%Y%m%d_%H%M%S")
            dest_name = f"{src.name}_{ts}"
            dest = dest_dir / dest_name
            self.log_ai(
                f"⚠️ Import: '{src.name}' already exists, saving as '{dest_name}'\n"
            )

        try:
            shutil.copytree(src, dest)
            self.dataset_path_var.set(str(dest))
            self.ds_status_label.configure(
                text="Dataset Status: Imported, validating...", text_color="gray"
            )
            self._dataset_validation_state = "not_validated"
            self.log_ai(f"📥 Imported dataset to: {dest}\n")
            self.update_ai_button_states()
            self.validate_selected_dataset()
        except Exception as e:
            self.log_ai(f"⚠️ Import failed: {e}\n")
            self.ds_status_label.configure(
                text="Dataset Status: Import failed", text_color="red"
            )

    def validate_selected_dataset(self):
        """Launch dataset validation in a background thread.

        Pre-checks run on UI thread (fast). Actual validation runs async.
        """
        ds_path = self.dataset_path_var.get()

        if not ds_path:
            self.ds_status_label.configure(
                text="Dataset Status: No path selected", text_color="red"
            )
            self.update_ai_button_states()
            return
        if not Path(ds_path).exists():
            self.ds_status_label.configure(
                text="Dataset Status: Path not found", text_color="red"
            )
            self.log_ai(f"❌ Validate: path not found on Windows: {ds_path}\n")
            self.update_ai_button_states()
            return

        # Prevent double-click
        if self._validate_thread and self._validate_thread.is_alive():
            self.log_ai("⚠️ Validation already running, please wait.\n")
            return

        self._dataset_validation_state = "validating"
        self.ds_status_label.configure(
            text="Dataset Status: Validating...", text_color="gray"
        )
        self.btn_validate_dataset.configure(state="disabled")
        self.update_ai_button_states()
        self._validate_thread = threading.Thread(
            target=self._run_validation_thread,
            args=(ds_path,),
            daemon=True,
        )
        self._validate_thread.start()

    def _run_validation_thread(self, ds_path):
        """Quick metadata-only validation. Reads meta/info.json via WSL cat.
        No video decoding, no frame iteration. Should finish in seconds."""
        try:
            ds_path_wsl = self._to_wsl_path(ds_path)
            info_path_wsl = ds_path_wsl.rstrip("/") + "/meta/info.json"

            # Step 1: Read meta/info.json
            result = subprocess.run(
                ["wsl.exe", "cat", info_path_wsl],
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW
                if sys.platform == "win32"
                else 0,
            )

            if result.returncode != 0:
                error_message = (
                    "meta/info.json not found or unreadable: "
                    f"{result.stderr.strip()}"
                )
                self.after(
                    0,
                    lambda message=error_message: self._on_validation_error(message),
                )
                return

            try:
                info = json.loads(result.stdout)
            except json.JSONDecodeError as je:
                error_message = f"meta/info.json invalid JSON: {je}"
                self.after(
                    0,
                    lambda message=error_message: self._on_validation_error(message),
                )
                return

            # Step 2: Validate required metadata fields
            issues = []
            total_episodes = info.get("total_episodes")
            total_frames = info.get("total_frames")
            fps = info.get("fps")
            features = info.get("features", {})

            if total_episodes is None:
                issues.append("missing total_episodes")
            if total_frames is None:
                issues.append("missing total_frames")
            if fps is None:
                issues.append("missing fps")

            # Extract action/state dims and camera keys
            action_dim = None
            state_dim = None
            cameras = []

            if features:
                action_feat = features.get("action", {})
                action_dim = (
                    action_feat.get("shape", [0])[0]
                    if action_feat.get("shape")
                    else None
                )
                state_feat = features.get("observation.state", {})
                state_dim = (
                    state_feat.get("shape", [0])[0] if state_feat.get("shape") else None
                )

                for key in features:
                    if key.startswith("observation.images."):
                        cam_name = key.replace("observation.images.", "")
                        cameras.append({"key": cam_name})

            if action_dim is None:
                issues.append("missing action.shape")
            if not cameras:
                issues.append("no camera keys found")

            # Stricter checks for TeLeRobot/SO-101 datasets
            if action_dim is not None and action_dim != 6:
                issues.append(f"action dim is {action_dim}, expected 6")
            if state_dim is not None and state_dim != 6:
                issues.append(f"state dim is {state_dim}, expected 6")
            if len(cameras) < 2:
                issues.append(f"only {len(cameras)} camera(s), expected at least 2")

            # Step 3: Quick folder checks
            data_exists = False
            try:
                check_data = subprocess.run(
                    ["wsl.exe", "test", "-d", f"{ds_path_wsl}/data"],
                    capture_output=True,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW
                    if sys.platform == "win32"
                    else 0,
                )
                data_exists = check_data.returncode == 0
            except Exception:
                pass

            if not data_exists:
                issues.append("data/ folder missing")

            # Step 4: Build summary and report
            summary = {
                "passed": len(issues) == 0,
                "mode": "quick",
                "episodes_total": total_episodes or 0,
                "total_frames": total_frames or 0,
                "fps": fps or 0,
                "action_dim": action_dim or 0,
                "state_dim": state_dim or 0,
                "cameras": cameras,
                "data_folder": data_exists,
                "issues": issues,
            }

            self.after(
                0, lambda: self._on_quick_validate_complete(summary, info, ds_path_wsl)
            )

        except subprocess.TimeoutExpired:
            self.after(0, lambda: self._on_validation_timeout())
        except Exception as e:
            error_message = str(e)
            self.after(
                0,
                lambda message=error_message: self._on_validation_error(message),
            )

    def _finish_validation_ui(self):
        """Return quick/deep validation controls to their shared idle state."""
        self._validate_thread = None
        self._deep_process = None
        self._deep_cancel = False
        self._deep_validation_active = False
        if hasattr(self, "deep_progress_label") and self.deep_progress_label:
            self.deep_progress_label.configure(text="")
        self.btn_validate_dataset.configure(state="normal")
        if hasattr(self, "btn_deep_validate"):
            self.btn_deep_validate.configure(
                text="Run Deep Validation",
                state="normal",
                fg_color="#3B8ED0",
                hover_color="#36719F",
            )

    def _on_quick_validate_complete(self, summary, info, ds_path_wsl):
        """Handle quick validation result on UI thread."""
        self._finish_validation_ui()

        passed = summary["passed"]
        issues = summary.get("issues", [])

        # Update summary display
        self._display_quick_summary(summary)

        if passed:
            self.ds_status_label.configure(
                text="Dataset Status: Valid", text_color="#3a8e8e"
            )
            self._dataset_validation_state = "valid"
        else:
            self.ds_status_label.configure(
                text=f"Dataset Status: Problem - {issues[0] if issues else 'unknown'}",
                text_color="red",
            )
            self._dataset_validation_state = "invalid"
            self._pending_quick_validation_summary = None
            self.log_ai(
                "Dataset Validation & Audit: FAIL\n"
                f"   Quick validation issues: {', '.join(issues) or 'unknown'}\n"
                "   Motion audit was not run.\n"
            )
        self.update_ai_button_states()
        if passed:
            selected_path = self.dataset_path_var.get()
            self._pending_quick_validation_summary = summary
            self.ds_status_label.configure(
                text="Dataset Status: Metadata valid, auditing motion...",
                text_color="gray",
            )
            self.after(
                0,
                lambda path=selected_path: self.motion_quality_audit(
                    expected_path=path
                ),
            )

    def _on_validation_timeout(self):
        """Called on UI thread when validation times out."""
        self._finish_validation_ui()
        self.log_ai("❌ Validate: timed out\n")
        self.ds_status_label.configure(
            text="Dataset Status: Validation timed out", text_color="red"
        )
        self._dataset_validation_state = "invalid"
        self.update_ai_button_states()

    def _on_validation_error(self, error_msg):
        """Called on UI thread when validation raises an exception."""
        self._finish_validation_ui()
        self.log_ai(f"❌ Validate: exception: {error_msg}\n")
        self.ds_status_label.configure(
            text=f"Dataset Status: Error - {error_msg[:40]}", text_color="red"
        )
        self._dataset_validation_state = "invalid"
        self.update_ai_button_states()

    def _log_thread_msg(self, msg):
        """Thread-safe logging helper."""
        self.log_ai(msg)

    def _update_progress_label(self, text):
        """Update the deep validation progress label."""
        if hasattr(self, "deep_progress_label") and self.deep_progress_label:
            self.deep_progress_label.configure(text=text)

    def _display_deep_dataset_summary(self, data):
        """Update Dataset Summary from the current native deep-validation report."""
        summary = format_deep_dataset_summary(data)
        self._supervisor_dataset_summary = summary
        self.ds_summary_label.configure(text=summary)

    def _display_quick_summary(self, summary):
        """Update the Dataset Summary label from quick validation result."""
        display = format_quick_dataset_summary(summary)
        self._supervisor_dataset_summary = display
        self.ds_summary_label.configure(text=display)

    def motion_quality_audit(self, expected_path=None):
        """Run the read-only dataset motion audit in a background thread."""
        ds_path = self.dataset_path_var.get()
        if expected_path is not None and ds_path != expected_path:
            self.log_ai(
                "Motion Quality Audit: skipped because the dataset selection changed.\n"
            )
            return
        if not ds_path:
            self.log_ai("Motion Quality Audit: no dataset selected.\n")
            return
        if not Path(ds_path).exists():
            self.log_ai(f"Motion Quality Audit: path not found: {ds_path}\n")
            return
        if self._validate_thread and self._validate_thread.is_alive():
            self.log_ai("Dataset validation or audit is already running.\n")
            return

        self.deep_progress_label.configure(text="Motion Quality Audit: working...")
        self.btn_deep_validate.configure(state="disabled")
        self.btn_validate_dataset.configure(state="disabled")
        self._validate_thread = threading.Thread(
            target=self._run_motion_quality_audit_thread,
            args=(ds_path,),
            daemon=True,
        )
        self._validate_thread.start()

    def _run_motion_quality_audit_thread(self, ds_path):
        proc = None
        try:
            project_root = Path(__file__).resolve().parent.parent
            argv = [
                "wsl.exe",
                f"{WSL_VENV_PATH}/bin/python",
                self._to_wsl_path(
                    str(project_root / "scripts" / "audit_dataset_motion.py")
                ),
                self._to_wsl_path(ds_path),
                "--json",
            ]
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW
                if sys.platform == "win32"
                else 0,
            )
            self._motion_audit_process = proc
            with self._ai_process_lock:
                self._ai_helper_processes[id(proc)] = ("motion audit", proc)
            try:
                stdout, _ = proc.communicate(timeout=300)
            except subprocess.TimeoutExpired:
                self._terminate_process_tree(proc)
                self.after(0, lambda: self._on_motion_audit_timeout())
                return
            finally:
                self._unregister_ai_process(proc)
            self.after(
                0,
                lambda rc=proc.returncode, output=stdout: self._on_motion_audit_complete(
                    rc, output
                ),
            )
        except Exception as error:
            if proc is not None and proc.poll() is None:
                self._terminate_process_tree(proc)
            self.after(
                0,
                lambda message=str(error): self._on_motion_audit_error(message),
            )

    def _finish_motion_audit_ui(self):
        self._validate_thread = None
        self._motion_audit_process = None
        self.btn_deep_validate.configure(state="normal")
        self.btn_validate_dataset.configure(state="normal")

    def _on_motion_audit_timeout(self):
        self._finish_motion_audit_ui()
        self.deep_progress_label.configure(text="Motion Quality Audit: timed out")
        self._pending_quick_validation_summary = None
        self.log_ai("Dataset Validation & Audit: FAIL — motion audit timed out.\n")
        self.update_ai_button_states()

    def _on_motion_audit_error(self, message):
        self._finish_motion_audit_ui()
        self.deep_progress_label.configure(text="Motion Quality Audit: error")
        self._pending_quick_validation_summary = None
        self.log_ai(f"Dataset Validation & Audit: FAIL — {message}\n")
        self.update_ai_button_states()

    def _on_motion_audit_complete(self, returncode, stdout_text):
        self._finish_motion_audit_ui()
        start_marker = "__MOTION_AUDIT_JSON_START__"
        end_marker = "__MOTION_AUDIT_JSON_END__"
        report_text = extract_marked_text(stdout_text, start_marker, end_marker)
        if returncode != 0 or report_text is None:
            self.deep_progress_label.configure(text="Motion Quality Audit: failed")
            tail = "\n".join(stdout_text.splitlines()[-20:])
            self._pending_quick_validation_summary = None
            self.log_ai(
                f"Dataset Validation & Audit: FAIL (exit {returncode}).\n"
                f"{tail[:2000]}\n"
            )
            self.update_ai_button_states()
            return
        try:
            report = json.loads(report_text)
        except json.JSONDecodeError as error:
            self.deep_progress_label.configure(text="Motion Quality Audit: invalid report")
            self._pending_quick_validation_summary = None
            self.log_ai(f"Dataset Validation & Audit: FAIL — invalid report: {error}\n")
            self.update_ai_button_states()
            return

        self._latest_motion_audit_report = report
        self._dataset_pose_verified_context = None
        self.dataset_pose_status_label.configure(
            text="Dataset start pose: ready", text_color="gray"
        )

        finite_failures = report.get("finite_failures", 0)
        quick_summary = self._pending_quick_validation_summary or {}
        self._pending_quick_validation_summary = None
        self.log_ai(summarize_dataset_validation(quick_summary, report))
        if finite_failures:
            self.deep_progress_label.configure(
                text=f"Motion Quality Audit: FAIL — {finite_failures} finite failure(s)"
            )
            self.ds_status_label.configure(
                text="Dataset Status: Motion audit found invalid values",
                text_color="red",
            )
            self._dataset_validation_state = "invalid"
        else:
            self.deep_progress_label.configure(text="Motion Quality Audit: COMPLETE")
            if self._dataset_validation_state == "valid":
                self.ds_status_label.configure(
                    text="Dataset Status: Valid",
                    text_color="#3a8e8e",
                )
                self._remember_current_compatible_run()
        self.update_ai_button_states()

    def deep_validate_dataset(self):
        """Run the full heavy validate_dataset.py on the current dataset.
        Launches in background thread. 1800s timeout."""
        ds_path = self.dataset_path_var.get()
        if not ds_path:
            self.log_ai("⚠️ Deep Validate: no dataset selected.\n")
            return
        if not Path(ds_path).exists():
            self.log_ai(f"⚠️ Deep Validate: path not found: {ds_path}\n")
            return
        if self._validate_thread and self._validate_thread.is_alive():
            self.log_ai("⚠️ Validation already running, please wait.\n")
            return

        self.log_ai(f"🔬 Deep Validate: starting on {ds_path}\n")
        self.ds_status_label.configure(
            text="Dataset Status: Deep validating...", text_color="gray"
        )
        self._deep_validation_active = True
        self.btn_deep_validate.configure(
            text="Cancel Validation",
            state="normal",
            fg_color="#d32f2f",
            hover_color="#a51f1f",
        )
        self.btn_validate_dataset.configure(state="disabled")
        self.update_ai_button_states()
        self._validate_thread = threading.Thread(
            target=self._run_deep_validation_thread,
            args=(ds_path,),
            daemon=True,
        )
        self._validate_thread.start()

    def _toggle_deep_validation(self):
        if getattr(self, "_deep_validation_active", False):
            self.cancel_deep_validation()
        else:
            self.deep_validate_dataset()

    def _save_deep_validation_log(self, output_lines):
        """Persist captured validator output when a raw log path is available."""
        if not self._raw_log_path or not output_lines:
            return
        try:
            subprocess.run(
                ["wsl.exe", "bash", "-lc", f"cat > {self._raw_log_path}"],
                input="\n".join(output_lines),
                text=True,
                timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW
                if sys.platform == "win32"
                else 0,
            )
        except Exception:
            pass

    def _run_deep_validation_thread(self, ds_path):
        """Run full validate_dataset.py with live output streaming via Popen.
        Reads stdout line by line, sends to UI. 1800s timeout. Supports cancel."""
        all_output = []
        try:
            ds_path_wsl = self._to_wsl_path(ds_path)
            project_root = Path(__file__).resolve().parent.parent
            script_wsl = self._to_wsl_path(
                str(project_root / "scripts" / "validate_dataset.py")
            )
            venv_python = f"{WSL_VENV_PATH}/bin/python"

            argv = ["wsl.exe", venv_python, script_wsl, ds_path_wsl, "--json"]

            self.after(
                0,
                lambda: self._log_thread_msg(f"🔬 Deep Validate started\n"),
            )

            # Create log directory for raw validation output
            log_dir_wsl = f"{WSL_OUTPUT_ROOT}/validation/logs"
            import datetime

            timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            log_file_wsl = f"{log_dir_wsl}/{timestamp}_deep_validate.log"
            try:
                subprocess.run(
                    ["wsl.exe", "mkdir", "-p", log_dir_wsl],
                    capture_output=True,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW
                    if sys.platform == "win32"
                    else 0,
                )
                self._raw_log_path = log_file_wsl
            except Exception:
                self._raw_log_path = None

            self._deep_process = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW
                if sys.platform == "win32"
                else 0,
            )

            # Use a queue to collect lines from a reader thread (works on Windows)
            line_queue = queue.Queue()
            all_output = []

            def reader_thread():
                """Read lines from process stdout and put them in a queue."""
                try:
                    for line in self._deep_process.stdout:
                        line_queue.put(("line", line.rstrip("\n\r")))
                    line_queue.put(("eof", None))
                except Exception as e:
                    line_queue.put(("error", str(e)))

            reader = threading.Thread(target=reader_thread, daemon=True)
            reader.start()

            overall_start = time.monotonic()
            last_output_time = time.monotonic()
            finished = False

            while not finished:
                # Check cancel flag
                if getattr(self, "_deep_cancel", False):
                    self._deep_process.kill()
                    reader.join(timeout=2)
                    self._save_deep_validation_log(all_output)
                    self.after(
                        0,
                        lambda: self._log_thread_msg(
                            "🔬 Deep Validate: cancelled by user\n"
                        ),
                    )
                    self.after(0, self._on_deep_cancelled)
                    return

                # Check overall timeout
                if time.monotonic() - overall_start > 1800:
                    self._deep_process.kill()
                    reader.join(timeout=2)
                    self._save_deep_validation_log(all_output)
                    self.after(
                        0,
                        lambda: self._log_thread_msg(
                            "❌ Deep Validate: timed out after 1800s\n"
                        ),
                    )
                    self.after(0, self._on_validation_timeout)
                    return

                # Heartbeat: only if no output for 15s, update progress label (not log),
                # never show "0s", log at most once per 60s
                elapsed = time.monotonic() - last_output_time
                if elapsed >= 15:
                    # Update the progress label with a subtle heartbeat
                    self.after(
                        0,
                        lambda e=elapsed: self._update_progress_label(
                            f"Deep Validate: working... ({int(e)}s since last update)"
                        ),
                    )
                    # Log to System Log at most once every 60 seconds
                    if not hasattr(self, "_last_heartbeat_log"):
                        self._last_heartbeat_log = 0
                    if time.monotonic() - self._last_heartbeat_log >= 60:
                        self.after(
                            0,
                            lambda e=elapsed: self._log_thread_msg(
                                f"⏳ Deep validation still running... ({int(e)}s since last output)\n"
                            ),
                        )
                        self._last_heartbeat_log = time.monotonic()
                    last_output_time = time.monotonic()  # Prevent immediate re-trigger

                try:
                    msg_type, data = line_queue.get(timeout=2.0)
                    if msg_type == "line":
                        all_output.append(data)
                        last_output_time = time.monotonic()

                        # Route [progress] lines to the progress label, not the log
                        if data.startswith("[progress]"):
                            parsed = {}
                            for part in data[len("[progress]") :].strip().split():
                                if "=" in part:
                                    k, v = part.split("=", 1)
                                    parsed[k] = v
                            if parsed.get("stage") == "lerobot_frames":
                                checked = parsed.get("checked", "?")
                                total = parsed.get("total", "?")
                                label_text = (
                                    f"Deep Validate: frame {checked} / {total}"
                                )
                                self.after(
                                    0,
                                    lambda t=label_text: self._update_progress_label(t),
                                )
                        else:
                            stripped = data.strip()
                            # Buffer JSON between markers — don't log
                            if stripped == "__VALIDATION_JSON_START__":
                                self._buffering_json = True
                            elif stripped == "__VALIDATION_JSON_END__":
                                self._buffering_json = False
                            elif self._buffering_json:
                                pass  # JSON content — buffered in all_output, don't log
                            elif not stripped:
                                pass  # Skip empty
                            elif stripped.startswith("[validate]"):
                                pass  # Skip internal progress
                            else:
                                display = stripped[:500]
                                self.after(
                                    0,
                                    lambda l=display: self._log_thread_msg(f"   {l}\n"),
                                )
                    elif msg_type == "eof":
                        finished = True
                    elif msg_type == "error":
                        self.after(
                            0,
                            lambda e=data: self._log_thread_msg(
                                f"⚠️ Reader error: {e}\n"
                            ),
                        )
                        finished = True
                except queue.Empty:
                    pass  # No line yet, loop back to check cancel/timeout/heartbeat

            # Process finished — wait for exit
            self._deep_process.wait(timeout=10)
            returncode = self._deep_process.returncode

            self._save_deep_validation_log(all_output)

            self.after(
                0,
                lambda: self._on_deep_validate_complete(
                    returncode, "\n".join(all_output), "", ds_path_wsl
                ),
            )
        except subprocess.TimeoutExpired:
            if self._deep_process:
                self._deep_process.kill()
            self._save_deep_validation_log(all_output)
            self.after(
                0,
                lambda: self._log_thread_msg(
                    "❌ Deep Validate: timed out after 1800s\n"
                ),
            )
            self.after(0, self._on_validation_timeout)
        except Exception as e:
            self._save_deep_validation_log(all_output)
            error_message = str(e)
            self.after(
                0,
                lambda message=error_message: self._on_validation_error(message),
            )

    def _on_deep_cancelled(self):
        """Handle user cancelling deep validation."""
        self._finish_validation_ui()
        self.ds_status_label.configure(
            text="Dataset Status: Deep validation cancelled", text_color="gray"
        )
        self.update_ai_button_states()

    def cancel_deep_validation(self):
        """Cancel running deep validation."""
        self._deep_cancel = True
        self.btn_deep_validate.configure(text="Cancelling...", state="disabled")
        self.log_ai("🔬 Deep Validate: cancelling...\n")

    def _on_deep_validate_complete(
        self, returncode, stdout_text, stderr_text, ds_path_wsl
    ):
        """Handle deep validation result on UI thread."""
        self._finish_validation_ui()

        if returncode == 0:
            self.log_ai("🔬 Deep Validate completed successfully.\n")
        else:
            self.log_ai(f"🔬 Deep Validate failed (exit {returncode}).\n")

        if returncode != 0:
            # FAILURE path: show relevant diagnostics
            if stderr_text:
                self.log_ai(f"⚠️ stderr:\n{stderr_text[:2000]}\n")
            if stdout_text:
                # Show last 50 lines only
                lines = stdout_text.splitlines()
                last = lines[-50:] if len(lines) > 50 else lines
                self.log_ai(
                    f"📤 Last {len(last)} stdout lines:\n"
                    + "\n".join(last)[:3000]
                    + "\n"
                )
            self.ds_status_label.configure(
                text=f"Dataset Status: Deep failed (exit {returncode})",
                text_color="red",
            )
            self._dataset_validation_state = "invalid"
            self.update_ai_button_states()
            return

        # SUCCESS path (exit code 0): parse JSON and show clean summary
        if not stdout_text:
            self.log_ai("⚠️ Deep Validate: no output produced\n")
            self.ds_status_label.configure(
                text="Dataset Status: Deep validation produced no output",
                text_color="red",
            )
            self._dataset_validation_state = "invalid"
            self.update_ai_button_states()
            return

        # Extract JSON from between markers
        start_marker = "__VALIDATION_JSON_START__"
        end_marker = "__VALIDATION_JSON_END__"
        json_text = extract_marked_text(stdout_text, start_marker, end_marker)

        if not json_text:
            self.log_ai("⚠️ Deep Validate: no JSON report found in output\n")
            lines = stdout_text.splitlines()
            last = lines[-50:] if len(lines) > 50 else lines
            self.log_ai(
                f"📤 Last 50 stdout lines:\n" + "\n".join(last)[:3000] + "\n"
            )
            self.ds_status_label.configure(
                text="Dataset Status: Deep validation report missing", text_color="red"
            )
            self._dataset_validation_state = "invalid"
            self.update_ai_button_states()
            return

        try:
            data = json.loads(json_text)
        except json.JSONDecodeError as je:
            self.log_ai(f"⚠️ Deep Validate: JSON parse failed: {je}\n")
            self.log_ai(
                f"📤 JSON text (first 500 chars):\n{json_text[:500]}\n"
            )
            self.ds_status_label.configure(
                text="Dataset Status: Deep validation report unparseable",
                text_color="red",
            )
            self._dataset_validation_state = "invalid"
            self.update_ai_button_states()
            return

        # Parse counters and status
        counters = data.get("counters", {})
        status = data.get("status", {})
        lerobot_ok = data.get("lerobot_frames_ok", 0)
        lerobot_fail = data.get("lerobot_frames_fail", 0)
        lerobot_used = data.get("lerobot_loader_used", False)
        action_ok = data.get("action_finite_ok", None)
        state_ok = data.get("state_finite_ok", None)
        passed = data.get("passed", False)

        # Build clean summary
        checked = lerobot_ok + lerobot_fail
        ds_info = data.get("dataset_info", {})
        total_frames = (
            ds_info.get("num_frames", "?") if isinstance(ds_info, dict) else "?"
        )
        episodes = counters.get("episodes_checked", "?")
        warnings = status.get("warnings", 0)
        errors = status.get("errors", len(data.get("issues", [])))

        self.log_ai(
            f"📊 Deep Validate: {'PASS' if passed else 'FAIL'}\n"
            f"   Frames checked:  {checked} / {total_frames}\n"
            f"   Frame failures:  {lerobot_fail}\n"
            f"   Episodes:        {episodes}\n"
            f"   LeRobot loader:  {'PASS' if lerobot_used else 'NOT USED'}\n"
            f"   Action finite:   {'PASS' if action_ok else 'FAIL' if action_ok is False else 'N/A'}\n"
            f"   State finite:    {'PASS' if state_ok else 'FAIL' if state_ok is False else 'N/A'}\n"
            f"   Action shape:   {status.get('action_shape', 'N/A')}\n"
            f"   State shape:    {status.get('state_shape', 'N/A')}\n"
            f"   Image shapes:   {status.get('image_shapes', 'N/A')}\n"
            f"   Missing cameras:{status.get('missing_cameras', 0)}\n"
            f"   Native frame loading: {'PASS' if lerobot_used else 'FAIL'}\n"
            f"   Errors: {errors}   Warnings: {warnings}\n"
        )

        # Update status and progress label
        is_complete = isinstance(total_frames, int) and checked == total_frames
        if passed and lerobot_fail == 0 and lerobot_used and is_complete:
            self.ds_status_label.configure(
                text="Dataset Status: Valid (deep)", text_color="#3a8e8e"
            )
            if hasattr(self, "deep_progress_label") and self.deep_progress_label:
                self.deep_progress_label.configure(
                    text=f"Deep Validate: PASS — {checked} / {total_frames} frames checked"
                )
            self._dataset_validation_state = "valid"
        else:
            self.ds_status_label.configure(
                text="Dataset Status: Deep validation found issues", text_color="red"
            )
            self._dataset_validation_state = "invalid"

        self._display_deep_dataset_summary(data)

        self.update_ai_button_states()

    def browse_checkpoint_path(self):
        # Resolve starting directory
        start_dir = None
        try:
            # Prefer the latest actual output dir's checkpoints
            if hasattr(self, "_actual_output_dir") and self._actual_output_dir:
                wsl_ckpt = f"{self._actual_output_dir}/checkpoints"
                result = subprocess.run(
                    ["wsl.exe", "wslpath", "-w", wsl_ckpt],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if result.returncode == 0 and result.stdout.strip():
                    win_path = result.stdout.strip()
                    if Path(win_path).exists():
                        start_dir = win_path
            # Fallback to training output root
            if not start_dir:
                result = subprocess.run(
                    ["wsl.exe", "wslpath", "-w", f"{WSL_OUTPUT_ROOT}/train"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if result.returncode == 0 and result.stdout.strip():
                    win_path = result.stdout.strip()
                    if Path(win_path).exists():
                        start_dir = win_path
        except Exception:
            pass

        folder = filedialog.askdirectory(
            title="Select Checkpoint Folder",
            initialdir=start_dir if start_dir else ".",
        )
        if folder:
            wsl_folder = self._to_wsl_path(folder)
            self.ckpt_path_frame.pack(fill="x", pady=(0, 4))
            self._checkpoint_last_inspected = None
            self.ckpt_path_var.set(wsl_folder)
            self.inspect_checkpoint_basic()

    def inspect_checkpoint_basic(self):
        ckpt = self.ckpt_path_var.get()
        if not ckpt:
            return
        # Normalize to WSL path
        wsl_ckpt = self._to_wsl_path(ckpt)
        if wsl_ckpt != ckpt:
            self.ckpt_path_var.set(wsl_ckpt)
        # Resolve pretrained_model subfolder
        if wsl_ckpt.endswith("/pretrained_model") or wsl_ckpt.endswith(
            "\\pretrained_model"
        ):
            wsl_ckpt = "/".join(wsl_ckpt.replace("\\", "/").rstrip("/").split("/")[:-1])
            self.ckpt_path_var.set(wsl_ckpt)

        # Validate using WSL test
        config_path = f"{wsl_ckpt}/pretrained_model/config.json"
        model_path = f"{wsl_ckpt}/pretrained_model/model.safetensors"

        try:
            config_ok = (
                subprocess.run(
                    ["wsl.exe", "test", "-f", config_path],
                    capture_output=True,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                ).returncode
                == 0
            )
            model_ok = (
                subprocess.run(
                    ["wsl.exe", "test", "-f", model_path],
                    capture_output=True,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                ).returncode
                == 0
            )
        except Exception:
            config_ok = False
            model_ok = False

        self._ckpt_valid = config_ok and model_ok
        if self._ckpt_valid:
            self.ckpt_status_label.configure(
                text="Checkpoint Status: Valid", text_color="#3a8e8e"
            )
        elif config_ok and not model_ok:
            self.ckpt_status_label.configure(
                text="Checkpoint Status: Missing model.safetensors", text_color="red"
            )
        else:
            self.ckpt_status_label.configure(
                text="Checkpoint Status: Not a valid checkpoint", text_color="red"
            )
        self._checkpoint_last_inspected = wsl_ckpt
        if self._ckpt_valid:
            restored = self._restore_dataset_for_checkpoint(wsl_ckpt)
            dataset_var = getattr(self, "dataset_path_var", None)
            current_dataset = dataset_var.get().strip() if dataset_var else ""
            if (
                not restored
                and current_dataset
                and Path(current_dataset).is_dir()
                and self._dataset_validation_state == "valid"
            ):
                compatible, _reason, _camera_map = self._check_offline_compatibility()
                if compatible:
                    self._remember_training_run(
                        wsl_ckpt, current_dataset, source="confirmed_existing_pair"
                    )
                    self.log_ai(
                        "Trained Run: current compatible dataset association remembered.\n"
                    )
        self.update_ai_button_states()
        if self._ckpt_valid:
            self.inspect_checkpoint()

    def inspect_checkpoint(self):
        """Read checkpoint files and display structured summary."""
        ckpt = self.ckpt_path_var.get()
        if not ckpt:
            self.log_ai("No checkpoint selected.\n")
            return

        wsl_ckpt = self._to_wsl_path(ckpt).replace("\\", "/").rstrip("/")
        if wsl_ckpt.endswith("/pretrained_model"):
            wsl_ckpt = wsl_ckpt.rsplit("/", 1)[0]
        if wsl_ckpt != ckpt:
            self.ckpt_path_var.set(wsl_ckpt)

        # Determine checkpoint name for display
        ckpt_name = wsl_ckpt.rsplit("/", 1)[-1]

        # Parse step: training_state/training_step.json → directory name
        step = None
        step_path = f"{wsl_ckpt}/training_state/training_step.json"
        try:
            step_data = self._read_wsl_json(step_path)
            step = step_data.get("step")
        except Exception:
            pass
        if step is None:
            try:
                if ckpt_name != "last" and ckpt_name.isdigit():
                    step = int(ckpt_name)
            except Exception:
                pass
        if step is None:
            self.log_ai(
                f"Checkpoint inspect: step not found (checked {step_path}, dir name '{ckpt_name}')\n"
            )
            step = "?"

        # Parse policy config from config.json
        config_path = f"{wsl_ckpt}/pretrained_model/config.json"
        try:
            config = self._read_wsl_json(config_path)
        except FileNotFoundError:
            self.log_ai(f"⚠️ config.json not found: {config_path}\n")
            return
        except Exception as e:
            self.log_ai(f"⚠️ Failed to read config.json: {e}\n")
            return

        # Policy type
        policy_type = config.get("type")
        if not policy_type:
            policy_type = config.get("policy", {}).get("type")
        if not policy_type:
            train_cfg_path = f"{wsl_ckpt}/pretrained_model/train_config.json"
            try:
                train_cfg = self._read_wsl_json(train_cfg_path)
                policy_type = train_cfg.get("policy", {}).get("type")
            except Exception:
                pass
        if not policy_type:
            policy_type = "?"

        # Action dim from output_features
        action_dim = None
        output_feats = config.get("output_features", {})
        action_feat = output_feats.get("action", {})
        action_shape = action_feat.get("shape", [])
        if action_shape:
            action_dim = action_shape[0] if len(action_shape) > 0 else action_shape

        # State dim from input_features
        state_dim = None
        input_feats = config.get("input_features", {})
        state_feat = input_feats.get("observation.state", {})
        state_shape = state_feat.get("shape", [])
        if state_shape:
            state_dim = state_shape[0] if len(state_shape) > 0 else state_shape

        # Camera keys from input_features
        cameras = [
            k.replace("observation.images.", "")
            for k in input_feats
            if k.startswith("observation.images.")
        ]

        if action_dim is None:
            self.log_ai(
                "Checkpoint inspect: action dim not found (checked output_features.action.shape)\n"
            )
            action_dim = "?"
        if state_dim is None:
            state_dim = "?"

        camera_text = ", ".join(cameras) if cameras else "?"
        details = (
            f"Checkpoint: {ckpt_name}\n"
            f"Policy: {policy_type}\n"
            f"Step: {step}\n"
            f"Action dim: {action_dim}\n"
            f"State dim: {state_dim}\n"
            f"Cameras: {camera_text}\n"
            f"Status: Valid\n"
        )
        self.ckpt_status_label.configure(
            text="Checkpoint Details\n" + details.rstrip(),
            text_color="#3a8e8e",
            justify="left",
        )
        self.log_ai("Checkpoint Details (automatic): VALID\n" + details)

    def return_to_server_start_pose(self, auto_confirm=False):
        """Preview the captured startup pose before any reset motion is authorized."""
        if self._reset_executing:
            return
        if (
            self._backend_session_id is None
            or self.server_process is None
            or self.server_process.poll() is not None
        ):
            self.log_to_terminal("Return to Start Pose: backend must be running.\n")
            return
        self._reset_executing = True
        self._reset_auto_confirm = bool(auto_confirm)
        self.btn_return_start.configure(state="disabled")
        threading.Thread(target=self._prepare_server_start_reset, daemon=True).start()

    def _reset_helper_argv(self, preview=False):
        script = self._to_wsl_path(
            str(Path(__file__).resolve().parent.parent / "scripts" / "_request_server_reset.py")
        )
        argv = [
            "wsl.exe",
            f"{WSL_VENV_PATH}/bin/python",
            "-u",
            script,
        ]
        if preview:
            argv.append("--preview")
        return argv

    @staticmethod
    def _parse_reset_helper_output(output):
        start = output.find("__RESET_JSON_START__")
        end = output.find("__RESET_JSON_END__")
        if start == -1 or end == -1:
            raise RuntimeError("Reset helper returned no structured result")
        return json.loads(output[start + len("__RESET_JSON_START__") : end])

    def _prepare_server_start_reset(self):
        try:
            proc = subprocess.Popen(
                self._reset_helper_argv(preview=True),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._register_ai_process("reset helper", proc)
            output, _stderr = self._collect_ai_process_output(proc, 20)
            result = self._parse_reset_helper_output(output)
            preview = result.get("preview")
            if proc.returncode != 0 or not result.get("passed") or not isinstance(
                preview, dict
            ):
                raise RuntimeError(result.get("error", "Reset preview failed"))
            current = preview.get("current_state")
            target = preview.get("target_state")
            if not isinstance(current, list) or not isinstance(target, list):
                raise RuntimeError("Reset preview contains no complete state")
            self._reset_preview_data = {
                **preview,
                "backend_session_id": self._backend_session_id,
                "prepared_at": time.monotonic(),
            }
            if self._reset_auto_confirm:
                self._reset_auto_confirm = False
                self._execute_server_start_reset(self._reset_preview_data)
            else:
                self.after(0, self._show_server_start_reset_dialog)
        except Exception as exc:
            self._reset_executing = False
            self._reset_auto_confirm = False
            self._reset_preview_data = None
            self.after(
                0,
                lambda e=str(exc): self.log_to_terminal(
                    f"Return to Start Pose: preview failed — {e}\n"
                ),
            )
            self.after(0, self._update_reset_button_state)

    def _show_server_start_reset_dialog(self):
        preview = self._reset_preview_data
        if preview is None:
            self._reset_executing = False
            self._update_reset_button_state()
            return
        lines = [
            "RETURN TO SERVER START POSE — CONFIRMATION REQUIRED",
            "",
            "This is the arm pose captured when this server session connected.",
            "It is not a universal hard-coded pose.",
            "The existing soft reset may send up to 60 small commands over 5 seconds.",
            "It stops early if movement appears stalled or resisted.",
            "Reset is blocked while an episode or another motor operation is active.",
            "",
            f"Maximum requested joint change: {preview.get('max_delta', '?'):.3f}",
            "",
            "Current → server-start target:",
        ]
        for key, current, target in zip(
            GRIPPER_JOINT_ORDER,
            preview["current_state"],
            preview["target_state"],
        ):
            lines.append(
                f"  {key}: {current:.4f} → {target:.4f} ({target-current:+.4f})"
            )
        dialog = ctk.CTkToplevel(self)
        dialog.title("Return to Server Start Pose")
        dialog.geometry("650x560")
        dialog.transient(self)
        dialog.grab_set()
        textbox = ctk.CTkTextbox(dialog, width=610, height=430, font=("Consolas", 11))
        textbox.pack(padx=20, pady=(20, 10))
        textbox.insert("1.0", "\n".join(lines))
        textbox.configure(state="disabled")
        buttons = ctk.CTkFrame(dialog, fg_color="transparent")
        buttons.pack(fill="x", padx=20, pady=(0, 20))

        def cancel():
            self._reset_preview_data = None
            self._reset_executing = False
            dialog.destroy()
            self.log_to_terminal("Return to Start Pose: cancelled.\n")
            self._update_reset_button_state()

        def confirm():
            confirmed = self._reset_preview_data
            self._reset_preview_data = None
            if confirmed is None:
                return
            if (
                time.monotonic() - confirmed["prepared_at"] > 30.0
                or confirmed["backend_session_id"] != self._backend_session_id
            ):
                dialog.destroy()
                self._reset_executing = False
                self.log_to_terminal(
                    "Return to Start Pose: confirmation expired or server changed.\n"
                )
                self._update_reset_button_state()
                return
            send_btn.configure(state="disabled")
            dialog.destroy()
            threading.Thread(
                target=self._execute_server_start_reset,
                args=(confirmed,),
                daemon=True,
            ).start()

        cancel_btn = ctk.CTkButton(buttons, text="Cancel", command=cancel)
        cancel_btn.pack(side="left", padx=(0, 10))
        cancel_btn.focus_set()
        send_btn = ctk.CTkButton(
            buttons,
            text="Begin Confirmed Soft Reset",
            fg_color="#8a5000",
            hover_color="#6a3d00",
            command=confirm,
        )
        send_btn.pack(side="left")
        dialog.protocol("WM_DELETE_WINDOW", cancel)

    def _execute_server_start_reset(self, preview):
        try:
            request = json.dumps(
                self._create_signed_reset_request(preview), allow_nan=False
            )
            proc = subprocess.Popen(
                self._reset_helper_argv(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._register_ai_process("reset helper", proc)
            proc.stdin.write(request)
            proc.stdin.close()
            output, _stderr = self._collect_ai_process_output(proc, 25)
            result = self._parse_reset_helper_output(output)
            if not result.get("passed"):
                raise RuntimeError(
                    result.get("error", "Reset result unknown; do not retry")
                )
            max_error = result.get("max_target_error")
            if not isinstance(max_error, (int, float)) or not math.isfinite(max_error):
                raise RuntimeError("Reset after-state verification is invalid")
            status = "PASS" if max_error <= 2.0 else "WARN"
            self.after(
                0,
                lambda s=status, e=max_error: self.log_to_terminal(
                    f"Return to Start Pose: {s}\n"
                    f"  Maximum target error: {e:.4f}\n"
                    "  Existing bounded soft-reset sequence completed.\n"
                ),
            )
        except subprocess.TimeoutExpired:
            self.after(
                0,
                lambda: self.log_to_terminal(
                    "Return to Start Pose: timed out — result unknown; do not retry.\n"
                ),
            )
        except Exception as exc:
            self.after(
                0,
                lambda e=str(exc): self.log_to_terminal(
                    f"Return to Start Pose: failed — {e}\n"
                ),
            )
        finally:
            self._reset_executing = False
            self._reset_preview_data = None
            self.after(0, self._update_reset_button_state)

    def _update_reset_button_state(self):
        if not hasattr(self, "btn_return_start"):
            return
        running = (
            self._backend_session_id is not None
            and self.server_process is not None
            and self.server_process.poll() is None
            and not self._reset_executing
        )
        self.btn_return_start.configure(state="normal" if running else "disabled")

    def _dataset_pose_helper_argv(self, target, digest, preview=False):
        script = self._to_wsl_path(
            str(
                Path(__file__).resolve().parent.parent
                / "scripts"
                / "_request_dataset_pose.py"
            )
        )
        return build_dataset_pose_helper_argv(
            script,
            target,
            digest,
            preview=preview,
            venv_python=f"{WSL_VENV_PATH}/bin/python",
        )

    @staticmethod
    def _parse_dataset_pose_output(output):
        return parse_dataset_pose_output(output)

    def _confirm_dataset_pose_notice(self, source):
        """Show each session's automatic/manual movement notice only as needed."""
        inference_seen = getattr(
            self, "_inference_pose_notice_acknowledged", False
        )
        manual_seen = getattr(self, "_manual_pose_notice_acknowledged", False)
        if source == "policy" and inference_seen:
            return True
        if source == "manual" and (inference_seen or manual_seen):
            return True

        from tkinter import messagebox

        automatic = source == "policy"
        confirmed = messagebox.askokcancel(
            "Dataset Start Pose Movement",
            (
                "Before autonomous inference begins, the robot will slowly move "
                "all six joints, including the gripper, to the dataset-derived "
                "starting pose.\n\n"
                if automatic
                else
                "The robot will slowly move all six joints, including the "
                "gripper, to the dataset-derived starting pose.\n\n"
            )
            + "Clear the workspace and remove anything held by the gripper.\n"
            + "If the robot is already at the appropriate pose, the check "
            "completes without unnecessary movement.\n\n"
            + (
                "This notice appears only before the first inference movement "
                "in this program session."
                if automatic
                else "Press Cancel if the robot or workspace is not ready."
            ),
            default="cancel",
            parent=self,
        )
        if not confirmed:
            return False
        if automatic:
            self._inference_pose_notice_acknowledged = True
        else:
            self._manual_pose_notice_acknowledged = True
        return True

    def _move_to_dataset_start_pose_manually(self):
        if not self._confirm_dataset_pose_notice("manual"):
            return False
        return self.move_to_dataset_start_pose(auto_confirm=True)

    def move_to_dataset_start_pose(self, auto_confirm=False):
        if self._dataset_pose_executing:
            return False
        if (
            self._backend_session_id is None
            or self.server_process is None
            or self.server_process.poll() is not None
        ):
            self.log_ai("Dataset start pose: backend must be running first.\n")
            return False
        if self._dataset_validation_state != "valid":
            self.log_ai("Dataset start pose: select and validate a dataset first.\n")
            return False
        try:
            target = self._dataset_pose_target()
            digest = self._dataset_pose_digest(target)
        except ValueError as exc:
            self.log_ai(f"Dataset start pose: {exc}.\n")
            return False
        self._dataset_pose_executing = True
        self._dataset_pose_verified_context = None
        self.dataset_pose_status_label.configure(
            text="Dataset start pose: reading current robot state...",
            text_color="gray",
        )
        self.update_ai_button_states()
        threading.Thread(
            target=self._prepare_dataset_pose_transition,
            args=(target, digest, auto_confirm),
            daemon=True,
        ).start()
        return True

    def _prepare_dataset_pose_transition(self, target, digest, auto_confirm=False):
        try:
            proc = subprocess.Popen(
                self._dataset_pose_helper_argv(target, digest, preview=True),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._register_ai_process("dataset pose helper", proc)
            output, _stderr = self._collect_ai_process_output(proc, 20)
            result = self._parse_dataset_pose_output(output)
            preview = result.get("preview")
            if proc.returncode != 0 or not result.get("passed") or not isinstance(
                preview, dict
            ):
                raise RuntimeError(result.get("error", "Dataset-pose preview failed"))
            if preview.get("target_state") != target or preview.get("dataset_digest") != digest:
                raise RuntimeError("Backend preview does not match the selected dataset")
            self._dataset_pose_preview_data = {
                **preview,
                "backend_session_id": self._backend_session_id,
                "dataset_path": self.dataset_path_var.get().strip(),
                "prepared_at": time.monotonic(),
            }
            if auto_confirm:
                self.after(0, self._execute_dataset_pose_preview)
            else:
                self.after(0, self._show_dataset_pose_dialog)
        except Exception as exc:
            self._dataset_pose_executing = False
            self._dataset_pose_preview_data = None
            self._policy_start_after_pose = False
            self.after(
                0,
                lambda e=str(exc): self.log_ai(
                    f"Dataset start pose: preview failed — {e}\n"
                ),
            )
            self.after(
                0,
                lambda: self.dataset_pose_status_label.configure(
                    text="Dataset start pose: preview failed", text_color="red"
                ),
            )
            self.after(0, self.update_ai_button_states)

    def _execute_dataset_pose_preview(self):
        """Execute a fresh dataset-pose preview without a second prompt."""
        confirmed = self._dataset_pose_preview_data
        self._dataset_pose_preview_data = None
        if confirmed is None:
            self._dataset_pose_executing = False
            self._policy_start_after_pose = False
            self.update_ai_button_states()
            return
        context_changed = (
            confirmed["backend_session_id"] != self._backend_session_id
            or confirmed["dataset_path"] != self.dataset_path_var.get().strip()
        )
        if time.monotonic() - confirmed["prepared_at"] > 30.0 or context_changed:
            self._dataset_pose_executing = False
            self._policy_start_after_pose = False
            self.log_ai("Dataset start pose: preview expired or context changed.\n")
            self.update_ai_button_states()
            return
        self.dataset_pose_status_label.configure(
            text="Dataset start pose: moving...", text_color="#d98c00"
        )
        threading.Thread(
            target=self._execute_dataset_pose_transition,
            args=(confirmed,),
            daemon=True,
        ).start()

    def _show_dataset_pose_dialog(self):
        preview = self._dataset_pose_preview_data
        if preview is None:
            self._dataset_pose_executing = False
            self.update_ai_button_states()
            return
        lines = [
            "MOVE TO DATASET-DERIVED STARTING POSE",
            "",
            "Target: an actual recorded first frame nearest the median start pose.",
            "The robot will reuse the existing slow soft-reset movement.",
            "No policy actions will run. Recording and other motor operations are blocked.",
            "",
            f"Maximum requested joint change: {preview.get('max_delta', 0):.3f}",
            "",
            "Current → recorded target:",
        ]
        for key, current, target in zip(
            GRIPPER_JOINT_ORDER,
            preview["current_state"],
            preview["target_state"],
        ):
            lines.append(
                f"  {key}: {current:.4f} → {target:.4f} ({target-current:+.4f})"
            )
        dialog = ctk.CTkToplevel(self)
        dialog.title("Move Robot to Dataset Start Pose")
        dialog.geometry("680x560")
        dialog.transient(self)
        dialog.grab_set()
        textbox = ctk.CTkTextbox(dialog, width=640, height=430, font=("Consolas", 11))
        textbox.pack(padx=20, pady=(20, 10))
        textbox.insert("1.0", "\n".join(lines))
        textbox.configure(state="disabled")
        buttons = ctk.CTkFrame(dialog, fg_color="transparent")
        buttons.pack(fill="x", padx=20, pady=(0, 20))

        def cancel():
            self._dataset_pose_preview_data = None
            self._dataset_pose_executing = False
            self._policy_start_after_pose = False
            dialog.destroy()
            self.dataset_pose_status_label.configure(
                text="Dataset start pose: cancelled", text_color="gray"
            )
            self.update_ai_button_states()

        def confirm():
            confirmed = self._dataset_pose_preview_data
            self._dataset_pose_preview_data = None
            if confirmed is None:
                return
            context_changed = (
                confirmed["backend_session_id"] != self._backend_session_id
                or confirmed["dataset_path"] != self.dataset_path_var.get().strip()
            )
            if time.monotonic() - confirmed["prepared_at"] > 30.0 or context_changed:
                dialog.destroy()
                self._dataset_pose_executing = False
                self.log_ai("Dataset start pose: confirmation expired or context changed.\n")
                self.update_ai_button_states()
                return
            send_button.configure(state="disabled")
            dialog.destroy()
            self.dataset_pose_status_label.configure(
                text="Dataset start pose: moving...", text_color="#d98c00"
            )
            threading.Thread(
                target=self._execute_dataset_pose_transition,
                args=(confirmed,),
                daemon=True,
            ).start()

        cancel_button = ctk.CTkButton(buttons, text="Cancel", command=cancel)
        cancel_button.pack(side="left", padx=(0, 10))
        cancel_button.focus_set()
        send_button = ctk.CTkButton(
            buttons,
            text="Begin Slow Confirmed Move",
            fg_color="#8a5000",
            hover_color="#6a3d00",
            command=confirm,
        )
        send_button.pack(side="left")
        dialog.protocol("WM_DELETE_WINDOW", cancel)

    def _execute_dataset_pose_transition(self, preview):
        verified = False
        try:
            request = json.dumps(
                self._create_signed_dataset_pose_request(preview), allow_nan=False
            )
            proc = subprocess.Popen(
                self._dataset_pose_helper_argv(
                    preview["target_state"], preview["dataset_digest"]
                ),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._register_ai_process("dataset pose helper", proc)
            proc.stdin.write(request)
            proc.stdin.close()
            output, _stderr = self._collect_ai_process_output(proc, 30)
            result = self._parse_dataset_pose_output(output)
            if not result.get("passed"):
                raise RuntimeError(result.get("error", "Movement result is unknown"))
            after = result.get("after_state")
            target = preview["target_state"]
            if not isinstance(after, list) or len(after) != 6:
                raise RuntimeError("Verified after-state is unavailable")
            errors = [abs(float(value) - target[index]) for index, value in enumerate(after)]
            verified = all(error <= (2.0 if index < 5 else 5.0) for index, error in enumerate(errors))
            if not verified:
                details = ", ".join(
                    f"{key.replace('.pos', '')}={error:.3f}"
                    for key, error in zip(GRIPPER_JOINT_ORDER, errors)
                )
                raise RuntimeError(
                    f"Robot stopped outside tolerance (maximum error {max(errors):.3f}; "
                    f"joint errors: {details})"
                )
            self._dataset_pose_verified_context = (
                self._backend_session_id,
                self.dataset_path_var.get().strip(),
                preview["dataset_digest"],
            )
            self.after(
                0,
                lambda e=max(errors): self.log_ai(
                    "Dataset Start Pose: VERIFIED\n"
                    f"  Maximum target error: {e:.4f}\n"
                    "  Ready for policy rollout.\n"
                ),
            )
            self.after(
                0,
                lambda: self.dataset_pose_status_label.configure(
                    text="Dataset start pose: verified", text_color="#3a8e8e"
                ),
            )
        except Exception as exc:
            self._dataset_pose_verified_context = None
            self._policy_start_after_pose = False
            self.after(
                0,
                lambda e=str(exc): self.log_ai(f"Dataset start pose: failed — {e}\n"),
            )
            self.after(
                0,
                lambda: self.dataset_pose_status_label.configure(
                    text="Dataset start pose: failed", text_color="red"
                ),
            )
        finally:
            self._dataset_pose_executing = False
            self._dataset_pose_preview_data = None
            self.after(0, self.update_ai_button_states)
            if verified and self._policy_start_after_pose:
                self._policy_start_after_pose = False
                self.after(0, lambda: self.start_policy_rollout(pose_prepared=True))


    def _policy_pose_is_verified(self):
        try:
            target = self._dataset_pose_target()
            digest = self._dataset_pose_digest(target)
        except Exception:
            return False
        return self._dataset_pose_verified_context == (
            self._backend_session_id,
            self.dataset_path_var.get().strip(),
            digest,
        )

    def _toggle_policy_rollout(self):
        with self._ai_process_lock:
            running = (
                self._policy_process is not None
                and self._policy_process.poll() is None
            )
        if running:
            self._stop_policy_rollout(announce=True)
        else:
            self.start_policy_rollout()

    def start_policy_rollout(self, pose_prepared=False):
        """Start one explicit native LeRobot policy session."""
        with self._ai_process_lock:
            running = (
                self._policy_process is not None
                and self._policy_process.poll() is None
            )
        if running:
            return
        if (
            self._backend_session_id is None
            or self.server_process is None
            or self.server_process.poll() is not None
            or not self._action_secret
        ):
            self._offer_inference_server_start()
            return
        compatible, reason, cam_map = self._check_offline_compatibility()
        if not compatible:
            self.log_ai(f"Policy Rollout: incompatible — {reason}\n")
            return
        if not pose_prepared:
            if not self._confirm_dataset_pose_notice("policy"):
                self.log_ai("Policy Rollout: cancelled before start-pose movement.\n")
                return
            self.log_ai(
                "Policy Rollout: moving to the Dataset-Derived Starting Pose first.\n"
            )
            self._policy_start_after_pose = True
            if not self.move_to_dataset_start_pose(auto_confirm=True):
                self._policy_start_after_pose = False
            return
        if not self._policy_pose_is_verified():
            self.log_ai(
                "Policy Rollout: start-pose verification was lost; launch cancelled.\n"
            )
            return

        checkpoint = self._to_wsl_path(self.ckpt_path_var.get().strip())
        project_root = Path(__file__).resolve().parent.parent
        script = self._to_wsl_path(
            str(project_root / "scripts" / "run_policy_rollout.py")
        )
        audit = getattr(self, "_latest_motion_audit_report", None) or {}
        fps = audit.get("dataset", {}).get("fps", 30)
        if (
            isinstance(fps, bool)
            or not isinstance(fps, (int, float))
            or not math.isfinite(float(fps))
            or not 1 <= float(fps) <= 60
        ):
            fps = 30
        argv = [
            "wsl.exe",
            f"{WSL_VENV_PATH}/bin/python",
            "-u",
            script,
            checkpoint,
            "--cam-map",
            json.dumps(cam_map or {}),
            "--fps",
            str(float(fps)),
        ]
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._register_ai_process("policy rollout", proc)
            with self._ai_process_lock:
                self._policy_process = proc
                self._policy_stop_requested = False
            proc.stdin.write(
                json.dumps({"action_secret": self._action_secret}) + "\n"
            )
            proc.stdin.close()
        except Exception as exc:
            if "proc" in locals():
                self._terminate_process_tree(proc)
            with self._ai_process_lock:
                self._policy_process = None
            self.log_ai(f"Policy Rollout: failed to start — {exc}\n")
            self.update_ai_button_states()
            return

        self._policy_progress_active = True
        self.log_ai(
            "Policy Rollout: starting native LeRobot control...\n"
            "  Custom dataset envelope: OFF\n"
            "  One-degree single-step cap: OFF\n"
            f"  Control rate: {float(fps):g} Hz\n"
        )
        self._update_policy_progress_display("Policy Rollout: starting...")
        self.update_ai_button_states()
        threading.Thread(
            target=self._policy_rollout_worker, args=(proc,), daemon=True
        ).start()

    def _offer_inference_server_start(self):
        if self._policy_start_after_backend or self._inference_camera_dialog is not None:
            return
        self._start_inference_backend_with_camera_mode(True)

    def _start_inference_backend_with_camera_mode(self, use_bridge):
        """Start inference using the single Windows-native camera service."""
        if self._policy_start_after_backend:
            return
        self.camera_bridge_var.set(True)
        self._policy_start_after_backend = True
        self._inference_launch_recording_value = self._setting("recording_enabled")
        self._set_launcher_settings(recording_enabled=False)
        self.log_ai(
            "Policy Rollout: starting backend with Windows Native Cameras "
            "(recording disabled)...\n"
        )
        self.launch_server()
        if self.server_process is None:
            self._cancel_pending_policy_launch()

    def _cancel_pending_policy_launch(self):
        self._policy_start_after_backend = False
        previous = getattr(self, "_inference_launch_recording_value", None)
        self._inference_launch_recording_value = None
        if previous is not None:
            self._set_launcher_settings(recording_enabled=previous)

    def _on_backend_ready(self):
        self._supervisor_backend_ready = True
        if getattr(self, "_supervisor_server_started_at", None) is None:
            self._supervisor_server_started_at = self._supervisor_timestamp()
        launch_profile = getattr(self, "_backend_launch_camera_profile", None)
        if launch_profile is not None:
            self._active_camera_profile = launch_profile
        self._camera_profile_restart_pending = False
        self._camera_profile_relaunching = False
        self._refresh_camera_profile_controls()
        self._update_reset_button_state()
        self._update_policy_server_button_visibility()
        if not self._policy_start_after_backend:
            return
        self._policy_start_after_backend = False
        previous = self._inference_launch_recording_value
        self._inference_launch_recording_value = None
        if previous is not None:
            self._set_launcher_settings(recording_enabled=previous)
            # The running backend already loaded recording=False. Restore the
            # user's preference for the next ordinary server launch.
            self.save_config()
        self.log_ai("Policy Rollout: backend ready; continuing automatically.\n")
        self.start_policy_rollout()

    def _policy_rollout_worker(self, proc):
        try:
            if proc.stdout is not None:
                for line in iter(proc.stdout.readline, ""):
                    if not line:
                        break
                    stripped = line.strip()
                    if is_policy_rollout_progress_line(stripped):
                        self._update_policy_progress_display(stripped)
                    else:
                        self.after(0, lambda text=line: self.log_ai(text))
            returncode = proc.wait()
            with self._ai_process_lock:
                requested = self._policy_stop_requested
            status = policy_rollout_final_status(returncode, requested)
            self._finalize_policy_progress(status)
        except Exception as exc:
            self._policy_progress_active = False
            self._ai_training_progress_text = ""
            self.after(
                0,
                lambda message=str(exc): self.log_ai(
                    f"Policy Rollout: process error — {message}\n"
                ),
            )
        finally:
            self._unregister_ai_process(proc)
            with self._ai_process_lock:
                if self._policy_process is proc:
                    self._policy_process = None
                return_to_pose = (
                    self._policy_stop_requested
                    and self._policy_return_pose_after_stop
                )
                self._policy_stop_requested = False
                self._policy_return_pose_after_stop = False
            self.after(0, self.update_ai_button_states)
            if return_to_pose:
                self.after(
                    0,
                    lambda: self.move_to_dataset_start_pose(auto_confirm=True),
                )

    def _stop_policy_rollout(self, announce=True, return_to_pose=False):
        if not hasattr(self, "_ai_process_lock"):
            return
        with self._ai_process_lock:
            proc = self._policy_process
            if proc is None or proc.poll() is not None:
                self._policy_process = None
                if announce:
                    self.log_ai("Policy Rollout: not running.\n")
                return
            self._policy_stop_requested = True
            self._policy_return_pose_after_stop = bool(return_to_pose)
        if announce:
            self.log_ai("Policy Rollout: stopping...\n")
        if hasattr(self, "btn_start_policy"):
            self.btn_start_policy.configure(
                text="Stopping Policy...", state="disabled"
            )
        try:
            # Drop the policy WebSocket immediately; the backend releases the
            # motor interlock on disconnect. Bounded tree cleanup follows.
            proc.terminate()
        except Exception:
            pass
        threading.Thread(
            target=self._terminate_process_tree, args=(proc,), daemon=True
        ).start()

    def _register_ai_process(self, label, process):
        """Track a non-backend child so E-STOP/close can terminate it."""
        register_process(self._ai_process_lock, self._ai_helper_processes, label, process)

    def _unregister_ai_process(self, process):
        unregister_process(self._ai_process_lock, self._ai_helper_processes, process)

    def _terminate_process_tree(self, process):
        """Best-effort bounded termination of a Windows child and descendants."""
        if process is None:
            return
        with self._ai_process_lock:
            tracked = self._ai_helper_processes.get(id(process))
        if process.poll() is None:
            try:
                subprocess.run(
                    taskkill_argv(process),
                    capture_output=True,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
            try:
                process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except Exception:
                    pass
        if tracked is not None:
            self._terminate_wsl_ai_process(tracked[0])

    def _terminate_wsl_ai_process(self, label):
        """Kill only the known Linux-side worker for a tracked launcher task."""
        command = wsl_termination_argv(label)
        if command is None:
            return
        try:
            subprocess.run(
                command,
                capture_output=True,
                timeout=8,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            pass

    def _terminate_all_ai_processes(self):
        with self._ai_process_lock:
            processes = list(self._ai_helper_processes.values())
        for _label, process in processes:
            self._terminate_process_tree(process)

    def _collect_ai_process_output(self, process, timeout, stdout_callback=None):
        """Drain output concurrently while enforcing a real wall-clock deadline."""
        return collect_process_output(
            process,
            timeout,
            self._terminate_process_tree,
            self._unregister_ai_process,
            stdout_callback=stdout_callback,
        )
















    def _check_offline_compatibility(self):
        """Compare checkpoint requirements against dataset metadata.
        Returns (compatible: bool, reason: str, camera_map: dict or None)."""
        ckpt = self.ckpt_path_var.get()
        if not ckpt or not getattr(self, "_ckpt_valid", False):
            return False, "Checkpoint not valid", None

        wsl_ckpt = self._to_wsl_path(ckpt).replace("\\", "/").rstrip("/")
        if wsl_ckpt.endswith("/pretrained_model"):
            wsl_ckpt = wsl_ckpt.rsplit("/", 1)[0]
        config_path = f"{wsl_ckpt}/pretrained_model/config.json"
        try:
            config = self._read_wsl_json(config_path)
        except FileNotFoundError:
            return False, "Checkpoint config.json missing", None
        except Exception:
            return False, "Failed to read checkpoint config", None

        # Dataset metadata (from quick validation or info.json)
        ds_path = self.dataset_path_var.get()
        if not ds_path or getattr(self, "_dataset_validation_state", "") != "valid":
            return False, "Dataset not validated", None

        # Read dataset info.json
        ds_wsl = self._to_wsl_path(ds_path)
        info_path = ds_wsl.rstrip("/") + "/meta/info.json"
        try:
            ds_info = self._read_wsl_json(info_path)
        except FileNotFoundError:
            return False, "Failed to read dataset info.json", None
        except Exception:
            return False, "Failed to parse dataset info.json", None

        return evaluate_offline_compatibility(config, ds_info)



    def update_ai_button_states(self, training_active=False):
        ds_valid = (
            getattr(self, "_dataset_validation_state", "not_validated") == "valid"
        )
        ckpt_text = self.ckpt_status_label.cget("text")
        ckpt_ok = "Selected" in ckpt_text
        train_running = getattr(self, "_train_process", None) is not None and (
            self._train_process == "starting"
            or (
                hasattr(self._train_process, "poll")
                and self._train_process.poll() is None
            )
        )

        self.btn_train_policy.configure(
            text="Stop Training" if train_running else "Train Policy",
            fg_color="#d32f2f" if train_running else "#3a8e8e",
            hover_color="#a51f1f" if train_running else "#2f7474",
            state="normal" if train_running or ds_valid else "disabled",
        )
        ckpt_valid = getattr(self, "_ckpt_valid", False)
        live_ok = ckpt_valid and ds_valid
        backend_ok = (
            self._backend_session_id is not None
            and self.server_process is not None
            and self.server_process.poll() is None
        )
        policy_running = (
            getattr(self, "_policy_process", None) is not None
            and self._policy_process.poll() is None
        )
        start_pose = (
            (getattr(self, "_latest_motion_audit_report", None) or {}).get(
                "inference_start_pose"
            )
            or {}
        )
        pose_available = isinstance(start_pose.get("target"), list) and len(
            start_pose["target"]
        ) == 6
        if hasattr(self, "btn_move_dataset_pose"):
            self.btn_move_dataset_pose.configure(
                state=(
                    "normal"
                    if ds_valid
                    and backend_ok
                    and pose_available
                    and not self._dataset_pose_executing
                    and not policy_running
                    else "disabled"
                )
            )
        if hasattr(self, "btn_start_policy"):
            policy_ready = (
                live_ok
                and pose_available
                and not self._dataset_pose_executing
            )
            self.btn_start_policy.configure(
                text=(
                    "Stop Policy"
                    if policy_running
                    else "Start Autonomous Policy"
                ),
                fg_color="#b52a2a" if policy_running else "#2a6e6e",
                state="normal" if policy_ready or policy_running else "disabled",
            )
        self._update_policy_server_button_visibility()
        # Disable Validate during validation run
        validating = (
            self._validate_thread is not None and self._validate_thread.is_alive()
        )
        self.btn_validate_dataset.configure(
            state="disabled" if validating else "normal"
        )
        # Open Output Folder: enabled if checkpoint dir exists (WSL check)
        if hasattr(self, "btn_open_output"):
            try:
                if hasattr(self, "_actual_output_dir") and self._actual_output_dir:
                    result = subprocess.run(
                        ["wsl.exe", "test", "-d", self._actual_output_dir],
                        capture_output=True,
                        timeout=10,
                        creationflags=subprocess.CREATE_NO_WINDOW
                        if sys.platform == "win32"
                        else 0,
                    )
                    if result.returncode == 0:
                        self.btn_open_output.configure(state="normal")
                    else:
                        self.btn_open_output.configure(state="disabled")
                else:
                    self.btn_open_output.configure(state="disabled")
            except Exception:
                self.btn_open_output.configure(state="disabled")

    def _update_policy_server_button_visibility(self):
        stop_server_button = getattr(self, "btn_policy_stop_server", None)
        if stop_server_button is None:
            return
        backend_ok = (
            self._backend_session_id is not None
            and self.server_process is not None
            and self.server_process.poll() is None
        )
        visible = getattr(self, "_policy_stop_server_visible", False)
        if backend_ok and not visible:
            stop_server_button.pack(side="left", padx=2)
            self._policy_stop_server_visible = True
        elif not backend_ok and visible:
            stop_server_button.pack_forget()
            self._policy_stop_server_visible = False
        policy_running = (
            getattr(self, "_policy_process", None) is not None
            and self._policy_process.poll() is None
        )
        inference_busy = (
            policy_running
            or getattr(self, "_policy_start_after_backend", False)
            or getattr(self, "_policy_start_after_pose", False)
            or getattr(self, "_dataset_pose_executing", False)
        )
        if backend_ok:
            stop_server_button.configure(
                state="disabled" if inference_busy else "normal",
                fg_color="#555555" if inference_busy else "#b52a2a",
                hover_color="#555555" if inference_busy else "#8f2020",
            )

    def _toggle_training(self):
        process = getattr(self, "_train_process", None)
        running = process == "starting" or (
            process is not None
            and hasattr(process, "poll")
            and process.poll() is None
        )
        if running:
            self.stop_training()
        else:
            self.start_training()

    def _on_training_policy_changed(self, policy_label):
        """Select the reviewed default batch size for the chosen policy."""
        policy = TRAINING_POLICIES.get(policy_label)
        if policy and hasattr(self, "train_batch_var"):
            self.train_batch_var.set(str(policy["batch_size"]))

    def _inspect_training_resume_checkpoint(self, checkpoint, prepare=False):
        """Run the no-hardware checkpoint resume inspector in WSL."""
        project_wsl = self._to_wsl_path(str(ROOT_DIR))
        command = build_resume_inspector_command(
            project_wsl, WSL_VENV_PATH, checkpoint, prepare=prepare
        )
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=(
                subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            ),
        )
        return parse_resume_inspector_result(
            result.returncode, result.stdout, result.stderr
        )

    def start_training(self):
        if getattr(self, "_dataset_validation_state", "not_validated") != "valid":
            self.train_progress_label.configure(
                text="Training: dataset not validated", text_color="red"
            )
            return
        existing_train = getattr(self, "_train_process", None)
        if existing_train == "starting" or (
            existing_train is not None
            and hasattr(existing_train, "poll")
            and existing_train.poll() is None
        ):
            return

        try:
            policy_type, steps, batch_size = resolve_training_configuration(
                self.train_policy_var.get(),
                self.train_preset_var.get(),
                self.train_batch_var.get(),
            )
        except ValueError as error:
            self.train_progress_label.configure(
                text=f"Training: {error}", text_color="red"
            )
            return

        ds_raw = self.dataset_path_var.get()
        ds_path = self._to_wsl_path(ds_raw)
        if not ds_path:
            self.train_progress_label.configure(
                text="Training: no dataset selected", text_color="red"
            )
            return

        resume_requested = bool(self.train_resume_var.get())
        resume_step = 0
        resume_config_path = None
        if resume_requested:
            checkpoint = self._to_wsl_path(self.ckpt_path_var.get().strip())
            if not checkpoint:
                self.train_progress_label.configure(
                    text="Training: select a checkpoint to resume", text_color="red"
                )
                return
            try:
                resume_report = self._inspect_training_resume_checkpoint(checkpoint)
                resume_step = int(resume_report["step"])
                saved_policy = str(resume_report["policy_type"]).lower()
                saved_dataset = str(resume_report["dataset_root"]).rstrip("/")
                if saved_policy != policy_type:
                    raise ValueError(
                        f"checkpoint policy is {saved_policy.upper()}, not "
                        f"{policy_type.upper()}"
                    )
                if saved_dataset != ds_path.rstrip("/"):
                    raise ValueError(
                        "selected dataset does not match the checkpoint training dataset"
                    )
                if steps <= resume_step:
                    raise ValueError(
                        f"preset must be above checkpoint step {resume_step:,}"
                    )
                saved_batch = int(resume_report["batch_size"])
                if batch_size != saved_batch:
                    confirmed = bool(
                        getattr(self, "_browser_resume_batch_confirmed", False)
                    ) or messagebox.askyesno(
                        "Resume with a different batch size?",
                        (
                            f"This checkpoint used batch size {saved_batch}, but "
                            f"{batch_size} is selected.\n\n"
                            "LeRobot can continue, but the resumed run will not be "
                            "sample-for-sample identical. Continue?"
                        ),
                    )
                    if not confirmed:
                        return
                resume_report = self._inspect_training_resume_checkpoint(
                    checkpoint, prepare=True
                )
                resume_config_path = resume_report["resume_config_path"]
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
                self.train_progress_label.configure(
                    text=f"Training: resume unavailable ({error})",
                    text_color="red",
                )
                self.log_ai(f"Training Resume: BLOCKED — {error}\n")
                return
            finally:
                self._browser_resume_batch_confirmed = False

        output_name = self.train_output_var.get().strip()
        if not output_name:
            output_name = "telerobot_training_run"
        output_dir = f"{WSL_OUTPUT_ROOT}/train/{output_name}"
        log_dir = f"{WSL_OUTPUT_ROOT}/train/logs"

        # Check if output dir already exists — append timestamp if so
        import datetime

        check = subprocess.run(
            ["wsl", "test", "-d", output_dir],
            capture_output=True,
            timeout=10,
        )
        if check.returncode == 0:
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            output_name = f"{output_name}_{ts}"
            output_dir = f"{WSL_OUTPUT_ROOT}/train/{output_name}"
            self.log_ai(
                f"⚠️ Output folder already exists; using {output_dir}\n"
            )
            self.train_output_var.set(output_name)  # Update UI
        self._actual_output_dir = output_dir  # Store for Open Output Folder

        log_path = f"{log_dir}/{output_name}.log"

        self.train_progress_label.configure(
            text=(
                f"Training: resuming {policy_type.upper()} "
                f"({resume_step:,} → {steps:,})..."
                if resume_requested
                else f"Training: starting {policy_type.upper()} ({steps} steps)..."
            ),
            text_color="white",
        )
        self._training_finalized = False
        self._train_stop_requested = False
        self._train_step = resume_step
        self._train_total = steps
        self._train_loss = None
        self._train_sps = None
        text = f"Preparing training — {resume_step} / {steps} — Loss: waiting..."
        self._update_training_progress_display(text)
        if resume_requested:
            self.log_ai(
                f"Training Resume: READY — {resume_step:,} → {steps:,}, "
                f"{policy_type.upper()}, batch {batch_size}; saving every 5,000 steps.\n"
            )
        # Mark as starting (sentinel) so Stop is enabled immediately
        self._train_process = "starting"
        train_run_id = uuid.uuid4().hex
        self._train_run_id = train_run_id
        self.update_ai_button_states(training_active=True)

        import threading as _thr

        def _run():
            import subprocess as _sp

            training_tail = []
            project_wsl = self._to_wsl_path(str(ROOT_DIR))
            train_bin = f"{WSL_VENV_PATH}/bin/lerobot-train"
            train_arguments = build_lerobot_training_arguments(
                policy_type,
                ds_path,
                output_dir,
                batch_size,
                steps,
                resume_config_path=resume_config_path,
            )
            cmd = build_training_wsl_command(
                project_wsl, train_bin, train_arguments, log_dir, log_path
            )
            try:
                if self._train_run_id != train_run_id or self._train_stop_requested:
                    return
                proc = _sp.Popen(
                    cmd,
                    stdout=_sp.PIPE,
                    stderr=_sp.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=_sp.CREATE_NO_WINDOW,
                )
                with self._ai_process_lock:
                    self._ai_helper_processes[id(proc)] = ("training", proc)
                    launch_cancelled = (
                        self._train_run_id != train_run_id
                        or self._train_stop_requested
                        or self._shutdown_in_progress
                    )
                    if not launch_cancelled:
                        self._train_process = proc
                try:
                    if launch_cancelled:
                        self._terminate_process_tree(proc)
                        return
                    read_errors = 0
                    for raw_line in iter(proc.stdout.readline, ""):
                        if not raw_line:
                            break
                        # Split on both \r and \n for tqdm progress lines
                        for line in raw_line.replace("\r", "\n").split("\n"):
                            if not line.strip():
                                continue
                            training_tail.append(line.strip())
                            del training_tail[:-30]
                            try:
                                self.terminal.after(0, self._parse_train_line, line)
                            except Exception:
                                read_errors += 1
                    proc.wait()
                finally:
                    self._unregister_ai_process(proc)
            except Exception as e:
                # Process launch/setup failure only
                self.terminal.after(
                    0,
                    lambda err=str(e): self.train_progress_label.configure(
                        text=f"Training: failed to start ({err[:60]})", text_color="red"
                    ),
                )
                self.terminal.after(0, self.update_ai_button_states)
                self._finalize_training_progress(
                    f"Training failed — {str(e)[:60]}",
                    output_path=None,
                )
                return
            if self._train_process is proc:
                self._train_process = None
            if self._train_run_id == train_run_id:
                self._train_run_id = None
            stopped = bool(getattr(self, "_train_stop_requested", False))
            loss_s = (
                f" — Loss: {self._train_loss:.3f}"
                if self._train_loss is not None
                else ""
            )

            # stop_training() already wrote the permanent stopped line.
            if stopped:
                self.after(0, self.update_ai_button_states)
                return

            success = (
                proc.returncode == 0
                and self._train_total > 0
                and self._train_step >= self._train_total
            )
            if success:
                final_text = (
                    f"Training completed 🎉 {self._train_step} / "
                    f"{self._train_total}{loss_s}"
                )
                self._finalize_training_progress(
                    final_text, output_path=self._actual_output_dir
                )
                # Auto-select the concrete WSL checkpoint after successful training.
                if hasattr(self, "_actual_output_dir") and self._actual_output_dir:
                    checkpoint_path = self._resolve_completed_training_checkpoint(
                        self._actual_output_dir, self._train_step
                    )
                    if checkpoint_path:
                        self._remember_training_run(
                            checkpoint_path,
                            ds_raw,
                            policy=policy_type,
                            step=self._train_step,
                            output_dir=self._actual_output_dir,
                        )
                        self.after(
                            0,
                            lambda path=checkpoint_path, dataset=ds_raw: self._select_checkpoint_path(
                                path, dataset
                            ),
                        )
            else:
                final_text = (
                    f"Training failed/incomplete — {self._train_step} / "
                    f"{self._train_total}{loss_s}"
                )
                self._finalize_training_progress(final_text, output_path=None)
                useful_tail = [
                    line
                    for line in training_tail
                    if not re.search(r"\b\d+%\|", line)
                ][-12:]
                details = (
                    "Training Failure Details\n"
                    f"  Exit code: {proc.returncode}\n"
                    f"  Full log: {log_path}\n"
                    + (
                        "  Last output:\n    " + "\n    ".join(useful_tail) + "\n"
                        if useful_tail
                        else "  No additional process output was captured.\n"
                    )
                )
                self.after(0, lambda text=details: self.log_ai(text))

            self.after(0, self.update_ai_button_states)
            if success:
                try:
                    result = _sp.run(
                        ["wsl.exe", "test", "-d", self._actual_output_dir],
                        capture_output=True,
                        timeout=10,
                        creationflags=_sp.CREATE_NO_WINDOW,
                    )
                    if result.returncode == 0:
                        self.after(
                            0,
                            lambda: self.btn_open_output.configure(state="normal"),
                        )
                except Exception:
                    pass

        thr = _thr.Thread(target=_run, daemon=True)
        thr.start()

    def stop_training(self):
        with self._ai_process_lock:
            proc = getattr(self, "_train_process", None)
            self._train_stop_requested = True
            self._train_run_id = None
            if proc == "starting":
                self._train_process = None
        if proc == "starting":
            # Training hasn't launched yet, nothing to kill
            self.train_progress_label.configure(
                text="Training: stopped", text_color="gray"
            )
            self.update_ai_button_states()
            return
        if proc is not None and proc.poll() is None:
            # Kill the entire process tree (WSL bash + python + tee)
            self._terminate_process_tree(proc)
            self._unregister_ai_process(proc)
            self.train_progress_label.configure(
                text="Training: stopped", text_color="gray"
            )
            step = getattr(self, "_train_step", "?")
            total = getattr(self, "_train_total", "?")
            loss = getattr(self, "_train_loss", None)
            loss_s = f" — Loss: {loss:.3f}" if loss is not None else ""
            self._finalize_training_progress(
                f"Training stopped — {step} / {total}{loss_s}",
                output_path=None,
            )
            self.btn_open_output.configure(state="disabled")
        else:
            self.train_progress_label.configure(
                text="Training: no active process", text_color="gray"
            )
        self._train_process = None
        self.update_ai_button_states()

    def _parse_train_line(self, line):
        """Parse training output. Update progress labels only. No textbox output."""
        if getattr(self, "_training_finalized", False):
            return
        stripped = line.strip()
        if not stripped:
            return

        if not hasattr(self, "_train_step"):
            self._train_step = 0
        if not hasattr(self, "_train_total"):
            self._train_total = 0
        if not hasattr(self, "_train_loss"):
            self._train_loss = None
        if not hasattr(self, "_train_sps"):
            self._train_sps = None

        (
            self._train_step,
            self._train_total,
            self._train_loss,
            self._train_sps,
            display_texts,
        ) = parse_training_progress_line(
            line,
            self._train_step,
            self._train_total,
            self._train_loss,
            self._train_sps,
        )
        for text in display_texts:
            self._update_training_progress_display(text)

    def open_training_output_folder(self):
        """Open the training output folder in Windows Explorer via WSL."""
        # Prefer stored actual path (may have timestamp appended)
        wsl_path = getattr(self, "_actual_output_dir", None)
        if not wsl_path:
            output_name = self.train_output_var.get().strip()
            if not output_name:
                return
            wsl_path = f"{WSL_OUTPUT_ROOT}/train/{output_name}"
        self.log_ai(f"📂 Opening training output via WSL: {wsl_path}\n")
        try:
            subprocess.run(
                ["wsl.exe", "bash", "-lc", f'cd "{wsl_path}" && explorer.exe .'],
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW
                if sys.platform == "win32"
                else 0,
            )
        except Exception as e:
            self.log_ai(f"⚠️ Could not open training output: {e}\n")

    def _checkpoint_files_exist(self, checkpoint_path):
        """Return whether a WSL checkpoint contains its required policy files."""
        for filename in ("config.json", "model.safetensors"):
            try:
                result = subprocess.run(
                    [
                        "wsl.exe",
                        "test",
                        "-f",
                        f"{checkpoint_path}/pretrained_model/{filename}",
                    ],
                    capture_output=True,
                    timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                return False
            if result.returncode != 0:
                return False
        return True

    def _read_wsl_json(self, path, timeout=30):
        """Read a JSON file through WSL without relying on Windows UNC paths."""
        result = subprocess.run(
            ["wsl.exe", "cat", path],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            raise FileNotFoundError(path)
        return json.loads(result.stdout)

    def _resolve_completed_training_checkpoint(self, output_dir, completed_step):
        """Find a concrete valid WSL checkpoint for a completed training run."""
        concrete = completed_checkpoint_candidate(output_dir, completed_step)
        if self._checkpoint_files_exist(concrete):
            return concrete

        last_link = f"{output_dir.rstrip('/')}/checkpoints/last"
        try:
            result = subprocess.run(
                ["wsl.exe", "readlink", "-f", last_link],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            resolved = result.stdout.strip() if result.returncode == 0 else ""
        except Exception:
            resolved = ""

        if resolved and self._checkpoint_files_exist(resolved):
            return resolved
        return None

    def _load_training_run_links(self):
        return load_training_run_links(TRAINING_RUN_LINKS_PATH)

    def _trained_runs_for_dataset(self, dataset_path):
        """Return registered checkpoints associated with one local dataset."""
        return training_runs_for_dataset(self._load_training_run_links(), dataset_path)

    def _refresh_trained_run_choices(self):
        menu = getattr(self, "trained_run_menu", None)
        runs = self._trained_runs_for_dataset(self.dataset_path_var.get().strip())
        choices = {}
        for label, checkpoint, _step in runs:
            unique_label = label
            suffix = 2
            while unique_label in choices:
                unique_label = f"{label} ({suffix})"
                suffix += 1
            choices[unique_label] = checkpoint
        self._trained_run_choices = choices
        if not choices:
            text = (
                "No trained runs remembered"
                if self.dataset_path_var.get().strip()
                else "Select a dataset first"
            )
            if hasattr(self, "trained_run_var"):
                self.trained_run_var.set(text)
            if menu is not None:
                menu.configure(values=[text], state="disabled")
            return
        current = self._to_wsl_path(
            self.ckpt_path_var.get().strip() if hasattr(self, "ckpt_path_var") else ""
        ).rstrip("/")
        selected = next(
            (label for label, checkpoint in choices.items() if checkpoint == current),
            None,
        )
        should_load = selected is None
        if selected is None:
            selected = next(iter(choices))
        if hasattr(self, "trained_run_var"):
            self.trained_run_var.set(selected)
        if menu is not None:
            menu.configure(values=list(choices), state="normal")
        if should_load:
            self.after(0, lambda value=selected: self._select_trained_run(value))

    def _select_trained_run(self, label):
        checkpoint = self._trained_run_choices.get(label)
        if not checkpoint:
            return
        self._checkpoint_last_inspected = None
        self.ckpt_path_var.set(checkpoint)
        self.inspect_checkpoint_basic()

    def _select_latest_trained_run_for_current_dataset(self):
        """Select the highest-step remembered checkpoint for the chosen dataset."""
        self._refresh_trained_run_choices()
        latest = next(iter(getattr(self, "_trained_run_choices", {})), None)
        if latest:
            self._select_trained_run(latest)

    def _remember_training_run(self, checkpoint_path, dataset_path, **metadata):
        """Persist the local dataset associated with one trained checkpoint."""
        key = normalize_checkpoint_path(checkpoint_path)
        if not key or not dataset_path:
            return
        with self._ai_process_lock:
            links = self._load_training_run_links()
            links[key] = {
                "dataset_path": str(dataset_path),
                **metadata,
            }
            temporary = TRAINING_RUN_LINKS_PATH.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(links, indent=2, sort_keys=True), encoding="utf-8"
            )
            temporary.replace(TRAINING_RUN_LINKS_PATH)
        if hasattr(self, "trained_run_menu"):
            self.after(0, self._refresh_trained_run_choices)

    def _restore_dataset_for_checkpoint(self, checkpoint_path):
        if not hasattr(self, "dataset_path_var"):
            return False
        key = normalize_checkpoint_path(checkpoint_path)
        links = self._load_training_run_links()
        linked = links.get(key, {})
        if not linked and key.endswith("/last"):
            try:
                resolved = subprocess.run(
                    ["wsl.exe", "readlink", "-f", key],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                ).stdout.strip()
                linked = links.get(normalize_checkpoint_path(resolved), {})
            except Exception:
                linked = {}
        dataset_path = linked.get("dataset_path")
        if not isinstance(dataset_path, str) or not Path(dataset_path).is_dir():
            return False
        if self.dataset_path_var.get().strip() != dataset_path:
            self.dataset_path_var.set(dataset_path)
            self.log_ai("Trained Run: associated dataset selected automatically.\n")
            self.after(0, self.validate_selected_dataset)
        return True

    def _remember_current_compatible_run(self):
        """Remember a user-confirmed checkpoint/dataset pair after validation."""
        if not getattr(self, "_ckpt_valid", False):
            return False
        checkpoint = self.ckpt_path_var.get().strip()
        dataset = self.dataset_path_var.get().strip()
        if not checkpoint or not dataset or not Path(dataset).is_dir():
            return False
        compatible, _reason, _camera_map = self._check_offline_compatibility()
        if not compatible:
            return False
        checkpoint = normalize_checkpoint_path(self._to_wsl_path(checkpoint))
        if checkpoint.endswith("/pretrained_model"):
            checkpoint = checkpoint.rsplit("/", 1)[0]
        self._remember_training_run(
            checkpoint, dataset, source="confirmed_existing_pair"
        )
        return True

    def _select_checkpoint_path(self, checkpoint_path, dataset_path=None):
        """Select a trained run and its associated dataset on the UI thread."""
        if (
            dataset_path
            and Path(dataset_path).is_dir()
            and self.dataset_path_var.get().strip() != dataset_path
        ):
            self.dataset_path_var.set(dataset_path)
        self._checkpoint_last_inspected = None
        self.ckpt_path_var.set(checkpoint_path)
        self.inspect_checkpoint_basic()
        # Keep the visible trained-run dropdown synchronized with the concrete
        # checkpoint selected after training completion.
        self._refresh_trained_run_choices()

    def _to_wsl_path(self, path):
        """Convert Windows and WSL UNC paths to Linux paths."""
        return to_wsl_path(path)

    def log_to_terminal(self, text):
        clean_text = text.strip("\r\n")
        if not clean_text:
            return

        debug_enabled = bool(self._setting("debug_logs"))

        compactor = getattr(self, "_terminal_log_compactor", None)
        if compactor is None:
            compactor = NormalModeLogCompactor()
            self._terminal_log_compactor = compactor
        for display_text in compactor.feed(
            clean_text, debug_enabled=debug_enabled
        ):
            self._insert_terminal_log_line(display_text, debug_enabled)
        return

    def _insert_terminal_log_line(self, clean_text, debug_enabled):
        if should_hide_log_line(clean_text, debug_enabled=debug_enabled):
            return

        supervisor_logs = getattr(self, "_supervisor_logs", None)
        if supervisor_logs is not None:
            supervisor_logs.append(clean_text)

        is_progress = is_live_telemetry_line(clean_text)
        terminal = getattr(self, "terminal", None)
        if terminal is not None:
            if is_progress:
                live_status = getattr(self, "terminal_live_status", None)
                if live_status is not None:
                    live_status.configure(text=clean_text)
            else:
                terminal.insert("end", clean_text + "\n")
                terminal.see("end")

        self.last_line_is_progress = False
        if self._webxr_log_active:
            try:
                self._webxr_log_queue.put_nowait(clean_text)
            except queue.Full:
                try:
                    self._webxr_log_queue.get_nowait()
                    self._webxr_log_queue.put_nowait(clean_text)
                except (queue.Empty, queue.Full):
                    pass

    def _flush_terminal_log_compactor(self):
        compactor = getattr(self, "_terminal_log_compactor", None)
        if compactor is None:
            return
        debug_enabled = (
            getattr(self, "debug_logs_var", None) is not None
            and self._setting("debug_logs")
        )
        display_lines, compacted = compactor.flush(debug_enabled=debug_enabled)
        self._robot_no_response_compacted = compacted
        for display_text in display_lines:
            self._insert_terminal_log_line(display_text, debug_enabled)

    def _start_webxr_log_mirror(self, action_secret):
        """Mirror only already-filtered Control Center lines to WebXR."""
        snapshot_lines = self.terminal.get("1.0", "end-1c").splitlines()[-500:]
        snapshot = "\n".join(snapshot_lines)
        if len(snapshot) > 250000:
            snapshot = snapshot[-250000:]
        self._webxr_log_queue = queue.Queue(maxsize=2000)
        self._webxr_log_stop = threading.Event()
        self._webxr_log_active = True
        threading.Thread(
            target=self._webxr_log_worker,
            args=(action_secret, snapshot),
            daemon=True,
        ).start()

    def _webxr_log_worker(self, action_secret, snapshot):
        import ssl as _ssl
        import urllib.error
        import urllib.request

        ssl_context = _ssl.create_default_context()
        ssl_context.check_hostname = False
        ssl_context.verify_mode = _ssl.CERT_NONE
        pending_snapshot = snapshot
        pending_lines = []
        endpoint = "https://127.0.0.1:8765/api/control-terminal"

        while not self._webxr_log_stop.is_set():
            if not pending_lines:
                try:
                    pending_lines.append(self._webxr_log_queue.get(timeout=0.1))
                except queue.Empty:
                    if pending_snapshot is None:
                        continue
            while len(pending_lines) < 50:
                try:
                    pending_lines.append(self._webxr_log_queue.get_nowait())
                except queue.Empty:
                    break

            payload = json.dumps({
                "snapshot": pending_snapshot,
                "lines": pending_lines,
            }).encode("utf-8")
            request = urllib.request.Request(
                endpoint,
                data=payload,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Telerobot-Action-Secret": action_secret,
                },
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=2.0, context=ssl_context
                ) as response:
                    if response.status != 200:
                        raise urllib.error.HTTPError(
                            endpoint, response.status, "mirror rejected", {}, None
                        )
                pending_snapshot = None
                pending_lines = []
            except Exception:
                self._webxr_log_stop.wait(0.5)

    def read_process_output(self, process):
        for line in iter(process.stdout.readline, ""):
            if line:
                self._queue_supervisor_event(
                    {"type": "backend_output", "process": process, "line": line}
                )
                if "Starting teleop loop" in line:
                    self._queue_supervisor_event(
                        {"type": "backend_ready", "process": process}
                    )
        process.stdout.close()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        self._queue_supervisor_event({"type": "backend_exited", "process": process})

    def _finish_supervisor_backend_output(self, event):
        """Apply one backend output line on the supervisor owner."""
        if self.server_process is event["process"]:
            self.log_to_terminal(event["line"])

    def _finish_supervisor_backend_ready(self, event):
        """Mark only the current live backend ready."""
        process = event["process"]
        if (
            self.server_process is process
            and not self._shutdown_in_progress
            and self._process_is_live(process)
        ):
            self._on_backend_ready()

    def _finish_supervisor_backend_exit(self, event):
        """Apply exit only to the process that still owns the lifecycle."""
        process = event["process"]
        if self.server_process is process:
            self._finish_backend_output(process)

    def _finish_backend_output(self, process):
        """Flush buffered output before applying backend-exit UI state."""
        self._flush_terminal_log_compactor()
        self._handle_backend_exit(process)

    def _handle_backend_exit(self, process):
        if self.server_process is not process:
            return
        returncode = process.poll()
        self.server_process = None
        self._clear_action_secret()
        self._backend_session_id = None
        self._supervisor_backend_ready = False
        self._dataset_pose_executing = False
        self._policy_start_after_pose = False
        self._policy_return_pose_after_stop = False
        self._cancel_pending_policy_launch()
        self._active_camera_profile = None
        self._backend_launch_camera_profile = None
        self._camera_profile_relaunching = False
        self._supervisor_server_stopped_at = self._supervisor_timestamp()
        self._supervisor_last_exit_code = returncode
        self._supervisor_last_error_code = (
            None if returncode == 0 else "backend_exit_unexpected"
        )
        if hasattr(self, "dataset_pose_status_label"):
            self.dataset_pose_status_label.configure(
                text="Dataset start pose: backend stopped", text_color="gray"
            )
        if not self._shutdown_in_progress:
            try:
                self.stop_camera_bridge()
            except Exception:
                pass
            self._show_server_idle_controls()
            if getattr(self, "_robot_no_response_compacted", False):
                self._update_policy_server_button_visibility()
                self._refresh_camera_profile_controls()
                return
            if returncode == 0:
                detail = "normally (code 0)"
            elif returncode is None:
                detail = "with an unknown status"
            else:
                detail = f"unexpectedly (code {returncode})"
            self.log_to_terminal(
                f">> Backend exited {detail}. Windows camera service stopped.\n"
            )
            self._update_policy_server_button_visibility()
            self._refresh_camera_profile_controls()

    def ensure_usbipd_buses_shared(self, buses, label):
        """Ensure one or more USB devices are shared with usbipd."""
        ensure_usbipd_buses_shared(self, buses, label)

    def ensure_arm_bus_shared(self, arm_busid):
        """Ensure the robot arm USB serial adapter is shared with usbipd."""
        self.ensure_usbipd_buses_shared(arm_busid, "Arm")

    def ensure_camera_buses_shared(self, camera_buses):
        """Ensure selected camera devices are shared with usbipd."""
        self.ensure_usbipd_buses_shared(camera_buses, "Camera")

    def discover_wsl_cameras(self):
        """Discover usable V4L2 camera capture nodes inside WSL.

        Delegates OpenCV/V4L2 probing to tools/discover_wsl_cameras.py and
        converts its CAMERA lines into launcher camera config dictionaries.
        """
        camera_names = ["right_wrist", "workspace", "side", "overhead", "left_wrist"]
        script_path = LAUNCHER_DIR / "discover_wsl_cameras.py"
        wsl_script_path = (
            str(script_path)
            .replace("\\", "/")
            .replace("C:", "/mnt/c")
            .replace("c:", "/mnt/c")
        )

        try:
            res = subprocess.run(
                [
                    "wsl",
                    "--",
                    "bash",
                    "-lc",
                    f"source {WSL_VENV_PATH}/bin/activate && PY_SITE=$(python3 -c 'import site; print(site.getsitepackages()[0])') && export LD_LIBRARY_PATH=$PY_SITE/cmeel.prefix/lib:$LD_LIBRARY_PATH && python3 '{wsl_script_path}'",
                ],
                capture_output=True,
                text=True,
                timeout=90,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as e:
            self.log_to_terminal(f"⚠️ Camera discovery failed: {e}\n")
            return []

        cameras = []

        for line in (res.stdout or "").splitlines():
            if line.startswith("SKIP\t"):
                parts = line.split("\t")
                if len(parts) >= 4:
                    self.log_to_terminal(
                        f"⚠️ Skipping {parts[1]} index {parts[2]}: {parts[3]}\n"
                    )
                continue

            if not line.startswith("CAMERA\t"):
                continue

            parts = line.split("\t")
            if len(parts) < 3:
                continue

            dev = parts[1]
            index = int(parts[2])
            usb_name = parts[3].strip() if len(parts) >= 4 else ""

            cam_fps = 30
            if len(parts) >= 5:
                try:
                    cam_fps = int(round(float(parts[4])))
                except (ValueError, TypeError):
                    cam_fps = 30

            if len(cameras) >= len(camera_names):
                break

            name = camera_names[len(cameras)]
            selected_width, selected_height, selected_camera_fps, _quality = (
                self.get_bridge_ui_settings()
            )

            cameras.append(
                {
                    "name": name,
                    "index": index,
                    "video_index": index,
                    "device": dev,
                    "usb_name": usb_name,
                    "width": selected_width,
                    "height": selected_height,
                    "fps": selected_camera_fps,
                    "fourcc": "MJPG",
                    "warmup_s": 15,
                    "backend": "V4L2",
                }
            )

        if cameras:
            self.log_to_terminal("✨ OpenCV-validated camera devices detected:\n")
            for cam in cameras:
                friendly = cam.get("usb_name") or f"index {cam['index']}"
                cam_fps = cam.get("fps", 30)
                self.log_to_terminal(
                    f"   - {cam['name']}: {friendly} | {cam['device']} → index {cam['index']} "
                    f"(MJPG 640x480@{cam_fps})\n"
                )
        else:
            self.log_to_terminal("❌ No OpenCV-usable MJPG cameras found in WSL.\n")

        return cameras

    def final_validate_selected_cameras(self):
        """Final OpenCV validation immediately before launching the server.

        Physical cameras are validated by tools/validate_wsl_cameras.py.
        Mock/no-camera modes skip validation.
        """
        if self._setting("no_cameras_mode") or not self.detected_cameras:
            return True

        import json

        camera_specs = []
        for cam in self.detected_cameras:
            camera_specs.append(
                {
                    "name": cam.get("name", "camera"),
                    "index": self.camera_config_index(cam),
                    "width": int(cam.get("width", 640)),
                    "height": int(cam.get("height", 480)),
                    "fps": int(cam.get("fps", 30)),
                    "fourcc": cam.get("fourcc", "MJPG"),
                }
            )

        specs_path = RUNTIME_DIR / "camera_specs.json"
        specs_path.write_text(json.dumps(camera_specs), encoding="utf-8")

        script_path = LAUNCHER_DIR / "validate_wsl_cameras.py"

        wsl_specs_path = (
            str(specs_path)
            .replace("\\", "/")
            .replace("C:", "/mnt/c")
            .replace("c:", "/mnt/c")
        )
        wsl_script_path = (
            str(script_path)
            .replace("\\", "/")
            .replace("C:", "/mnt/c")
            .replace("c:", "/mnt/c")
        )

        try:
            res = subprocess.run(
                [
                    "wsl",
                    "--",
                    "bash",
                    "-lc",
                    f"source {WSL_VENV_PATH}/bin/activate && PY_SITE=$(python3 -c 'import site; print(site.getsitepackages()[0])') && export LD_LIBRARY_PATH=$PY_SITE/cmeel.prefix/lib:$LD_LIBRARY_PATH && python3 '{wsl_script_path}' '{wsl_specs_path}'",
                ],
                capture_output=True,
                text=True,
                timeout=25,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as e:
            self.log_to_terminal(f"❌ Final camera validation failed to run: {e}\n")
            return False

        failed = []
        for line in (res.stdout or "").splitlines():
            if line.startswith("FAIL\t"):
                parts = line.split("\t")
                if len(parts) >= 3:
                    detail = parts[3] if len(parts) >= 4 else ""
                    failed.append((parts[1], parts[2], detail))

        if res.returncode == 0 and not failed:
            return True

        if failed:
            self.log_to_terminal("❌ Camera validation failed just before launch:\n")
            for name, index, detail in failed:
                detail_suffix = f" {detail}" if detail else ""
                self.log_to_terminal(
                    f"   - {name}: index {index} did not produce the requested frame."
                    f"{detail_suffix}\n"
                )
        else:
            err = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            self.log_to_terminal(
                f"❌ Camera validation failed just before launch: {err}\n"
            )

        return False

    def clean_camera_friendly_name(self, name):
        """Clean duplicated/cluttered camera names from usbipd/V4L2 output."""
        return clean_camera_friendly_name(name)

    @staticmethod
    def _camera_role_key(camera):
        return camera_role_key(camera)

    def _load_camera_roles(self):
        try:
            data = json.loads(CAMERA_ROLES_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return {}

    def _saved_camera_vidpid_for_role(self, role):
        """Return the stable USB identity saved for a camera role, if known."""
        for key, saved_role in self._load_camera_roles().items():
            if saved_role != role:
                continue
            vidpid = str(key).split("|", 1)[0].strip().lower()
            if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", vidpid):
                return vidpid
        return ""

    def _save_camera_roles(self, assignments):
        roles = self._load_camera_roles()
        for camera in assignments:
            key = self._camera_role_key(camera)
            role = camera.get("role")
            if key and role in {
                "disabled",
                "right_wrist",
                "left_wrist",
                "workspace",
                "side",
                "overhead",
            }:
                roles[key] = role
        temporary = CAMERA_ROLES_PATH.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(roles, indent=2, sort_keys=True), encoding="utf-8"
        )
        temporary.replace(CAMERA_ROLES_PATH)

    def build_windows_camera_candidates(self, usbipd_out):
        """Build camera candidate list from Windows usbipd output before WSL attach."""
        return build_windows_camera_candidates(usbipd_out, self.is_usbipd_busid)

    def prompt_camera_assignment_before_attach(self, camera_candidates):
        """Prompt for camera roles before cameras are attached to WSL."""
        pending_roles = prompt_camera_assignment_window(self, camera_candidates)

        self.pending_camera_roles = pending_roles
        self.camera_roles_prompted_before_attach = True
        self._save_camera_roles(pending_roles)

        self.log_to_terminal(
            "✨ Camera role assignment selected. Cameras will attach after this step.\n"
        )

    def apply_pending_roles_to_discovered_cameras(self):
        """Apply pre-attach role choices to OpenCV-discovered cameras by order."""
        pending = [
            item
            for item in list(getattr(self, "pending_camera_roles", []) or [])
            if item.get("role") != "disabled"
        ]
        if not pending or not self.detected_cameras:
            return

        assigned = []
        for i, cam in enumerate(self.detected_cameras[: len(pending)]):
            role = pending[i].get("role", "disabled")

            new_cam = copy.deepcopy(cam)
            new_cam["name"] = role

            # Preserve friendlier Windows-side name if available.
            if pending[i].get("usb_name"):
                new_cam["usb_name"] = self.clean_camera_friendly_name(
                    pending[i]["usb_name"]
                )
            elif new_cam.get("usb_name"):
                new_cam["usb_name"] = self.clean_camera_friendly_name(
                    new_cam["usb_name"]
                )

            assigned.append(new_cam)

        if assigned:
            self.detected_cameras = assigned
            self.log_to_terminal("✨ Camera role assignment applied:\n")
            for cam in self.detected_cameras:
                device = cam.get(
                    "usb_name",
                    "index {}".format(cam.get("video_index", cam.get("index", "?"))),
                )
                self.log_to_terminal(
                    "   - {}: {} → index {}\n".format(
                        cam["name"],
                        device,
                        cam.get("video_index", cam.get("index", "?")),
                    )
                )

    def stop_wsl_keepalive(self):
        """Stop the temporary WSL keepalive process if it is running."""
        proc = getattr(self, "wsl_keepalive_process", None)
        if proc is None:
            return

        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass

        self.wsl_keepalive_process = None

    def keep_wsl_alive_for_usbipd(self):
        """Keep WSL alive only during USB attach.

        This avoids a fixed timer. The launcher starts this temporary process
        after the camera role prompt and before usbipd attach. Once the real
        telerobot server process starts, stop_wsl_keepalive() is called and the
        server itself keeps WSL alive.
        """
        try:
            existing = getattr(self, "wsl_keepalive_process", None)
            if existing is not None and existing.poll() is None:
                return

            self.wsl_keepalive_process = subprocess.Popen(
                ["wsl", "--", "bash", "-lc", "sleep infinity"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

            time.sleep(1.0)
        except Exception as e:
            self.log_to_terminal(f"⚠️ Warning keeping WSL alive: {e}\n")

    def attach_usbipd_device_to_wsl(self, busid, label, attempts=3):
        """Detach then attach one usbipd device to WSL with retries."""
        return attach_usbipd_device_to_wsl(self, busid, label, attempts=attempts)

    def release_camera_buses_to_windows(self, buses, settle_s=2.0):
        """Release selected cameras from WSL before Windows Bridge capture."""
        return release_usbipd_devices_to_windows(
            self, buses, label="Camera", settle_s=settle_s
        )

    def find_wsl_serial_port(self, attempts=12, delay_s=1.0):
        """Find the first WSL serial port for the robot arm."""
        return find_wsl_serial_port(self, attempts=attempts, delay_s=delay_s)

    def get_enabled_camera_buses(self, usbipd_out):
        """Return camera BUSIDs that should be attached to WSL.

        If the pre-attach role prompt ran, this returns only cameras with
        non-disabled roles. Otherwise, it falls back to all Windows-detected
        camera candidates.
        """
        if getattr(self, "camera_roles_prompted_before_attach", False):
            return [
                item.get("busid")
                for item in getattr(self, "pending_camera_roles", [])
                if item.get("busid") and item.get("role") != "disabled"
            ]

        return [
            cam.get("busid")
            for cam in self.build_windows_camera_candidates(usbipd_out)
            if cam.get("busid")
        ]

    def begin_launch(self):
        """Prepare launcher UI/state for a new server launch."""
        self._startup_in_progress = True
        self.detected_port = "/dev/ttyACM0"
        self.detected_cameras = []
        self._supervisor_backend_ready = False
        self._supervisor_server_started_at = None
        self._supervisor_server_stopped_at = None
        self._supervisor_last_exit_code = None
        self._supervisor_last_error_code = None
        compactor = getattr(self, "_terminal_log_compactor", None)
        if compactor is None:
            compactor = NormalModeLogCompactor()
            self._terminal_log_compactor = compactor
        compactor.reset()
        self._robot_no_response_compacted = False

        self.log_to_terminal("\n>> Starting Server...\n")
        self.warn_if_firewall_rules_missing()
        # A backend PID is not available yet, but this is already an active
        # server transition.  Make the desktop control a Stop button now.
        self._show_server_starting_controls()

    def toggle_server(self):
        """Use the normal server button as a Launch/Stop state toggle."""
        process = self.server_process
        if (
            (process is not None and process.poll() is None)
            or self._startup_transition_active()
        ):
            self.stop_server()
        else:
            self.launch_server()

    def restart_program(self):
        """Restart the Windows launcher, safely stopping the backend first."""
        self._restart_after_shutdown = True
        process = self.server_process
        if process is not None and process.poll() is None:
            self.log_to_terminal("\n>> Restarting Program...\n")
            self._request_shutdown(close_after=False)
        else:
            self._restart_launcher_process()

    def _restart_launcher_process(self):
        handoff_id = None
        try:
            handoff_id = create_restart_handoff(
                RUNTIME_DIR, self._supervisor_command_token
            )
        except Exception as exc:
            self.log_to_terminal(
                f">> Dashboard session handoff unavailable: {type(exc).__name__}: {exc}\n"
            )
        self._stop_supervisor_web_ui()
        # The successor has to acquire the same mutex.  Release it only for
        # this controlled handoff, immediately before creating that process.
        _release_launcher_instance_guard()
        try:
            argv = [sys.executable, str(Path(__file__).resolve())]
            if self._browser_only:
                argv.append("--browser-only")
            if handoff_id is not None:
                # This identifier is not a secret.  The token itself stays in
                # a short-lived owner-only runtime file and is consumed once.
                argv.append(f"--dashboard-handoff={handoff_id}")
            subprocess.Popen(
                argv,
                cwd=str(ROOT_DIR),
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as exc:
            if handoff_id is not None:
                discard_restart_handoff(RUNTIME_DIR, handoff_id)
            self.log_to_terminal(
                f">> Restart launcher could not be started: {type(exc).__name__}: {exc}\n"
            )
        finally:
            self._destroy_launcher_root()

    def _destroy_launcher_root(self):
        """Mark controlled teardown before destroying the Tk interpreter."""
        self._root_destroy_expected = True
        self.destroy()

    def scan_windows_usb_devices(self):
        """Return raw output from `usbipd list`."""
        self.log_to_terminal(">> Scanning Windows for USB Devices...\n")

        try:
            result = subprocess.run(
                ["usbipd", "list"],
                capture_output=True,
                text=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return result.stdout
        except Exception as e:
            self.log_to_terminal(f"⚠️ Error running usbipd: {e}\n")
            return ""

    def prepare_camera_role_selection(self, usbipd_out):
        """Prepare camera roles before any camera is attached or opened.

        Returns ``False`` when browser-only mode needs an explicit dashboard
        assignment.  The desktop launcher retains its existing Tk prompt.
        """
        if self._setting("no_cameras_mode"):
            return True

        if getattr(self, "_browser_only", False):
            # Browser assignments describe verified OpenCV indexes, not usbipd
            # devices.  Do not reconstruct them from USB listing order.
            pending = list(getattr(self, "pending_camera_roles", []) or [])
            if not pending:
                pending = saved_windows_role_assignments(
                    self._load_camera_roles(), CAMERA_ROLE_PRESETS
                )
            enabled = [item for item in pending if item.get("role") != "disabled"]
            try:
                valid = (
                    bool(enabled)
                    and all(item.get("role") in CAMERA_ROLE_PRESETS for item in pending)
                    and len({item.get("role") for item in enabled}) == len(enabled)
                    and len({require_windows_index(item) for item in enabled})
                    == len(enabled)
                )
            except (AttributeError, ValueError):
                valid = False
            if valid:
                self.pending_camera_roles = pending
                self.camera_roles_prompted_before_attach = True
                # Generic browser candidates are not USB identity claims, so
                # they must never be released through usbipd.
                self.last_camera_buses = []
                self.log_to_terminal("✨ Saved browser camera roles applied.\n")
                return True

            self.pending_camera_roles = []
            self.camera_roles_prompted_before_attach = False
            self._supervisor_camera_scan_status = "required"
            self.log_to_terminal(
                "Camera roles are required before launch. In the Web Dashboard, "
                "open Manage Camera Roles, choose Scan Cameras, assign each role, "
                "and select Save Camera Roles.\n"
            )
            return False

        camera_candidates = self.build_windows_camera_candidates(usbipd_out)
        if not camera_candidates:
            return True

        saved_roles = self._load_camera_roles()
        for camera in camera_candidates:
            camera["saved_role"] = saved_roles.get(self._camera_role_key(camera))
        restored = [
            {
                "role": camera.get("saved_role"),
                "busid": camera.get("busid"),
                "vidpid": camera.get("vidpid", ""),
                "usb_name": camera.get("usb_name", ""),
            }
            for camera in camera_candidates
        ]
        roles = [item.get("role") for item in restored]
        reusable = (
            all(role in CAMERA_ROLE_PRESETS for role in roles)
            and any(role != "disabled" for role in roles)
            and len([role for role in roles if role != "disabled"])
            == len(set(role for role in roles if role != "disabled"))
        )
        if reusable:
            self.pending_camera_roles = restored
            self.camera_roles_prompted_before_attach = True
            self.log_to_terminal("✨ Saved camera roles applied.\n")
        else:
            self.prompt_camera_assignment_before_attach(camera_candidates)
        self.last_camera_buses = [
            cam.get("busid")
            for cam in getattr(self, "pending_camera_roles", [])
            if cam.get("busid") and cam.get("role") != "disabled"
        ]
        return True

    def manage_camera_roles(self):
        """Allow explicit role changes while the backend is stopped."""
        if self.server_process is not None and self.server_process.poll() is None:
            self.log_to_terminal(
                "Stop the server before changing persistent camera roles.\n"
            )
            return
        usbipd_out = self.scan_windows_usb_devices()
        candidates = self.build_windows_camera_candidates(usbipd_out)
        if not candidates:
            self.log_to_terminal("No Windows cameras were detected.\n")
            return
        saved_roles = self._load_camera_roles()
        for camera in candidates:
            camera["saved_role"] = saved_roles.get(self._camera_role_key(camera))
        self.prompt_camera_assignment_before_attach(candidates)
        self.last_camera_buses = [
            item.get("busid")
            for item in self.pending_camera_roles
            if item.get("busid") and item.get("role") != "disabled"
        ]

    def setup_robot_arm(self, usbipd_out):
        """Attach the robot arm to WSL and detect its serial port."""
        arm_ready = self._setting("dummy_mode")

        if self._setting("dummy_mode"):
            self.log_to_terminal(
                ">> Dummy Mode Active: Bypassing physical Arm connection.\n"
            )
            return True

        self.log_to_terminal(">> Setting up Robot Arm...\n")

        try:
            arm_busid = None

            for line in usbipd_out.splitlines():
                if "1a86:55d3" in line or "CH34" in line:
                    parts = line.split()
                    if parts and self.is_usbipd_busid(parts[0]):
                        arm_busid = parts[0]
                        break

            if not arm_busid:
                self.log_to_terminal("⚠️ WARNING: No robot arm found via usbipd list.\n")
                return False

            self.ensure_arm_bus_shared(arm_busid)

            arm_attached_ok, attach_text = self.attach_usbipd_device_to_wsl(
                arm_busid,
                "Arm",
                attempts=3,
            )

            if not arm_attached_ok:
                short_attach_error = (
                    attach_text.splitlines()[-1]
                    if attach_text.splitlines()
                    else attach_text
                ).strip()
                self.log_to_terminal(
                    f"⚠️ Failed to attach Arm BUSID {arm_busid}: {short_attach_error}\n"
                )
                return False

            self.log_to_terminal(f"✨ Successfully attached Arm BUSID {arm_busid}!\n")

            port_match = self.find_wsl_serial_port()
            if not port_match:
                self.log_to_terminal(
                    "⚠️ Arm attached, but no ttyACM/ttyUSB serial port appeared.\n"
                )
                return False

            self.detected_port = port_match
            self.log_to_terminal(f"✨ Auto-detected Arm Port: {self.detected_port}\n")
            arm_ready = True

        except Exception as e:
            self.log_to_terminal(f"⚠️ Error attaching Arm: {e}\n")
            return False

        return arm_ready

    def stop_camera_bridge(self):
        processes = getattr(self, "camera_bridge_processes", {})
        stopped_any = False

        for role, proc in list(processes.items()):
            if proc is None:
                continue
            stopped_any = True
            token = getattr(self, "camera_bridge_tokens", {}).get(role)
            port = getattr(self, "camera_bridge_ports", {}).get(role)
            if token and port:
                try:
                    shutdown_url = (
                        f"http://127.0.0.1:{int(port)}/shutdown?"
                        + urllib.parse.urlencode({"token": token})
                    )
                    with urllib.request.urlopen(shutdown_url, timeout=1.0):
                        pass
                except Exception:
                    pass
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception:
                        pass

        self._scrub_camera_bridge_tokens()
        self.camera_bridge_processes.clear()
        self.camera_bridge_tokens.clear()
        self.camera_bridge_ports.clear()

        # Kill orphaned bridge child processes too. py.exe can leave python.exe children behind.
        try:
            ps_cmd = (
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.CommandLine -match 'camera_bridge_windows.py' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            pass

        if stopped_any:
            self._camera_bridge_released_at = time.monotonic()
            self.log_to_terminal(">> Windows Native Camera Service stopped.\n")

    def _redact_camera_tokens(self, text):
        """Remove live Bridge credentials from persisted or displayed text."""
        redacted = str(text)
        for token in getattr(self, "camera_bridge_tokens", {}).values():
            if token:
                redacted = redacted.replace(str(token), "REDACTED")
        return re.sub(
            r"([?&]token=)[^&\s\"']+",
            r"\1REDACTED",
            redacted,
            flags=re.IGNORECASE,
        )

    def _scrub_camera_bridge_tokens(self):
        """Scrub stopped Bridge credentials from config and launcher camera state."""
        for camera in getattr(self, "detected_cameras", []):
            for key in ("index", "video_index"):
                value = camera.get(key)
                if isinstance(value, str) and "token=" in value.lower():
                    camera[key] = self._redact_camera_tokens(value)

        try:
            if CONFIG_PATH.exists():
                content = CONFIG_PATH.read_text(encoding="utf-8")
                scrubbed = self._redact_camera_tokens(content)
                if scrubbed != content:
                    CONFIG_PATH.write_text(scrubbed, encoding="utf-8")
        except OSError:
            self.log_to_terminal(
                ">> WARNING: could not scrub stopped camera-service credentials "
                "from config.yaml.\n"
            )

    def _settle_windows_camera_preview_handoff(self):
        """Release a preview worker and briefly settle before native capture.

        The identification worker is intentionally separate from the bridge so
        a browser never has a live camera handle.  Media Foundation can still
        take a moment after a worker exits to relinquish a device, especially
        on the first enumerated camera.  This barrier is deliberately bounded
        and never treats an unverified stream as ready.
        """
        preview = getattr(self, "_supervisor_camera_preview_process", None)
        if self._process_is_live(preview):
            self.log_to_terminal(
                ">> Releasing Windows camera previews before native capture...\n"
            )
            self._stop_supervisor_camera_preview()

        released_at = getattr(
            self, "_supervisor_camera_preview_released_at", None
        )
        if released_at is not None:
            remaining = CAMERA_PREVIEW_RELEASE_SETTLE_SECONDS - (
                time.monotonic() - released_at
            )
            if remaining > 0:
                self.log_to_terminal(
                    ">> Waiting briefly for Windows camera preview handles to release...\n"
                )
                stop_event = getattr(self, "_startup_stop_event", None)
                if stop_event is not None:
                    stop_event.wait(remaining)
                else:
                    time.sleep(remaining)

        bridge_released_at = getattr(self, "_camera_bridge_released_at", None)
        if bridge_released_at is not None:
            bridge_remaining = CAMERA_BRIDGE_RELEASE_SETTLE_SECONDS - (
                time.monotonic() - bridge_released_at
            )
            if bridge_remaining > 0:
                stop_event = getattr(self, "_startup_stop_event", None)
                if stop_event is not None:
                    stop_event.wait(bridge_remaining)
                else:
                    time.sleep(bridge_remaining)

    def start_camera_bridges(self, role_indices):
        """Start one Windows-native camera service per selected camera role.

        Args:
            role_indices: List of (role_name, camera_index) tuples.

        Returns:
            dict[str, str]: role -> video_url for successfully started bridges.
        """
        import json
        import secrets
        import sys
        import time
        import urllib.request

        self.stop_camera_bridge()
        self._settle_windows_camera_preview_handoff()

        bridge_script = LAUNCHER_DIR / "camera_bridge_windows.py"
        bridge_width, bridge_height, bridge_fps, bridge_quality = (
            self.get_bridge_ui_settings()
        )

        self.camera_bridge_last_width = bridge_width
        self.camera_bridge_last_height = bridge_height
        self.camera_bridge_last_fps = bridge_fps
        self.camera_bridge_last_quality = bridge_quality

        base_port = 8766
        successful = {}

        for i, (role, camera_index) in enumerate(role_indices):
            stop_event = getattr(self, "_startup_stop_event", None)
            if stop_event is not None and stop_event.is_set():
                break
            port = base_port + i
            last_status = "not ready yet"
            started = False
            token = None
            video_url = None
            proc = None
            device_vidpid = self._saved_camera_vidpid_for_role(role)

            for attempt in range(CAMERA_BRIDGE_HANDOFF_MAX_ATTEMPTS):
                token = secrets.token_urlsafe(24)
                token_path = self.runtime_dir / (
                    f"camera_bridge_token_{port}_{uuid.uuid4().hex}.txt"
                )
                token_path.write_text(token, encoding="utf-8")
                try:
                    token_path.chmod(0o600)
                except OSError:
                    pass

                attempt_suffix = (
                    "" if attempt == 0 else f" (retry {attempt})"
                )
                self.log_to_terminal(
                    f"Starting bridge for '{role}' -> Windows camera index "
                    f"{camera_index} on port {port}{attempt_suffix}...\n"
                )

                cmd = [
                    sys.executable,
                    str(bridge_script),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--token-file",
                    str(token_path),
                    "--index",
                    str(camera_index),
                    "--width",
                    str(bridge_width),
                    "--height",
                    str(bridge_height),
                    "--fps",
                    str(bridge_fps),
                    "--capture-fps",
                    str(bridge_fps),
                    "--jpeg-quality",
                    str(bridge_quality),
                    "--backend",
                    "winrt" if device_vidpid else "msmf",
                ]
                if device_vidpid:
                    cmd.extend(["--device-vidpid", device_vidpid])
                if "wrist" in role:
                    cmd.extend(["--powerline-hz", "60"])
                try:
                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(ROOT_DIR),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                except Exception as e:
                    last_status = f"could not start bridge process: {e}"
                    try:
                        token_path.unlink()
                    except OSError:
                        pass
                    proc = None
                    break

                health_url = f"http://127.0.0.1:{port}/health?token={token}"
                video_url = f"http://127.0.0.1:{port}/video.mjpg?token={token}"
                deadline = time.time() + 10.0
                saw_health = False
                saw_frames = False

                while time.time() < deadline:
                    stop_event = getattr(self, "_startup_stop_event", None)
                    if stop_event is not None and stop_event.is_set():
                        last_status = "server start cancelled"
                        break
                    if proc.poll() is not None:
                        last_status = "bridge process exited early"
                        break

                    try:
                        with urllib.request.urlopen(health_url, timeout=0.5) as response:
                            body = response.read().decode("utf-8", "replace")
                        info = json.loads(body)
                        saw_health = True
                        frames = int(info.get("frames", 0) or 0)
                        saw_frames = saw_frames or frames > 0
                        if windows_camera_source_ready(info, bridge_fps):
                            started = True
                            break
                        # Include negotiated settings and the bridge's concrete
                        # open/read state even when no frame arrived yet.
                        last_status = format_windows_camera_health(info, bridge_fps)
                    except Exception as e:
                        last_status = f"{type(e).__name__}: {e}"

                    stop_event = getattr(self, "_startup_stop_event", None)
                    if stop_event is not None:
                        stop_event.wait(0.2)
                    else:
                        time.sleep(0.2)

                try:
                    token_path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass

                if started:
                    break

                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

                if saw_health and attempt + 1 < CAMERA_BRIDGE_HANDOFF_MAX_ATTEMPTS:
                    # A bridge can receive old buffered frames and then stop.
                    # Retry only when it never proves fresh, repeated delivery;
                    # measuring a full FPS window is deliberately not part of
                    # startup.
                    retry_reason = (
                        "no frames"
                        if not saw_frames
                        else "no active recent frames"
                    )
                    self.log_to_terminal(
                        f"  {retry_reason.capitalize()} from '{role}' after native "
                        "preview handoff; retrying once after a short Windows "
                        "camera settle.\n"
                    )
                    stop_event = getattr(self, "_startup_stop_event", None)
                    if stop_event is not None:
                        stop_event.wait(CAMERA_BRIDGE_HANDOFF_RETRY_DELAY_SECONDS)
                    else:
                        time.sleep(CAMERA_BRIDGE_HANDOFF_RETRY_DELAY_SECONDS)
                    continue
                break

            if started:
                self.camera_bridge_processes[role] = proc
                self.camera_bridge_tokens[role] = token
                self.camera_bridge_ports[role] = port
                successful[role] = video_url
                self.log_to_terminal(f"  Camera ready for '{role}' on port {port}.\n")
            else:
                self.log_to_terminal(
                    f"  FAILED bridge for '{role}' (index {camera_index}, port {port}): "
                    f"{self._redact_camera_tokens(last_status)}\n"
                )

        return successful

    def setup_physical_cameras(self, usbipd_out):
        """Attach selected cameras to WSL and discover OpenCV-usable devices."""
        if self._setting("no_cameras_mode"):
            self.detected_cameras = []
            self.log_to_terminal(
                ">> No Cameras Mode Active: Bypassing physical Camera connection.\n"
            )
            return True

        if hasattr(self, "camera_bridge_var") and self.camera_bridge_var.get():
            self.log_to_terminal(
                ">> Windows Native Camera Service Active: cameras remain on Windows.\n"
            )

            camera_buses = self.get_enabled_camera_buses(usbipd_out)
            if camera_buses:
                self.log_to_terminal(
                    ">> Preparing selected cameras for Windows-native capture...\n"
                )
                self.release_camera_buses_to_windows(camera_buses)

            if getattr(self, "camera_roles_prompted_before_attach", False):
                pending_roles = getattr(self, "pending_camera_roles", []) or []
                enabled_roles = [
                    item for item in pending_roles if item.get("role") != "disabled"
                ]
                if not enabled_roles:
                    self.abort_launch(
                        "❌ No enabled camera role was selected for Windows-native capture. Server launch aborted."
                    )
                    return False
                if getattr(self, "_browser_only", False):
                    try:
                        role_indices = [
                            (item.get("role", "workspace"), require_windows_index(item))
                            for item in enabled_roles
                        ]
                    except ValueError:
                        self.abort_launch(
                            "Browser camera roles are missing an explicit Windows camera "
                            "index. Scan and save camera roles again before launch."
                        )
                        return False
                else:
                    role_indices = [
                        (item.get("role", "workspace"), idx)
                        for idx, item in enumerate(pending_roles)
                        if item.get("role") != "disabled"
                    ]
            else:
                role_indices = [("workspace", 0)]

            urls = self.start_camera_bridges(role_indices)
            # Re-read bridge settings AFTER start for fresh values
            bridge_width = int(getattr(self, "camera_bridge_last_width", 640))
            bridge_height = int(getattr(self, "camera_bridge_last_height", 480))
            bridge_fps = int(getattr(self, "camera_bridge_last_fps", 30))
            expected_roles = {role for role, _index in role_indices}
            missing_roles = sorted(expected_roles.difference(urls))
            unexpected_roles = sorted(set(urls).difference(expected_roles))
            if unexpected_roles:
                self.stop_camera_bridge()
                missing_detail = (
                    f" Missing roles: {', '.join(missing_roles)}."
                    if missing_roles
                    else ""
                )
                unexpected_detail = (
                    f" Unexpected roles: {', '.join(unexpected_roles)}."
                    if unexpected_roles
                    else ""
                )
                self.abort_launch(
                    "❌ Windows-native camera startup was incomplete; all camera "
                    f"services were stopped.{missing_detail}{unexpected_detail} "
                    "Server launch aborted."
                )
                return False
            if not urls:
                # Failed bridges are terminated by start_camera_bridges and
                # never receive tracked process/token entries. Also run the
                # normal cleanup path when none of the selected roles worked.
                self.stop_camera_bridge()
                self.abort_launch(
                    f"❌ Windows-native cameras did not sustain {bridge_fps} FPS. Server launch aborted."
                )
                return False

            if missing_roles:
                # Isolate a failed role. The failed bridge has already been
                # terminated and removed; the remaining URLs are the sole
                # source for runtime config and dashboard camera state below.
                self.log_to_terminal(
                    "WARNING: Windows-native camera startup skipped failed roles: "
                    f"{', '.join(missing_roles)}. Continuing with ready roles: "
                    f"{', '.join(sorted(urls))}.\n"
                )

            self.detected_cameras = []
            for role, url in urls.items():
                self.detected_cameras.append(
                    {
                        "name": role,
                        "index": url,
                        "width": bridge_width,
                        "height": bridge_height,
                        "fps": bridge_fps,
                        "fourcc": "MJPG",
                        "warmup_s": 2,
                        "backend": "ANY",
                        "usb_name": "Windows Native Camera Service",
                    }
                )

            role_list = ", ".join(urls.keys())
            self.log_to_terminal(
                f"✨ Windows-native cameras ready: {role_list} "
                f"({bridge_width}x{bridge_height}@{bridge_fps}).\n"
            )
            return True

        # Retained for a future native-Linux launcher. Windows deliberately keeps
        # cameras outside WSL; USBIP remains in use for the robot serial device.
        self.log_to_terminal(">> Setting up Cameras...\n")

        try:
            camera_buses = self.get_enabled_camera_buses(usbipd_out)

            if not camera_buses:
                self.log_to_terminal("⚠️ WARNING: No cameras found via usbipd list.\n")
                return True

            selected_camera_buses = list(getattr(self, "last_camera_buses", []) or [])

            if getattr(self, "camera_roles_prompted_before_attach", False):
                camera_buses = [
                    bus for bus in camera_buses if bus in selected_camera_buses
                ]

            self.last_camera_buses = list(camera_buses)

            if not camera_buses:
                self.abort_launch(
                    "❌ No enabled cameras were selected. Server launch aborted. Enable at least one camera role."
                )
                return False

            self.ensure_camera_buses_shared(camera_buses)

            for bus in camera_buses:
                attached_ok, attach_text = self.attach_usbipd_device_to_wsl(
                    bus,
                    "Camera",
                    attempts=3,
                )

                if not attached_ok:
                    short_attach_error = (
                        attach_text.splitlines()[-1]
                        if attach_text.splitlines()
                        else attach_text
                    ).strip()
                    self.log_to_terminal(
                        f"⚠️ Failed to attach Camera BUSID {bus}: {short_attach_error}\n"
                    )

                    if self._setting("debug_logs") and attach_text:
                        self.log_to_terminal(
                            f"Debug attach output for Camera BUSID {bus}:\n{attach_text}\n"
                        )

            self.log_to_terminal(
                ">> Pausing for 5 seconds to let webcam hardware fully initialize...\n"
            )
            time.sleep(5)

            self.log_to_terminal(">> Unlocking Camera Permissions via Root...\n")
            subprocess.run(
                ["wsl", "-u", "root", "sh", "-c", "chmod 666 /dev/video*"],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

            self.detected_cameras = self.discover_wsl_cameras()

            if getattr(self, "camera_roles_prompted_before_attach", False):
                self.apply_pending_roles_to_discovered_cameras()

            if not self.detected_cameras:
                self.abort_launch(
                    "❌ Cameras were attached, but none could be opened by OpenCV in WSL. Server launch aborted. Try unplug/replug cameras or use No Cameras Mode."
                )
                return False

            self.log_to_terminal(
                ">> Camera configured: OpenCV-validated MJPG + V4L2 + 640x480.\n"
            )
            return True

        except Exception as e:
            self.log_to_terminal(f"⚠️ Error attaching Camera: {e}\n")
            return True

    def validate_cameras_before_launch(self):
        """Run final camera validation before starting the backend server."""
        if hasattr(self, "camera_bridge_var") and self.camera_bridge_var.get():
            return True

        if self.detected_cameras and not self._setting("no_cameras_mode"):
            if not self.final_validate_selected_cameras():
                self.abort_launch(
                    "❌ Selected cameras could not be reopened before launch. Server launch aborted. Try launching again or use No Cameras Mode."
                )
                return False

        return True

    def wsl_project_path(self):
        """Return ROOT_DIR as a WSL /mnt/... path."""
        return self._to_wsl_path(ROOT_DIR)

    def calibration_missing(self):
        """Return True when no usable LeRobot calibration JSON file exists."""
        if self._setting("dummy_mode"):
            return False

        check_cmd = (
            "if find ~/.cache/huggingface/lerobot/calibration "
            "-type f -name '*.json' 2>/dev/null | head -1 | grep -q .; then "
            "echo CALIBRATION_OK; "
            "else echo NEEDS_CALIBRATION; fi"
        )

        try:
            res = subprocess.run(
                ["wsl", "--", "bash", "-lc", check_cmd],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

            out = (res.stdout or "") + (res.stderr or "")
            return "NEEDS_CALIBRATION" in out

        except Exception as e:
            self.log_to_terminal(
                f"WARNING: Could not check robot calibration state: {e}\n"
            )
            # Safer to require calibration than to let backend crash on input().
            return True

    def open_calibration_terminal(self):
        """Open an interactive terminal so LeRobot calibration input() can work."""
        RUNTIME_DIR.mkdir(exist_ok=True)

        wsl_path = self.wsl_project_path()
        bat_path = RUNTIME_DIR / "run_first_time_calibration.bat"

        bat_lines = [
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
            "echo Then close this window and click LAUNCH SERVER again.",
            "echo.",
            f"wsl -- bash -lc \"cd '{wsl_path}' && source {WSL_VENV_PATH}/bin/activate && PY_SITE=$(python3 -c 'import site; print(site.getsitepackages()[0])') && export LD_LIBRARY_PATH=$PY_SITE/cmeel.prefix/lib:$LD_LIBRARY_PATH && telerobot --config config.yaml --calibrate-only\"",
            "echo.",
            "echo Calibration command ended.",
            "echo Shutting down WSL to release USB devices and ports...",
            "wsl --shutdown",
            "echo.",
            "echo WSL shutdown complete.",
            "echo You may close this window and click LAUNCH SERVER again.",
        ]

        bat_path.write_text(
            "\r\n".join(bat_lines) + "\r\n", encoding="ascii", errors="replace"
        )

        subprocess.Popen(
            ["cmd.exe", "/c", str(bat_path)],
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )

    def handle_first_time_calibration_if_needed(self):
        """Launch interactive calibration if needed. Return True if normal launch should stop."""
        if not self.calibration_missing():
            return False

        self.log_to_terminal(
            "\n⚠️ First-time robot calibration is required.\n"
            "   A calibration terminal window will open.\n"
            "   Follow the instructions there.\n"
            "   After it finishes, WSL will shut down automatically.\n"
            "   Then click LAUNCH SERVER again.\n"
        )

        self.open_calibration_terminal()
        self.abort_launch(
            "⚠️ Calibration required. Complete calibration in the opened terminal, then launch again."
        )
        return True

    def firewall_rule_exists(self, rule_name):
        """Return True if a Windows firewall rule exists."""
        try:
            res = subprocess.run(
                [
                    "netsh",
                    "advfirewall",
                    "firewall",
                    "show",
                    "rule",
                    f"name={rule_name}",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            # Get-NetFirewallRule can hide local-store rules from a normal
            # (non-admin) launcher. netsh reports them without elevation and
            # returns a non-zero status when no matching rule exists.
            return res.returncode == 0
        except Exception:
            return False

    def warn_if_firewall_rules_missing(self):
        """Warn if required TeLeRobot firewall rules are missing."""
        missing = []
        for rule_name, port in [
            ("TeLeRobot 8765", 8765),
            ("TeLeRobot 8080", 8080),
            ("TeLeRobot Dashboard 8770", 8770),
        ]:
            if not self.firewall_rule_exists(rule_name):
                missing.append(str(port))

        if missing:
            self.log_to_terminal(
                "⚠️ Windows firewall rule missing for port(s): "
                + ", ".join(missing)
                + ". Run Setup_TeLeRobot.bat again or add the firewall rules manually.\n"
            )

    def handle_calibration_menu(self, selection):
        """Handle calibration dropdown selection."""
        if selection == "Delete Calibration":
            self.delete_calibration_files()
        elif selection == "Export Calibration":
            self.export_calibration_files()
        elif selection == "Import Calibration":
            self.import_calibration_files()

        if hasattr(self, "calibration_menu"):
            self.calibration_menu.set("Select action")

    def delete_calibration_files(self):
        """Delete LeRobot calibration files so calibration can be rerun."""
        from tkinter import messagebox

        if self.server_process is not None:
            messagebox.showwarning(
                "Server running",
                "Stop the server with E-STOP before deleting calibration files.",
            )
            return

        confirmed = messagebox.askyesno(
            "Delete calibration?",
            "Delete existing LeRobot robot calibration files?\n\n"
            "The next launch will require first-time calibration again.",
        )

        if not confirmed:
            return

        try:
            res = subprocess.run(
                [
                    "wsl",
                    "--",
                    "bash",
                    "-lc",
                    "rm -rf ~/.cache/huggingface/lerobot/calibration && "
                    "mkdir -p ~/.cache/huggingface/lerobot/calibration && "
                    "echo CALIBRATION_DELETED",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

            output = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()

            if res.returncode == 0 and "CALIBRATION_DELETED" in output:
                self.log_to_terminal(
                    "✅ Calibration files deleted. WSL will shut down now.\n"
                )
                subprocess.run(
                    ["wsl", "--shutdown"], creationflags=subprocess.CREATE_NO_WINDOW
                )
                self.log_to_terminal(
                    "✅ WSL shutdown complete. Next launch will trigger calibration.\n"
                )
            else:
                self.log_to_terminal(
                    f"❌ Failed to delete calibration files: {output}\n"
                )

        except Exception as e:
            self.log_to_terminal(f"❌ Failed to delete calibration files: {e}\n")

    def export_calibration_files(self):
        """Export LeRobot calibration folder to the Windows Desktop."""
        from tkinter import messagebox

        try:
            desktop_win = Path.home() / "Desktop"
            export_win = desktop_win / "telerobot_calibration_backup"
            export_wsl = self._to_wsl_path(export_win)

            cmd = (
                f"rm -rf '{export_wsl}' && "
                "if [ -d ~/.cache/huggingface/lerobot/calibration ] && "
                '[ -n "$(find ~/.cache/huggingface/lerobot/calibration -type f 2>/dev/null | head -1)" ]; then '
                f"cp -r ~/.cache/huggingface/lerobot/calibration '{export_wsl}' && "
                "echo CALIBRATION_EXPORTED; "
                "else echo NO_CALIBRATION; fi"
            )

            res = subprocess.run(
                ["wsl", "--", "bash", "-lc", cmd],
                capture_output=True,
                text=True,
                timeout=20,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

            output = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()

            if "CALIBRATION_EXPORTED" in output:
                messagebox.showinfo(
                    "Export complete",
                    f"Calibration exported to Desktop:\n{export_win}",
                )
                self.log_to_terminal("Calibration exported to Desktop.\n")
            elif "NO_CALIBRATION" in output:
                messagebox.showwarning(
                    "No calibration found",
                    "No calibration files were found to export.",
                )
                self.log_to_terminal("WARNING: No calibration files found to export.\n")
            else:
                messagebox.showerror("Export failed", output or "Unknown export error.")
                self.log_to_terminal(f"Calibration export failed: {output}\n")

        except Exception as e:
            messagebox.showerror("Export failed", str(e))
            self.log_to_terminal(f"Calibration export failed: {e}\n")

    def import_calibration_files(self):
        """Import a calibration folder from Windows into WSL.

        Accepted selections:
        - telerobot_calibration_backup
        - telerobot_calibration_backup/calibration
        - telerobot_calibration_backup/calibration/robots
        - telerobot_calibration_backup/calibration/robots/<robot_id>
        """
        from tkinter import filedialog, messagebox

        if self.server_process is not None:
            messagebox.showwarning(
                "Server running",
                "Stop the server with E-STOP before importing calibration files.",
            )
            return

        selected = filedialog.askdirectory(
            title="Select calibration backup, calibration, robots, or robot folder"
        )

        if not selected:
            self.log_to_terminal("Calibration import cancelled: no folder selected.\n")
            return

        selected_path = Path(selected)
        self.log_to_terminal(f"Import calibration selected: {selected_path}\n")

        if not selected_path.exists() or not selected_path.is_dir():
            messagebox.showerror(
                "Invalid folder",
                f"Selected folder does not exist:\n{selected_path}",
            )
            self.log_to_terminal(
                f"Calibration import failed: folder does not exist: {selected_path}\n"
            )
            return

        # Decide what the selected folder represents.
        #
        # Final WSL target should be:
        # ~/.cache/huggingface/lerobot/calibration
        #
        # Normal expected structure:
        # calibration/
        #   robots/
        #     so_follower/
        #       *.json or calibration files
        mode = None
        source_path = None
        robot_folder_name = None

        if (selected_path / "calibration").is_dir():
            # User selected telerobot_calibration_backup.
            mode = "calibration_root"
            source_path = selected_path / "calibration"

        elif selected_path.name.lower() == "calibration":
            # User selected the calibration folder itself.
            mode = "calibration_root"
            source_path = selected_path

        elif selected_path.name.lower() == "robots":
            # User selected calibration/robots.
            mode = "robots_folder"
            source_path = selected_path

        elif (selected_path / "robots").is_dir():
            # User selected a folder that itself is a calibration folder.
            mode = "calibration_root"
            source_path = selected_path

        else:
            # User may have selected calibration/robots/<robot_id>, e.g. so_follower.
            parent = selected_path.parent
            if parent.name.lower() == "robots":
                mode = "single_robot_folder"
                source_path = selected_path
                robot_folder_name = selected_path.name

        if mode is None or source_path is None:
            messagebox.showerror(
                "Invalid folder",
                "Selected folder does not look like a LeRobot calibration backup.\n\n"
                "Please select one of:\n"
                "- telerobot_calibration_backup\n"
                "- calibration\n"
                "- robots\n"
                "- a robot folder inside robots, such as so_follower",
            )
            self.log_to_terminal(
                f"Calibration import failed: invalid folder structure: {selected_path}\n"
            )
            return

        source_wsl = self._to_wsl_path(source_path)
        self.log_to_terminal(f"Calibration import source mode: {mode}\n")
        self.log_to_terminal(f"Calibration import source: {source_path}\n")
        self.log_to_terminal(f"Calibration import WSL source: {source_wsl}\n")

        try:
            if mode == "calibration_root":
                cmd = (
                    "set -e; "
                    "mkdir -p ~/.cache/huggingface/lerobot; "
                    "rm -rf ~/.cache/huggingface/lerobot/calibration; "
                    f"cp -r '{source_wsl}' ~/.cache/huggingface/lerobot/calibration; "
                    "echo CALIBRATION_IMPORTED"
                )

            elif mode == "robots_folder":
                cmd = (
                    "set -e; "
                    "mkdir -p ~/.cache/huggingface/lerobot/calibration; "
                    "rm -rf ~/.cache/huggingface/lerobot/calibration/robots; "
                    f"cp -r '{source_wsl}' ~/.cache/huggingface/lerobot/calibration/robots; "
                    "echo CALIBRATION_IMPORTED"
                )

            elif mode == "single_robot_folder":
                robot_folder_name_safe = robot_folder_name.replace("'", "'\"'\"'")
                cmd = (
                    "set -e; "
                    "mkdir -p ~/.cache/huggingface/lerobot/calibration/robots; "
                    f"rm -rf ~/.cache/huggingface/lerobot/calibration/robots/'{robot_folder_name_safe}'; "
                    f"cp -r '{source_wsl}' ~/.cache/huggingface/lerobot/calibration/robots/'{robot_folder_name_safe}'; "
                    "echo CALIBRATION_IMPORTED"
                )

            else:
                raise RuntimeError(f"Unknown calibration import mode: {mode}")

            self.log_to_terminal("Importing calibration into WSL...\n")

            res = subprocess.run(
                ["wsl", "--", "bash", "-lc", cmd],
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

            output = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()

            if res.returncode == 0 and "CALIBRATION_IMPORTED" in output:
                messagebox.showinfo(
                    "Import complete", "Calibration imported successfully."
                )
                self.log_to_terminal(
                    "Calibration imported successfully. WSL will shut down now.\n"
                )
                subprocess.run(
                    ["wsl", "--shutdown"], creationflags=subprocess.CREATE_NO_WINDOW
                )
                self.log_to_terminal("WSL shutdown complete.\n")
            else:
                messagebox.showerror("Import failed", output or "Unknown import error.")
                self.log_to_terminal(f"Calibration import failed: {output}\n")

        except Exception as e:
            messagebox.showerror("Import failed", str(e))
            self.log_to_terminal(
                f"Calibration import failed: {type(e).__name__}: {e}\n"
            )

    def start_backend_server(self):
        """Start the WSL telerobot backend process."""
        wsl_path = (
            str(ROOT_DIR)
            .replace("\\", "/")
            .replace("C:", "/mnt/c")
            .replace("c:", "/mnt/c")
        )
        dummy_flag = "--dummy" if self._setting("dummy_mode") else ""
        debug_flag = "1" if self._setting("debug_logs") else "0"
        mock_camera_flag = "1" if self._setting("no_cameras_mode") else "0"
        inference_only_flag = "1" if self._policy_start_after_backend else "0"

        self._backend_session_id = uuid.uuid4().hex
        self._action_secret = secrets.token_urlsafe(32)
        self._action_secret_path = self.runtime_dir / (
            f"action_secret_{self._backend_session_id}.txt"
        )
        self._action_secret_path.write_text(self._action_secret, encoding="utf-8")
        try:
            self._action_secret_path.chmod(0o600)
        except OSError:
            pass
        wsl_action_secret_path = self._to_wsl_path(str(self._action_secret_path))

        cmd = (
            f"wsl -- bash -c \"cd '{wsl_path}' && export PYTHONUNBUFFERED=1 && "
            f"export TELEROBOT_DEBUG={debug_flag} && export TELEROBOT_MOCK_CAMERAS={mock_camera_flag} && "
            f"export TELEROBOT_INFERENCE_ONLY={inference_only_flag} && "
            f"source {WSL_VENV_PATH}/bin/activate && PY_SITE=$(python3 -c 'import site; print(site.getsitepackages()[0])') && export LD_LIBRARY_PATH=$PY_SITE/cmeel.prefix/lib:$LD_LIBRARY_PATH && "
            f"export TELEROBOT_PORT={self.detected_port} && "
            f"export TELEROBOT_ACTION_SECRET_FILE='{wsl_action_secret_path}' && "
            f'{WSL_VENV_PATH}/bin/python -u -m telerobot.cli {dummy_flag}"'
        )

        try:
            self.server_process = subprocess.Popen(
                cmd,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            self._clear_action_secret()
            self._backend_session_id = None
            raise

        self._startup_in_progress = False

        self._show_server_running_controls()

        # The real server process now keeps WSL alive; stop the temporary USB attach keepalive.
        self.stop_wsl_keepalive()

        self._start_webxr_log_mirror(self._action_secret)

        threading.Thread(
            target=self.read_process_output, args=(self.server_process,), daemon=True
        ).start()

    def launch_server(self, *, recording_target_confirmed=False):
        if not recording_target_confirmed and not self.confirm_recording_dataset_target():
            self._camera_profile_relaunching = False
            self._refresh_camera_profile_controls()
            return

        self._backend_launch_camera_profile = self._selected_camera_profile()
        self.begin_launch()
        self._refresh_camera_profile_controls()

        if self._cancel_startup_if_requested():
            return False

        usbipd_out = self.scan_windows_usb_devices()
        if self._cancel_startup_if_requested():
            return False
        if not self.prepare_camera_role_selection(usbipd_out):
            self.abort_launch(
                "Camera roles must be assigned in the Web Dashboard before "
                "launching the server."
            )
            return False

        if self._cancel_startup_if_requested():
            return False

        # Start WSL after camera role selection and keep it alive during USB attach.
        self.keep_wsl_alive_for_usbipd()
        if self._cancel_startup_if_requested():
            return False

        if not self.setup_robot_arm(usbipd_out):
            if self._cancel_startup_if_requested():
                return False
            self.abort_launch(
                "❌ Robot arm was not attached or no ttyACM/ttyUSB port was detected. Server launch aborted."
            )
            return

        if self._cancel_startup_if_requested():
            return False

        if not self.setup_physical_cameras(usbipd_out):
            if self._cancel_startup_if_requested():
                return False
            return

        if self._cancel_startup_if_requested():
            return False

        if not self.validate_cameras_before_launch():
            if self._cancel_startup_if_requested():
                return False
            return

        if self._cancel_startup_if_requested():
            return False

        if not self._setting("no_cameras_mode") and not self.detected_cameras:
            self.abort_launch(
                "No usable camera was detected. Connect a camera and try again, "
                "or enable No Cameras Mode if you want to run without cameras."
            )
            return

        self.write_runtime_settings(quiet=True)
        self.save_config()

        if self._cancel_startup_if_requested():
            return False

        if self.handle_first_time_calibration_if_needed():
            return

        if self._cancel_startup_if_requested():
            return False

        try:
            self.start_backend_server()
        except Exception as exc:
            try:
                self.stop_camera_bridge()
            except Exception:
                pass
            self.abort_launch(f"Backend failed to start: {type(exc).__name__}: {exc}")
            return False

        return True

    def _validate_browser_recording_target(self, decision):
        """Validate a browser recording choice without committing launcher state."""
        self._browser_recording_start_error = "recording_target_confirmation_required"
        if not isinstance(decision, dict):
            return False
        requested = self._setting("dataset_name").strip()
        if not requested or recording_dataset_dirname(requested) != requested:
            self._browser_recording_start_error = "invalid_dataset_name"
            return False
        repo_id = self._setting("repository_id").strip()
        root = recording_dataset_root(CONFIG_PATH, repo_id, requested)
        exists = root.exists()
        info_path = root / "meta" / "info.json"
        requires_fresh = bool(getattr(self, "_camera_profile_requires_new_dataset", False))
        mode = decision.get("recording_mode")

        if mode == "resume":
            if not exists or not info_path.is_file() or requires_fresh:
                self._browser_recording_start_error = (
                    "recording_resume_unavailable"
                )
                return False
            return True

        if mode != "new":
            return False
        new_name = decision.get("new_dataset_name", "").strip()
        if not new_name or recording_dataset_dirname(new_name) != new_name:
            self._browser_recording_start_error = "invalid_dataset_name"
            return False
        new_root = recording_dataset_root(CONFIG_PATH, repo_id, new_name)
        if new_root.exists():
            self._browser_recording_start_error = "dataset_already_exists"
            return False
        return True

    def _prepare_browser_recording_target(self, decision):
        """Commit a previously validated browser recording choice at launch time."""
        if not self._validate_browser_recording_target(decision):
            return False
        mode = decision.get("recording_mode")
        requested = self._setting("dataset_name").strip()
        if mode == "resume":
            self.log_to_terminal(f"Dataset recording will resume: {requested}\n")
            return True

        new_name = decision["new_dataset_name"].strip()
        self._set_launcher_settings(dataset_name=new_name)
        self._camera_profile_requires_new_dataset = False
        self.log_to_terminal(f"New dataset selected: {new_name}\n")
        return True

    def _browser_recording_target(self):
        """Describe the next recording launch without mutating files or configuration."""
        if not self._setting("recording_enabled"):
            return {"enabled": False, "decision": "not_required"}
        requested = self._setting("dataset_name").strip()
        if not requested or recording_dataset_dirname(requested) != requested:
            return {"enabled": True, "decision": "invalid_name"}
        try:
            repository_id = self._setting("repository_id").strip()
            root = recording_dataset_root(CONFIG_PATH, repository_id, requested)
            exists = root.exists()
            valid_dataset = (root / "meta" / "info.json").is_file()
        except OSError:
            return {"enabled": True, "decision": "unavailable"}
        if not exists:
            return {"enabled": True, "decision": "new", "dataset_name": requested}
        if not valid_dataset:
            return {"enabled": True, "decision": "unavailable", "dataset_name": requested}
        if getattr(self, "_camera_profile_requires_new_dataset", False):
            return {
                "enabled": True,
                "decision": "new_required",
                "dataset_name": requested,
                "suggested_new_name": next_available_recording_name(
                    CONFIG_PATH, repository_id, requested
                ),
            }
        return {
            "enabled": True,
            "decision": "resume_or_new",
            "dataset_name": requested,
            "suggested_new_name": next_available_recording_name(
                CONFIG_PATH, repository_id, requested
            ),
        }

    def confirm_recording_dataset_target(self):
        """Confirm resume or choose a fresh name before hardware setup begins."""
        if not self._setting("recording_enabled"):
            return True

        from tkinter import messagebox

        requested = self._setting("dataset_name").strip()
        if not requested:
            messagebox.showerror(
                "Dataset name required",
                "Enter a name before starting the server with recording enabled.",
            )
            return False

        safe_name = recording_dataset_dirname(requested)
        if safe_name != requested:
            self._set_launcher_settings(dataset_name=safe_name)
            self.log_to_terminal(f"Dataset name normalized to: {safe_name}\n")

        repo_id = self._setting("repository_id")
        root = recording_dataset_root(CONFIG_PATH, repo_id, safe_name)
        if not root.exists():
            self._camera_profile_requires_new_dataset = False
            return True

        info_path = root / "meta" / "info.json"
        if not info_path.is_file():
            try:
                occupied = any(root.iterdir())
            except OSError as exc:
                messagebox.showerror("Dataset unavailable", str(exc))
                return False
            if occupied:
                messagebox.showerror(
                    "Dataset folder unavailable",
                    f"The folder already contains files but is not a valid dataset:\n{root}\n\n"
                    "Choose another dataset name.",
                )
                return False
            self._camera_profile_requires_new_dataset = False
            return True

        if getattr(self, "_camera_profile_requires_new_dataset", False):
            messagebox.showwarning(
                "New dataset required",
                f"The camera profile changed, so '{safe_name}' cannot be resumed.\n\n"
                "Choose a name for a new dataset, or cancel and disable recording.",
            )
            choice = False
        else:
            choice = messagebox.askyesnocancel(
                "Dataset already exists",
                f"A dataset named '{safe_name}' already exists.\n\n"
                "Yes: resume recording into it\n"
                "No: choose a name for a new dataset\n"
                "Cancel: do not start the server",
                default="cancel",
            )
        if choice is None:
            return False
        if choice:
            self.log_to_terminal(f"Dataset recording will resume: {safe_name}\n")
            return True

        suggestion = next_available_recording_name(CONFIG_PATH, repo_id, safe_name)
        requested_new = self._ask_new_dataset_name(suggestion)
        if requested_new is None:
            return False
        requested_new = requested_new.strip()
        if not requested_new:
            messagebox.showerror(
                "Dataset name required", "Enter a non-empty dataset name."
            )
            return False
        new_name = recording_dataset_dirname(requested_new)
        new_root = recording_dataset_root(CONFIG_PATH, repo_id, new_name)
        if new_root.exists():
            messagebox.showerror(
                "Dataset already exists",
                f"A dataset named '{new_name}' already exists. Choose another name.",
            )
            return False
        self._set_launcher_settings(dataset_name=new_name)
        self._camera_profile_requires_new_dataset = False
        self.log_to_terminal(f"New dataset selected: {new_name}\n")
        return True

    def _ask_new_dataset_name(self, suggestion):
        """Show a readable launcher-styled dataset-name prompt."""
        result = {"value": None}
        dialog = ctk.CTkToplevel(self)
        dialog.title("New Dataset")
        dialog.geometry("560x220")
        dialog.minsize(520, 200)
        dialog.transient(self)
        dialog.grab_set()
        ctk.CTkLabel(
            dialog,
            text="Enter a name for the new dataset:",
            font=("", 16, "bold"),
        ).pack(anchor="w", padx=24, pady=(24, 10))
        entry = ctk.CTkEntry(dialog, width=500, height=38)
        entry.pack(fill="x", padx=24)
        entry.insert(0, suggestion)
        entry.select_range(0, "end")
        entry.focus_set()
        buttons = ctk.CTkFrame(dialog, fg_color="transparent")
        buttons.pack(fill="x", padx=24, pady=22)

        def finish(value=None):
            result["value"] = value
            dialog.destroy()

        ctk.CTkButton(
            buttons, text="Cancel", width=110, command=finish
        ).pack(side="right", padx=(8, 0))
        ctk.CTkButton(
            buttons,
            text="Create Dataset",
            width=150,
            command=lambda: finish(entry.get()),
        ).pack(side="right")
        dialog.bind("<Return>", lambda _event: finish(entry.get()))
        dialog.bind("<Escape>", lambda _event: finish())
        dialog.protocol("WM_DELETE_WINDOW", finish)
        self.wait_window(dialog)
        return result["value"]

    def _safe_shutdown_stage(self, errors, label, callback):
        """Run one cleanup stage without allowing it to skip later stages."""
        try:
            return callback()
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}: {exc}")
            return None

    def _run_shutdown_command(self, args, timeout):
        return subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def _shutdown_worker(self, process, errors, shutdown_generation):
        if process is not None and getattr(process, "pid", None):
            self._safe_shutdown_stage(
                errors,
                "Windows backend process tree",
                lambda: self._run_shutdown_command(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    5,
                ),
            )

        self._safe_shutdown_stage(
            errors,
            "WSL backend kill",
            lambda: self._run_shutdown_command(
                ["wsl", "--", "bash", "-lc", "pkill -9 -f '[t]elerobot' || true"],
                8,
            ),
        )
        self._safe_shutdown_stage(
            errors, "AI helper process stop", self._terminate_all_ai_processes
        )
        result = self._safe_shutdown_stage(
            errors,
            "WSL shutdown",
            lambda: self._run_shutdown_command(
                ["wsl", "--shutdown"],
                20,
            ),
        )
        if result is not None and result.returncode != 0:
            errors.append(f"WSL shutdown: exit {result.returncode}")
        exit_code = None
        if process is not None:
            try:
                exit_code = process.poll()
            except Exception:
                pass

        self._queue_supervisor_event(
            {
                "type": "shutdown_finished",
                "generation": shutdown_generation,
                "errors": tuple(errors),
                "had_process": process is not None,
                "exit_code": exit_code,
            }
        )

    def _finish_supervisor_shutdown(self, event):
        """Apply only the current shutdown worker's completion."""
        if (
            not self._shutdown_in_progress
            or event["generation"] != self._supervisor_shutdown_generation
        ):
            return
        if event["had_process"]:
            self._supervisor_last_exit_code = event["exit_code"]
        self._finish_shutdown(list(event["errors"]))

    def _finish_shutdown(self, errors):
        self._shutdown_in_progress = False
        self._supervisor_server_stopped_at = self._supervisor_timestamp()
        self._supervisor_last_error_code = (
            "shutdown_incomplete" if errors else None
        )
        camera_restart_pending = getattr(
            self, "_camera_profile_restart_pending", False
        )
        self._camera_profile_restart_pending = False
        if errors:
            message = (
                ">> WARNING: shutdown was not fully confirmed: "
                + "; ".join(errors)
                + "\n"
            )
        else:
            message = ">> Backend, Windows camera service, and WSL shutdown confirmed.\n"
        self._safe_shutdown_stage(
            errors, "shutdown status log", lambda: self.log_to_terminal(message)
        )

        if getattr(self, "_restart_after_shutdown", False):
            self._restart_after_shutdown = False
            self._stop_supervisor_web_ui()
            self._restart_launcher_process()
            return
        if self._close_after_shutdown:
            self._camera_profile_relaunching = False
            self._stop_supervisor_web_ui()
            self._safe_shutdown_stage(
                errors, "launcher destroy", self._destroy_launcher_root
            )
            return
        if camera_restart_pending and not errors:
            self._camera_profile_relaunching = True
            self._refresh_camera_profile_controls()
            self.after(0, self._launch_after_camera_profile_restart)
            return
        if camera_restart_pending:
            self._camera_profile_relaunching = False
            self._safe_shutdown_stage(
                errors,
                "camera profile restart failure log",
                lambda: self.log_to_terminal(
                    ">> Camera profile restart cancelled because shutdown was not "
                    "fully confirmed. The selection remains for a manual next launch.\n"
                ),
            )
        self._safe_shutdown_stage(
            errors, "server controls restore", self._show_server_idle_controls
        )
        self._refresh_camera_profile_controls()

    def _launch_after_camera_profile_restart(self):
        """Run exactly one ordinary launch after a confirmed clean shutdown."""
        self.launch_server()
        if not self._camera_server_running():
            self._camera_profile_relaunching = False
            self._refresh_camera_profile_controls()

    def _request_shutdown(self, close_after=False):
        with self._ai_process_lock:
            self._close_after_shutdown = self._close_after_shutdown or close_after
            if self._shutdown_in_progress:
                return
            self._shutdown_in_progress = True
            self._supervisor_shutdown_generation += 1
            shutdown_generation = self._supervisor_shutdown_generation
        self._startup_in_progress = False
        stop_event = getattr(self, "_startup_stop_event", None)
        if stop_event is not None:
            stop_event.clear()
        errors = []
        process = self.server_process
        self._cancel_pending_policy_launch()

        with self._ai_process_lock:
            self._train_stop_requested = True
            self._train_run_id = None
            if getattr(self, "_train_process", None) == "starting":
                self._train_process = None
        self._safe_shutdown_stage(errors, "action secret cleanup", self._clear_action_secret)
        self._backend_session_id = None
        self._supervisor_backend_ready = False
        self._policy_start_after_pose = False
        self._policy_return_pose_after_stop = False
        self.server_process = None
        self.after(0, self._update_policy_server_button_visibility)
        if process is not None:
            self._safe_shutdown_stage(errors, "immediate backend kill", process.kill)
        self._safe_shutdown_stage(errors, "WSL keepalive stop", self.stop_wsl_keepalive)
        self._safe_shutdown_stage(
            errors, "Windows camera service stop", self.stop_camera_bridge
        )
        self._safe_shutdown_stage(
            errors, "server controls disable", self._show_server_stopping_controls
        )
        self.after(0, self._refresh_camera_profile_controls)

        worker = threading.Thread(
            target=self._shutdown_worker,
            args=(process, errors, shutdown_generation),
            daemon=False,
        )
        try:
            worker.start()
        except Exception:
            self._shutdown_worker(process, errors, shutdown_generation)

    def stop_server(self):
        self.log_to_terminal("\n>> Stopping Server immediately...\n")
        startup_only = self._startup_transition_active() and not self._camera_server_running()
        if startup_only:
            stop_event = getattr(self, "_startup_stop_event", None)
            if stop_event is not None:
                stop_event.set()
            # The synchronous launch path will observe the latch at its next
            # safe boundary and run the regular cleanup itself.  Do not clear
            # the latch by starting a second shutdown here.
            return
        self._request_shutdown(close_after=False)

    def on_closing(self):
        self._request_shutdown(close_after=True)


def _run_browser_supervisor_loop(
    app, *, tick_seconds=0.2, sleep_seconds=0.02, max_tk_events=20
):
    """Run browser supervision without letting Tk timers starve commands."""
    next_cycle_at = time.monotonic()
    while True:
        now = time.monotonic()
        if now >= next_cycle_at:
            app._run_supervisor_cycle()
            next_cycle_at = now + tick_seconds
        if getattr(app, "_root_destroy_expected", False) is True:
            return
        try:
            for _ in range(max_tk_events):
                if not app.tk.dooneevent(_TK_DONT_WAIT):
                    break
        except tkinter.TclError:
            if getattr(app, "_root_destroy_expected", False) is True:
                return
            raise
        time.sleep(sleep_seconds)


def run_launcher(argv=None):
    """Acquire the process guard before any launcher window is constructed."""
    global _launcher_instance_guard
    args = list(sys.argv[1:] if argv is None else argv)
    handoff_args = [
        item.removeprefix("--dashboard-handoff=")
        for item in args
        if item.startswith("--dashboard-handoff=")
    ]
    handoff_id = handoff_args[0] if len(handoff_args) == 1 else None
    handoff_token = consume_restart_handoff(RUNTIME_DIR, handoff_id)
    _launcher_instance_guard = acquire_launcher_instance()
    if _launcher_instance_guard is None:
        _show_existing_launcher_message()
        return 2
    try:
        browser_only = "--browser-only" in args
        app = TelerobotLauncher(
            browser_only=browser_only, supervisor_command_token=handoff_token
        )
        if browser_only:
            app.withdraw()
            # Only a regular browser-only launch opens a page.  A successful
            # restart handoff retains the original tab and it reconnects as
            # soon as the successor has rebound port 8770.
            if handoff_token is None:
                app.open_web_dashboard()
            _run_browser_supervisor_loop(app)
        else:
            app.mainloop()
    finally:
        _release_launcher_instance_guard()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_launcher())

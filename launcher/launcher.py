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
import math
import secrets
import shlex
import uuid
from collections import defaultdict
from pathlib import Path
from tkinter import filedialog
from camera_prompt import prompt_camera_assignment_window
from usb import (
    ensure_usbipd_buses_shared,
    attach_usbipd_device_to_wsl,
    find_wsl_serial_port,
    release_usbipd_devices_to_windows,
)
from log_filters import should_hide_log_line
from camera_candidates import (
    clean_camera_friendly_name,
    build_windows_camera_candidates,
)
from config_writer import (
    save_launcher_config,
    camera_config_index,
    next_available_recording_name,
    recording_dataset_dirname,
    recording_dataset_root,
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
WSL_VENV_PATH = "/home/pavlo/telerobot-venv-0.6"
GRIPPER_JOINT_ORDER = (
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
)
DEFAULT_BRIDGE_RESOLUTION = "640x480"
BRIDGE_RESOLUTIONS = ("640x480", "960x720", "1280x960")
TRAINING_POLICIES = {
    "ACT (Recommended)": {"type": "act", "batch_size": 8},
    "Diffusion": {"type": "diffusion", "batch_size": 2},
}
TRAINING_BATCH_SIZES = ("2", "4", "8", "16", "32")
TRAINING_PRESETS = {
    "Quick Test: 200 steps": 200,
    "Short Run: 5,000 steps": 5_000,
    "Full Training: 50,000 steps": 50_000,
    "Extended Training: 100,000 steps": 100_000,
}
MANUAL_STEP_PROPOSAL_TTL_SECONDS = 120.0
MANUAL_STEP_SEQUENCE_TTL_SECONDS = 30.0


def manual_step_proposal_is_fresh(prepared_at, now=None):
    """Return whether a UI proposal is still recent enough to review."""
    current = time.monotonic() if now is None else now
    return current - prepared_at <= MANUAL_STEP_PROPOSAL_TTL_SECONDS


def summarize_motion_audit(report):
    """Build a concise user-facing summary from a motion audit report."""
    dataset = report.get("dataset", {})
    flagged_by_reason = defaultdict(list)
    informational_counts = defaultdict(int)
    for episode in report.get("episodes", []):
        episode_index = episode.get("episode")
        for flag in episode.get("flags", []):
            flagged_by_reason[flag].append(episode_index)
        for flag in episode.get("informational_flags", []):
            informational_counts[flag] += 1

    flagged = report.get("episodes_requiring_review", [])
    lines = [
        "Motion Quality Audit: COMPLETE",
        f"   Episodes: {dataset.get('episodes', '?')}   Frames: {dataset.get('frames', '?')}",
        f"   Finite failures: {report.get('finite_failures', '?')}",
        (
            "   Episodes to review: " + ", ".join(str(value) for value in flagged)
            if flagged
            else "   Episodes to review: none"
        ),
    ]
    readable_names = {
        "large_action_state_gap": "Large action/state gap",
        "arm_boundary_heavy": "Arm boundary-heavy",
    }
    for reason, episodes in sorted(flagged_by_reason.items()):
        label = readable_names.get(reason, reason.replace("_", " ").title())
        lines.append(f"   {label}: {', '.join(str(value) for value in episodes)}")
    if informational_counts:
        details = ", ".join(
            f"{name.replace('_', ' ')} in {count} episode(s)"
            for name, count in sorted(informational_counts.items())
        )
        lines.append(f"   Informational only: {details}")
    return "\n".join(lines) + "\n"


def summarize_dataset_validation(quick_summary, audit_report):
    """Combine automatic metadata and motion checks into one result."""
    cameras = quick_summary.get("cameras", [])
    camera_names = ", ".join(camera.get("key", "?") for camera in cameras)
    finite_failures = audit_report.get("finite_failures", 0)
    passed = bool(quick_summary.get("passed")) and finite_failures == 0
    lines = [
        f"Dataset Validation & Audit: {'PASS' if passed else 'FAIL'}",
        f"   Episodes: {quick_summary.get('episodes_total', '?')}",
        f"   Frames: {quick_summary.get('total_frames', '?')}",
        f"   FPS: {quick_summary.get('fps', '?')}",
        (
            f"   Action / state dimensions: {quick_summary.get('action_dim', '?')} / "
            f"{quick_summary.get('state_dim', '?')}"
        ),
        f"   Cameras: {camera_names or 'none'}",
        f"   Finite failures: {finite_failures}",
    ]
    start_pose = audit_report.get("inference_start_pose") or {}
    names = start_pose.get("joint_names") or []
    target = start_pose.get("target") or []
    if len(names) == len(target) == 6:
        pose = ", ".join(
            f"{name.replace('.pos', '')}={float(value):.2f}"
            for name, value in zip(names, target)
        )
        lines.append(f"   Dataset-Derived Starting Pose: {pose}")
    return "\n".join(lines) + "\n"


def resolve_training_configuration(policy_label, preset_label, batch_size_text=None):
    """Resolve reviewed UI choices into safe LeRobot command values."""
    if policy_label not in TRAINING_POLICIES:
        raise ValueError(f"Unsupported policy: {policy_label}")
    if preset_label not in TRAINING_PRESETS:
        raise ValueError(f"Unsupported training preset: {preset_label}")
    policy = TRAINING_POLICIES[policy_label]
    batch_size_text = (
        str(policy["batch_size"]) if batch_size_text is None else str(batch_size_text)
    )
    if batch_size_text not in TRAINING_BATCH_SIZES:
        raise ValueError(f"Unsupported batch size: {batch_size_text}")
    return policy["type"], TRAINING_PRESETS[preset_label], int(batch_size_text)


def build_lerobot_training_arguments(
    policy_type,
    dataset_path,
    output_dir,
    batch_size,
    steps,
    resume_config_path=None,
):
    """Build fresh or native-resume LeRobot arguments without invoking training."""
    arguments = []
    if resume_config_path:
        arguments.extend(
            [
                f"--config_path={resume_config_path}",
                "--resume=true",
            ]
        )
    else:
        arguments.extend(
            [
                f"--policy.type={policy_type}",
                "--policy.push_to_hub=false",
                f"--dataset.root={dataset_path}",
                "--dataset.repo_id=telerobot_training",
            ]
        )
    arguments.extend(
        [
            f"--output_dir={output_dir}",
            "--wandb.enable=false",
            f"--batch_size={batch_size}",
            f"--steps={steps}",
            f"--save_freq={min(steps, 5_000)}",
            "--log_freq=100",
            "--env_eval_freq=0",
        ]
    )
    return arguments

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")


class TelerobotLauncher(ctk.CTk):
    def __init__(self):
        super().__init__()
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
        self.show_health = False
        self._validate_thread = None
        self.btn_deep_validate = None
        self._deep_process = None
        self._deep_cancel = False
        self._deep_validation_active = False
        self.btn_deep_cancel = None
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
        self._gripper_context_generation = 0
        self._live_print_passed = False
        self._live_print_context = None
        self._gripper_prepared = None  # {"action": {...}, "data": {...}}
        self._supervised_step_prepared = None
        self._supervised_step_executing = False
        self._manual_step_process = None
        self._manual_step_session_context = None
        self._manual_step_ready = False
        self._manual_step_pending = None
        self._manual_step_continue_sequence = False
        self._manual_step_last_verified_at = None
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
        self._shutdown_in_progress = False
        self._close_after_shutdown = False
        self._ai_process_lock = threading.RLock()
        self._ai_helper_processes = {}
        self._train_run_id = None
        self.btn_test_offline = None
        self._checkpoint_inspection_after_id = None
        self._checkpoint_last_inspected = None
        self._restart_after_shutdown = False
        self._inference_camera_dialog = None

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

        self.tab_control = self.tabs.add("Control Center")
        self.tab_training = self.tabs.add("Training & AI")

        self.build_control_center()
        self.build_training_center()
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

    def _current_gripper_safety_context(self):
        """Return the launcher state to which a Live Print pass is bound."""
        return (self._gripper_context_generation, self._backend_session_id)

    def _invalidate_gripper_safety_context(self, *_args):
        """Invalidate prepared motion whenever its policy/runtime context changes."""
        with self._ai_process_lock:
            self._gripper_context_generation += 1
            self._live_print_passed = False
            self._live_print_context = None
            self._gripper_prepared = None
            self._supervised_step_prepared = None
        button = getattr(self, "btn_gripper_only", None)
        if button is not None:
            button.configure(state="disabled")
        step_button = getattr(self, "btn_supervised_step", None)
        if step_button is not None:
            step_button.configure(state="disabled")

    def _on_checkpoint_path_changed(self, *_args):
        """Invalidate motion context and inspect a settled checkpoint path."""
        self._stop_policy_rollout(announce=False)
        self._stop_manual_step_session(announce=False)
        self._invalidate_gripper_safety_context()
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
        self._stop_manual_step_session(announce=False)
        self._invalidate_gripper_safety_context()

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

    def _start_pose_json(self):
        report = getattr(self, "_latest_motion_audit_report", None) or {}
        return json.dumps(report.get("inference_start_pose") or {}, allow_nan=False)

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

    @staticmethod
    def _validated_gripper_delta(raw_value):
        value = float(raw_value)
        if not math.isfinite(value) or value <= 0 or value > 10.0:
            raise ValueError("Gripper Max Delta must be finite and greater than 0, up to 10")
        return value

    def _create_signed_gripper_request(self, prepared):
        """Bind the backend request to the exact state and target the user confirmed."""
        if not self._action_secret or not self._backend_session_id:
            raise RuntimeError("Backend action authorization is not active")
        data = prepared["data"]
        prepared_state = [float(value) for value in data["current_state"]]
        gripper_target = float(data["final_gripper_target"])
        if (
            len(prepared_state) != 6
            or not all(math.isfinite(value) for value in prepared_state)
            or not math.isfinite(gripper_target)
        ):
            raise ValueError("Prepared command contains invalid state values")
        action = prepared.get("action")
        if not isinstance(action, dict) or set(action) != set(GRIPPER_JOINT_ORDER):
            raise ValueError("Confirmed command must contain exactly six .pos keys")
        expected_action = {
            key: gripper_target if index == 5 else prepared_state[index]
            for index, key in enumerate(GRIPPER_JOINT_ORDER)
        }
        for key, expected in expected_action.items():
            value = action[key]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) != expected
            ):
                raise ValueError("Confirmed command does not match its prepared state")

        request_id = secrets.token_hex(16)
        issued_at = time.time()
        signed_payload = {
            "gripper_target": gripper_target,
            "issued_at": issued_at,
            "prepared_state": prepared_state,
            "request_id": request_id,
        }
        canonical = json.dumps(
            signed_payload,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        signature = hmac.new(
            self._action_secret.encode("utf-8"), canonical, hashlib.sha256
        ).hexdigest()
        return {
            "type": "send_gripper_action",
            **signed_payload,
            "signature": signature,
        }

    def _create_signed_supervised_step_request(self, prepared):
        """Bind one request to the exact proposal shown in the confirmation."""
        if not self._action_secret or not self._backend_session_id:
            raise RuntimeError("Backend action authorization is not active")
        action = prepared.get("action")
        data = prepared.get("data", {})
        joints = data.get("joints")
        if (
            not isinstance(action, dict)
            or list(action) != list(GRIPPER_JOINT_ORDER)
            or not isinstance(joints, list)
            or len(joints) != 6
        ):
            raise ValueError("Prepared step must contain six ordered .pos targets")
        prepared_state = []
        target_action = {}
        for index, key in enumerate(GRIPPER_JOINT_ORDER):
            joint = joints[index]
            if joint.get("joint") != key:
                raise ValueError("Prepared step joint order does not match")
            state = joint.get("observed_state")
            target = joint.get("final_target")
            action_target = action.get(key)
            values = (state, target, action_target)
            if any(
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                for value in values
            ) or float(target) != float(action_target):
                raise ValueError("Prepared step contains invalid or mismatched values")
            limit = 1.0 if index < 5 else 2.0
            if abs(float(target) - float(state)) > limit + 1e-6:
                raise ValueError("Prepared step exceeds the launcher safety cap")
            prepared_state.append(float(state))
            target_action[key] = float(target)

        request_id = secrets.token_hex(16)
        issued_at = time.time()
        signed_payload = {
            "issued_at": issued_at,
            "prepared_state": prepared_state,
            "request_id": request_id,
            "target_action": target_action,
        }
        canonical = json.dumps(
            signed_payload,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        signature = hmac.new(
            self._action_secret.encode("utf-8"), canonical, hashlib.sha256
        ).hexdigest()
        return {
            "type": "send_supervised_step",
            **signed_payload,
            "signature": signature,
        }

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
        return (
            isinstance(value, str) and re.match(r"^\d+-\d+$", value.strip()) is not None
        )

    def abort_launch(self, message):
        """Abort server launch cleanly and restore launcher buttons."""
        self._cancel_pending_policy_launch()
        self._invalidate_gripper_safety_context()
        self._clear_action_secret()
        self._backend_session_id = None
        self.stop_wsl_keepalive()
        self.log_to_terminal(message + "\n")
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
        self.server_process = None

    def camera_config_index(self, cam):
        """Return a numeric OpenCV camera index for config.yaml."""
        return camera_config_index(cam)

    def current_runtime_settings(self):
        """Return launcher-controlled live teleop settings."""
        return {
            "workspace_scale": self.precision_var.get(),
            "gripper_trigger_mode": self.gripper_trigger_mode_var.get(),
            "motion_smoothing": self.motion_smoothing_var.get(),
            "gripper_speed_mode": self.gripper_speed_mode_var.get(),
        }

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

    def on_runtime_setting_changed(self, *_args):
        """Callback for dropdown changes."""
        self.write_runtime_settings(quiet=False)

    def save_config(self):
        """Write config.yaml from the current launcher state."""
        save_launcher_config(self, CONFIG_PATH)

    def get_bridge_ui_settings(self):
        resolution_text = (
            self.camera_bridge_resolution_var.get()
            if hasattr(self, "camera_bridge_resolution_var")
            else DEFAULT_BRIDGE_RESOLUTION
        )
        try:
            width_text, height_text = resolution_text.lower().split("x", 1)
            bridge_width = int(width_text)
            bridge_height = int(height_text)
        except Exception:
            bridge_width = 640
            bridge_height = 480

        fps_text = (
            self.camera_bridge_fps_var.get()
            if hasattr(self, "camera_bridge_fps_var")
            else "30"
        )
        try:
            bridge_fps = int(fps_text)
        except Exception:
            bridge_fps = 30
        bridge_fps = max(1, min(60, bridge_fps))

        quality_text = (
            self.camera_bridge_quality_var.get()
            if hasattr(self, "camera_bridge_quality_var")
            else "50"
        )
        try:
            bridge_quality = int(quality_text)
        except Exception:
            bridge_quality = 50
        bridge_quality = max(10, min(95, bridge_quality))

        latency_overlay = (
            self.camera_bridge_latency_overlay_var.get()
            if hasattr(self, "camera_bridge_latency_overlay_var")
            else False
        )

        return bridge_width, bridge_height, bridge_fps, bridge_quality, latency_overlay

    def apply_bridge_settings_live(self):
        import json
        import urllib.parse
        import urllib.request

        processes = getattr(self, "camera_bridge_processes", {})
        tokens = getattr(self, "camera_bridge_tokens", {})
        ports = getattr(self, "camera_bridge_ports", {})

        if not processes:
            self.log_to_terminal(
                "Bridge settings will apply on next launch. Bridge is not currently running.\n"
            )
            return

        bridge_width, bridge_height, bridge_fps, bridge_quality, latency_overlay = (
            self.get_bridge_ui_settings()
        )

        any_applied = False
        for role, proc in list(processes.items()):
            if proc is None or proc.poll() is not None:
                continue
            token = tokens.get(role)
            port = ports.get(role)
            if not token or not port:
                continue

            params = urllib.parse.urlencode(
                {
                    "token": token,
                    "width": bridge_width,
                    "height": bridge_height,
                    "fps": bridge_fps,
                    "jpeg_quality": bridge_quality,
                    "backend": "msmf",
                    "latency_overlay": "1" if latency_overlay else "0",
                }
            )
            url = f"http://127.0.0.1:{port}/set?{params}"

            for attempt in range(1, 3):
                try:
                    with urllib.request.urlopen(url, timeout=3.0) as response:
                        body = response.read().decode("utf-8", "replace")
                    info = json.loads(body)

                    if not info.get("ok"):
                        self.log_to_terminal(
                            f"  Bridge settings update failed for '{role}': {info}\n"
                        )
                        break

                    any_applied = True
                    break
                except Exception as e:
                    if attempt < 2:
                        time.sleep(0.5)
                    else:
                        self.log_to_terminal(
                            f"  Bridge settings update failed for '{role}' after 2 attempts: {type(e).__name__}: {e}\n"
                        )

        if any_applied:
            self.camera_bridge_last_width = bridge_width
            self.camera_bridge_last_height = bridge_height
            self.camera_bridge_last_fps = bridge_fps
            self.camera_bridge_last_quality = bridge_quality

            for cam in getattr(self, "detected_cameras", []) or []:
                if cam.get("usb_name") == "Windows Camera Bridge":
                    cam["width"] = bridge_width
                    cam["height"] = bridge_height
                    cam["fps"] = bridge_fps

            self.save_config()
            self.log_to_terminal(
                f"✨ Bridge settings applied live: {bridge_width}x{bridge_height}@{bridge_fps}, JPEG {bridge_quality}.\n"
            )
            self.log_to_terminal(
                "   If dataset recording is active, these changes may cause frame shape mismatches. Restart recording if needed.\n"
            )

    def update_bridge_controls_visibility(self):
        """Show bridge tuning controls only when Windows Camera Bridge is enabled."""
        frame = getattr(self, "bridge_options_frame", None)
        if frame is None:
            return

        if self.camera_bridge_var.get():
            frame.pack(side="left", fill="x", expand=False)
        else:
            frame.pack_forget()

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

        self.camera_bridge_var = ctk.BooleanVar(value=False)

        bridge_row_frame = ctk.CTkFrame(toggles_frame, fg_color="transparent")
        bridge_row_frame.pack(fill="x", padx=10, pady=(5, 5))

        ctk.CTkCheckBox(
            bridge_row_frame,
            text="Use Windows Camera Bridge",
            variable=self.camera_bridge_var,
            command=self.update_bridge_controls_visibility,
        ).pack(side="left", padx=(0, 12))

        # Hidden bridge camera index default. Role is assigned through the normal camera role popup.
        self.camera_bridge_index_var = ctk.StringVar(value="0")

        self.bridge_options_frame = ctk.CTkFrame(
            bridge_row_frame, fg_color="transparent"
        )

        ctk.CTkLabel(self.bridge_options_frame, text="Res:").pack(side="left")
        self.camera_bridge_resolution_var = ctk.StringVar(
            value=DEFAULT_BRIDGE_RESOLUTION
        )
        ctk.CTkOptionMenu(
            self.bridge_options_frame,
            variable=self.camera_bridge_resolution_var,
            values=list(BRIDGE_RESOLUTIONS),
            width=120,
        ).pack(side="left", padx=5)

        ctk.CTkLabel(self.bridge_options_frame, text="FPS:").pack(
            side="left", padx=(8, 0)
        )
        self.camera_bridge_fps_var = ctk.StringVar(value="30")
        ctk.CTkOptionMenu(
            self.bridge_options_frame,
            variable=self.camera_bridge_fps_var,
            values=["15", "20", "30", "60"],
            width=75,
        ).pack(side="left", padx=5)

        ctk.CTkLabel(self.bridge_options_frame, text="JPEG:").pack(
            side="left", padx=(8, 0)
        )
        self.camera_bridge_quality_var = ctk.StringVar(value="50")
        ctk.CTkEntry(
            self.bridge_options_frame,
            textvariable=self.camera_bridge_quality_var,
            width=55,
        ).pack(side="left", padx=5)

        self.camera_bridge_latency_overlay_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            self.bridge_options_frame,
            text="Latency Overlay",
            variable=self.camera_bridge_latency_overlay_var,
        ).pack(side="left", padx=(8, 0))

        ctk.CTkButton(
            self.bridge_options_frame,
            text="Apply",
            width=70,
            command=self.apply_bridge_settings_live,
        ).pack(side="left", padx=(8, 0))

        self.update_bridge_controls_visibility()

        self.mock_cameras_var = ctk.BooleanVar(value=False)

        self.debug_logs_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            toggles_frame, text="Debug Logs", variable=self.debug_logs_var
        ).pack(anchor="w", padx=10, pady=(5, 10))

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

        self.log_to_terminal("Generating SSL certificates if needed...\n")

        cmd = (
            f"cd '{project_wsl}' && "
            "mkdir -p ssl_cert && "
            "if [ ! -f ssl_cert/server.key ] || [ ! -f ssl_cert/server.crt ]; then "
            "openssl req -x509 -newkey rsa:4096 -keyout ssl_cert/server.key -out ssl_cert/server.crt "
            "-days 365 -nodes -subj '/CN=localhost'; "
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
        self.btn_deep_cancel = ctk.CTkButton(
            deep_validation_frame,
            text="Cancel",
            width=80,
            command=self.cancel_deep_validation,
            state="disabled",
        )
        # Retained internally for compatibility; the primary button now toggles.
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
        self.btn_stop_training = ctk.CTkButton(
            tr,
            text="Stop Training",
            fg_color="#d32f2f",
            state="disabled",
            command=self.stop_training,
        )
        # Retained internally for compatibility; the primary button now toggles.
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

        self.btn_test_offline = ctk.CTkButton(
            right,
            text="Deep Policy Check",
            width=190,
            command=self.test_offline,
        )
        # Legacy diagnostic retained internally, but removed from the normal workflow.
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
        self.btn_live_print = ctk.CTkButton(
            pr,
            text="Live Preview — No Motion",
            fg_color="#2a6e6e",
            state="disabled",
            command=self.live_print_test,
        )
        self.btn_gripper_only = ctk.CTkButton(
            pr,
            text="Gripper-Only Test",
            fg_color="#8a5000",
            state="disabled",
            command=self.gripper_only_test,
        )
        self.btn_supervised_step = ctk.CTkButton(
            pr,
            text="Run One Supervised Step",
            fg_color="#9b3d19",
            state="disabled",
            command=self.supervised_single_step,
        )
        self.btn_manual_step_stop = ctk.CTkButton(
            pr,
            text="Stop Manual Mode",
            width=120,
            state="disabled",
            command=self._stop_manual_step_session,
        )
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

        # The gripper delta is intentionally no longer user-adjustable. Preserve
        # the existing fail-closed validation and fixed 10-unit safety limit.
        self.gripper_delta_var = ctk.StringVar(value="10")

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
        """Thread-safe append to the Training & AI System Log."""
        if not getattr(self, "ai_log_textbox", None):
            return

        def _append():
            self.ai_log_textbox.configure(state="normal")
            self._remove_ai_progress_line()
            self.ai_log_textbox.insert("end", message)
            self._append_ai_progress_line()
            self.ai_log_textbox.see("end")
            self.ai_log_textbox.configure(state="disabled")

        self.after(0, _append)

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
                self.after(
                    0,
                    lambda: self._on_validation_complete(
                        -1,
                        "",
                        f"meta/info.json not found or unreadable: {result.stderr.strip()}",
                        ds_path_wsl,
                    ),
                )
                return

            try:
                info = json.loads(result.stdout)
            except json.JSONDecodeError as je:
                self.after(
                    0,
                    lambda: self._on_validation_complete(
                        -2, "", f"meta/info.json invalid JSON: {je}", ds_path_wsl
                    ),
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
            action_names = []
            cameras = []

            if features:
                action_feat = features.get("action", {})
                action_dim = (
                    action_feat.get("shape", [0])[0]
                    if action_feat.get("shape")
                    else None
                )
                action_names = action_feat.get("names", [])

                state_feat = features.get("observation.state", {})
                state_dim = (
                    state_feat.get("shape", [0])[0] if state_feat.get("shape") else None
                )

                for key in features:
                    if key.startswith("observation.images."):
                        cam_name = key.replace("observation.images.", "")
                        cam_shape = features[key].get("shape", [])
                        cam_info = features[key].get("info", {})
                        cameras.append(
                            {
                                "key": cam_name,
                                "shape": cam_shape,
                                "fps": cam_info.get("video.fps", "?"),
                            }
                        )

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
            videos_exist = False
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
            try:
                check_vids = subprocess.run(
                    ["wsl.exe", "test", "-d", f"{ds_path_wsl}/videos"],
                    capture_output=True,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW
                    if sys.platform == "win32"
                    else 0,
                )
                videos_exist = check_vids.returncode == 0
            except Exception:
                pass

            if not data_exists:
                issues.append("data/ folder missing")
            if not videos_exist:
                # Not a hard failure — some datasets may not have videos
                pass

            # Step 4: Build summary and report
            summary = {
                "passed": len(issues) == 0,
                "mode": "quick",
                "episodes_total": total_episodes or 0,
                "episodes_passed": total_episodes or 0,
                "total_frames": total_frames or 0,
                "fps": fps or 0,
                "action_dim": action_dim or 0,
                "state_dim": state_dim or 0,
                "action_names": action_names,
                "cameras": cameras,
                "data_folder": data_exists,
                "videos_folder": videos_exist,
                "issues": issues,
            }

            self.after(
                0, lambda: self._on_quick_validate_complete(summary, info, ds_path_wsl)
            )

        except subprocess.TimeoutExpired:
            self.after(0, lambda: self._on_validation_timeout())
        except Exception as e:
            self.after(0, lambda: self._on_validation_error(str(e)))

    def _on_validation_complete(
        self, returncode, stdout_text, stderr_text, ds_path_wsl
    ):
        """Called on UI thread after validation finishes."""
        self._validate_thread = None
        self.btn_validate_dataset.configure(state="normal")

        if returncode == 0:
            self.log_ai("🔍 Quick Validate completed successfully.\n")
        else:
            self.log_ai(f"🔍 Quick Validate failed (exit {returncode}).\n")
        if stdout_text:
            self.log_ai(
                f"📤 stdout ({len(stdout_text)} chars):\n{stdout_text[:2000]}\n"
            )
        else:
            self.log_ai(f"📤 stdout: (empty)\n")
        if stderr_text:
            self.log_ai(f"⚠️ stderr:\n{stderr_text[:2000]}\n")

        if returncode == 0 and stdout_text:
            try:
                data = json.loads(stdout_text)
                self._display_dataset_summary(data)
                self.ds_status_label.configure(
                    text="Dataset Status: Valid", text_color="#3a8e8e"
                )
                self._dataset_validation_state = "valid"
            except json.JSONDecodeError as je:
                self.log_ai(f"❌ Validate: JSON parse error: {je}\n")
                self.ds_status_label.configure(
                    text="Dataset Status: Invalid JSON output", text_color="red"
                )
                self._dataset_validation_state = "invalid"
        else:
            self.ds_status_label.configure(
                text=f"Dataset Status: Failed (exit {returncode})", text_color="red"
            )
            self._dataset_validation_state = "invalid"
        self.update_ai_button_states()

    def _on_quick_validate_complete(self, summary, info, ds_path_wsl):
        """Handle quick validation result on UI thread."""
        self._validate_thread = None
        self.btn_validate_dataset.configure(state="normal")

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
        self._validate_thread = None
        self._deep_cancel = False
        self._deep_validation_active = False
        if hasattr(self, "deep_progress_label") and self.deep_progress_label:
            self.deep_progress_label.configure(text="")
        if hasattr(self, "btn_deep_cancel"):
            self.btn_deep_cancel.configure(state="disabled")
        self.btn_validate_dataset.configure(state="normal")
        if hasattr(self, "btn_deep_validate"):
            self.btn_deep_validate.configure(
                text="Run Deep Validation",
                state="normal",
                fg_color="#3B8ED0",
                hover_color="#36719F",
            )
        self.log_ai("❌ Validate: timed out\n")
        self.ds_status_label.configure(
            text="Dataset Status: Validation timed out", text_color="red"
        )
        self._dataset_validation_state = "invalid"
        self.update_ai_button_states()

    def _on_validation_error(self, error_msg):
        """Called on UI thread when validation raises an exception."""
        self._validate_thread = None
        self._deep_cancel = False
        self._deep_validation_active = False
        if hasattr(self, "deep_progress_label") and self.deep_progress_label:
            self.deep_progress_label.configure(text="")
        if hasattr(self, "btn_deep_cancel"):
            self.btn_deep_cancel.configure(state="disabled")
        self.btn_validate_dataset.configure(state="normal")
        if hasattr(self, "btn_deep_validate"):
            self.btn_deep_validate.configure(
                text="Run Deep Validation",
                state="normal",
                fg_color="#3B8ED0",
                hover_color="#36719F",
            )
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

    def _display_dataset_summary(self, data):
        """Update the Dataset Summary label from validation result (quick or deep)."""
        lines = []

        # Extract dataset info (nested in dataset_info for deep validation)
        ds_info = data.get("dataset_info", data)

        # Episodes
        episodes = (
            ds_info.get("num_episodes")
            or ds_info.get("info", {}).get("total_episodes")
            or data.get("episodes_passed")
            or data.get("episodes_total")
        )
        if episodes is not None:
            lines.append(f"Episodes: {episodes}")

        # Frames
        frames = (
            ds_info.get("num_frames")
            or ds_info.get("info", {}).get("total_frames")
            or data.get("total_frames")
        )
        if frames is not None:
            lines.append(f"Frames: {frames}")

        # FPS
        fps = ds_info.get("info", {}).get("fps") or data.get("fps")
        if fps is not None:
            lines.append(f"FPS: {fps}")

        # Action dim
        action_shape = ds_info.get("features", {}).get("action", {}).get("shape")
        action_dim = (
            action_shape[0]
            if action_shape and len(action_shape) > 0
            else data.get("action_dim")
        )
        if action_dim is not None:
            lines.append(f"Action dim: {action_dim}")

        # State dim
        state_shape = (
            ds_info.get("features", {}).get("observation.state", {}).get("shape")
        )
        state_dim = (
            state_shape[0]
            if state_shape and len(state_shape) > 0
            else data.get("state_dim")
        )
        if state_dim is not None:
            lines.append(f"State dim: {state_dim}")

        # Cameras
        features = ds_info.get("features", data.get("features", {}))
        cameras = [
            k.replace("observation.images.", "")
            for k in features
            if k.startswith("observation.images.")
        ]
        if not cameras:
            cameras = [c.get("key", "") for c in data.get("cameras", [])]
        if cameras:
            lines.append(f"Cameras: {', '.join(cameras)}")

        # Status
        passed = data.get("passed")
        status_text = "PASS" if passed else "FAIL" if passed is False else "N/A"
        lines.append(f"Status: {status_text}")

        self.ds_summary_label.configure(text="\n".join(lines))

    def _display_quick_summary(self, summary):
        """Update the Dataset Summary label from quick validation result."""
        lines = []
        lines.append(f"Episodes: {summary.get('episodes_total', '?')}")
        lines.append(f"Frames: {summary.get('total_frames', '?')}")
        lines.append(f"FPS: {summary.get('fps', '?')}")
        lines.append(f"Action dim: {summary.get('action_dim', '?')}")
        lines.append(f"State dim: {summary.get('state_dim', '?')}")
        cameras = summary.get("cameras", [])
        if cameras:
            cam_names = ", ".join(c["key"] for c in cameras)
            lines.append(f"Cameras: {cam_names}")
        lines.append(f"Data: {'OK' if summary.get('data_folder') else 'MISSING'}")
        lines.append(f"Status: {'PASS' if summary.get('passed') else 'FAIL'}")
        self.ds_summary_label.configure(text="\n".join(lines))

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
                "/home/pavlo/telerobot-venv-0.6/bin/python",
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
        start = stdout_text.find(start_marker)
        end = stdout_text.find(end_marker)
        if returncode != 0 or start == -1 or end <= start:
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
            report = json.loads(
                stdout_text[start + len(start_marker) : end].strip()
            )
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
            venv_python = "/home/pavlo/telerobot-venv-0.6/bin/python"

            argv = ["wsl.exe", venv_python, script_wsl, ds_path_wsl, "--json"]

            self.after(
                0,
                lambda: self._log_thread_msg(f"🔬 Deep Validate started\n"),
            )

            # Create log directory for raw validation output
            log_dir_wsl = "/home/pavlo/telerobot_outputs/validation/logs"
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
                    # Save raw output to log file
                    if (
                        hasattr(self, "_raw_log_path")
                        and self._raw_log_path
                        and all_output
                    ):
                        try:
                            raw_text = "\n".join(all_output)
                            subprocess.run(
                                [
                                    "wsl.exe",
                                    "bash",
                                    "-lc",
                                    f"cat > {self._raw_log_path}",
                                ],
                                input=raw_text,
                                text=True,
                                timeout=30,
                                creationflags=subprocess.CREATE_NO_WINDOW
                                if sys.platform == "win32"
                                else 0,
                            )
                        except Exception:
                            pass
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
                    # Save raw output to log file
                    if (
                        hasattr(self, "_raw_log_path")
                        and self._raw_log_path
                        and all_output
                    ):
                        try:
                            raw_text = "\n".join(all_output)
                            subprocess.run(
                                [
                                    "wsl.exe",
                                    "bash",
                                    "-lc",
                                    f"cat > {self._raw_log_path}",
                                ],
                                input=raw_text,
                                text=True,
                                timeout=30,
                                creationflags=subprocess.CREATE_NO_WINDOW
                                if sys.platform == "win32"
                                else 0,
                            )
                        except Exception:
                            pass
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
                            # Parse: [progress] episode=5 total=64 stage=video_check
                            parsed = {}
                            for part in data[len("[progress]") :].strip().split():
                                if "=" in part:
                                    k, v = part.split("=", 1)
                                    parsed[k] = v
                            ep = parsed.get("episode", "?")
                            total = parsed.get("total", "?")
                            stage = parsed.get("stage", "?")
                            result = parsed.get("result", "")

                            if stage == "start":
                                label_text = f"Deep Validate: Episode {ep} / {total}"
                            elif stage == "video_check":
                                label_text = f"Deep Validate: Episode {ep} / {total} — checking videos"
                            elif stage == "done":
                                if result == "av1_skipped":
                                    label_text = f"Deep Validate: Episode {ep} / {total} — videos skipped (AV1)"
                                else:
                                    label_text = (
                                        f"Deep Validate: Episode {ep} / {total} — done"
                                    )
                            elif stage == "video_done":
                                if result == "skipped_av1":
                                    label_text = f"Deep Validate: Episode {ep} / {total} — videos skipped (AV1)"
                                else:
                                    label_text = f"Deep Validate: Episode {ep} / {total} — videos OK"
                            elif stage == "lerobot_frames":
                                checked = parsed.get("checked", "?")
                                ltotal = parsed.get("total", "?")
                                label_text = (
                                    f"Deep Validate: frame {checked} / {ltotal}"
                                )
                            else:
                                # Generic fallback
                                ep_display = parsed.get("episode", "")
                                total_display = parsed.get("total", "")
                                if ep_display and total_display:
                                    label_text = f"Deep Validate: {stage} {ep_display} / {total_display}"
                                else:
                                    label_text = f"Deep Validate: {stage}"

                            self.after(
                                0, lambda t=label_text: self._update_progress_label(t)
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

            # Save raw output to log file
            if hasattr(self, "_raw_log_path") and self._raw_log_path and all_output:
                try:
                    raw_text = "\n".join(all_output)
                    subprocess.run(
                        ["wsl.exe", "bash", "-lc", f"cat > {self._raw_log_path}"],
                        input=raw_text,
                        text=True,
                        timeout=30,
                        creationflags=subprocess.CREATE_NO_WINDOW
                        if sys.platform == "win32"
                        else 0,
                    )
                except Exception:
                    pass

            self.after(
                0,
                lambda: self._on_deep_validate_complete(
                    returncode, "\n".join(all_output), "", ds_path_wsl
                ),
            )
        except subprocess.TimeoutExpired:
            if self._deep_process:
                self._deep_process.kill()
            # Save raw output to log file
            if hasattr(self, "_raw_log_path") and self._raw_log_path and all_output:
                try:
                    raw_text = "\n".join(all_output)
                    subprocess.run(
                        ["wsl.exe", "bash", "-lc", f"cat > {self._raw_log_path}"],
                        input=raw_text,
                        text=True,
                        timeout=30,
                        creationflags=subprocess.CREATE_NO_WINDOW
                        if sys.platform == "win32"
                        else 0,
                    )
                except Exception:
                    pass
            self.after(
                0,
                lambda: self._log_thread_msg(
                    "❌ Deep Validate: timed out after 1800s\n"
                ),
            )
            self.after(0, self._on_validation_timeout)
        except Exception as e:
            # Save raw output to log file
            if hasattr(self, "_raw_log_path") and self._raw_log_path and all_output:
                try:
                    raw_text = "\n".join(all_output)
                    subprocess.run(
                        ["wsl.exe", "bash", "-lc", f"cat > {self._raw_log_path}"],
                        input=raw_text,
                        text=True,
                        timeout=30,
                        creationflags=subprocess.CREATE_NO_WINDOW
                        if sys.platform == "win32"
                        else 0,
                    )
                except Exception:
                    pass
            self.after(0, lambda: self._on_validation_error(str(e)))

    def _on_deep_cancelled(self):
        """Handle user cancelling deep validation."""
        self._validate_thread = None
        self._deep_process = None
        self._deep_cancel = False
        self._deep_validation_active = False
        if hasattr(self, "deep_progress_label") and self.deep_progress_label:
            self.deep_progress_label.configure(text="")
        self.btn_deep_validate.configure(
            text="Run Deep Validation",
            state="normal",
            fg_color="#3B8ED0",
            hover_color="#36719F",
        )
        self.btn_validate_dataset.configure(state="normal")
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
        self._validate_thread = None
        self._deep_cancel = False
        self._deep_validation_active = False
        self.btn_deep_validate.configure(
            text="Run Deep Validation",
            state="normal",
            fg_color="#3B8ED0",
            hover_color="#36719F",
        )
        self.btn_deep_cancel.configure(state="disabled")
        if hasattr(self, "deep_progress_label") and self.deep_progress_label:
            self.deep_progress_label.configure(text="")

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
        json_text = None
        start_marker = "__VALIDATION_JSON_START__"
        end_marker = "__VALIDATION_JSON_END__"
        start_idx = stdout_text.find(start_marker)
        end_idx = stdout_text.find(end_marker)

        if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
            json_text = stdout_text[start_idx + len(start_marker) : end_idx].strip()
        else:
            # No markers — try parsing entire stdout as fallback
            json_text = stdout_text.strip()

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
        # Extract total_frames from correct JSON paths
        total_frames = "?"
        ds_info = data.get("dataset_info", {})
        if isinstance(ds_info, dict):
            total_frames = ds_info.get("num_frames") or ds_info.get("info", {}).get(
                "total_frames"
            )
        if total_frames is None or total_frames == "?":
            total_frames = data.get("total_frames")
        if total_frames is None or total_frames == "?":
            # Last resort: parse from progress lines
            for line in stdout_text.splitlines():
                if "lerobot_frame_validation_done" in line and "total=" in line:
                    import re

                    m = re.search(r"total=(\d+)", line)
                    if m:
                        total_frames = int(m.group(1))
                        break
        if total_frames is None:
            total_frames = "?"
        episodes = counters.get("episodes_checked", data.get("episodes_total", "?"))
        warnings = status.get(
            "warnings",
            len(data.get("warnings_list", [])) if "warnings_list" in data else "?",
        )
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
            f"   Video read path: {'LeRobotDataset' if lerobot_used else 'cv2/PyAV fallback'}\n"
            f"   Errors: {errors}   Warnings: {warnings}\n"
        )

        # Update status and progress label
        is_complete = (
            isinstance(total_frames, int) and checked == total_frames
        ) or checked > 0
        if passed and lerobot_fail == 0:
            if (
                is_complete
                and isinstance(total_frames, int)
                and checked == total_frames
            ):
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
                    text="Dataset Status: Valid (deep)", text_color="#3a8e8e"
                )
                self._dataset_validation_state = "valid"
        else:
            self.ds_status_label.configure(
                text="Dataset Status: Deep validation found issues", text_color="red"
            )
            self._dataset_validation_state = "invalid"

        # Also show the old dataset summary if available
        self._display_dataset_summary(data)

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
                    ["wsl.exe", "wslpath", "-w", "/home/pavlo/telerobot_outputs/train"],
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

    def return_to_server_start_pose(self):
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
        self._stop_manual_step_session(announce=False)
        self._reset_executing = True
        self.btn_return_start.configure(state="disabled")
        threading.Thread(target=self._prepare_server_start_reset, daemon=True).start()

    def _reset_helper_argv(self, preview=False):
        script = self._to_wsl_path(
            str(Path(__file__).resolve().parent.parent / "scripts" / "_request_server_reset.py")
        )
        argv = [
            "wsl.exe",
            "/home/pavlo/telerobot-venv-0.6/bin/python",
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
            self.after(0, self._show_server_start_reset_dialog)
        except Exception as exc:
            self._reset_executing = False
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
            self.after(0, self._invalidate_gripper_safety_context)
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
        argv = [
            "wsl.exe",
            "/home/pavlo/telerobot-venv-0.6/bin/python",
            "-u",
            script,
            "--target-json",
            json.dumps(target, allow_nan=False, separators=(",", ":")),
            "--dataset-digest",
            digest,
        ]
        if preview:
            argv.append("--preview")
        return argv

    @staticmethod
    def _parse_dataset_pose_output(output):
        start = output.find("__DATASET_POSE_JSON_START__")
        end = output.find("__DATASET_POSE_JSON_END__")
        if start == -1 or end == -1:
            raise RuntimeError("Dataset-pose helper returned no structured result")
        return json.loads(output[start + len("__DATASET_POSE_JSON_START__") : end])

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
        self._stop_manual_step_session(announce=False)
        self._invalidate_gripper_safety_context()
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
            self.after(0, self._invalidate_gripper_safety_context)
            self.after(0, self.update_ai_button_states)
            if verified and self._policy_start_after_pose:
                self._policy_start_after_pose = False
                self.after(0, lambda: self.start_policy_rollout(pose_prepared=True))

    def live_print_test(self):
        self._invalidate_gripper_safety_context()
        if (
            self._backend_session_id is None
            or self.server_process is None
            or self.server_process.poll() is not None
        ):
            self.log_ai("Live Preview: backend must be running first.\n")
            return
        ckpt = self.ckpt_path_var.get()
        if not ckpt or not getattr(self, "_ckpt_valid", False):
            return
        compatible, reason, cam_map = self._check_offline_compatibility()
        if not compatible:
            self.log_ai(f"Live Preview: incompatible — {reason}\n")
            return
        self._update_training_progress_display("Live Preview: capturing state...")
        self.btn_live_print.configure(state="disabled")
        import threading as _thr

        live_context = self._current_gripper_safety_context()
        thr = _thr.Thread(
            target=self._run_live_print,
            args=(ckpt, cam_map, live_context),
            daemon=True,
        )
        thr.start()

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

        dialog = ctk.CTkToplevel(self)
        self._inference_camera_dialog = dialog
        dialog.title("Choose Inference Camera Mode")
        dialog.geometry("560x275")
        dialog.resizable(False, False)
        dialog.transient(self)
        dialog.grab_set()

        ctk.CTkLabel(
            dialog,
            text="Start the inference backend",
            font=("", 17, "bold"),
        ).pack(pady=(24, 8))
        ctk.CTkLabel(
            dialog,
            text=(
                "Choose how the selected cameras should be connected.\n"
                "Dataset recording will be disabled for this server session."
            ),
            wraplength=500,
            justify="center",
        ).pack(padx=24, pady=(0, 18))

        buttons = ctk.CTkFrame(dialog, fg_color="transparent")
        buttons.pack(pady=4)

        def close_dialog():
            active = self._inference_camera_dialog
            self._inference_camera_dialog = None
            if active is not None:
                try:
                    active.grab_release()
                except Exception:
                    pass
                active.destroy()

        def choose_mode(use_bridge):
            close_dialog()
            self._start_inference_backend_with_camera_mode(use_bridge)

        ctk.CTkButton(
            buttons,
            text="Windows Camera Bridge",
            width=210,
            command=lambda: choose_mode(True),
        ).pack(side="left", padx=6)
        ctk.CTkButton(
            buttons,
            text="Direct WSL Cameras",
            width=210,
            command=lambda: choose_mode(False),
        ).pack(side="left", padx=6)
        ctk.CTkButton(
            dialog,
            text="Cancel",
            width=130,
            fg_color="#555555",
            hover_color="#444444",
            command=close_dialog,
        ).pack(pady=(14, 12))
        dialog.protocol("WM_DELETE_WINDOW", close_dialog)
        dialog.after(50, dialog.focus_force)

    def _start_inference_backend_with_camera_mode(self, use_bridge):
        """Start an inference-only backend using the explicitly chosen camera path."""
        if self._policy_start_after_backend:
            return
        self.camera_bridge_var.set(bool(use_bridge))
        mode_name = (
            "Windows Camera Bridge" if use_bridge else "Direct WSL Cameras"
        )
        self._policy_start_after_backend = True
        self._inference_launch_recording_value = self.enable_dataset_var.get()
        self.enable_dataset_var.set(False)
        self.log_ai(
            f"Policy Rollout: starting backend in inference mode using {mode_name} "
            "(recording disabled)...\n"
        )
        self.launch_server()
        if self.server_process is None:
            self._cancel_pending_policy_launch()

    def _cancel_pending_policy_launch(self):
        self._policy_start_after_backend = False
        previous = getattr(self, "_inference_launch_recording_value", None)
        self._inference_launch_recording_value = None
        if previous is not None and hasattr(self, "enable_dataset_var"):
            self.enable_dataset_var.set(previous)

    def _on_backend_ready(self):
        self._update_reset_button_state()
        self._update_policy_server_button_visibility()
        if not self._policy_start_after_backend:
            return
        self._policy_start_after_backend = False
        previous = self._inference_launch_recording_value
        self._inference_launch_recording_value = None
        if previous is not None:
            self.enable_dataset_var.set(previous)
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
                    if re.fullmatch(
                        r"Policy Rollout: \d+ actions sent", stripped
                    ):
                        self._update_policy_progress_display(stripped)
                    else:
                        self.after(0, lambda text=line: self.log_ai(text))
            returncode = proc.wait()
            with self._ai_process_lock:
                requested = self._policy_stop_requested
            status = (
                (
                    "Policy Rollout: stopped by user.\n"
                    "  Robot left at its current pose; clear the gripper before "
                    "starting another movement."
                )
                if requested
                else (
                    "Policy Rollout: stopped."
                    if returncode == 0
                    else f"Policy Rollout: failed (exit {returncode})."
                )
            )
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
        with self._ai_process_lock:
            self._ai_helper_processes[id(process)] = (label, process)

    def _unregister_ai_process(self, process):
        with self._ai_process_lock:
            self._ai_helper_processes.pop(id(process), None)

    def _terminate_process_tree(self, process):
        """Best-effort bounded termination of a Windows child and descendants."""
        if process is None:
            return
        with self._ai_process_lock:
            tracked = self._ai_helper_processes.get(id(process))
        if process.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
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
        patterns = {
            "live print": "[r]un_live_inference.py",
            "manual step session": "[r]un_live_inference.py",
            "policy rollout": "[r]un_policy_rollout.py",
            "reset helper": "[_]request_server_reset.py",
            "dataset pose helper": "[_]request_dataset_pose.py",
            "offline test": "[r]un_offline_inference.py",
            "gripper preparation": "[r]un_gripper_test.py",
            "gripper execution": "[_]send_gripper_command.py",
            "training": "[l]erobot_train.py",
        }
        pattern = patterns.get(label)
        if pattern is None:
            return
        try:
            subprocess.run(
                [
                    "wsl.exe",
                    "--",
                    "bash",
                    "-lc",
                    f"pkill -9 -f '{pattern}' || true",
                ],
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
        stdout_lines = []
        stderr_lines = []

        def _read(stream, destination, callback=None):
            if stream is None:
                return
            try:
                for line in iter(stream.readline, ""):
                    if not line:
                        break
                    destination.append(line)
                    if callback is not None:
                        callback(line)
            except (OSError, ValueError):
                pass

        readers = []
        if process.stdout is not None:
            readers.append(
                threading.Thread(
                    target=_read,
                    args=(process.stdout, stdout_lines, stdout_callback),
                    daemon=True,
                )
            )
        if process.stderr is not None and process.stderr is not process.stdout:
            readers.append(
                threading.Thread(
                    target=_read,
                    args=(process.stderr, stderr_lines),
                    daemon=True,
                )
            )
        for reader in readers:
            reader.start()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._terminate_process_tree(process)
            raise
        finally:
            for reader in readers:
                reader.join(timeout=5)
            self._unregister_ai_process(process)
        return "".join(stdout_lines), "".join(stderr_lines)

    def _run_live_print(self, ckpt_path, cam_map, live_context):
        try:
            self._live_test_finalized = False
            project_root = Path(__file__).resolve().parent.parent
            wsl_script = self._to_wsl_path(
                str(project_root / "scripts" / "run_live_inference.py")
            )
            wsl_ckpt = self._to_wsl_path(ckpt_path)
            ds_path = self.dataset_path_var.get()
            wsl_ds = self._to_wsl_path(ds_path) if ds_path else ""
            envelope_report = self._to_wsl_path(
                str(self.runtime_dir / "offline_policy_diagnostics.json")
            )
            venv = "/home/pavlo/telerobot-venv-0.6/bin/python"

            # Detect camera mode
            bridge_mode = getattr(self, "camera_bridge_var", None)
            is_bridge = bridge_mode.get() if bridge_mode else False
            camera_mode = "windows_bridge" if is_bridge else "direct_wsl"

            argv = [
                "wsl.exe",
                venv,
                wsl_script,
                wsl_ckpt,
                wsl_ds,
                "--envelope-report",
                envelope_report,
                "--start-pose-json",
                self._start_pose_json(),
                "--cam-map",
                json.dumps(cam_map or {}),
                "--camera-mode",
                camera_mode,
            ]

            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._register_ai_process("live print", proc)

            def _live_progress(line):
                stripped = line.strip()
                if stripped.startswith("[progress]"):
                    msg = stripped.replace("[progress] ", "")
                    if not getattr(self, "_live_test_finalized", False):
                        self.after(
                            0, lambda m=msg: self._update_training_progress_display(m)
                        )

            full_stdout, full_stderr = self._collect_ai_process_output(
                proc, 120, _live_progress
            )

            if proc.returncode != 0:
                err = full_stderr.strip() or full_stdout.strip()[-300:]
                self.after(
                    0,
                    lambda: self.log_ai(
                        f"Live Preview: FAIL (exit {proc.returncode})\n"
                        f"Command: {' '.join(argv)}\n"
                        f"Error: {err[:500]}\n"
                    ),
                )
                self.after(
                    0,
                    lambda: self._update_training_progress_display(
                        "Live Preview: FAIL"
                    ),
                )
                self.after(0, lambda: self.btn_live_print.configure(state="normal"))
                return

            # Parse JSON from markers
            start = full_stdout.find("__LIVE_JSON_START__")
            end = full_stdout.find("__LIVE_JSON_END__")
            if start == -1 or end == -1:
                last = "\n".join(full_stdout.splitlines()[-20:])
                self.after(
                    0,
                    lambda: self.log_ai(
                        f"Live Preview: no JSON result. Last 20 lines:\n{last[:1000]}\n"
                    ),
                )
                self.after(
                    0,
                    lambda: self._update_training_progress_display(
                        "Live Preview: no result"
                    ),
                )
                self.after(0, lambda: self.btn_live_print.configure(state="normal"))
                return

            data = json.loads(full_stdout[start + len("__LIVE_JSON_START__") : end])
            self._live_test_finalized = True
            self.after(
                0,
                lambda d=data, c=live_context: self._show_live_print_result(d, c),
            )

        except subprocess.TimeoutExpired:
            self.after(0, lambda: self.log_ai("Live Preview: timed out\n"))
            self.after(0, lambda: self.btn_live_print.configure(state="normal"))
        except Exception as e:
            self.after(0, lambda: self.log_ai(f"Live Preview error: {str(e)}\n"))
            self.after(0, lambda: self.btn_live_print.configure(state="normal"))

    def _show_live_print_result(self, data, live_context):
        passed = data.get("passed", False)
        inference_passed = data.get("inference_passed", False)
        action = data.get("action_raw", [])
        joints = data.get("joint_names", [])
        envelope = data.get("safety_envelope", {})
        preparation = data.get("single_step_preparation", {})
        error = data.get("error", "")
        tb = data.get("traceback", "")
        etype = data.get("exception_type", "")

        status = "PASS" if passed else "BLOCKED" if inference_passed else "FAIL"
        source_label = (
            "Manual Step Preparation"
            if data.get("manual_request_id")
            else "Live Preview — No Motion"
        )
        lines = [f"{source_label}: {status}"]
        pipeline = data.get("inference_pipeline", {})
        if pipeline:
            action_steps = pipeline.get("policy_action_steps", "?")
            lines.append(
                "  LeRobot pipeline: saved processors → select_action "
                f"(policy queue: {action_steps} step(s))"
            )
        start_pose = data.get("start_pose_check", {})
        if start_pose:
            lines.append(
                "  Dataset-Derived Starting Pose: "
                + ("MATCH" if start_pose.get("passed") else "MISMATCH")
            )
            for joint in start_pose.get("joints", []):
                if not joint.get("matched"):
                    lines.append(
                        f"    {joint.get('joint', '?')}: current={joint.get('current', 0):.3f}, "
                        f"recorded={joint.get('target', 0):.3f}"
                    )
        if envelope:
            lines.append(
                "  Safety envelope: "
                + ("PASS" if envelope.get("passed", False) else "BLOCKED")
            )
            lines.append(
                f"  Corrected coordinates: {envelope.get('corrected_coordinate_count', '?')}"
            )
            lines.append(
                f"  Rejected coordinates: {envelope.get('rejected_coordinate_count', '?')}"
            )
            for joint in envelope.get("joints", []):
                correction = joint.get("correction")
                if joint.get("rejected") or (
                    correction is not None and correction > 1e-6
                ):
                    raw = joint.get("prediction_raw")
                    state = joint.get("observed_state")
                    bounded = joint.get("bounded_target")
                    raw_text = f"{raw:.3f}" if isinstance(raw, (int, float)) else "?"
                    state_text = (
                        f"{state:.3f}" if isinstance(state, (int, float)) else "?"
                    )
                    bounded_text = (
                        f"{bounded:.3f}"
                        if isinstance(bounded, (int, float))
                        else "rejected"
                    )
                    suffix = " REJECTED" if joint.get("rejected") else ""
                    reason = joint.get("rejection_reason")
                    reason_text = f" ({reason})" if reason else ""
                    lines.append(
                        f"    {joint.get('joint', '?')}: state={state_text}, "
                        f"raw={raw_text} → {bounded_text}{suffix}{reason_text}"
                    )
        elif joints and action:
            for name, val in zip(joints, action):
                lines.append(f"  {name}: {val:.4f}")
        if preparation:
            lines.append(
                "  Single-Step Preparation: "
                + ("READY" if preparation.get("ready", False) else "BLOCKED")
            )
            lines.append("    Preparation only — execution is not authorized")
            lines.append(
                f"    Per-step caps: arm {preparation.get('arm_delta_limit', '?')}°, "
                f"gripper {preparation.get('gripper_delta_limit', '?')}"
            )
            for joint in preparation.get("joints", []):
                state = joint.get("observed_state")
                raw = joint.get("prediction_raw")
                bounded = joint.get("envelope_target")
                final = joint.get("final_target")
                delta = joint.get("final_delta")
                values = (state, raw, bounded, final, delta)
                if all(isinstance(value, (int, float)) for value in values):
                    lines.append(
                        f"    {joint.get('joint', '?')}: current={state:.3f}, "
                        f"raw={raw:.3f}, envelope={bounded:.3f}, "
                        f"proposed={final:.3f}, delta={delta:+.3f}"
                    )
            for issue in preparation.get("issues", []):
                lines.append(f"    Blocked: {issue}")
        lines.append(f"  All finite: {data.get('all_finite', False)}")
        if data.get("camera_shapes"):
            lines.append(f"  Cameras: {data['camera_shapes']}")

        if error:
            lines.append(f"  Exception: {etype}: {error}")
            if tb:
                # Show last 20 lines of traceback
                tb_lines = tb.strip().split("\n")[-20:]
                lines.append(f"  Traceback (last 20 lines):")
                for tl in tb_lines:
                    lines.append(f"    {tl}")

        self.log_ai("\n".join(lines) + "\n")

        if passed and live_context == self._current_gripper_safety_context():
            self._live_print_passed = True
            self._live_print_context = live_context
            if preparation.get("ready") and isinstance(
                preparation.get("command"), dict
            ):
                self._supervised_step_prepared = {
                    "action": dict(preparation["command"]),
                    "data": preparation,
                    "context": live_context,
                    "prepared_at": time.monotonic(),
                }
            else:
                self._supervised_step_prepared = None
        else:
            self._invalidate_gripper_safety_context()
        self.btn_live_print.configure(state="normal")
        self.update_ai_button_states()

    def _manual_step_stable_context(self, cam_map):
        bridge = bool(getattr(self, "camera_bridge_var", None).get())
        return (
            self._backend_session_id,
            self.ckpt_path_var.get().strip(),
            self.dataset_path_var.get().strip(),
            bridge,
            json.dumps(cam_map or {}, sort_keys=True),
        )

    def _start_manual_step_session(self, cam_map, live_context):
        stable_context = self._manual_step_stable_context(cam_map)
        current = self._manual_step_process
        if current is not None and current.poll() is None:
            if self._manual_step_session_context == stable_context:
                if self._manual_step_ready:
                    self._request_manual_step_inference(live_context)
                return
            self._stop_manual_step_session(announce=False)

        project_root = Path(__file__).resolve().parent.parent
        wsl_script = self._to_wsl_path(
            str(project_root / "scripts" / "run_live_inference.py")
        )
        envelope_report = self._to_wsl_path(
            str(self.runtime_dir / "offline_policy_diagnostics.json")
        )
        bridge = bool(getattr(self, "camera_bridge_var", None).get())
        argv = [
            "wsl.exe",
            "/home/pavlo/telerobot-venv-0.6/bin/python",
            "-u",
            wsl_script,
            self._to_wsl_path(self.ckpt_path_var.get()),
            self._to_wsl_path(self.dataset_path_var.get()),
            "--envelope-report",
            envelope_report,
            "--start-pose-json",
            self._start_pose_json(),
            "--cam-map",
            json.dumps(cam_map or {}),
            "--camera-mode",
            "windows_bridge" if bridge else "direct_wsl",
            "--persistent",
        ]
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        with self._ai_process_lock:
            self._manual_step_process = proc
            self._manual_step_session_context = stable_context
            self._manual_step_ready = False
            self._manual_step_pending = None
            self._manual_step_continue_sequence = False
            self._manual_step_last_verified_at = None
        self._register_ai_process("manual step session", proc)
        self._update_training_progress_display("Manual Step: loading checkpoint once...")
        self.update_ai_button_states()
        threading.Thread(
            target=self._read_manual_step_session,
            args=(proc, live_context),
            daemon=True,
        ).start()

    def _read_manual_step_session(self, proc, initial_live_context):
        buffer = None
        try:
            for line in iter(proc.stdout.readline, ""):
                stripped = line.strip()
                if stripped == "__MANUAL_STEP_SESSION_READY__":
                    with self._ai_process_lock:
                        if self._manual_step_process is not proc:
                            return
                        self._manual_step_ready = True
                    self.after(
                        0,
                        lambda: self._request_manual_step_inference(
                            initial_live_context
                        ),
                    )
                    continue
                if stripped == "__LIVE_JSON_START__":
                    buffer = []
                    continue
                if stripped == "__LIVE_JSON_END__" and buffer is not None:
                    try:
                        data = json.loads("".join(buffer))
                    except Exception as exc:
                        self.after(
                            0,
                            lambda e=str(exc): self.log_ai(
                                f"Manual Step: invalid inference result — {e}\n"
                            ),
                        )
                        buffer = None
                        continue
                    with self._ai_process_lock:
                        pending = self._manual_step_pending
                        if pending and data.get("manual_request_id") == pending["id"]:
                            self._manual_step_pending = None
                        else:
                            pending = None
                    if pending is not None:
                        self.after(
                            0,
                            lambda d=data, c=pending["context"]: self._show_manual_step_result(
                                d, c
                            ),
                        )
                    elif data.get("error"):
                        self.after(
                            0,
                            lambda e=data["error"]: self.log_ai(
                                f"Manual Step: session failed — {e}\n"
                            ),
                        )
                    buffer = None
                    continue
                if buffer is not None:
                    buffer.append(line)
                elif stripped.startswith("[progress]"):
                    message = stripped.replace("[progress] ", "")
                    self.after(
                        0,
                        lambda m=message: self._update_training_progress_display(
                            f"Manual Step: {m}"
                        ),
                    )
        finally:
            self._unregister_ai_process(proc)
            with self._ai_process_lock:
                if self._manual_step_process is proc:
                    self._manual_step_process = None
                    self._manual_step_session_context = None
                    self._manual_step_ready = False
                    self._manual_step_pending = None
                    self._manual_step_continue_sequence = False
                    self._manual_step_last_verified_at = None
            self.after(0, self.update_ai_button_states)

    def _show_manual_step_result(self, data, live_context):
        """Display a proposal and reset the chunk if it cannot be executed."""
        self._show_live_print_result(data, live_context)
        if self._supervised_step_prepared is None:
            self._reset_manual_step_sequence()

    def _reset_manual_step_sequence(self):
        """Make the next manual inference start a fresh policy action chunk."""
        self._manual_step_continue_sequence = False
        self._manual_step_last_verified_at = None

    def _request_manual_step_inference(self, live_context=None):
        live_context = live_context or self._current_gripper_safety_context()
        with self._ai_process_lock:
            proc = self._manual_step_process
            if (
                proc is None
                or proc.poll() is not None
                or not self._manual_step_ready
                or self._manual_step_pending is not None
                or self._supervised_step_executing
            ):
                return
            request_id = secrets.token_hex(16)
            now = time.monotonic()
            continue_sequence = bool(
                self._manual_step_continue_sequence
                and self._manual_step_last_verified_at is not None
                and now - self._manual_step_last_verified_at
                <= MANUAL_STEP_SEQUENCE_TTL_SECONDS
            )
            if not continue_sequence:
                self._manual_step_continue_sequence = False
                self._manual_step_last_verified_at = None
            self._manual_step_pending = {"id": request_id, "context": live_context}
            try:
                proc.stdin.write(
                    json.dumps(
                        {
                            "type": "infer",
                            "request_id": request_id,
                            "reset_policy": not continue_sequence,
                        }
                    )
                    + "\n"
                )
                proc.stdin.flush()
            except Exception:
                self._manual_step_pending = None
                raise
        self._update_training_progress_display("Manual Step: fresh inference...")
        self.update_ai_button_states()

    def _stop_manual_step_session(self, announce=True):
        if not hasattr(self, "_ai_process_lock"):
            self._manual_step_process = None
            self._manual_step_session_context = None
            self._manual_step_ready = False
            self._manual_step_pending = None
            self._manual_step_continue_sequence = False
            self._manual_step_last_verified_at = None
            self._supervised_step_prepared = None
            return
        with self._ai_process_lock:
            proc = self._manual_step_process
            self._manual_step_process = None
            self._manual_step_session_context = None
            self._manual_step_ready = False
            self._manual_step_pending = None
            self._manual_step_continue_sequence = False
            self._manual_step_last_verified_at = None
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.stdin.write(json.dumps({"type": "quit"}) + "\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                    proc.wait(timeout=3)
                except Exception:
                    self._terminate_process_tree(proc)
            self._unregister_ai_process(proc)
        self._supervised_step_prepared = None
        if announce:
            self.log_ai("Manual Step Mode stopped.\n")
        if hasattr(self, "btn_manual_step_stop"):
            self.update_ai_button_states()

    def supervised_single_step(self):
        """Show a Cancel-default confirmation for one prepared six-joint step."""
        prepared = self._supervised_step_prepared
        if prepared is None:
            if self._supervised_step_executing or self._manual_step_pending is not None:
                return
            if (
                self._backend_session_id is None
                or self.server_process is None
                or self.server_process.poll() is not None
            ):
                self.log_ai("Manual Step: backend must be running first.\n")
                return
            compatible, reason, cam_map = self._check_offline_compatibility()
            if not compatible:
                self.log_ai(f"Manual Step: incompatible — {reason}\n")
                return
            self._invalidate_gripper_safety_context()
            live_context = self._current_gripper_safety_context()
            self._start_manual_step_session(cam_map, live_context)
            return
        if self._supervised_step_executing:
            return
        if not manual_step_proposal_is_fresh(prepared["prepared_at"]):
            self._supervised_step_prepared = None
            self._reset_manual_step_sequence()
            self.log_ai(
                "Manual Step: proposal expired; refreshing from current state...\n"
            )
            self.update_ai_button_states()
            self.after(0, self.supervised_single_step)
            return
        if prepared["context"] != self._current_gripper_safety_context():
            self._supervised_step_prepared = None
            self._reset_manual_step_sequence()
            self.log_ai("Supervised Step: context changed - prepare again.\n")
            self.update_ai_button_states()
            return

        lines = [
            "SUPERVISED SINGLE STEP — CONFIRMATION REQUIRED",
            "",
            "This will move all six motors with exactly ONE command.",
            "Arm joints are capped to 1.0°; gripper is capped to 2.0 units.",
            "VR/reset motor dispatch pauses through after-state verification.",
            "No retry and no autonomous or continuous rollout will run.",
            "",
            "Current → confirmed target (delta):",
        ]
        for joint in prepared["data"].get("joints", []):
            lines.append(
                f"  {joint['joint']}: {joint['observed_state']:.4f} → "
                f"{joint['final_target']:.4f} ({joint['final_delta']:+.4f})"
            )

        dialog = ctk.CTkToplevel(self)
        dialog.title("Supervised Single-Step Confirmation")
        dialog.geometry("620x520")
        dialog.transient(self)
        dialog.grab_set()
        self.btn_supervised_step.configure(state="disabled")
        self.btn_gripper_only.configure(state="disabled")
        self.btn_live_print.configure(state="disabled")
        textbox = ctk.CTkTextbox(dialog, width=580, height=395, font=("Consolas", 11))
        textbox.pack(padx=20, pady=(20, 10))
        textbox.insert("1.0", "\n".join(lines))
        textbox.configure(state="disabled")
        btn_frame = ctk.CTkFrame(dialog, fg_color="transparent")
        btn_frame.pack(fill="x", padx=20, pady=(0, 20))

        def on_cancel():
            self._supervised_step_prepared = None
            self._reset_manual_step_sequence()
            dialog.destroy()
            self.log_ai("Supervised Step: cancelled — 0 commands sent\n")
            self.update_ai_button_states()

        def on_send():
            confirmed = self._supervised_step_prepared
            self._supervised_step_prepared = None
            if confirmed is None or self._supervised_step_executing:
                return
            if not manual_step_proposal_is_fresh(confirmed["prepared_at"]):
                dialog.destroy()
                self._reset_manual_step_sequence()
                self.log_ai(
                    "Manual Step: confirmation expired; refreshing from current state...\n"
                )
                self.update_ai_button_states()
                self.after(0, self.supervised_single_step)
                return
            if confirmed["context"] != self._current_gripper_safety_context():
                dialog.destroy()
                self._reset_manual_step_sequence()
                self.log_ai("Supervised Step: context changed - prepare again.\n")
                self.update_ai_button_states()
                return
            self._supervised_step_executing = True
            send_btn.configure(state="disabled")
            dialog.destroy()
            self.btn_supervised_step.configure(state="disabled")
            self._update_training_progress_display("Supervised Step: sending...")
            threading.Thread(
                target=self._execute_supervised_step_command,
                args=(confirmed,),
                daemon=True,
            ).start()

        cancel_btn = ctk.CTkButton(btn_frame, text="Cancel", command=on_cancel)
        cancel_btn.pack(side="left", padx=(0, 10))
        cancel_btn.focus_set()
        send_btn = ctk.CTkButton(
            btn_frame,
            text="Send Exactly One Command",
            fg_color="#9b3d19",
            hover_color="#712b12",
            command=on_send,
        )
        send_btn.pack(side="left")
        dialog.protocol("WM_DELETE_WINDOW", on_cancel)

    def _execute_supervised_step_command(self, prepared):
        """Dispatch one signed request, then verify its exact acknowledgement."""
        continue_sequence = False
        try:
            if prepared["context"] != self._current_gripper_safety_context():
                raise RuntimeError("Policy or backend context changed before execution")
            project_root = Path(__file__).resolve().parent.parent
            wsl_script = self._to_wsl_path(
                str(project_root / "scripts" / "_send_supervised_step.py")
            )
            request_json = json.dumps(
                self._create_signed_supervised_step_request(prepared),
                allow_nan=False,
            )
            proc = subprocess.Popen(
                ["wsl.exe", "/home/pavlo/telerobot-venv-0.6/bin/python", "-u", wsl_script],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._register_ai_process("supervised step execution", proc)
            with self._ai_process_lock:
                dispatch_allowed = (
                    not self._shutdown_in_progress
                    and prepared["context"] == self._current_gripper_safety_context()
                )
                if dispatch_allowed:
                    proc.stdin.write(request_json)
                    proc.stdin.close()
            if not dispatch_allowed:
                self._terminate_process_tree(proc)
                self._unregister_ai_process(proc)
                raise RuntimeError("Context changed before command dispatch")

            def progress(line):
                stripped = line.strip()
                if stripped.startswith("[progress]"):
                    message = stripped.replace("[progress] ", "")
                    self.after(
                        0,
                        lambda m=message: self._update_training_progress_display(m),
                    )

            full, _stderr = self._collect_ai_process_output(proc, 30, progress)
            start = full.find("__SUPERVISED_STEP_JSON_START__")
            end = full.find("__SUPERVISED_STEP_JSON_END__")
            if start == -1 or end == -1:
                raise RuntimeError("No execution result; command status is unknown")
            result = json.loads(
                full[start + len("__SUPERVISED_STEP_JSON_START__") : end]
            )
            commands_sent = result.get("motor_commands_sent", "unknown")
            if not result.get("passed"):
                error = result.get("error", "unknown execution failure")
                self.after(
                    0,
                    lambda e=error, c=commands_sent: self.log_ai(
                        f"Supervised Step: FAIL — commands sent: {c}\nError: {e}\n"
                    ),
                )
                return
            if proc.returncode != 0 or commands_sent != 1:
                raise RuntimeError("Execution result and process status disagree")

            after = result.get("after_state")
            joints = prepared["data"].get("joints", [])
            if (
                not isinstance(after, list)
                or len(after) != 6
                or len(joints) != 6
                or not all(
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                    for value in after
                )
            ):
                raise RuntimeError("Verified after-state is incomplete or invalid")
            rows = []
            safe = True
            moved_joints = 0
            tracking_joints = 0
            for index, (key, joint) in enumerate(zip(GRIPPER_JOINT_ORDER, joints)):
                before = float(joint["observed_state"])
                target = float(joint["final_target"])
                actual = float(after[index])
                moved = actual - before
                error = actual - target
                movement_limit = 1.5 if index < 5 else 2.5
                tracking_limit = 1.5 if index < 5 else 3.0
                display_tracking_tolerance = 0.25 if index < 5 else 0.5
                safe = safe and abs(moved) <= movement_limit and abs(error) <= tracking_limit
                moved_joints += int(abs(moved) >= 0.05)
                tracking_joints += int(abs(error) <= display_tracking_tolerance)
                rows.append(
                    f"  {key}: before={before:.4f}, target={target:.4f}, "
                    f"after={actual:.4f}, moved={moved:+.4f}, error={error:+.4f}"
                )
            with self._ai_process_lock:
                manual_proc = self._manual_step_process
                manual_session_alive = bool(
                    manual_proc is not None
                    and manual_proc.poll() is None
                    and self._manual_step_ready
                )
            continue_sequence = safe and manual_session_alive
            self.after(
                0,
                lambda r=rows,
                p=safe,
                m=moved_joints,
                t=tracking_joints,
                c=continue_sequence: self.log_ai(
                    f"Supervised Step Safety: {'PASS' if p else 'FAIL'}\n"
                    + "\n".join(r)
                    + f"\n  Observed movement: {m}/6 joints"
                    + f"\n  Within target tolerance: {t}/6 joints"
                    + "\n  Commands sent: exactly 1\n"
                    + (
                        "  Policy sequence: ready for next confirmed timestep\n"
                        if c
                        else "  Policy sequence: next preparation starts fresh\n"
                    )
                ),
            )
            self.after(
                0,
                lambda p=safe: self._update_training_progress_display(
                    f"Supervised Step Safety: {'PASS' if p else 'FAIL'} — 1 command"
                ),
            )
        except subprocess.TimeoutExpired:
            self.after(
                0,
                lambda: self.log_ai(
                    "Supervised Step: timed out — command status unknown; do not retry\n"
                ),
            )
        except Exception as exc:
            self.after(
                0,
                lambda e=str(exc): self.log_ai(f"Supervised Step: error — {e}\n"),
            )
        finally:
            with self._ai_process_lock:
                self._manual_step_continue_sequence = continue_sequence
                self._manual_step_last_verified_at = (
                    time.monotonic() if continue_sequence else None
                )
            self._supervised_step_executing = False
            self._supervised_step_prepared = None
            self.after(0, self._invalidate_gripper_safety_context)
            self.after(0, self.update_ai_button_states)

    def gripper_only_test(self):
        self._supervised_step_prepared = None
        self.btn_supervised_step.configure(state="disabled")
        current_context = self._current_gripper_safety_context()
        if (
            not getattr(self, "_live_print_passed", False)
            or self._live_print_context != current_context
        ):
            self.log_ai("Gripper-Only: Live Preview must pass first.\n")
            return
        try:
            max_delta = self._validated_gripper_delta(self.gripper_delta_var.get())
        except (TypeError, ValueError) as exc:
            self.log_ai(f"Gripper-Only: invalid safety delta - {exc}\n")
            return
        # Launch preparation in background
        self._update_training_progress_display("Gripper-Only: preparing...")
        self.btn_gripper_only.configure(state="disabled")
        import threading as _thr

        thr = _thr.Thread(
            target=self._run_gripper_prepare,
            args=(current_context, max_delta),
            daemon=True,
        )
        thr.start()

    def _run_gripper_prepare(self, prepared_context, max_delta):
        """Run preparation, then show confirmation dialog."""
        try:
            project_root = Path(__file__).resolve().parent.parent
            wsl_script = self._to_wsl_path(
                str(project_root / "scripts" / "run_gripper_test.py")
            )
            venv = "/home/pavlo/telerobot-venv-0.6/bin/python"
            ckpt = self.ckpt_path_var.get()
            wsl_ckpt = self._to_wsl_path(ckpt)
            ds_path = self.dataset_path_var.get()
            wsl_ds = self._to_wsl_path(ds_path) if ds_path else ""
            max_delta_val = str(max_delta)
            bridge_mode = getattr(self, "camera_bridge_var", None)
            is_bridge = bridge_mode.get() if bridge_mode else False
            camera_mode = "windows_bridge" if is_bridge else "direct_wsl"

            proc = subprocess.Popen(
                [
                    "wsl.exe",
                    venv,
                    wsl_script,
                    wsl_ckpt,
                    wsl_ds,
                    "--camera-mode",
                    camera_mode,
                    "--max-delta",
                    max_delta_val,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._register_ai_process("gripper preparation", proc)

            def _prepare_progress(line):
                stripped = line.strip()
                if stripped.startswith("[progress]"):
                    msg = stripped.replace("[progress] ", "")
                    self.after(
                        0, lambda m=msg: self._update_training_progress_display(m)
                    )

            full, _stderr = self._collect_ai_process_output(
                proc, 180, _prepare_progress
            )

            start = full.find("__GRIPPER_JSON_START__")
            end = full.find("__GRIPPER_JSON_END__")
            if start != -1 and end != -1:
                data = json.loads(full[start + len("__GRIPPER_JSON_START__") : end])
                if data.get("stage") == "prepared" and data.get("passed"):
                    if prepared_context != self._current_gripper_safety_context():
                        raise RuntimeError("Policy or backend context changed during preparation")
                    # Store prepared command
                    self._gripper_prepared = {
                        "action": data["proposed_action"],
                        "data": data,
                        "context": prepared_context,
                        "prepared_at": time.monotonic(),
                    }
                    self.after(0, self._show_gripper_dialog)
                    return
                else:
                    error = data.get("error", "unknown")
                    self.after(
                        0, lambda: self.log_ai(f"Gripper-Only: FAIL \u2014 {error}\n")
                    )
            else:
                self.after(0, lambda: self.log_ai(f"Gripper-Only: no result\n"))
            self.after(
                0, lambda: self._update_training_progress_display("Gripper-Only: FAIL")
            )
            self.after(0, lambda: self.btn_gripper_only.configure(state="normal"))
            self.after(0, self.update_ai_button_states)
        except subprocess.TimeoutExpired:
            self.after(0, lambda: self.log_ai("Gripper-Only: preparation timed out\n"))
            self.after(0, lambda: self.btn_gripper_only.configure(state="normal"))
        except Exception as e:
            self.after(0, lambda: self.log_ai(f"Gripper-Only error: {str(e)}\n"))
            self.after(0, lambda: self.btn_gripper_only.configure(state="normal"))

    def _show_gripper_dialog(self):
        """Show detailed confirmation dialog before sending gripper command."""
        if not self._gripper_prepared:
            return
        data = self._gripper_prepared["data"]
        action = self._gripper_prepared["action"]

        # Build dialog text
        lines = [
            "GRIPPER-ONLY COMMAND \u2014 CONFIRMATION REQUIRED",
            "",
            f"Checkpoint: {self.ckpt_path_var.get()}",
            f"Max delta: {data.get('max_delta', '?')}",
            "",
            f"Normalized gripper:  {data.get('normalized_gripper', '?'):.4f}",
            f"Postprocessed target:{data.get('postprocessed_gripper', '?'):.4f}",
            f"Current position:    {data.get('current_gripper_pos', '?'):.4f}",
            f"Unclamped delta:     {data.get('unclamped_delta', '?'):.4f}",
            f"Clamped delta:       {data.get('clamped_delta', '?'):.4f}",
            f"Final target:        {data.get('final_gripper_target', '?'):.4f}",
            "",
            "Proposed command (.pos keys):",
        ]
        for k, v in action.items():
            lines.append(f"  {k}: {v:.4f}")
        lines += [
            "",
            "All five arm joints will be held at current positions.",
            "Exactly ONE motor command will be sent.",
            "VR/reset motor dispatch pauses until after-state verification.",
            "No autonomous rollout will run.",
        ]

        dialog = ctk.CTkToplevel(self)
        dialog.title("Gripper-Only Confirmation")
        dialog.geometry("520x500")
        dialog.transient(self)
        dialog.grab_set()

        textbox = ctk.CTkTextbox(dialog, width=480, height=380, font=("Consolas", 11))
        textbox.pack(padx=20, pady=(20, 10))
        textbox.insert("1.0", "\n".join(lines))
        textbox.configure(state="disabled")

        btn_frame = ctk.CTkFrame(dialog, fg_color="transparent")
        btn_frame.pack(fill="x", padx=20, pady=(0, 20))

        def on_cancel():
            self._gripper_prepared = None
            dialog.destroy()
            self.log_ai("Gripper-Only: cancelled \u2014 0 commands sent\n")
            self._update_training_progress_display("Gripper-Only: cancelled")
            self.btn_gripper_only.configure(state="normal")
            self.update_ai_button_states()

        def on_send():
            prepared = self._gripper_prepared
            self._gripper_prepared = None
            if prepared is None:
                return
            if time.monotonic() - prepared["prepared_at"] > 30.0:
                dialog.destroy()
                self.log_ai("Gripper-Only: confirmation expired - prepare again.\n")
                self._update_training_progress_display("Gripper-Only: expired")
                self.update_ai_button_states()
                return
            if prepared["context"] != self._current_gripper_safety_context():
                dialog.destroy()
                self.log_ai("Gripper-Only: context changed - prepare again.\n")
                self._update_training_progress_display("Gripper-Only: invalidated")
                self.update_ai_button_states()
                return
            dialog.destroy()
            self._update_training_progress_display("Gripper-Only: sending...")
            import threading as _thr

            thr = _thr.Thread(
                target=self._execute_gripper_command,
                args=(prepared,),
                daemon=True,
            )
            thr.start()

        cancel_btn = ctk.CTkButton(btn_frame, text="Cancel", command=on_cancel)
        cancel_btn.pack(side="left", padx=(0, 10))
        cancel_btn.focus_set()

        send_btn = ctk.CTkButton(
            btn_frame,
            text="Send One Gripper Command",
            fg_color="#8a5000",
            hover_color="#6a3d00",
            command=on_send,
        )
        send_btn.pack(side="left")

        dialog.protocol("WM_DELETE_WINDOW", on_cancel)

    def _execute_gripper_command(self, prepared):
        """Send one gripper command via WSL subprocess, then verify."""
        data = prepared["data"]

        try:
            if prepared["context"] != self._current_gripper_safety_context():
                raise RuntimeError("Policy or backend context changed before execution")
            project_root = Path(__file__).resolve().parent.parent
            wsl_script = self._to_wsl_path(
                str(project_root / "scripts" / "_send_gripper_command.py")
            )
            venv = "/home/pavlo/telerobot-venv-0.6/bin/python"
            request_json = json.dumps(
                self._create_signed_gripper_request(prepared), allow_nan=False
            )

            proc = subprocess.Popen(
                ["wsl.exe", venv, "-u", wsl_script],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._register_ai_process("gripper execution", proc)
            with self._ai_process_lock:
                dispatch_allowed = (
                    not self._shutdown_in_progress
                    and prepared["context"] == self._current_gripper_safety_context()
                )
                if dispatch_allowed:
                    proc.stdin.write(request_json)
                    proc.stdin.close()
            if not dispatch_allowed:
                self._terminate_process_tree(proc)
                self._unregister_ai_process(proc)
                raise RuntimeError(
                    "Policy or backend context changed before command dispatch"
                )
            self._gripper_exec_finalized = False

            def _execution_progress(line):
                stripped = line.strip()
                if getattr(self, "_gripper_exec_finalized", False):
                    return
                if stripped.startswith("[progress]"):
                    msg = stripped.replace("[progress] ", "")
                    if "Sending" in msg:
                        self.after(
                            0,
                            lambda: self._update_training_progress_display(
                                "Gripper-Only: sending one confirmed command..."
                            ),
                        )
                    else:
                        self.after(
                            0, lambda m=msg: self._update_training_progress_display(m)
                        )
                elif stripped.startswith("__GRIPPER_EXEC_JSON_START__"):
                    pass

            full, _stderr = self._collect_ai_process_output(
                proc, 30, _execution_progress
            )
            self._gripper_exec_finalized = True

            if proc.returncode != 0 and "__GRIPPER_EXEC_JSON_START__" not in full:
                last = full.strip()[-300:] if full.strip() else "(no output)"
                self.after(
                    0,
                    lambda: self.log_ai(
                        f"Gripper-Only: FAIL before acknowledgement - command result unknown\n"
                        f"Error: {last}\n"
                    ),
                )
                self.after(
                    0,
                    lambda: self._update_training_progress_display(
                        "Gripper-Only: FAIL - commands unknown"
                    ),
                )
                self.after(0, lambda: self.btn_gripper_only.configure(state="normal"))
                self._gripper_prepared = None
                return

            # Parse execution result
            start = full.find("__GRIPPER_EXEC_JSON_START__")
            end = full.find("__GRIPPER_EXEC_JSON_END__")
            if start == -1 or end == -1:
                self.after(
                    0,
                    lambda: self.log_ai(
                        "Gripper-Only: no execution result - command status unknown\n"
                    ),
                )
                self.after(0, lambda: self.btn_gripper_only.configure(state="normal"))
                self._gripper_prepared = None
                return

            exec_data = json.loads(
                full[start + len("__GRIPPER_EXEC_JSON_START__") : end]
            )
            commands_sent = exec_data.get("motor_commands_sent", "unknown")
            if not exec_data.get("passed"):
                error = exec_data.get("error", "unknown execution failure")
                self.after(
                    0,
                    lambda e=error, c=commands_sent: self.log_ai(
                        f"Gripper-Only: FAIL - commands sent: {c}\nError: {e}\n"
                    ),
                )
                self.after(
                    0,
                    lambda c=commands_sent: self._update_training_progress_display(
                        f"Gripper-Only: FAIL - commands: {c}"
                    ),
                )
                self.after(0, lambda: self.btn_gripper_only.configure(state="normal"))
                return
            if proc.returncode != 0 or commands_sent != 1:
                raise RuntimeError("Execution result and process status disagree")

            after_state = exec_data.get("after_state")
            before_state = data.get("current_state")
            if (
                not isinstance(after_state, list)
                or len(after_state) != 6
                or not all(
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                    for value in after_state
                )
            ):
                raise RuntimeError("Verified after-state is incomplete or invalid")
            if not isinstance(before_state, list) or len(before_state) != 6:
                raise RuntimeError("Prepared before-state is incomplete")
            before_gripper = data.get("current_gripper_pos", 0)

            arm_drift = [abs(after_state[i] - before_state[i]) for i in range(5)]
            max_drift = max(arm_drift) if arm_drift else 0
            passed = max_drift < 1.0

            self.after(
                0,
                lambda: self.log_ai(
                    f"Gripper-Only: {'PASS' if passed else 'WARN' if max_drift < 2.0 else 'FAIL'}\n"
                    f"  Before: {before_gripper:.4f}\n"
                    f"  Target: {data.get('final_gripper_target', '?'):.4f}\n"
                    f"  After:  {after_state[5]:.4f}\n"
                    f"  Max arm drift: {max_drift:.4f}\n"
                    f"  Commands sent: 1\n"
                ),
            )
            self.after(
                0,
                lambda: self._update_training_progress_display(
                    f"Gripper-Only: {'PASS' if passed else 'FAIL'} \u2014 1 command"
                ),
            )
            self._gripper_prepared = None
            self.after(0, lambda: self.btn_gripper_only.configure(state="normal"))

        except subprocess.TimeoutExpired:
            self._gripper_exec_finalized = True
            self._gripper_prepared = None
            self.after(
                0,
                lambda: self.log_ai(
                    "Gripper-Only: execution timed out - command status unknown; "
                    "do not retry\n"
                ),
            )
            self.after(0, lambda: self.btn_gripper_only.configure(state="normal"))
        except Exception as e:
            self.after(
                0,
                lambda: self.log_ai(f"Gripper-Only: execution error \u2014 {str(e)}\n"),
            )
            self.after(0, lambda: self.btn_gripper_only.configure(state="normal"))
            self._gripper_prepared = None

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

        # Checkpoint requirements
        ckpt_cameras = set(
            k.replace("observation.images.", "")
            for k in config.get("input_features", {})
            if k.startswith("observation.images.")
        )
        output_feats = config.get("output_features", {})
        action_shape = output_feats.get("action", {}).get("shape", [])
        ckpt_action_dim = action_shape[0] if action_shape else None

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

        ds_features = ds_info.get("features", {})
        ds_cameras = set(
            k.replace("observation.images.", "")
            for k in ds_features
            if k.startswith("observation.images.")
        )
        ds_action_shape = ds_features.get("action", {}).get("shape", [])
        ds_state_shape = ds_features.get("observation.state", {}).get("shape", [])

        # Check action dim
        ds_action_dim = ds_action_shape[0] if ds_action_shape else None
        if (
            ckpt_action_dim is not None
            and ds_action_dim is not None
            and ckpt_action_dim != ds_action_dim
        ):
            return (
                False,
                f"Action dim mismatch: checkpoint {ckpt_action_dim} vs dataset {ds_action_dim}",
                None,
            )

        # Check cameras
        if ckpt_cameras == ds_cameras:
            return True, "Compatible", None

        # Try known mapping: right_wrist -> wrist
        known_map = {"right_wrist": "wrist"}
        mapped_ckpt = set(known_map.get(c, c) for c in ckpt_cameras)
        if mapped_ckpt == ds_cameras:
            return (
                True,
                f"Compatible with camera mapping: right_wrist -> wrist",
                known_map,
            )

        # Mismatch
        missing = ckpt_cameras - ds_cameras
        extra = ds_cameras - ckpt_cameras
        parts = []
        if missing:
            parts.append(f"checkpoint needs {missing}")
        if extra:
            parts.append(f"dataset has extra {extra}")
        return False, "Camera mismatch: " + ", ".join(parts), None

    def test_offline(self):
        ckpt = self.ckpt_path_var.get()
        ds_path = self.dataset_path_var.get()
        if not ckpt or not ds_path:
            self.log_ai("⚠️ Select checkpoint and dataset first.\n")
            return
        if not getattr(self, "_ckpt_valid", False):
            self.log_ai("⚠️ Checkpoint not valid.\n")
            return
        compatible, reason, camera_map = self._check_offline_compatibility()
        if not compatible:
            self.log_ai(f"⚠️ Checkpoint/Dataset Status: Incompatible — {reason}\n")
            return
        if camera_map:
            self.log_ai(f"Compatible with camera mapping: {camera_map}\n")
        # Show preparing immediately (synchronous, before thread)
        self._update_training_progress_display("Offline test: preparing...")
        # Disable button
        if hasattr(self, "btn_test_offline") and self.btn_test_offline:
            self.btn_test_offline.configure(state="disabled")
        import threading as _thr

        thr = _thr.Thread(
            target=self._run_offline_test, args=(ckpt, ds_path), daemon=True
        )
        thr.start()

    def _run_offline_test(self, ckpt_path, ds_path):
        try:
            project_root = Path(__file__).resolve().parent.parent
            script = str(project_root / "scripts" / "run_offline_inference.py")
            wsl_script = self._to_wsl_path(script)
            wsl_ckpt = self._to_wsl_path(ckpt_path)
            wsl_ds = self._to_wsl_path(ds_path)
            report_path = self.runtime_dir / "offline_policy_diagnostics.json"
            wsl_report = self._to_wsl_path(str(report_path))
            venv = "/home/pavlo/telerobot-venv-0.6/bin/python"

            argv = [
                "wsl.exe",
                venv,
                wsl_script,
                wsl_ckpt,
                wsl_ds,
                "--samples",
                "200",
                "--report",
                wsl_report,
            ]

            # Preflight: verify checkpoint exists in WSL
            for check_path, label in [
                (wsl_ckpt, "checkpoint dir"),
                (f"{wsl_ckpt}/pretrained_model/config.json", "config.json"),
                (f"{wsl_ckpt}/pretrained_model/model.safetensors", "model.safetensors"),
            ]:
                chk = subprocess.run(
                    [
                        "wsl.exe",
                        "test",
                        "-f"
                        if label.endswith(".json") or label.endswith(".safetensors")
                        else "-d",
                        check_path,
                    ],
                    capture_output=True,
                    timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if chk.returncode != 0:
                    self.after(
                        0,
                        lambda l=label, p=check_path: self.log_ai(
                            f"Offline test: {l} not found in WSL: {p}\n"
                        ),
                    )
                    self.after(
                        0,
                        lambda: self._update_training_progress_display(
                            "Offline test: FAIL — checkpoint not found in WSL"
                        ),
                    )
                    self.after(
                        0,
                        lambda: (
                            self.btn_test_offline.configure(state="normal")
                            if hasattr(self, "btn_test_offline")
                            and self.btn_test_offline
                            else None
                        ),
                    )
                    return

            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._register_ai_process("offline test", proc)

            def _offline_progress(line):
                stripped = line.strip()
                if stripped.startswith("[progress]"):
                    msg = stripped.replace("[progress] stage=", "Offline test: ")
                    self.after(
                        0, lambda m=msg: self._update_training_progress_display(m)
                    )

            full_stdout, full_stderr = self._collect_ai_process_output(
                proc, 300, _offline_progress
            )
            returncode = proc.returncode

            if returncode != 0:
                err_msg = (
                    full_stderr.strip() or full_stdout.strip()[-200:]
                    if full_stdout.strip()
                    else "(no output)"
                )
                self.after(
                    0,
                    lambda: self.log_ai(
                        f"Offline test: FAIL (exit {returncode})\n"
                        f"Command: {' '.join(argv)}\n"
                        f"Stderr: {err_msg[:500]}\n"
                    ),
                )
                self.after(
                    0,
                    lambda: self._update_training_progress_display(
                        "Offline test: FAIL"
                    ),
                )
                self.after(
                    0,
                    lambda: (
                        self.btn_test_offline.configure(state="normal")
                        if hasattr(self, "btn_test_offline") and self.btn_test_offline
                        else None
                    ),
                )
                return

            # Parse JSON from markers
            start = full_stdout.find("__VALIDATION_JSON_START__")
            end = full_stdout.find("__VALIDATION_JSON_END__")
            if start == -1 or end == -1:
                last_lines = "\n".join(full_stdout.splitlines()[-20:])
                self.after(
                    0,
                    lambda: self.log_ai(
                        f"Offline test: report parsing failed\n"
                        f"Last 20 stdout lines:\n{last_lines[:1000]}\n"
                    ),
                )
                self.after(
                    0,
                    lambda: self._update_training_progress_display(
                        "Offline test: report parsing failed"
                    ),
                )
                self.after(
                    0,
                    lambda: (
                        self.btn_test_offline.configure(state="normal")
                        if hasattr(self, "btn_test_offline") and self.btn_test_offline
                        else None
                    ),
                )
                return

            data = json.loads(
                full_stdout[start + len("__VALIDATION_JSON_START__") : end]
            )
            passed = data.get("passed", False)
            samples = data.get("samples_checked", "?")
            avg_ms = round(data.get("avg_inference_time_s", 0) * 1000, 1)
            shape = data.get("output_shape", [])
            saturation = data.get("saturation", {})
            envelope = data.get("safety_envelope_simulation", {})
            gate_passed = data.get("sampled_saturation_gate_passed", False)

            def _fmt(value):
                try:
                    return f"{float(value):.3f}"
                except (TypeError, ValueError):
                    return "?"

            result_line = (
                f"Offline test: {'PASS' if passed else 'FAIL'} — "
                f"{samples} samples, "
                f"{avg_ms} ms avg, "
                f"output {shape}"
            )
            diagnostic_lines = [
                result_line,
                "Sampled saturation gate: "
                + ("PASS" if gate_passed else "BLOCKED"),
                f"Action normalization: {data.get('normalization', {}).get('action_mode', 'unknown')}",
                f"Arm hard saturation hits: {saturation.get('arm_hard_saturation_hits', '?')}",
                f"Arm near-boundary hits: {saturation.get('arm_near_boundary_hits', '?')}",
                f"Arm outside-dataset hits: {saturation.get('arm_outside_dataset_hits', '?')}",
                "Offline safety-envelope simulation: "
                + (
                    "PASS"
                    if envelope.get("candidate_gate_passed", False)
                    else "BLOCKED"
                ),
                "  Simulation only — execution remains blocked",
                f"  Arm coordinates corrected: {envelope.get('corrected_arm_coordinate_count', '?')}",
                f"  Arm coordinates rejected: {envelope.get('rejected_arm_coordinate_count', '?')}",
                "  Maximum arm correction: "
                + _fmt(envelope.get("absolute_arm_correction", {}).get("max")),
            ]
            for joint in saturation.get("joints", []):
                boundary = joint.get("boundary", {})
                delta = joint.get("absolute_target_delta", {})
                recorded_delta = joint.get("absolute_recorded_target_delta", {})
                raw = joint.get("prediction_raw", {})
                diagnostic_lines.append(
                    f"  {joint.get('name', '?')}: "
                    f"pred=[{_fmt(raw.get('min'))}, {_fmt(raw.get('max'))}] "
                    f"near={boundary.get('prediction_near_count', '?')} "
                    f"hard={boundary.get('hard_sample_count', '?')} "
                    f"outside={boundary.get('outside_dataset_count', '?')} "
                    f"|policy delta| p99={_fmt(delta.get('q99'))} "
                    f"|recorded delta| p99={_fmt(recorded_delta.get('q99'))}"
                )
            for event in saturation.get("events", [])[:5]:
                diagnostic_lines.append(
                    f"  event episode={event.get('episode_index', '?')} "
                    f"frame={event.get('frame_index', '?')} "
                    f"joint={event.get('joint', '?')} "
                    f"prediction={_fmt(event.get('prediction_raw'))}"
                )
            diagnostic_lines.append(f"Report: {report_path}")
            diagnostic_text = "\n".join(diagnostic_lines) + "\n"
            self.after(0, lambda text=diagnostic_text: self.log_ai(text))
            self.after(
                0, lambda r=result_line: self._update_training_progress_display(r)
            )
            self.after(
                0,
                lambda: (
                    self.btn_test_offline.configure(state="normal")
                    if hasattr(self, "btn_test_offline") and self.btn_test_offline
                    else None
                ),
            )

        except subprocess.TimeoutExpired:
            self.after(0, lambda: self.log_ai("Offline test: timed out\n"))
            self.after(
                0,
                lambda: self._update_training_progress_display(
                    "Offline test: timed out"
                ),
            )
            self.after(
                0,
                lambda: (
                    self.btn_test_offline.configure(state="normal")
                    if hasattr(self, "btn_test_offline") and self.btn_test_offline
                    else None
                ),
            )
        except Exception as e:
            self.after(
                0, lambda err=str(e): self.log_ai(f"Offline test error: {err}\n")
            )
            self.after(
                0, lambda: self._update_training_progress_display("Offline test: error")
            )
            self.after(
                0,
                lambda: (
                    self.btn_test_offline.configure(state="normal")
                    if hasattr(self, "btn_test_offline") and self.btn_test_offline
                    else None
                ),
            )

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
        self.btn_stop_training.configure(
            state="normal" if train_running else "disabled"
        )
        # Live Preview: valid checkpoint + compatible dataset
        ckpt_valid = getattr(self, "_ckpt_valid", False)
        live_ok = ckpt_valid and ds_valid
        self.btn_live_print.configure(state="normal" if live_ok else "disabled")
        # Gripper-Only: requires Live Print pass in current session
        gripper_ok = (
            getattr(self, "_live_print_passed", False)
            and self._live_print_context == self._current_gripper_safety_context()
            and self._backend_session_id is not None
            and self.server_process is not None
            and self.server_process.poll() is None
        )
        self.btn_gripper_only.configure(state="normal" if gripper_ok else "disabled")
        step = getattr(self, "_supervised_step_prepared", None)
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
        step_ready = (
            step is not None
            and not getattr(self, "_supervised_step_executing", False)
            and step.get("context") == self._current_gripper_safety_context()
            and manual_step_proposal_is_fresh(step.get("prepared_at", 0))
            and backend_ok
        )
        session_loading = (
            self._manual_step_process is not None
            and self._manual_step_process.poll() is None
            and not self._manual_step_ready
        )
        pending = self._manual_step_pending is not None
        if getattr(self, "_supervised_step_executing", False):
            step_text = "Step In Progress..."
        elif step_ready:
            step_text = "Review & Send Step"
        elif session_loading:
            step_text = "Loading Manual Mode..."
        elif pending:
            step_text = "Running Inference..."
        else:
            step_text = "Run One Supervised Step"
        step_available = bool(
            step_ready
            or (
                ckpt_valid
                and ds_valid
                and backend_ok
                and not session_loading
                and not pending
                and not getattr(self, "_supervised_step_executing", False)
            )
        )
        self.btn_supervised_step.configure(
            text=step_text,
            state="normal" if step_available else "disabled",
        )
        manual_running = (
            self._manual_step_process is not None
            and self._manual_step_process.poll() is None
        )
        if hasattr(self, "btn_manual_step_stop"):
            self.btn_manual_step_stop.configure(
                state="normal" if manual_running else "disabled"
            )

        # Offline diagnostics button
        if hasattr(self, "btn_test_offline"):
            self.btn_test_offline.configure(
                state="normal" if ckpt_valid and ds_valid else "disabled"
            )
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
        script_path = f"{project_wsl}/scripts/prepare_training_resume.py"
        command = [
            "wsl.exe",
            f"{WSL_VENV_PATH}/bin/python",
            script_path,
            "--checkpoint",
            checkpoint,
        ]
        if prepare:
            command.append("--prepare")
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
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        try:
            report = json.loads(lines[-1]) if lines else {}
        except json.JSONDecodeError:
            report = {}
        if result.returncode != 0 or not report.get("resumable"):
            detail = report.get("error") or result.stderr.strip() or "unknown error"
            raise ValueError(f"Selected checkpoint cannot resume: {detail}")
        return report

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
                    confirmed = messagebox.askyesno(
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

        output_name = self.train_output_var.get().strip()
        if not output_name:
            output_name = "telerobot_training_run"
        output_dir = f"/home/pavlo/telerobot_outputs/train/{output_name}"
        log_dir = "/home/pavlo/telerobot_outputs/train/logs"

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
            output_dir = f"/home/pavlo/telerobot_outputs/train/{output_name}"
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
            quoted_arguments = " ".join(
                shlex.quote(argument) for argument in train_arguments
            )
            cmd = [
                "wsl",
                "bash",
                "-c",
                f"set -o pipefail; cd {shlex.quote(project_wsl)} && "
                f"mkdir -p {shlex.quote(log_dir)} && "
                f"{shlex.quote(train_bin)} {quoted_arguments} "
                f"2>&1 | tee {shlex.quote(log_path)}",
            ]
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
        import re

        if not hasattr(self, "_train_step"):
            self._train_step = 0
        if not hasattr(self, "_train_total"):
            self._train_total = 0
        if not hasattr(self, "_train_loss"):
            self._train_loss = None
        if not hasattr(self, "_train_sps"):
            self._train_sps = None

        # Check ALL patterns — don't return after first match
        # Loss parsing: extract and store, update display if we have step
        if "loss:" in stripped.lower():
            m_step = re.search(r"step:\s*(\d+)", stripped, re.IGNORECASE)
            m_loss = re.search(r"loss:\s*([\d.]+)", stripped, re.IGNORECASE)
            if m_loss:
                self._train_loss = float(m_loss.group(1))
            if m_step:
                self._train_step = int(m_step.group(1))
            loss_str = (
                f"Loss: {self._train_loss:.3f}"
                if self._train_loss is not None
                else "Loss: waiting..."
            )
            text = f"Training: {self._train_step} / {self._train_total} — {loss_str}"
            self._update_training_progress_display(text)

        # Saving checkpoint
        if "saving checkpoint" in stripped.lower():
            m = re.search(r"checkpoint\s*(\d+)", stripped, re.IGNORECASE)
            ckpt = m.group(1) if m else "?"
            loss_str = (
                f" — Loss: {self._train_loss:.3f}"
                if self._train_loss is not None
                else ""
            )
            text = f"Saving checkpoint {ckpt}{loss_str}"
            self._update_training_progress_display(text)

        # tqdm progress (always parse, don't return if loss was also found)
        if "%" in stripped and "|" in stripped:
            m_step = re.search(r"(\d+)/(\d+)", stripped)
            m_pct = re.search(r"(\d+)%", stripped)
            m_sps = re.search(r"([\d.]+)step/s", stripped)
            if m_step:
                self._train_step = int(m_step.group(1))
                self._train_total = int(m_step.group(2))
                pct = m_pct.group(1) if m_pct else "?"
                if m_sps:
                    self._train_sps = m_sps.group(1)
                loss_str = (
                    f"Loss: {self._train_loss:.3f}"
                    if self._train_loss is not None
                    else "Loss: waiting..."
                )
                sps_str = f" — {self._train_sps} steps/s" if self._train_sps else ""
                text = f"Training: {self._train_step} / {self._train_total} — {pct}%{sps_str} — {loss_str}"
                self._update_training_progress_display(text)

    def open_training_output_folder(self):
        """Open the training output folder in Windows Explorer via WSL."""
        # Prefer stored actual path (may have timestamp appended)
        wsl_path = getattr(self, "_actual_output_dir", None)
        if not wsl_path:
            output_name = self.train_output_var.get().strip()
            if not output_name:
                return
            wsl_path = f"/home/pavlo/telerobot_outputs/train/{output_name}"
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

    def open_training_logs(self):
        """Open the training logs folder via WSL explorer."""
        wsl_path = "/home/pavlo/telerobot_outputs/train/logs"
        self.log_ai(f"📂 Opening training logs via WSL: {wsl_path}\n")
        try:
            subprocess.run(
                ["wsl.exe", "bash", "-lc", f'cd "{wsl_path}" && explorer.exe .'],
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW
                if sys.platform == "win32"
                else 0,
            )
        except Exception as e:
            self.log_ai(f"⚠️ Could not open logs: {e}\n")

    def _to_windows_path(self, path):
        """Convert a WSL path like /home/pavlo/... to a Windows-accessible path.
        Uses wsl wslpath -w for WSL paths. Returns path as-is for Windows paths."""
        if not path:
            return path
        if path.startswith("/"):
            # WSL path — convert via wslpath
            try:
                result = subprocess.run(
                    ["wsl", "wslpath", "-w", path],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0 and result.stdout.strip():
                    return result.stdout.strip()
            except Exception:
                pass
        return path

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
        concrete = f"{output_dir.rstrip('/')}/checkpoints/{int(completed_step):06d}"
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
        try:
            data = json.loads(TRAINING_RUN_LINKS_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _local_path_key(path):
        return str(path or "").replace("\\", "/").rstrip("/").casefold()

    def _trained_runs_for_dataset(self, dataset_path):
        """Return registered checkpoints associated with one local dataset."""
        dataset_key = self._local_path_key(dataset_path)
        if not dataset_key:
            return []
        matches = []
        for checkpoint, metadata in self._load_training_run_links().items():
            if not isinstance(metadata, dict):
                continue
            if self._local_path_key(metadata.get("dataset_path")) != dataset_key:
                continue
            checkpoint = str(checkpoint).replace("\\", "/").rstrip("/")
            parts = checkpoint.split("/")
            checkpoint_name = parts[-1]
            if len(parts) >= 3 and parts[-2] == "checkpoints":
                run_name = parts[-3]
            else:
                run_name = parts[-2] if len(parts) >= 2 else "run"
            policy = str(metadata.get("policy") or "").upper()
            step = metadata.get("step")
            details = [value for value in (policy, f"step {step}" if step else "") if value]
            label = f"{run_name} / {checkpoint_name}"
            if details:
                label += f" — {', '.join(details)}"
            matches.append((label, checkpoint, int(step or 0)))
        return sorted(matches, key=lambda item: (item[2], item[0]), reverse=True)

    def _refresh_trained_run_choices(self):
        menu = getattr(self, "trained_run_menu", None)
        if menu is None:
            return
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
            self.trained_run_var.set(text)
            menu.configure(values=[text], state="disabled")
            return
        current = self._to_wsl_path(self.ckpt_path_var.get().strip()).rstrip("/")
        selected = next(
            (label for label, checkpoint in choices.items() if checkpoint == current),
            None,
        )
        should_load = selected is None
        if selected is None:
            selected = next(iter(choices))
        self.trained_run_var.set(selected)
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

    def _remember_training_run(self, checkpoint_path, dataset_path, **metadata):
        """Persist the local dataset associated with one trained checkpoint."""
        key = str(checkpoint_path).replace("\\", "/").rstrip("/")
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
        key = str(checkpoint_path).replace("\\", "/").rstrip("/")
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
                linked = links.get(resolved.replace("\\", "/").rstrip("/"), {})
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
        checkpoint = self._to_wsl_path(checkpoint).replace("\\", "/").rstrip("/")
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
        """Convert a Windows path to a WSL path.
        Handles C:\\... -> /mnt/c/..., \\wsl.localhost\\... -> /home/..."""
        if not path:
            return path
        if path.startswith("/") and not path.startswith("//"):
            return path  # Already a WSL path
        # Parse WSL UNC paths directly. Passing them back through wslpath can
        # strip their separators and produce a bogus /mnt/c/... path.
        normalized = str(path).replace("\\", "/")
        unc_match = re.match(
            r"^//(?:wsl\.localhost|wsl\$)/[^/]+(?P<linux_path>/.*)$",
            normalized,
            flags=re.IGNORECASE,
        )
        if unc_match:
            return unc_match.group("linux_path")
        # Standard Windows path: C:\\... -> /mnt/c/...
        wsl = normalized
        if ":" in wsl:
            drive = wsl[0].lower()
            return f"/mnt/{drive}{wsl[2:]}"
        return path

    def log_to_terminal(self, text):
        if not getattr(self, "terminal", None):
            return
        clean_text = text.strip("\r\n")
        if not clean_text:
            return

        debug_enabled = (
            getattr(self, "debug_logs_var", None) is not None
            and self.debug_logs_var.get()
        )

        if should_hide_log_line(clean_text, debug_enabled=debug_enabled):
            return

        is_progress = clean_text.startswith("⏱ Loop") or clean_text.startswith("Loop")

        if getattr(self, "last_line_is_progress", False) and is_progress:
            self.terminal.delete("end-2c linestart", "end-1c")
            self.terminal.insert("end", clean_text + "\n")
        else:
            self.terminal.insert("end", clean_text + "\n")

        self.last_line_is_progress = is_progress
        self.terminal.see("end")
        if self._webxr_log_active:
            try:
                self._webxr_log_queue.put_nowait(clean_text)
            except queue.Full:
                try:
                    self._webxr_log_queue.get_nowait()
                    self._webxr_log_queue.put_nowait(clean_text)
                except (queue.Empty, queue.Full):
                    pass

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
                self.terminal.after(0, self.log_to_terminal, line)
                if "Starting teleop loop" in line:
                    self.after(0, self._on_backend_ready)
        process.stdout.close()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        self.after(0, lambda p=process: self._handle_backend_exit(p))

    def _handle_backend_exit(self, process):
        if self.server_process is not process:
            return
        self.server_process = None
        self._invalidate_gripper_safety_context()
        self._clear_action_secret()
        self._backend_session_id = None
        self._dataset_pose_executing = False
        self._policy_start_after_pose = False
        self._policy_return_pose_after_stop = False
        self._cancel_pending_policy_launch()
        if hasattr(self, "dataset_pose_status_label"):
            self.dataset_pose_status_label.configure(
                text="Dataset start pose: backend stopped", text_color="gray"
            )
        if not self._shutdown_in_progress:
            try:
                self.stop_camera_bridge()
            except Exception:
                pass
            if hasattr(self, "btn_estop"):
                self.btn_estop.configure(state="disabled")
            if hasattr(self, "btn_return_start"):
                self.btn_return_start.configure(state="disabled")
            self.btn_launch.configure(
                state="normal",
                text="LAUNCH SERVER",
                fg_color="green",
                hover_color="darkgreen",
            )
            returncode = process.poll()
            if returncode == 0:
                detail = "normally (code 0)"
            elif returncode is None:
                detail = "with an unknown status"
            else:
                detail = f"unexpectedly (code {returncode})"
            self.log_to_terminal(
                f">> Backend exited {detail}. Camera Bridge stopped.\n"
            )
            self._update_policy_server_button_visibility()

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

            cameras.append(
                {
                    "name": name,
                    "index": index,
                    "video_index": index,
                    "device": dev,
                    "usb_name": usb_name,
                    "width": 640,
                    "height": 480,
                    "fps": cam_fps,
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
        if self.no_cameras_var.get() or not self.detected_cameras:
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
                    failed.append((parts[1], parts[2]))

        if res.returncode == 0 and not failed:
            return True

        if failed:
            self.log_to_terminal("❌ Camera validation failed just before launch:\n")
            for name, index in failed:
                self.log_to_terminal(
                    f"   - {name}: OpenCV could not reopen index {index}\n"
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
        return "|".join(
            [
                str(camera.get("vidpid", "")).strip().lower(),
                str(camera.get("usb_name", "")).strip().lower(),
                str(camera.get("busid", "")).strip().lower(),
            ]
        )

    def _load_camera_roles(self):
        try:
            data = json.loads(CAMERA_ROLES_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return {}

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
        self.detected_port = "/dev/ttyACM0"
        self.detected_cameras = []

        self.log_to_terminal("\n>> Starting Server...\n")
        self.warn_if_firewall_rules_missing()
        self.btn_launch.configure(state="disabled", text="RUNNING...")
        if hasattr(self, "btn_estop"):
            self.btn_estop.configure(state="normal")
        self.btn_return_start.configure(state="disabled")

    def toggle_server(self):
        """Use the normal server button as a Launch/Stop state toggle."""
        process = self.server_process
        if process is not None and process.poll() is None:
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
        try:
            subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve())],
                cwd=str(ROOT_DIR),
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        finally:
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
        """Prompt for camera roles before attaching cameras to WSL."""
        if self.no_cameras_var.get():
            return

        camera_candidates = self.build_windows_camera_candidates(usbipd_out)
        if not camera_candidates:
            return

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
            all(role is not None for role in roles)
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

    def refresh_ui_state(self):
        """Refresh derived launcher state without restarting active processes."""
        self._update_reset_button_state()
        checkpoint = self.ckpt_path_var.get().strip()
        if checkpoint:
            self.inspect_checkpoint_basic()
        dataset = self.dataset_path_var.get().strip()
        if dataset and not (
            self._validate_thread is not None and self._validate_thread.is_alive()
        ):
            self.validate_selected_dataset()
        self.update_ai_button_states()
        self.log_to_terminal("UI state refreshed.\n")

    def setup_robot_arm(self, usbipd_out):
        """Attach the robot arm to WSL and detect its serial port."""
        arm_ready = self.dummy_var.get()

        if self.dummy_var.get():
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
            self.log_to_terminal(">> Windows Camera Bridge stopped.\n")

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
                ">> WARNING: could not scrub stopped Camera Bridge credentials "
                "from config.yaml.\n"
            )

    def start_camera_bridges(self, role_indices):
        """Start one Windows Camera Bridge process per selected camera role.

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

        bridge_script = LAUNCHER_DIR / "camera_bridge_windows.py"
        bridge_width, bridge_height, bridge_fps, bridge_quality, latency_overlay = (
            self.get_bridge_ui_settings()
        )

        self.camera_bridge_last_width = bridge_width
        self.camera_bridge_last_height = bridge_height
        self.camera_bridge_last_fps = bridge_fps
        self.camera_bridge_last_quality = bridge_quality

        base_port = 8766
        successful = {}

        for i, (role, camera_index) in enumerate(role_indices):
            port = base_port + i
            token = secrets.token_urlsafe(24)
            token_path = self.runtime_dir / (
                f"camera_bridge_token_{port}_{uuid.uuid4().hex}.txt"
            )
            token_path.write_text(token, encoding="utf-8")
            try:
                token_path.chmod(0o600)
            except OSError:
                pass

            self.log_to_terminal(
                f"Starting bridge for '{role}' -> Windows camera index {camera_index} on port {port}...\n"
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
                "--jpeg-quality",
                str(bridge_quality),
                "--backend",
                "auto",
            ]
            if latency_overlay:
                cmd.append("--latency-overlay")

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
                try:
                    token_path.unlink()
                except OSError:
                    pass
                self.log_to_terminal(
                    f"  FAILED to start bridge process for '{role}' (index {camera_index}, port {port}): {e}\n"
                )
                continue

            health_url = f"http://127.0.0.1:{port}/health?token={token}"
            video_url = f"http://127.0.0.1:{port}/video.mjpg?token={token}"

            deadline = time.time() + 10.0
            last_status = "not ready yet"
            started = False

            while time.time() < deadline:
                if proc.poll() is not None:
                    last_status = "bridge process exited early"
                    break

                try:
                    with urllib.request.urlopen(health_url, timeout=0.5) as response:
                        body = response.read().decode("utf-8", "replace")
                    info = json.loads(body)
                    frames = int(info.get("frames", 0) or 0)
                    if info.get("ok") or frames > 0:
                        started = True
                        break
                    last_status = info.get("error") or "bridge warming up"
                except Exception as e:
                    last_status = f"{type(e).__name__}: {e}"

                time.sleep(0.2)

            try:
                token_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

            if started:
                self.camera_bridge_processes[role] = proc
                self.camera_bridge_tokens[role] = token
                self.camera_bridge_ports[role] = port
                successful[role] = video_url
                self.log_to_terminal(f"  Bridge ready for '{role}' on port {port}.\n")
            else:
                self.log_to_terminal(
                    f"  FAILED bridge for '{role}' (index {camera_index}, port {port}): "
                    f"{self._redact_camera_tokens(last_status)}\n"
                )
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

        if len(role_indices) >= 2:
            self.log_to_terminal(
                "  Multiple USB cameras can exceed USB controller bandwidth/resources. "
                "If a camera fails, lower resolution/FPS or use different USB ports/controllers.\n"
            )

        return successful

    def setup_physical_cameras(self, usbipd_out):
        """Attach selected cameras to WSL and discover OpenCV-usable devices."""
        if self.no_cameras_var.get():
            self.detected_cameras = []
            self.log_to_terminal(
                ">> No Cameras Mode Active: Bypassing physical Camera connection.\n"
            )
            return True

        if hasattr(self, "camera_bridge_var") and self.camera_bridge_var.get():
            self.log_to_terminal(
                ">> Windows Camera Bridge Mode Active: bypassing WSL USB camera passthrough.\n"
            )

            camera_buses = self.get_enabled_camera_buses(usbipd_out)
            if camera_buses:
                self.log_to_terminal(
                    ">> Releasing selected cameras from WSL for Windows Camera Bridge...\n"
                )
                self.release_camera_buses_to_windows(camera_buses)

            if getattr(self, "camera_roles_prompted_before_attach", False):
                pending_roles = getattr(self, "pending_camera_roles", []) or []
                enabled_with_indices = [
                    (i, item)
                    for i, item in enumerate(pending_roles)
                    if item.get("role") != "disabled"
                ]
                if not enabled_with_indices:
                    self.abort_launch(
                        "❌ No enabled camera role was selected for Windows Camera Bridge. Server launch aborted."
                    )
                    return False
                role_indices = [
                    (item.get("role", "workspace"), idx)
                    for idx, item in enabled_with_indices
                ]
            else:
                role_indices = [("workspace", 0)]

            urls = self.start_camera_bridges(role_indices)
            # Re-read bridge settings AFTER start for fresh values
            bridge_width = int(getattr(self, "camera_bridge_last_width", 640))
            bridge_height = int(getattr(self, "camera_bridge_last_height", 480))
            bridge_fps = int(getattr(self, "camera_bridge_last_fps", 30))
            bridge_quality = int(getattr(self, "camera_bridge_last_quality", 50))
            if not urls:
                self.abort_launch(
                    "❌ No Windows Camera Bridge processes became ready. Server launch aborted."
                )
                return False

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
                        "usb_name": "Windows Camera Bridge",
                    }
                )

            role_list = ", ".join(urls.keys())
            self.log_to_terminal(
                f"✨ Cameras configured via Windows Camera Bridge: {role_list} "
                f"({bridge_width}x{bridge_height}@{bridge_fps}, JPEG {bridge_quality}).\n"
            )
            return True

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

                    if self.debug_logs_var.get() and attach_text:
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

        if self.detected_cameras and not self.no_cameras_var.get():
            if not self.final_validate_selected_cameras():
                self.abort_launch(
                    "❌ Selected cameras could not be reopened before launch. Server launch aborted. Try launching again or use No Cameras Mode."
                )
                return False

        return True

    def wsl_project_path(self):
        """Return ROOT_DIR as a WSL /mnt/... path."""
        return (
            str(ROOT_DIR)
            .replace("\\", "/")
            .replace("C:", "/mnt/c")
            .replace("c:", "/mnt/c")
        )

    def calibration_missing(self):
        """Return True when no usable LeRobot calibration JSON file exists."""
        if self.dummy_var.get():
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
                f"âš ï¸ Could not check robot calibration state: {e}\n"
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
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"Get-NetFirewallRule -DisplayName '{rule_name}' -ErrorAction SilentlyContinue",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return bool((res.stdout or "").strip())
        except Exception:
            return False

    def warn_if_firewall_rules_missing(self):
        """Warn if required TeLeRobot firewall rules are missing."""
        missing = []
        for rule_name, port in [("TeLeRobot 8765", 8765), ("TeLeRobot 8080", 8080)]:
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
            export_wsl = self.windows_path_to_wsl_path(export_win)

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
                self.log_to_terminal("âœ… Calibration exported to Desktop.\n")
            elif "NO_CALIBRATION" in output:
                messagebox.showwarning(
                    "No calibration found",
                    "No calibration files were found to export.",
                )
                self.log_to_terminal("âš ï¸ No calibration files found to export.\n")
            else:
                messagebox.showerror("Export failed", output or "Unknown export error.")
                self.log_to_terminal(f"âŒ Calibration export failed: {output}\n")

        except Exception as e:
            messagebox.showerror("Export failed", str(e))
            self.log_to_terminal(f"âŒ Calibration export failed: {e}\n")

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

        def to_wsl_path(win_path):
            p = str(Path(win_path).resolve()).replace("\\", "/")
            if len(p) >= 2 and p[1] == ":":
                return "/mnt/" + p[0].lower() + p[2:]
            return p

        source_wsl = to_wsl_path(source_path)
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
        dummy_flag = "--dummy" if self.dummy_var.get() else ""
        debug_flag = "1" if self.debug_logs_var.get() else "0"
        mock_camera_flag = "1" if self.no_cameras_var.get() else "0"
        inference_only_flag = "1" if self._policy_start_after_backend else "0"

        self._invalidate_gripper_safety_context()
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

        self.btn_launch.configure(
            state="normal",
            text="STOP SERVER",
            fg_color="#b52a2a",
            hover_color="#8f2020",
        )

        # The real server process now keeps WSL alive; stop the temporary USB attach keepalive.
        self.stop_wsl_keepalive()

        self._start_webxr_log_mirror(self._action_secret)

        threading.Thread(
            target=self.read_process_output, args=(self.server_process,), daemon=True
        ).start()

    def launch_server(self):
        if not self.confirm_recording_dataset_target():
            return

        self.begin_launch()

        usbipd_out = self.scan_windows_usb_devices()
        self.prepare_camera_role_selection(usbipd_out)

        # Start WSL after camera role selection and keep it alive during USB attach.
        self.keep_wsl_alive_for_usbipd()

        if not self.setup_robot_arm(usbipd_out):
            self.abort_launch(
                "❌ Robot arm was not attached or no ttyACM/ttyUSB port was detected. Server launch aborted."
            )
            return

        if not self.setup_physical_cameras(usbipd_out):
            return

        if not self.validate_cameras_before_launch():
            return

        if not self.no_cameras_var.get() and not self.detected_cameras:
            self.abort_launch(
                "âŒ No usable camera was detected. Connect a camera and try again, or enable No Cameras Mode if you want to run without cameras."
            )
            return

        self.write_runtime_settings(quiet=True)
        self.save_config()

        if self.handle_first_time_calibration_if_needed():
            return

        try:
            self.start_backend_server()
        except Exception as exc:
            try:
                self.stop_camera_bridge()
            except Exception:
                pass
            self.abort_launch(f"Backend failed to start: {type(exc).__name__}: {exc}")

    def confirm_recording_dataset_target(self):
        """Confirm resume or choose a fresh name before hardware setup begins."""
        if not self.enable_dataset_var.get():
            return True

        from tkinter import messagebox

        requested = self.dataset_name_var.get().strip()
        if not requested:
            messagebox.showerror(
                "Dataset name required",
                "Enter a name before starting the server with recording enabled.",
            )
            return False

        safe_name = recording_dataset_dirname(requested)
        if safe_name != requested:
            self.dataset_name_var.set(safe_name)
            self.log_to_terminal(f"Dataset name normalized to: {safe_name}\n")

        repo_id = self.repo_var.get()
        root = recording_dataset_root(CONFIG_PATH, repo_id, safe_name)
        if not root.exists():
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
            return True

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
        self.dataset_name_var.set(new_name)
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

    def _shutdown_worker(self, process, errors):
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

        try:
            self.after(0, lambda: self._finish_shutdown(errors))
        except Exception:
            self._shutdown_in_progress = False

    def _finish_shutdown(self, errors):
        self._shutdown_in_progress = False
        if errors:
            message = (
                ">> WARNING: shutdown was not fully confirmed: "
                + "; ".join(errors)
                + "\n"
            )
        else:
            message = ">> Backend, Camera Bridge, and WSL shutdown confirmed.\n"
        self._safe_shutdown_stage(
            errors, "shutdown status log", lambda: self.log_to_terminal(message)
        )

        if getattr(self, "_restart_after_shutdown", False):
            self._restart_after_shutdown = False
            self._restart_launcher_process()
            return
        if self._close_after_shutdown:
            self._safe_shutdown_stage(errors, "launcher destroy", self.destroy)
            return
        self._safe_shutdown_stage(
            errors,
            "Launch button restore",
            lambda: self.btn_launch.configure(
                state="normal",
                text="LAUNCH SERVER",
                fg_color="green",
                hover_color="darkgreen",
            ),
        )
        self._safe_shutdown_stage(
            errors,
            "E-STOP button reset",
            lambda: (
                self.btn_estop.configure(state="disabled")
                if hasattr(self, "btn_estop")
                else None
            ),
        )
        if hasattr(self, "btn_return_start"):
            self._safe_shutdown_stage(
                errors,
                "Reset button disable",
                lambda: self.btn_return_start.configure(state="disabled"),
            )

    def _request_shutdown(self, close_after=False):
        with self._ai_process_lock:
            self._close_after_shutdown = self._close_after_shutdown or close_after
            if self._shutdown_in_progress:
                return
            self._shutdown_in_progress = True
        errors = []
        process = self.server_process
        self._cancel_pending_policy_launch()

        self._safe_shutdown_stage(
            errors, "AI safety invalidation", self._invalidate_gripper_safety_context
        )
        with self._ai_process_lock:
            self._train_stop_requested = True
            self._train_run_id = None
            if getattr(self, "_train_process", None) == "starting":
                self._train_process = None
        self._safe_shutdown_stage(errors, "action secret cleanup", self._clear_action_secret)
        self._backend_session_id = None
        self._policy_start_after_pose = False
        self._policy_return_pose_after_stop = False
        self.server_process = None
        self.after(0, self._update_policy_server_button_visibility)
        if process is not None:
            self._safe_shutdown_stage(errors, "immediate backend kill", process.kill)
        self._safe_shutdown_stage(errors, "WSL keepalive stop", self.stop_wsl_keepalive)
        self._safe_shutdown_stage(errors, "Camera Bridge stop", self.stop_camera_bridge)
        self._safe_shutdown_stage(
            errors,
            "E-STOP button disable",
            lambda: (
                self.btn_estop.configure(state="disabled")
                if hasattr(self, "btn_estop")
                else None
            ),
        )
        if hasattr(self, "btn_return_start"):
            self._safe_shutdown_stage(
                errors,
                "Reset button disable",
                lambda: self.btn_return_start.configure(state="disabled"),
            )
        self._safe_shutdown_stage(
            errors,
            "Launch button disable",
            lambda: self.btn_launch.configure(
                state="disabled", text="SHUTTING DOWN WSL..."
            ),
        )

        worker = threading.Thread(
            target=self._shutdown_worker,
            args=(process, errors),
            daemon=False,
        )
        try:
            worker.start()
        except Exception:
            self._shutdown_worker(process, errors)

    def stop_server(self):
        self.log_to_terminal("\n>> Stopping Server immediately...\n")
        self._request_shutdown(close_after=False)

    def on_closing(self):
        self._request_shutdown(close_after=True)


if __name__ == "__main__":
    app = TelerobotLauncher()
    app.mainloop()

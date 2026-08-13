import json
import io
import sys
import tempfile
import threading
import types
import unittest
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

fake_ctk = types.ModuleType("customtkinter")
fake_ctk.CTk = object
fake_ctk.set_appearance_mode = lambda *_args: None
fake_ctk.set_default_color_theme = lambda *_args: None
sys.modules.setdefault("customtkinter", fake_ctk)
fake_tkinter = sys.modules.setdefault("tkinter", types.ModuleType("tkinter"))
if not hasattr(fake_tkinter, "filedialog"):
    fake_tkinter.filedialog = types.SimpleNamespace()
fake_tkinter.messagebox = types.SimpleNamespace()

launcher_module = import_module("launcher")
log_filters = import_module("log_filters")
dataset_validation = import_module("dataset_validation")
training_runs = import_module("training_runs")
training_runtime = import_module("training_runtime")
policy_runtime = import_module("policy_runtime")
process_runtime = import_module("process_runtime")
camera_candidates = import_module("camera_candidates")
usb = import_module("usb")


def attached_lifecycle(process, session_id="session", *, ready=False):
    """Create the sole backend owner state required by a launcher test."""
    lifecycle = launcher_module.BackendLifecycle()
    lifecycle.begin()
    lifecycle.attach_process(process, session_id)
    if ready:
        lifecycle.mark_ready(process)
    return lifecycle


class LauncherUsabilityTests(unittest.TestCase):
    def test_ai_logs_are_flushed_in_one_batched_ui_update(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.ai_log_textbox = Mock()
        app._ai_log_queue = launcher_module.queue.Queue(maxsize=10)
        app._remove_ai_progress_line = Mock()
        app._append_ai_progress_line = Mock()
        app._backend_lifecycle = launcher_module.BackendLifecycle()
        app.after = Mock()

        app.log_ai("first\n")
        app.log_ai("second\n")
        app._flush_ai_log_queue()

        app.ai_log_textbox.insert.assert_called_once_with(
            "end", "first\nsecond\n"
        )
        app.after.assert_called_once_with(50, app._flush_ai_log_queue)

    def test_windows_camera_allows_one_frame_per_second_timing_tolerance(self):
        self.assertFalse(
            launcher_module.windows_camera_source_ready(
                {"ok": True, "frames": 20, "capture_fps": 28.9}
            )
        )
        self.assertTrue(
            launcher_module.windows_camera_source_ready(
                {"ok": True, "frames": 29, "capture_fps": 29.0}
            )
        )
        self.assertFalse(
            launcher_module.windows_camera_source_ready(
                {"ok": True, "frames": 22, "capture_fps": 22.3}
            )
        )

    def test_windows_camera_starts_on_fresh_delivery_without_waiting_for_rate(self):
        self.assertFalse(
            launcher_module.windows_camera_source_ready(
                {
                    "ok": True,
                    "frames": 30,
                    "capture_fps": 30.0,
                    "capture_measurement_ready": False,
                    "stream_active": False,
                    "last_frame_age_seconds": 0.05,
                }
            )
        )
        self.assertTrue(
            launcher_module.windows_camera_source_ready(
                {
                    "ok": True,
                    "frames": 4,
                    "capture_fps": 0.0,
                    "capture_measurement_ready": False,
                    "stream_active": True,
                    "last_frame_age_seconds": 0.05,
                }
            )
        )
        self.assertFalse(
            launcher_module.windows_camera_source_ready(
                {
                    "ok": True,
                    "frames": 30,
                    "capture_fps": 30.0,
                    "capture_measurement_ready": True,
                    "stream_active": True,
                    "last_frame_age_seconds": 0.8,
                }
            )
        )
        self.assertTrue(
            launcher_module.windows_camera_source_ready(
                {
                    "ok": True,
                    "frames": 30,
                    "capture_fps": 30.0,
                    "capture_measurement_ready": True,
                    "stream_active": True,
                    "last_frame_age_seconds": 0.05,
                }
            )
        )

    def test_windows_camera_failure_detail_includes_negotiated_health_without_token(self):
        detail = launcher_module.format_windows_camera_health(
            {
                "backend": "MSMF",
                "width": 640,
                "height": 480,
                "fps_target": 30,
                "capture_fps_target": 60,
                "actual_width": 640,
                "actual_height": 480,
                "actual_fps": 60,
                "actual_fourcc": "MJPG",
                "capture_fps": 22.3,
                "error": "token=should-not-appear",
            },
            30,
        )

        self.assertIn("backend=MSMF", detail)
        self.assertIn("requested=640x480@30 FPS", detail)
        self.assertIn("capture target=60 FPS", detail)
        self.assertIn("actual=640x480@60.0 FPS MJPG", detail)
        self.assertIn(
            "distinct visual rate=22.3 FPS; recent camera callbacks required", detail
        )
        self.assertNotIn("should-not-appear", detail)

    def test_zero_frame_camera_failure_includes_open_state(self):
        detail = launcher_module.format_windows_camera_health(
            {
                "frames": 0,
                "backend": "MSMF",
                "width": 640,
                "height": 480,
                "fps_target": 30,
                "capture_fps_target": 60,
                "error": "Opening Windows camera index 0 (attempt 2)",
                "open_attempts": 2,
            },
            30,
        )

        self.assertIn("frames=0", detail)
        self.assertIn("capture status=Opening Windows camera index 0", detail)
        self.assertIn("open attempts=2", detail)

    def test_windows_camera_backend_is_always_enabled(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.camera_bridge_var = Mock()

        app.update_bridge_controls_visibility()

        app.camera_bridge_var.set.assert_called_once_with(True)

    @patch.object(launcher_module.subprocess, "run")
    def test_wsl_camera_uses_selected_fps_not_advertised_maximum(self, run):
        run.return_value = SimpleNamespace(
            stdout="CAMERA\t/dev/video0\t0\tIntegrated Camera\t60\n",
            stderr="",
            returncode=0,
        )
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.log_to_terminal = Mock()
        app.get_bridge_ui_settings = Mock(return_value=(640, 480, 30, 50))

        with patch.object(
            launcher_module.subprocess, "CREATE_NO_WINDOW", 0, create=True
        ):
            cameras = app.discover_wsl_cameras()

        self.assertEqual(cameras[0]["fps"], 30)

    def _deep_validation_app(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.btn_deep_validate = Mock()
        app.btn_validate_dataset = Mock()
        app.deep_progress_label = Mock()
        app.ds_status_label = Mock()
        app.log_ai = Mock()
        app.update_ai_button_states = Mock()
        app._display_deep_dataset_summary = Mock()
        return app

    def test_deep_validation_accepts_complete_native_report(self):
        app = self._deep_validation_app()
        report = {
            "passed": True,
            "dataset_info": {"num_frames": 2},
            "counters": {"episodes_checked": 1},
            "status": {"warnings": 0, "errors": 0},
            "lerobot_loader_used": True,
            "lerobot_frames_ok": 2,
            "lerobot_frames_fail": 0,
            "action_finite_ok": True,
            "state_finite_ok": True,
        }
        output = (
            "__VALIDATION_JSON_START__\n"
            + json.dumps(report)
            + "\n__VALIDATION_JSON_END__"
        )

        app._on_deep_validate_complete(0, output, "", "/dataset")

        self.assertEqual(app._dataset_validation_state, "valid")
        app.ds_status_label.configure.assert_called_with(
            text="Dataset Status: Valid (deep)", text_color="#3a8e8e"
        )

    def test_deep_validation_rejects_incomplete_native_report(self):
        app = self._deep_validation_app()
        report = {
            "passed": True,
            "dataset_info": {"num_frames": 2},
            "counters": {"episodes_checked": 1},
            "status": {"warnings": 0, "errors": 0},
            "lerobot_loader_used": True,
            "lerobot_frames_ok": 1,
            "lerobot_frames_fail": 0,
            "action_finite_ok": True,
            "state_finite_ok": True,
        }
        output = (
            "__VALIDATION_JSON_START__\n"
            + json.dumps(report)
            + "\n__VALIDATION_JSON_END__"
        )

        app._on_deep_validate_complete(0, output, "", "/dataset")

        self.assertEqual(app._dataset_validation_state, "invalid")
        app.ds_status_label.configure.assert_called_with(
            text="Dataset Status: Deep validation found issues", text_color="red"
        )

    def test_quick_validation_read_error_uses_shared_error_handler(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.after = lambda _delay, callback: callback()
        app._on_validation_error = Mock()
        result = SimpleNamespace(returncode=1, stdout="", stderr="not found")

        with (
            patch.object(launcher_module, "to_wsl_path", return_value="/dataset"),
            patch.object(launcher_module.subprocess, "run", return_value=result),
        ):
            app._run_validation_thread("C:/dataset")

        app._on_validation_error.assert_called_once_with(
            "meta/info.json not found or unreadable: not found"
        )

    def test_validation_exception_message_survives_deferred_ui_callback(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        callbacks = []
        app.after = lambda _delay, callback: callbacks.append(callback)
        app._on_validation_error = Mock()

        with patch.object(
            launcher_module,
            "to_wsl_path",
            side_effect=RuntimeError("conversion failed"),
        ):
            app._run_validation_thread("C:/dataset")
        callbacks[0]()

        app._on_validation_error.assert_called_once_with("conversion failed")

    def test_deep_validation_log_persistence_is_centralized_and_optional(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._raw_log_path = "/tmp/deep-validation.log"

        with patch.object(launcher_module.subprocess, "run") as run:
            app._save_deep_validation_log(["first", "second"])
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["input"], "first\nsecond")

            run.reset_mock()
            app._save_deep_validation_log([])
            run.assert_not_called()

    def test_policy_toggle_starts_when_idle(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._ai_process_lock = threading.RLock()
        app._policy_process = None
        app.start_policy_rollout = Mock()
        app._stop_policy_rollout = Mock()

        app._toggle_policy_rollout()

        app.start_policy_rollout.assert_called_once_with()
        app._stop_policy_rollout.assert_not_called()

    def test_policy_toggle_stops_when_running(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._ai_process_lock = threading.RLock()
        app._policy_process = Mock()
        app._policy_process.poll.return_value = None
        app.start_policy_rollout = Mock()
        app._stop_policy_rollout = Mock()

        app._toggle_policy_rollout()

        app._stop_policy_rollout.assert_called_once_with(announce=True)
        app.start_policy_rollout.assert_not_called()

    def test_server_toggle_uses_normal_stop_when_running(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.server_process = Mock()
        app.server_process.poll.return_value = None
        app.stop_server = Mock()
        app.launch_server = Mock()

        app.toggle_server()

        app.stop_server.assert_called_once_with()
        app.launch_server.assert_not_called()

    def test_policy_start_always_requests_dataset_pose(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._ai_process_lock = threading.RLock()
        app._policy_process = None
        app._policy_start_after_pose = False
        app._action_secret = "secret"
        app.server_process = Mock()
        app.server_process.poll.return_value = None
        app._backend_lifecycle = attached_lifecycle(app.server_process)
        app._check_offline_compatibility = Mock(
            return_value=(True, "Compatible", None)
        )
        app._policy_pose_is_verified = Mock(return_value=True)
        app._confirm_dataset_pose_notice = Mock(return_value=True)
        app.move_to_dataset_start_pose = Mock(return_value=True)
        app.log_ai = Mock()

        app.start_policy_rollout()

        self.assertTrue(app._policy_start_after_pose)
        app.move_to_dataset_start_pose.assert_called_once_with(auto_confirm=True)

    def test_manual_notice_does_not_suppress_later_inference_notice(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._manual_pose_notice_acknowledged = False
        app._inference_pose_notice_acknowledged = False
        fake_tkinter.messagebox.askokcancel = Mock(return_value=True)

        self.assertTrue(app._confirm_dataset_pose_notice("manual"))
        self.assertFalse(app._inference_pose_notice_acknowledged)
        self.assertTrue(app._confirm_dataset_pose_notice("policy"))
        self.assertEqual(fake_tkinter.messagebox.askokcancel.call_count, 2)

    def test_inference_notice_suppresses_later_manual_notice(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._manual_pose_notice_acknowledged = False
        app._inference_pose_notice_acknowledged = False
        fake_tkinter.messagebox.askokcancel = Mock(return_value=True)

        self.assertTrue(app._confirm_dataset_pose_notice("policy"))
        self.assertTrue(app._confirm_dataset_pose_notice("manual"))
        fake_tkinter.messagebox.askokcancel.assert_called_once()

    def test_backend_ready_continues_pending_policy_launch(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.server_process = Mock()
        app._backend_lifecycle = launcher_module.BackendLifecycle()
        app._backend_lifecycle.begin()
        identity = app._backend_lifecycle.attach_process(app.server_process, "session")
        app._policy_start_after_backend = True
        app._inference_launch_recording_value = True
        app.enable_dataset_var = Mock()
        app._update_reset_button_state = Mock()
        app._update_policy_server_button_visibility = Mock()
        app.save_config = Mock()
        app.log_ai = Mock()
        app.start_policy_rollout = Mock()

        app._on_backend_ready(identity)

        self.assertTrue(app._backend_lifecycle.snapshot()["ready"])
        app.enable_dataset_var.set.assert_called_once_with(True)
        app.save_config.assert_called_once_with()
        app.start_policy_rollout.assert_called_once_with()

    def test_inference_camera_choice_configures_backend_before_launch(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._policy_start_after_backend = False
        app._inference_launch_recording_value = None
        app.camera_bridge_var = Mock()
        app.enable_dataset_var = Mock()
        app.enable_dataset_var.get.return_value = True
        app.log_ai = Mock()
        app.launch_server = Mock()
        app.server_process = Mock()

        app._start_inference_backend_with_camera_mode(True)

        app.camera_bridge_var.set.assert_called_once_with(True)
        app.enable_dataset_var.set.assert_called_once_with(False)
        self.assertTrue(app._policy_start_after_backend)
        self.assertTrue(app._inference_launch_recording_value)
        app.launch_server.assert_called_once_with()
        self.assertIn(
            "Windows Native Cameras", app.log_ai.call_args.args[0]
        )

    def test_user_stopped_policy_does_not_return_to_dataset_pose(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        proc = Mock()
        proc.stdout = None
        proc.wait.return_value = 0
        app._ai_process_lock = threading.RLock()
        app._policy_process = proc
        app._policy_stop_requested = True
        app._policy_return_pose_after_stop = False
        app._unregister_ai_process = Mock()
        app.log_ai = Mock()
        app._update_training_progress_display = Mock()
        app.update_ai_button_states = Mock()
        app.move_to_dataset_start_pose = Mock()
        app.after = lambda _delay, callback: callback()

        app._policy_rollout_worker(proc)

        app.move_to_dataset_start_pose.assert_not_called()

    def test_policy_action_counts_use_mutable_progress_line(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        proc = Mock()
        proc.stdout = io.StringIO(
            "Policy Rollout: 30 actions sent\nPolicy detail\n"
        )
        proc.wait.return_value = 0
        app._ai_process_lock = threading.RLock()
        app._policy_process = proc
        app._policy_stop_requested = False
        app._policy_return_pose_after_stop = False
        app._unregister_ai_process = Mock()
        app._update_policy_progress_display = Mock()
        app._finalize_policy_progress = Mock()
        app.log_ai = Mock()
        app.update_ai_button_states = Mock()
        app.after = lambda _delay, callback: callback()

        app._policy_rollout_worker(proc)

        app._update_policy_progress_display.assert_called_once_with(
            "Policy Rollout: 30 actions sent"
        )
        app.log_ai.assert_called_once_with("Policy detail\n")

    def test_policy_runtime_helpers_preserve_pose_and_rollout_formats(self):
        argv = policy_runtime.build_dataset_pose_helper_argv(
            "/project/scripts/_request_dataset_pose.py",
            [1, 2, 3, 4, 5, 6],
            "a" * 64,
            preview=True,
        )
        self.assertEqual(argv[-1], "--preview")
        self.assertIn("[1,2,3,4,5,6]", argv)
        self.assertEqual(
            policy_runtime.parse_dataset_pose_output(
                "noise __DATASET_POSE_JSON_START__{\"ok\":true}"
                "__DATASET_POSE_JSON_END__"
            ),
            {"ok": True},
        )
        self.assertTrue(
            policy_runtime.is_policy_rollout_progress_line(
                "Policy Rollout: 30 actions sent"
            )
        )
        self.assertEqual(
            policy_runtime.policy_rollout_final_status(1, False),
            "Policy Rollout: failed (exit 1).",
        )

    def test_policy_runtime_compatibility_maps_right_wrist(self):
        compatible, reason, camera_map = policy_runtime.evaluate_offline_compatibility(
            {
                "input_features": {"observation.images.right_wrist": {}},
                "output_features": {"action": {"shape": [6]}},
            },
            {
                "features": {
                    "observation.images.wrist": {},
                    "action": {"shape": [6]},
                }
            },
        )
        self.assertTrue(compatible)
        self.assertEqual(reason, "Compatible with camera mapping: right_wrist -> wrist")
        self.assertEqual(camera_map, {"right_wrist": "wrist"})

    def test_process_runtime_builds_bounded_termination_commands(self):
        process = SimpleNamespace(pid=1234)
        self.assertEqual(
            process_runtime.taskkill_argv(process),
            ["taskkill", "/F", "/T", "/PID", "1234"],
        )
        self.assertEqual(
            process_runtime.wsl_termination_argv("training"),
            [
                "wsl.exe",
                "--",
                "bash",
                "-lc",
                "pkill -9 -f '[l]erobot_train.py' || true",
            ],
        )
        self.assertIsNone(process_runtime.wsl_termination_argv("unknown"))

    def test_camera_usb_identity_helpers_preserve_launcher_wrapper_behavior(self):
        camera = {"vidpid": " 1234:ABCD ", "usb_name": " Wrist ", "busid": " 6-1 "}
        self.assertEqual(camera_candidates.camera_role_key(camera), "1234:abcd|wrist|6-1")
        self.assertTrue(usb.is_usbipd_busid("6-1"))
        self.assertFalse(usb.is_usbipd_busid("{device-guid}"))

    def test_combined_dataset_validation_has_one_result_header(self):
        quick = {
            "passed": True,
            "episodes_total": 50,
            "total_frames": 30669,
            "fps": 30,
            "action_dim": 6,
            "state_dim": 6,
            "cameras": [{"key": "right_wrist"}, {"key": "overhead"}],
        }
        audit = {
            "finite_failures": 0,
            "episodes_requiring_review": [3, 32],
            "episodes": [
                {"episode": 3, "flags": ["large_action_state_gap"]},
                {"episode": 32, "flags": ["arm_boundary_heavy"]},
            ],
        }

        summary = launcher_module.summarize_dataset_validation(quick, audit)

        self.assertEqual(summary.count("Dataset Validation & Audit:"), 1)
        self.assertIn("Dataset Validation & Audit: PASS", summary)
        self.assertNotIn("Review flags", summary)
        self.assertNotIn("Boundary-heavy episodes", summary)
        self.assertNotIn("Action/state-gap episodes", summary)

    def test_dataset_validation_helpers_parse_and_format_without_launcher_state(self):
        report = {"passed": True, "dataset_info": {"num_frames": 2}}
        output = (
            "before\n__VALIDATION_JSON_START__\n"
            + json.dumps(report)
            + "\n__VALIDATION_JSON_END__\nafter"
        )

        self.assertEqual(
            dataset_validation.extract_marked_text(
                output, "__VALIDATION_JSON_START__", "__VALIDATION_JSON_END__"
            ),
            json.dumps(report),
        )
        self.assertIsNone(
            dataset_validation.extract_marked_text(
                "incomplete __VALIDATION_JSON_START__",
                "__VALIDATION_JSON_START__",
                "__VALIDATION_JSON_END__",
            )
        )
        self.assertEqual(
            dataset_validation.format_quick_dataset_summary(
                {"passed": True, "data_folder": True}
            ),
            "Episodes: ?\nFrames: ?\nFPS: ?\nAction dim: ?\nState dim: ?\n"
            "Data: OK\nStatus: PASS",
        )

    def test_trained_run_restores_its_associated_dataset(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._ai_process_lock = threading.RLock()
        app.dataset_path_var = Mock()
        app.dataset_path_var.get.return_value = ""
        app.log_ai = Mock()
        app.after = Mock()
        app.validate_selected_dataset = Mock()
        checkpoint = "/home/pavlo/train/run/checkpoints/050000"

        with tempfile.TemporaryDirectory() as parent:
            dataset = Path(parent) / "dataset"
            dataset.mkdir()
            registry = Path(parent) / "training_run_links.json"
            with patch.object(launcher_module, "TRAINING_RUN_LINKS_PATH", registry):
                app._remember_training_run(
                    checkpoint, str(dataset), policy="act", step=50000
                )
                restored = app._restore_dataset_for_checkpoint(checkpoint)

        self.assertTrue(restored)
        app.dataset_path_var.set.assert_called_once_with(str(dataset))
        app.log_ai.assert_called_once()
        app.after.assert_called_once()

    def test_trained_run_list_is_filtered_by_dataset(self):
        with tempfile.TemporaryDirectory() as parent:
            registry = Path(parent) / "training_run_links.json"
            registry.write_text(
                json.dumps(
                    {
                        "/train/run_a/checkpoints/005000": {
                            "dataset_path": "C:/datasets/a",
                            "policy": "act",
                            "step": 5000,
                        },
                        "/train/run_b/checkpoints/010000": {
                            "dataset_path": "C:/datasets/b",
                            "policy": "diffusion",
                            "step": 10000,
                        },
                    }
                ),
                encoding="utf-8",
            )
            runs = launcher_module.training_runs_for_dataset(
                launcher_module.load_training_run_links(registry),
                "C:\\datasets\\a",
            )

        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0][1], "/train/run_a/checkpoints/005000")
        self.assertIn("ACT", runs[0][0])

    def test_training_run_helpers_normalize_and_sort_registry_entries(self):
        links = {
            r"C:\runs\older\checkpoints\000200": {
                "dataset_path": r"C:\datasets\selected",
                "policy": "act",
                "step": 200,
            },
            "/runs/newer/checkpoints/000500/": {
                "dataset_path": "c:/datasets/selected/",
                "policy": "diffusion",
                "step": 500,
            },
            "/runs/other/checkpoints/000600": {"dataset_path": "C:/datasets/other"},
            "/runs/invalid/checkpoints/000700": "not metadata",
        }

        runs = training_runs.training_runs_for_dataset(links, "C:/DATASETS/selected")

        self.assertEqual(
            [checkpoint for _label, checkpoint, _step in runs],
            [
                "/runs/newer/checkpoints/000500",
                "C:/runs/older/checkpoints/000200",
            ],
        )
        self.assertEqual(
            training_runs.completed_checkpoint_candidate("/runs/newer/", 500),
            "/runs/newer/checkpoints/000500",
        )

    def test_camera_roles_are_persisted_by_device_identity(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        assignments = [
            {
                "vidpid": "1234:5678",
                "usb_name": "USB Camera",
                "busid": "6-1",
                "role": "right_wrist",
            }
        ]
        with tempfile.TemporaryDirectory() as parent:
            registry = Path(parent) / "camera_roles.json"
            with patch.object(launcher_module, "CAMERA_ROLES_PATH", registry):
                app._save_camera_roles(assignments)
                roles = app._load_camera_roles()

        self.assertEqual(
            roles[launcher_module.camera_role_key(assignments[0])], "right_wrist"
        )

    def test_saved_camera_roles_skip_assignment_prompt(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.no_cameras_var = Mock()
        app.no_cameras_var.get.return_value = False
        cameras = [
            {
                "vidpid": "1234:5678",
                "usb_name": "Wrist Camera",
                "busid": "6-1",
            },
            {
                "vidpid": "8765:4321",
                "usb_name": "Overhead Camera",
                "busid": "6-3",
            },
        ]
        app._load_camera_roles = Mock(
            return_value={
                launcher_module.camera_role_key(cameras[0]): "right_wrist",
                launcher_module.camera_role_key(cameras[1]): "overhead",
            }
        )
        app.prompt_camera_assignment_before_attach = Mock()
        app.log_to_terminal = Mock()

        with patch.object(
            launcher_module,
            "build_windows_camera_candidates",
            return_value=cameras,
        ):
            self.assertTrue(app.prepare_camera_role_selection("usbipd output"))

        app.prompt_camera_assignment_before_attach.assert_not_called()
        self.assertEqual(
            [item["role"] for item in app.pending_camera_roles],
            ["right_wrist", "overhead"],
        )

    def test_browser_only_missing_camera_roles_requires_dashboard_without_tk(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._browser_only = True
        app.no_cameras_var = Mock()
        app.no_cameras_var.get.return_value = False
        app.pending_camera_roles = []
        app._load_camera_roles = Mock(return_value={})
        app.prompt_camera_assignment_before_attach = Mock()
        app.log_to_terminal = Mock()

        self.assertFalse(app.prepare_camera_role_selection("usbipd output"))

        app.prompt_camera_assignment_before_attach.assert_not_called()
        self.assertFalse(app.camera_roles_prompted_before_attach)
        self.assertEqual(app.pending_camera_roles, [])
        self.assertEqual(app._camera_assignments().scan_status, "required")
        self.assertIn("Manage Camera Roles", app.log_to_terminal.call_args.args[0])

    def test_browser_only_reuses_explicit_windows_camera_roles_without_usb_mapping(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._browser_only = True
        app.no_cameras_var = Mock()
        app.no_cameras_var.get.return_value = False
        app.pending_camera_roles = [
            {"role": "right_wrist", "windows_index": 4},
            {"role": "overhead", "windows_index": 1},
        ]
        app.log_to_terminal = Mock()

        self.assertTrue(app.prepare_camera_role_selection("unrelated usbipd output"))

        self.assertTrue(app.camera_roles_prompted_before_attach)
        self.assertEqual(app.last_camera_buses, [])
        app.log_to_terminal.assert_called_once_with(
            "✨ Saved browser camera roles applied.\n"
        )

    def test_browser_only_restores_saved_windows_index_roles_after_restart(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._browser_only = True
        app.no_cameras_var = Mock()
        app.no_cameras_var.get.return_value = False
        app.log_to_terminal = Mock()
        app._load_camera_roles = Mock(
            return_value={
                "windows-index:1": "overhead",
                "windows-index:4": "right_wrist",
                "1234:5678|legacy camera|6-1": "workspace",
            }
        )

        self.assertTrue(app.prepare_camera_role_selection("unrelated usbipd output"))

        self.assertEqual(
            app.pending_camera_roles,
            [
                {"role": "overhead", "windows_index": 1},
                {"role": "right_wrist", "windows_index": 4},
            ],
        )
        self.assertTrue(app.camera_roles_prompted_before_attach)

    def test_desktop_missing_camera_roles_keeps_tk_assignment_fallback(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._browser_only = False
        app.no_cameras_var = Mock()
        app.no_cameras_var.get.return_value = False
        camera = {
            "vidpid": "1234:5678",
            "usb_name": "Wrist Camera",
            "busid": "6-1",
        }
        app._load_camera_roles = Mock(return_value={})
        app.prompt_camera_assignment_before_attach = Mock()
        app.log_to_terminal = Mock()

        with patch.object(
            launcher_module,
            "build_windows_camera_candidates",
            return_value=[camera],
        ):
            self.assertTrue(app.prepare_camera_role_selection("usbipd output"))

        app.prompt_camera_assignment_before_attach.assert_called_once_with([camera])

    def test_browser_only_invalid_saved_camera_role_requires_dashboard(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._browser_only = True
        app.no_cameras_var = Mock()
        app.no_cameras_var.get.return_value = False
        app.pending_camera_roles = [
            {"role": "not-a-camera-role", "windows_index": 3}
        ]
        app.prompt_camera_assignment_before_attach = Mock()
        app.log_to_terminal = Mock()

        self.assertFalse(app.prepare_camera_role_selection("usbipd output"))

        app.prompt_camera_assignment_before_attach.assert_not_called()
        self.assertEqual(app.pending_camera_roles, [])

    def _browser_camera_command_app(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._browser_only = True
        app._backend_lifecycle = launcher_module.BackendLifecycle()
        app._camera_assignments().scan_status = "idle"
        app._camera_assignments().candidates = []
        app._camera_assignments().pending_start = None
        app._camera_assignments().workflow = "idle"
        app._camera_assignments().launch_id = None
        app._camera_assignments().generation = 0
        app._camera_assignments().completed_generation = None
        app._camera_assignments().completed_at = None
        app._camera_server_running = Mock(return_value=False)
        app.enable_dataset_var = Mock()
        app.enable_dataset_var.get.return_value = False
        app.no_cameras_var = Mock()
        app.no_cameras_var.get.return_value = False
        app.prepare_camera_role_selection = Mock(return_value=False)
        app._queue_browser_camera_start_for_assignment = Mock(return_value=True)
        app._cancel_browser_camera_start = Mock()
        app.launch_server = Mock(return_value=True)
        app._publish_supervisor_observation = Mock()
        app._supervisor_commands = Mock()
        app.log_to_terminal = Mock()
        return app

    def test_browser_start_pauses_for_camera_roles_before_launching_hardware(self):
        app = self._browser_camera_command_app()

        app._execute_supervisor_command(
            {"command_id": "start-1", "type": "server.start", "payload": {}}
        )

        app.prepare_camera_role_selection.assert_not_called()
        app._queue_browser_camera_start_for_assignment.assert_called_once_with({})
        app.launch_server.assert_not_called()
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["reason_code"],
            "camera_role_assignment_required",
        )

    def test_browser_start_defers_recording_mutation_until_camera_continue(self):
        app = self._browser_camera_command_app()
        app.enable_dataset_var.get.return_value = True
        app._validate_browser_recording_target = Mock(return_value=True)
        app._prepare_browser_recording_target = Mock()
        decision = {"recording_mode": "new", "new_dataset_name": "fresh_demo"}

        app._execute_supervisor_command(
            {"command_id": "start-recording", "type": "server.start", "payload": decision}
        )

        app._validate_browser_recording_target.assert_called_once_with(decision)
        app._prepare_browser_recording_target.assert_not_called()
        app._queue_browser_camera_start_for_assignment.assert_called_once_with(decision)
        app.launch_server.assert_not_called()

    def test_browser_scan_prompts_when_any_camera_is_not_recognized(self):
        complete = lambda candidates: launcher_module.CameraAssignmentState.roles_are_complete(
            candidates, launcher_module.CAMERA_ROLE_PRESETS
        )
        known_and_new = [
            {"role": "right_wrist", "recognized": True},
            {"role": "disabled", "recognized": False},
        ]
        known_with_saved_disabled = [
            {"role": "right_wrist", "recognized": True},
            {"role": "disabled", "recognized": True},
        ]

        self.assertFalse(complete(known_and_new))
        self.assertTrue(complete(known_with_saved_disabled))

    def test_saving_browser_roles_consumes_paused_start_and_resumes_once(self):
        app = self._browser_camera_command_app()
        app._camera_assignments().scan_status = "succeeded"
        launch_id = "a" * 32
        app._camera_assignments().pending_start = {
            "recording_decision": {}, "launch_id": launch_id, "scan_generation": 3
        }
        app._camera_assignments().completed_generation = 3
        app._camera_assignments().completed_at = launcher_module.time.monotonic()
        app._camera_assignments().candidates = [
            {
                "key": "windows-index:2",
                "windows_index": 2,
                "role": "disabled",
                "preview_status": "ready",
            }
        ]
        app._save_camera_roles = Mock()
        app._resume_browser_camera_start = Mock(return_value=True)

        app._execute_supervisor_command(
            {
                "command_id": "roles-1",
                "type": "camera.roles",
                "payload": {
                    "assignments": [
                        {"key": "windows-index:2", "role": "right_wrist"}
                    ],
                    "launch_id": launch_id,
                },
            }
        )

        app._save_camera_roles.assert_called_once()
        app._resume_browser_camera_start.assert_called_once_with(launch_id)
        app.launch_server.assert_not_called()
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["status"],
            "succeeded",
        )

    def test_resuming_browser_camera_start_publishes_terminal_assignment_first(self):
        app = self._browser_camera_command_app()
        launch_id = "a" * 32
        app._camera_assignments().pending_start = {
            "recording_decision": {}, "launch_id": launch_id
        }
        events = []
        app._publish_supervisor_observation.side_effect = (
            lambda: events.append("published")
        )
        app.launch_server.side_effect = lambda **_kwargs: events.append("launched") or True
        app._camera_server_running.return_value = True

        resumed = app._resume_browser_camera_start(launch_id)

        self.assertTrue(resumed)
        self.assertEqual(events, ["published", "launched"])
        self.assertIsNone(app._camera_assignments().pending_start)
        self.assertIsNone(app._camera_assignments().launch_id)
        self.assertEqual(app._camera_assignments().workflow, "idle")

    def test_invalidated_recording_resume_releases_start_lifecycle(self):
        app = self._browser_camera_command_app()
        launch_id = "b" * 32
        app.enable_dataset_var.get.return_value = True
        app._backend_lifecycle.begin()
        app._startup_in_progress = True
        app._camera_assignments().pending_start = {
            "recording_decision": {"recording_mode": "resume"},
            "launch_id": launch_id,
        }
        app._prepare_browser_recording_target = Mock(return_value=False)

        self.assertFalse(app._resume_browser_camera_start(launch_id))

        lifecycle = app._backend_lifecycle.snapshot()
        self.assertEqual(lifecycle["status"], "idle")
        self.assertEqual(
            lifecycle["last_error_code"], "recording_target_invalidated"
        )
        self.assertFalse(app._startup_in_progress)

    def test_browser_stop_cancels_paused_camera_start_without_server_process(self):
        app = self._browser_camera_command_app()
        app._camera_assignments().pending_start = {
            "recording_decision": {}, "launch_id": "a" * 32
        }

        app._execute_supervisor_command(
            {"command_id": "stop-1", "type": "server.stop", "payload": {}}
        )

        app._cancel_browser_camera_start.assert_called_once_with(stop_scan=True)
        app.launch_server.assert_not_called()
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["status"],
            "succeeded",
        )

    def test_dashboard_stop_latches_cancellation_during_pre_backend_start(self):
        app = self._browser_camera_command_app()
        app._startup_in_progress = True
        app._startup_stop_event = launcher_module.threading.Event()
        app._backend_lifecycle.begin()
        app._supervisor_state = Mock()
        app._supervisor_state.instance_id = "supervisor"
        app._supervisor_commands.submit.return_value = {"status": "accepted"}

        result = app._dispatch_supervisor_command(
            "stop", {"command_id": "stop-early", "payload": {}}
        )

        self.assertTrue(app._startup_stop_event.is_set())
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(
            app._supervisor_commands.submit.call_args.args[0]["type"],
            "server.stop",
        )

    def test_startup_cancellation_uses_normal_shutdown_at_safe_checkpoint(self):
        app = self._browser_camera_command_app()
        app._startup_in_progress = True
        app._startup_stop_event = launcher_module.threading.Event()
        app._startup_stop_event.set()
        app._cancel_browser_camera_start = Mock()
        app._request_shutdown = Mock()

        cancelled = app._cancel_startup_if_requested()

        self.assertTrue(cancelled)
        self.assertFalse(app._startup_in_progress)
        self.assertFalse(app._startup_stop_event.is_set())
        app._cancel_browser_camera_start.assert_called_once_with(stop_scan=True)
        app._request_shutdown.assert_called_once_with(close_after=False)

    def test_browser_role_continue_rejects_a_stale_launch_id(self):
        app = self._browser_camera_command_app()
        app._camera_assignments().scan_status = "succeeded"
        app._camera_assignments().pending_start = {
            "recording_decision": {}, "launch_id": "a" * 32
        }
        app._camera_assignments().candidates = [
            {"key": "windows-index:2", "windows_index": 2, "role": "disabled"}
        ]
        app._save_camera_roles = Mock()

        app._execute_supervisor_command(
            {
                "command_id": "roles-stale",
                "type": "camera.roles",
                "payload": {
                    "assignments": [
                        {"key": "windows-index:2", "role": "right_wrist"}
                    ],
                    "launch_id": "b" * 32,
                },
            }
        )

        app._save_camera_roles.assert_not_called()
        app.launch_server.assert_not_called()
        app._supervisor_commands.complete.assert_called_once()
        app._publish_supervisor_observation.assert_called_once()
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["reason_code"],
            "stale_camera_assignment",
        )

    def test_camera_roles_rejects_an_orphan_launch_id_exactly_once(self):
        app = self._browser_camera_command_app()
        app._camera_assignments().scan_status = "succeeded"

        app._execute_supervisor_command(
            {
                "command_id": "roles-orphaned",
                "type": "camera.roles",
                "payload": {"assignments": [], "launch_id": "a" * 32},
            }
        )

        app._supervisor_commands.complete.assert_called_once()
        app._publish_supervisor_observation.assert_called_once()
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["reason_code"],
            "stale_camera_assignment",
        )

    def test_assignment_pause_blocks_profile_toggles_and_recording_changes(self):
        commands = (
            ("camera.profile", {"resolution": "640x480", "fps": 30}),
            ("launcher.toggles", {"dummy_mode": False, "no_cameras_mode": False, "debug_logs": False}),
            ("recording.config", {"enabled": False, "dataset_name": "demo", "repository_id": "org/demo", "push_to_hub": False}),
        )
        for index, (command_type, payload) in enumerate(commands):
            with self.subTest(command_type=command_type):
                app = self._browser_camera_command_app()
                app._camera_assignments().pending_start = {"launch_id": "a" * 32}
                app._execute_supervisor_command(
                    {"command_id": f"blocked-{index}", "type": command_type, "payload": payload}
                )
                self.assertEqual(
                    app._supervisor_commands.complete.call_args.args[1]["reason_code"],
                    "camera_assignment_active",
                )

    def test_failed_assignment_scan_keeps_pending_launch_recoverable(self):
        app = self._browser_camera_command_app()
        app._load_camera_roles = Mock(return_value={})
        app._start_supervisor_windows_camera_scan = Mock(return_value=False)
        app._queue_browser_camera_start_for_assignment = (
            launcher_module.TelerobotLauncher._queue_browser_camera_start_for_assignment.__get__(app)
        )

        self.assertFalse(app._queue_browser_camera_start_for_assignment({}))

        self.assertIsNotNone(app._camera_assignments().pending_start)
        self.assertIsNotNone(app._camera_assignments().launch_id)
        self.assertEqual(app._camera_assignments().workflow, "failed")

        app._execute_supervisor_command(
            {"command_id": "rescan-fail", "type": "camera.scan", "payload": {}}
        )
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["reason_code"],
            "camera_scan_failed",
        )

    def test_saved_windows_roles_are_checked_before_preview_capture(self):
        app = self._browser_camera_command_app()
        app._load_camera_roles = Mock(
            return_value={
                "windows-index:0": "workspace",
                "windows-index:1": "right_wrist",
            }
        )
        app._start_supervisor_windows_camera_index_probe = Mock(return_value=True)
        app._start_supervisor_windows_camera_scan = Mock(return_value=True)
        app._queue_browser_camera_start_for_assignment = (
            launcher_module.TelerobotLauncher._queue_browser_camera_start_for_assignment.__get__(app)
        )

        self.assertTrue(app._queue_browser_camera_start_for_assignment({}))

        app._start_supervisor_windows_camera_index_probe.assert_called_once_with(
            [
                {"role": "workspace", "windows_index": 0},
                {"role": "right_wrist", "windows_index": 1},
            ]
        )
        app._start_supervisor_windows_camera_scan.assert_not_called()
        self.assertIn(
            "Checking saved Windows camera roles",
            app.log_to_terminal.call_args.args[0],
        )

    def test_incomplete_saved_windows_roles_go_straight_to_preview_capture(self):
        app = self._browser_camera_command_app()
        app._load_camera_roles = Mock(
            return_value={"windows-index:0": "not-a-camera-role"}
        )
        app._start_supervisor_windows_camera_index_probe = Mock(return_value=True)
        app._start_supervisor_windows_camera_scan = Mock(return_value=True)
        app._queue_browser_camera_start_for_assignment = (
            launcher_module.TelerobotLauncher._queue_browser_camera_start_for_assignment.__get__(app)
        )

        self.assertTrue(app._queue_browser_camera_start_for_assignment({}))

        app._start_supervisor_windows_camera_index_probe.assert_not_called()
        app._start_supervisor_windows_camera_scan.assert_called_once_with()

    def test_assignment_continue_rejects_expired_scan_without_launching(self):
        app = self._browser_camera_command_app()
        launch_id = "a" * 32
        app._camera_assignments().scan_status = "succeeded"
        app._camera_assignments().pending_start = {
            "recording_decision": {}, "launch_id": launch_id, "scan_generation": 4
        }
        app._camera_assignments().completed_generation = 4
        app._camera_assignments().completed_at = (
            launcher_module.time.monotonic()
            - launcher_module.CAMERA_ASSIGNMENT_TTL_SECONDS
            - 1
        )
        app._camera_assignments().candidates = [
            {"key": "windows-index:2", "windows_index": 2, "role": "disabled"}
        ]
        app._save_camera_roles = Mock()

        app._execute_supervisor_command(
            {
                "command_id": "roles-expired",
                "type": "camera.roles",
                "payload": {
                    "assignments": [{"key": "windows-index:2", "role": "right_wrist"}],
                    "launch_id": launch_id,
                },
            }
        )

        app._save_camera_roles.assert_not_called()
        app.launch_server.assert_not_called()
        self.assertEqual(app._camera_assignments().workflow, "awaiting_roles")
        app._supervisor_commands.complete.assert_called_once()
        app._publish_supervisor_observation.assert_called_once()
        self.assertEqual(
            app._supervisor_commands.complete.call_args.args[1]["reason_code"],
            "camera_scan_expired",
        )

    def test_launch_aborts_before_hardware_when_browser_roles_are_required(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.confirm_recording_dataset_target = Mock(return_value=True)
        app._selected_camera_profile = Mock(return_value=(640, 480, 30))
        app.begin_launch = Mock()
        app._refresh_camera_profile_controls = Mock()
        app.scan_windows_usb_devices = Mock(return_value="usbipd output")
        app.prepare_camera_role_selection = Mock(return_value=False)
        app.abort_launch = Mock()
        app.keep_wsl_alive_for_usbipd = Mock()
        app.setup_robot_arm = Mock()
        app.setup_physical_cameras = Mock()

        self.assertFalse(app.launch_server())

        app.abort_launch.assert_called_once()
        app.keep_wsl_alive_for_usbipd.assert_not_called()
        app.setup_robot_arm.assert_not_called()
        app.setup_physical_cameras.assert_not_called()

    def _quick_validation_app(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._validate_thread = Mock()
        app.btn_validate_dataset = Mock()
        app.log_ai = Mock()
        app._display_quick_summary = Mock()
        app.ds_status_label = Mock()
        app.update_ai_button_states = Mock()
        app.dataset_path_var = Mock()
        app.dataset_path_var.get.return_value = "C:/datasets/selected"
        app.motion_quality_audit = Mock()
        app.after = Mock(side_effect=lambda _delay, callback: callback())
        return app

    def test_successful_quick_validation_starts_motion_audit(self):
        app = self._quick_validation_app()
        summary = {
            "passed": True,
            "issues": [],
            "cameras": [],
            "episodes_total": 2,
            "total_frames": 100,
            "fps": 30,
            "action_dim": 6,
            "state_dim": 6,
            "data_folder": True,
        }

        app._on_quick_validate_complete(summary, {}, "/mnt/c/datasets/selected")

        app.motion_quality_audit.assert_called_once_with(
            expected_path="C:/datasets/selected"
        )

    def test_failed_quick_validation_does_not_start_motion_audit(self):
        app = self._quick_validation_app()
        summary = {
            "passed": False,
            "issues": ["bad metadata"],
            "cameras": [],
            "episodes_total": 0,
            "total_frames": 0,
            "fps": 30,
            "action_dim": 6,
            "state_dim": 6,
            "data_folder": False,
        }

        app._on_quick_validate_complete(summary, {}, "/mnt/c/datasets/selected")

        app.motion_quality_audit.assert_not_called()

    def test_training_choices_resolve_to_reviewed_lerobot_values(self):
        self.assertEqual(
            launcher_module.resolve_training_configuration(
                "ACT (Recommended)", "Full Training: 50,000 steps"
            ),
            ("act", 50_000, 8),
        )
        self.assertEqual(
            launcher_module.resolve_training_configuration(
                "Diffusion", "Short Run: 5,000 steps"
            ),
            ("diffusion", 5_000, 2),
        )

    def test_training_choices_reject_unreviewed_values(self):
        with self.assertRaises(ValueError):
            launcher_module.resolve_training_configuration(
                "Unknown", "Quick Test: 200 steps"
            )
        with self.assertRaises(ValueError):
            launcher_module.resolve_training_configuration(
                "ACT (Recommended)", "Custom shell text"
            )

    def test_training_batch_choice_and_checkpoint_frequency(self):
        self.assertEqual(
            launcher_module.resolve_training_configuration(
                "ACT (Recommended)", "Extended Training: 100,000 steps", "16"
            ),
            ("act", 100_000, 16),
        )
        with self.assertRaises(ValueError):
            launcher_module.resolve_training_configuration(
                "ACT (Recommended)", "Extended Training: 100,000 steps", "64"
            )
        fresh = launcher_module.build_lerobot_training_arguments(
            "act", "/data/set", "/output/run", 16, 100_000
        )
        resumed = launcher_module.build_lerobot_training_arguments(
            "act",
            "/data/set",
            "/output/resumed",
            8,
            100_000,
            resume_config_path="/checkpoint/pretrained_model/resume.json",
        )
        self.assertIn("--save_freq=5000", fresh)
        self.assertIn("--policy.type=act", fresh)
        self.assertIn("--resume=true", resumed)
        self.assertIn(
            "--config_path=/checkpoint/pretrained_model/resume.json", resumed
        )
        self.assertNotIn("--policy.type=act", resumed)

    def test_training_runtime_builds_resume_and_training_commands(self):
        resume_command = training_runtime.build_resume_inspector_command(
            "/project root",
            "/venv",
            "/checkpoint/path",
            prepare=True,
        )
        train_command = training_runtime.build_training_wsl_command(
            "/project root",
            "/venv/bin/lerobot-train",
            ["--dataset.root=/data set", "--steps=200"],
            "/logs dir",
            "/logs dir/run name.log",
        )

        self.assertEqual(
            resume_command,
            [
                "wsl.exe",
                "/venv/bin/python",
                "/project root/scripts/prepare_training_resume.py",
                "--checkpoint",
                "/checkpoint/path",
                "--prepare",
            ],
        )
        self.assertEqual(train_command[:3], ["wsl", "bash", "-c"])
        self.assertIn("cd '/project root'", train_command[3])
        self.assertIn("'--dataset.root=/data set'", train_command[3])
        self.assertIn("tee '/logs dir/run name.log'", train_command[3])

    def test_training_runtime_parses_resume_and_combined_progress(self):
        report = training_runtime.parse_resume_inspector_result(
            0,
            "prelude\n" + json.dumps({"resumable": True, "step": 200}),
            "",
        )
        self.assertEqual(report["step"], 200)
        with self.assertRaisesRegex(
            ValueError, "Selected checkpoint cannot resume: incompatible"
        ):
            training_runtime.parse_resume_inspector_result(
                1, json.dumps({"error": "incompatible"}), "stderr detail"
            )

        state = training_runtime.parse_training_progress_line(
            "step: 4 loss: 1.25 40%| 4/10 [00:00, 2.5step/s]", 0, 10, None, None
        )
        self.assertEqual(state[:4], (4, 10, 1.25, "2.5"))
        self.assertEqual(
            state[4],
            [
                "Training: 4 / 10 — Loss: 1.250",
                "Training: 4 / 10 — 40% — 2.5 steps/s — Loss: 1.250",
            ],
        )

    def test_launcher_applies_each_training_progress_display_in_order(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._training_finalized = False
        app._update_training_progress_display = Mock()

        app._parse_train_line(
            "step: 4 loss: 1.25 40%| 4/10 [00:00, 2.5step/s]"
        )

        self.assertEqual((app._train_step, app._train_total), (4, 10))
        self.assertEqual(app._train_loss, 1.25)
        self.assertEqual(app._train_sps, "2.5")
        self.assertEqual(
            app._update_training_progress_display.call_args_list,
            [
                unittest.mock.call("Training: 4 / 0 — Loss: 1.250"),
                unittest.mock.call(
                    "Training: 4 / 10 — 40% — 2.5 steps/s — Loss: 1.250"
                ),
            ],
        )

    def test_webxr_mirror_receives_only_visible_control_log_lines(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.terminal = Mock()
        app.debug_logs_var = Mock()
        app.debug_logs_var.get.return_value = False
        app.last_line_is_progress = False
        app._webxr_log_active = True
        app._webxr_log_queue = launcher_module.queue.Queue(maxsize=10)

        app.log_to_terminal("Robot connected\n")
        app.log_to_terminal("Streaming video encoding active (vcodec=auto)\n")

        self.assertEqual(app._webxr_log_queue.get_nowait(), "Robot connected")
        with self.assertRaises(launcher_module.queue.Empty):
            app._webxr_log_queue.get_nowait()

    def test_live_telemetry_updates_fixed_status_without_moving_log_history(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.terminal = Mock()
        app.terminal_live_status = Mock()
        app.debug_logs_var = Mock()
        app.debug_logs_var.get.return_value = False
        app.last_line_is_progress = False
        app._webxr_log_active = False

        telemetry = "Loop 600 | camera: workspace 16.7fps | loop fps: 1000.0"
        app.log_to_terminal(telemetry + "\n")

        app.terminal_live_status.configure.assert_called_once_with(text=telemetry)
        app.terminal.insert.assert_not_called()
        app.terminal.see.assert_not_called()

    def test_firewall_check_uses_non_admin_netsh_result(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        with patch.object(
            launcher_module.subprocess,
            "run",
            return_value=Mock(returncode=0),
        ) as run, patch.object(
            launcher_module.subprocess, "CREATE_NO_WINDOW", 0, create=True
        ):
            self.assertTrue(app.firewall_rule_exists("TeLeRobot 8765"))

        self.assertEqual(
            run.call_args.args[0],
            [
                "netsh",
                "advfirewall",
                "firewall",
                "show",
                "rule",
                "name=TeLeRobot 8765",
            ],
        )

    def test_certificate_generation_covers_current_lan_ip(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._local_lan_ip = Mock(return_value="192.168.8.112")
        app.log_to_terminal = Mock()
        app.refresh_health_status = Mock()
        app.run_hidden_command = Mock(
            return_value=Mock(returncode=0, stdout="SSL_GENERATED", stderr="")
        )

        with patch.object(
            launcher_module, "to_wsl_path", return_value="/mnt/c/project"
        ) as to_wsl:
            app.generate_ssl_certificates()

        to_wsl.assert_called_once_with(launcher_module.ROOT_DIR)
        command = app.run_hidden_command.call_args.args[0][4]
        self.assertIn("-checkip '192.168.8.112'", command)
        self.assertIn(
            "subjectAltName=DNS:localhost,IP:127.0.0.1,IP:192.168.8.112",
            command,
        )
        self.assertIn("server.crt.new", command)

    def test_cancelled_dataset_choice_stops_before_launch_setup(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.confirm_recording_dataset_target = Mock(return_value=False)
        app.begin_launch = Mock()

        app.launch_server()

        app.begin_launch.assert_not_called()

    def test_bridge_defaults_to_telerobot_480p_resolution(self):
        app = object.__new__(launcher_module.TelerobotLauncher)

        width, height, fps, quality = app.get_bridge_ui_settings()

        self.assertEqual((width, height), (640, 480))
        self.assertEqual((fps, quality), (30, 50))
        self.assertEqual(launcher_module.DEFAULT_BRIDGE_RESOLUTION, "640x480")

    def test_bridge_uses_selected_preset_profile_and_rejects_invalid_values(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.camera_resolution_var = SimpleNamespace(get=lambda: "1280x960")
        app.camera_fps_var = SimpleNamespace(get=lambda: "60")

        self.assertEqual(app.get_bridge_ui_settings(), (1280, 960, 60, 50))

        app.camera_resolution_var = SimpleNamespace(get=lambda: "1920x1080")
        app.camera_fps_var = SimpleNamespace(get=lambda: "29.97")
        self.assertEqual(app.get_bridge_ui_settings(), (640, 480, 30, 50))

    def test_choose_dataset_starts_quick_validation_automatically(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.datasets_root = PROJECT_ROOT / "datasets"
        app.dataset_path_var = Mock()
        app.ds_status_label = Mock()
        app.update_ai_button_states = Mock()
        app.validate_selected_dataset = Mock()
        app._validate_thread = None

        with patch.object(
            launcher_module.filedialog,
            "askdirectory",
            return_value=str(PROJECT_ROOT / "datasets" / "imported"),
            create=True,
        ):
            app.choose_dataset()

        app.validate_selected_dataset.assert_called_once_with()
        self.assertEqual(app._dataset_validation_state, "not_validated")
        self.assertIn(
            "validating",
            app.ds_status_label.configure.call_args.kwargs["text"].lower(),
        )

    def test_dataset_cannot_change_while_validation_is_running(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._validate_thread = Mock()
        app._validate_thread.is_alive.return_value = True
        app.ds_status_label = Mock()

        with patch.object(
            launcher_module.filedialog, "askdirectory", create=True
        ) as picker:
            app.choose_dataset()

        picker.assert_not_called()
        self.assertIn(
            "already running",
            app.ds_status_label.configure.call_args.kwargs["text"].lower(),
        )

    def test_bus_handoff_and_codec_details_are_debug_only(self):
        details = (
            "Released Camera BUSID 6-1 from WSL for Windows use.",
            "Releasing selected cameras from WSL for Windows Camera Bridge...",
            "Streaming video encoding active (vcodec=auto)",
            "Web dashboard: https://127.0.0.1:8770",
            "Remote dashboard executing: server.start",
            "Map: 100%|##########| 519/519",
            "[libx264 @ 0x123] frame I:261 Avg QP:31.92",
        )

        for line in details:
            with self.subTest(line=line):
                self.assertTrue(
                    log_filters.should_hide_log_line(line, debug_enabled=False)
                )
                self.assertFalse(
                    log_filters.should_hide_log_line(line, debug_enabled=True)
                )
        self.assertFalse(
            log_filters.should_hide_log_line(
                "Remote dashboard: https://192.168.8.112:8770",
                debug_enabled=False,
            )
        )

    def test_wsl_unc_checkpoint_path_converts_without_wslpath(self):
        unc_path = (
            r"\\wsl.localhost\Ubuntu-24.04\home\pavlo\telerobot_outputs"
            r"\train\run\checkpoints\000200"
        )

        with patch.object(launcher_module.subprocess, "run") as run:
            converted = launcher_module.to_wsl_path(unc_path)

        self.assertEqual(
            converted,
            "/home/pavlo/telerobot_outputs/train/run/checkpoints/000200",
        )
        run.assert_not_called()

    def test_launcher_uses_shared_windows_path_conversion(self):
        self.assertEqual(
            launcher_module.to_wsl_path(r"D:\robot data\run"),
            "/mnt/d/robot data/run",
        )

    def test_completed_training_prefers_concrete_step_checkpoint(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._checkpoint_files_exist = Mock(return_value=True)

        checkpoint = app._resolve_completed_training_checkpoint(
            "/home/pavlo/telerobot_outputs/train/run", 200
        )

        self.assertEqual(
            checkpoint,
            "/home/pavlo/telerobot_outputs/train/run/checkpoints/000200",
        )
        app._checkpoint_files_exist.assert_called_once_with(checkpoint)

    def test_completed_training_resolves_last_link_as_fallback(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        resolved = "/home/pavlo/telerobot_outputs/train/run/checkpoints/000199"
        app._checkpoint_files_exist = Mock(side_effect=[False, True])
        result = SimpleNamespace(returncode=0, stdout=resolved + "\n")

        with patch.object(launcher_module.subprocess, "run", return_value=result):
            checkpoint = app._resolve_completed_training_checkpoint(
                "/home/pavlo/telerobot_outputs/train/run", 200
            )

        self.assertEqual(checkpoint, resolved)

    def test_completed_checkpoint_selection_refreshes_visible_run_choice(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        checkpoint = "/home/pavlo/train/run/checkpoints/100000"
        app.dataset_path_var = Mock()
        app.dataset_path_var.get.return_value = "C:/datasets/example"
        app.ckpt_path_var = Mock()
        app.inspect_checkpoint_basic = Mock()
        app._refresh_trained_run_choices = Mock()
        app._checkpoint_last_inspected = "old"

        with patch.object(launcher_module.Path, "is_dir", return_value=True):
            app._select_checkpoint_path(checkpoint, "C:/datasets/example")

        app.dataset_path_var.set.assert_not_called()
        app.ckpt_path_var.set.assert_called_once_with(checkpoint)
        self.assertIsNone(app._checkpoint_last_inspected)
        app.inspect_checkpoint_basic.assert_called_once_with()
        app._refresh_trained_run_choices.assert_called_once_with()

    def test_checkpoint_inspection_reads_wsl_path_without_windows_conversion(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        checkpoint = "/home/pavlo/train/run/checkpoints/005000"
        app.ckpt_path_var = Mock()
        app.ckpt_path_var.get.return_value = checkpoint
        app.log_ai = Mock()
        app.ckpt_status_label = Mock()
        app._to_windows_path = Mock(side_effect=AssertionError("must not convert"))
        config = {
            "type": "diffusion",
            "input_features": {
                "observation.state": {"shape": [6]},
                "observation.images.right_wrist": {},
                "observation.images.overhead": {},
            },
            "output_features": {"action": {"shape": [6]}},
        }
        app._read_wsl_json = Mock(
            side_effect=[FileNotFoundError("no training state"), config]
        )

        app.inspect_checkpoint()

        app._to_windows_path.assert_not_called()
        self.assertIn("Status: Valid", app.log_ai.call_args.args[0])
        self.assertNotIn("not found", app.log_ai.call_args.args[0].lower())
        self.assertIn(
            "Policy: diffusion",
            app.ckpt_status_label.configure.call_args.kwargs["text"],
        )

    def test_basic_checkpoint_validation_loads_details_automatically(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        checkpoint = "/home/pavlo/train/run/checkpoints/050000"
        app.ckpt_path_var = Mock()
        app.ckpt_path_var.get.return_value = checkpoint
        app.ckpt_status_label = Mock()
        app.update_ai_button_states = Mock()
        app.inspect_checkpoint = Mock()
        result = SimpleNamespace(returncode=0)

        with (
            patch.object(launcher_module, "to_wsl_path", return_value=checkpoint),
            patch.object(launcher_module.subprocess, "run", return_value=result),
            patch.object(
                launcher_module.subprocess, "CREATE_NO_WINDOW", 0, create=True
            ),
        ):
            app.inspect_checkpoint_basic()

        app.inspect_checkpoint.assert_called_once_with()
        self.assertTrue(app._ckpt_valid)

    def test_typed_checkpoint_path_is_inspected_after_debounce(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        checkpoint = "/home/pavlo/train/run/checkpoints/050000"
        app.ckpt_path_var = Mock()
        app.ckpt_path_var.get.return_value = checkpoint
        app._checkpoint_inspection_after_id = None
        app._checkpoint_last_inspected = None
        app.inspect_checkpoint_basic = Mock()
        app.after = Mock(return_value="timer-id")

        app._on_checkpoint_path_changed()
        callback = app.after.call_args.args[1]
        callback()

        app.inspect_checkpoint_basic.assert_called_once_with()
        self.assertEqual(app._checkpoint_inspection_after_id, None)

    def test_compatibility_reads_checkpoint_and_dataset_through_wsl(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        checkpoint = "/home/pavlo/train/run/checkpoints/005000"
        dataset = "C:/project/datasets/recorded/run"
        app.ckpt_path_var = Mock()
        app.ckpt_path_var.get.return_value = checkpoint
        app.dataset_path_var = Mock()
        app.dataset_path_var.get.return_value = dataset
        app._ckpt_valid = True
        app._dataset_validation_state = "valid"
        checkpoint_config = {
            "input_features": {
                "observation.images.right_wrist": {},
                "observation.images.overhead": {},
            },
            "output_features": {"action": {"shape": [6]}},
        }
        dataset_info = {
            "features": {
                "action": {"shape": [6]},
                "observation.state": {"shape": [6]},
                "observation.images.right_wrist": {},
                "observation.images.overhead": {},
            }
        }
        app._read_wsl_json = Mock(side_effect=[checkpoint_config, dataset_info])

        compatible, reason, camera_map = app._check_offline_compatibility()

        self.assertTrue(compatible, reason)
        self.assertIsNone(camera_map)
        self.assertEqual(
            app._read_wsl_json.call_args_list[0].args[0],
            checkpoint + "/pretrained_model/config.json",
        )
        self.assertEqual(
            app._read_wsl_json.call_args_list[1].args[0],
            "/mnt/c/project/datasets/recorded/run/meta/info.json",
        )


if __name__ == "__main__":
    unittest.main()

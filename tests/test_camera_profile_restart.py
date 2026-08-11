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

fake_ctk = sys.modules.setdefault("customtkinter", types.ModuleType("customtkinter"))
fake_ctk.CTk = object
fake_ctk.set_appearance_mode = lambda *_args: None
fake_ctk.set_default_color_theme = lambda *_args: None
fake_tkinter = sys.modules.setdefault("tkinter", types.ModuleType("tkinter"))
fake_tkinter.filedialog = getattr(fake_tkinter, "filedialog", types.SimpleNamespace())
fake_tkinter.messagebox = getattr(
    fake_tkinter, "messagebox", types.SimpleNamespace()
)
for messagebox_method in (
    "showwarning",
    "showerror",
    "askokcancel",
    "askyesnocancel",
):
    if not hasattr(fake_tkinter.messagebox, messagebox_method):
        setattr(fake_tkinter.messagebox, messagebox_method, Mock())

launcher_module = import_module("launcher")


class LiveProcess:
    def poll(self):
        return None


class CameraProfileRestartTests(unittest.TestCase):
    def setUp(self):
        for name in ("showwarning", "showerror", "askokcancel", "askyesnocancel"):
            method = getattr(fake_tkinter.messagebox, name, None)
            if not callable(getattr(method, "reset_mock", None)):
                method = Mock()
                setattr(fake_tkinter.messagebox, name, method)
            method.reset_mock()

    def _app(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.server_process = LiveProcess()
        app._backend_lifecycle = launcher_module.BackendLifecycle()
        app._backend_lifecycle.begin()
        app._backend_lifecycle.attach_process(app.server_process, "session")
        app.camera_resolution_var = SimpleNamespace(get=lambda: "1280x960")
        app.camera_fps_var = SimpleNamespace(get=lambda: "60")
        app._active_camera_profile = (640, 480, 30)
        app._camera_profile_restart_pending = False
        app._camera_profile_relaunching = False
        app._camera_profile_requires_new_dataset = False
        app._policy_start_after_backend = False
        app._policy_start_after_pose = False
        app._policy_process = None
        app._dataset_pose_executing = False
        app._reset_executing = False
        app._train_process = None
        app._validate_thread = None
        app._deep_validation_active = False
        app._deep_process = None
        app._ai_process_lock = threading.RLock()
        app._ai_helper_processes = {}
        app.camera_resolution_menu = Mock()
        app.camera_fps_menu = Mock()
        app.btn_apply_camera_profile = Mock()
        app.camera_profile_status_label = Mock()
        app.log_to_terminal = Mock()
        app._request_shutdown = Mock()
        return app

    def test_running_profile_change_enables_apply_and_shows_active_selected(self):
        app = self._app()

        app._refresh_camera_profile_controls()

        app.btn_apply_camera_profile.configure.assert_called_with(state="normal")
        status = app.camera_profile_status_label.configure.call_args.kwargs["text"]
        self.assertIn("Active: 640x480 @ 30 FPS", status)
        self.assertIn("Selected: 1280x960 @ 60 FPS", status)

    def test_busy_operation_blocks_before_dataset_query(self):
        app = self._app()
        app._reset_executing = True
        app._query_backend_dataset_state = Mock()

        app.apply_camera_profile_restart()

        app._query_backend_dataset_state.assert_not_called()
        app._request_shutdown.assert_not_called()
        fake_tkinter.messagebox.showwarning.assert_called_once()

    def test_all_required_operation_states_are_busy(self):
        cases = {
            "shutdown": lambda app: app._lifecycle().request_shutdown(),
            "policy pending": lambda app: setattr(
                app, "_policy_start_after_backend", True
            ),
            "policy live": lambda app: setattr(
                app, "_policy_process", LiveProcess()
            ),
            "dataset pose": lambda app: setattr(
                app, "_dataset_pose_executing", True
            ),
            "reset": lambda app: setattr(app, "_reset_executing", True),
            "training starting": lambda app: setattr(
                app, "_train_process", "starting"
            ),
            "validation": lambda app: setattr(
                app, "_validate_thread", SimpleNamespace(is_alive=lambda: True)
            ),
            "deep validation": lambda app: setattr(
                app, "_deep_validation_active", True
            ),
            "tracked helper": lambda app: app._ai_helper_processes.update(
                {1: ("helper", LiveProcess())}
            ),
        }
        for label, activate in cases.items():
            with self.subTest(label=label):
                app = self._app()
                activate(app)
                self.assertIsNotNone(app._camera_profile_busy_reason())

    def test_recording_state_blocks_restart_fail_closed(self):
        app = self._app()
        app._query_backend_dataset_state = Mock(
            return_value={"type": "dataset_state", "configured": True, "recording": True}
        )

        app.apply_camera_profile_restart()

        app._request_shutdown.assert_not_called()
        fake_tkinter.messagebox.askokcancel.assert_not_called()
        fake_tkinter.messagebox.showwarning.assert_called_once()

    def test_query_error_does_not_stop_server(self):
        app = self._app()
        app._query_backend_dataset_state = Mock(side_effect=RuntimeError("offline"))

        app.apply_camera_profile_restart()

        app._request_shutdown.assert_not_called()
        fake_tkinter.messagebox.showerror.assert_called_once()

    def test_confirmed_restart_rechecks_state_and_requests_shutdown_once(self):
        app = self._app()
        app._query_backend_dataset_state = Mock(
            side_effect=[
                {"type": "dataset_state", "configured": True, "recording": False},
                {"type": "dataset_state", "configured": True, "recording": False},
            ]
        )
        fake_tkinter.messagebox.askokcancel.return_value = True

        app.apply_camera_profile_restart()

        self.assertEqual(app._query_backend_dataset_state.call_count, 2)
        self.assertTrue(app._camera_profile_restart_pending)
        self.assertTrue(app._camera_profile_requires_new_dataset)
        app._request_shutdown.assert_called_once_with(close_after=False)
        confirmation = fake_tkinter.messagebox.askokcancel.call_args.args[1]
        self.assertIn("640x480 @ 30 FPS \u2192 1280x960 @ 60 FPS", confirmation)
        self.assertIn("headset will disconnect", confirmation)
        self.assertIn("cannot be resumed", confirmation)

    def test_clean_shutdown_schedules_exactly_one_normal_launch(self):
        app = self._app()
        app.server_process = None
        shutdown_request = app._lifecycle().request_shutdown()
        app._lifecycle().finish_shutdown(shutdown_request.generation)
        app._camera_profile_restart_pending = True
        app._camera_profile_requires_new_dataset = True
        app._restart_after_shutdown = False
        app.btn_launch = Mock()
        app.btn_estop = Mock()
        app.log_to_terminal = Mock()
        app.after = lambda _delay, callback: callback()

        def launch():
            app.server_process = LiveProcess()

        app.launch_server = Mock(side_effect=launch)

        app._finish_shutdown([])

        app.launch_server.assert_called_once_with()
        self.assertFalse(app._camera_profile_restart_pending)

    def test_shutdown_error_never_relaunches(self):
        app = self._app()
        app.server_process = None
        shutdown_request = app._lifecycle().request_shutdown()
        app._lifecycle().finish_shutdown(
            shutdown_request.generation, errors=("WSL shutdown: exit 1",)
        )
        app._camera_profile_restart_pending = True
        app._camera_profile_requires_new_dataset = True
        app._restart_after_shutdown = False
        app.btn_launch = Mock()
        app.btn_estop = Mock()
        app.launch_server = Mock()

        app._finish_shutdown(["WSL shutdown: exit 1"])

        app.launch_server.assert_not_called()
        self.assertFalse(app._camera_profile_relaunching)
        self.assertTrue(app._camera_profile_requires_new_dataset)

    def test_changed_profile_forces_new_name_instead_of_dataset_resume(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.enable_dataset_var = SimpleNamespace(get=lambda: True)
        dataset_name = Mock()
        dataset_name.get.return_value = "existing"
        app.dataset_name_var = dataset_name
        app.repo_var = SimpleNamespace(get=lambda: "owner/repo")
        app.log_to_terminal = Mock()
        app._camera_profile_requires_new_dataset = True
        app._ask_new_dataset_name = Mock(return_value="fresh")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "existing"
            (root / "meta").mkdir(parents=True)
            (root / "meta" / "info.json").write_text("{}", encoding="utf-8")
            fresh_root = Path(temp_dir) / "fresh"
            with (
                patch.object(
                    launcher_module,
                    "recording_dataset_root",
                    side_effect=[root, fresh_root],
                ),
                patch.object(
                    launcher_module,
                    "next_available_recording_name",
                    return_value="existing_2",
                ),
            ):
                accepted = app.confirm_recording_dataset_target()

        self.assertTrue(accepted)
        fake_tkinter.messagebox.askyesnocancel.assert_not_called()
        fake_tkinter.messagebox.showwarning.assert_called_once()
        dataset_name.set.assert_called_with("fresh")
        self.assertFalse(app._camera_profile_requires_new_dataset)


if __name__ == "__main__":
    unittest.main()

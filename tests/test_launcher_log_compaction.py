import sys
import types
import unittest
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

fake_ctk = sys.modules.setdefault("customtkinter", types.ModuleType("customtkinter"))
fake_ctk.CTk = object
fake_ctk.set_appearance_mode = lambda *_args: None
fake_ctk.set_default_color_theme = lambda *_args: None
fake_tkinter = sys.modules.setdefault("tkinter", types.ModuleType("tkinter"))
fake_tkinter.filedialog = getattr(fake_tkinter, "filedialog", types.SimpleNamespace())

launcher_module = import_module("launcher")
log_filters = import_module("log_filters")


def motor_check_trace(*, missing_ids=(1, 2, 3, 4, 5, 6), found="{}"):
    lines = [
        "Traceback (most recent call last):",
        '  File "/venv/lerobot/robots/so_follower/so_follower.py", line 87, in connect',
        "RuntimeError: FeetechMotorsBus motor check failed on port '/dev/ttyACM0':",
        "Missing motor IDs:",
    ]
    lines.extend(f"  - {motor_id} (expected model: 777)" for motor_id in missing_ids)
    lines.extend(
        [
            "Full expected motor list (id: model_number):",
            "{1: 777, 2: 777, 3: 777, 4: 777, 5: 777, 6: 777}",
            "Full found motor list (id: model_number):",
            found,
        ]
    )
    return lines


class LauncherLogCompactionTests(unittest.TestCase):
    def _app(self, *, debug=False):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.terminal = Mock()
        app.debug_logs_var = SimpleNamespace(get=lambda: debug)
        app._terminal_log_compactor = log_filters.NormalModeLogCompactor()
        app._robot_no_response_compacted = False
        app._webxr_log_active = False
        app.last_line_is_progress = False
        return app

    @staticmethod
    def _inserted_text(app):
        return "".join(call.args[1] for call in app.terminal.insert.call_args_list)

    def test_normal_mode_compacts_all_six_missing_motors_to_one_message(self):
        app = self._app()

        for line in motor_check_trace():
            app.log_to_terminal(line)
        app._flush_terminal_log_compactor()

        app.terminal.insert.assert_called_once_with(
            "end", log_filters.ROBOT_NO_RESPONSE_MESSAGE + "\n"
        )
        self.assertTrue(app._robot_no_response_compacted)
        self.assertNotIn("Traceback", self._inserted_text(app))

    def test_debug_mode_preserves_full_original_traceback_and_details(self):
        app = self._app(debug=True)
        original = motor_check_trace()

        for line in original:
            app.log_to_terminal(line)
        app._flush_terminal_log_compactor()

        displayed = self._inserted_text(app)
        self.assertIn("Traceback (most recent call last):", displayed)
        self.assertIn("Missing motor IDs:", displayed)
        self.assertIn("Full found motor list (id: model_number):", displayed)
        self.assertIn("{}\n", displayed)
        self.assertNotIn(log_filters.ROBOT_NO_RESPONSE_MESSAGE, displayed)
        self.assertFalse(app._robot_no_response_compacted)

    def test_partial_motor_failure_is_not_compacted(self):
        app = self._app()

        for line in motor_check_trace(
            missing_ids=(1, 2, 3, 4, 5), found="{6: 777}"
        ):
            app.log_to_terminal(line)
        app._flush_terminal_log_compactor()

        displayed = self._inserted_text(app)
        self.assertIn("Traceback (most recent call last):", displayed)
        self.assertIn("  - 5 (expected model: 777)", displayed)
        self.assertIn("{6: 777}", displayed)
        self.assertNotIn(log_filters.ROBOT_NO_RESPONSE_MESSAGE, displayed)
        self.assertFalse(app._robot_no_response_compacted)

    def test_begin_launch_resets_buffered_traceback_and_compaction_status(self):
        app = self._app()
        app.log_to_terminal("Traceback (most recent call last):")
        app._robot_no_response_compacted = True
        app.detected_port = "old"
        app.detected_cameras = ["old"]
        app.warn_if_firewall_rules_missing = Mock()
        app.btn_launch = Mock()
        app.btn_estop = Mock()
        app.btn_return_start = Mock()

        app.begin_launch()
        app.log_to_terminal("ordinary new-launch detail")
        app._flush_terminal_log_compactor()

        displayed = self._inserted_text(app)
        self.assertNotIn("Traceback", displayed)
        self.assertIn(">> Starting Server...", displayed)
        self.assertIn("ordinary new-launch detail", displayed)
        self.assertFalse(app._robot_no_response_compacted)


if __name__ == "__main__":
    unittest.main()

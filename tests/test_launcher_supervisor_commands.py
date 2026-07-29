import sys
import types
import unittest
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock

from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

fake_ctk = sys.modules.setdefault("customtkinter", types.ModuleType("customtkinter"))
fake_ctk.CTk = object
fake_ctk.set_appearance_mode = lambda *_args: None
fake_ctk.set_default_color_theme = lambda *_args: None
fake_tkinter = sys.modules.setdefault("tkinter", types.ModuleType("tkinter"))
fake_tkinter.filedialog = getattr(fake_tkinter, "filedialog", types.SimpleNamespace())

launcher_module = import_module("launcher")


class LauncherSupervisorCommandTests(unittest.TestCase):
    def _app(self, *, recording=False):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.enable_dataset_var = SimpleNamespace(get=lambda: recording)
        app._shutdown_in_progress = False
        app._supervisor_commands = Mock()
        app._publish_supervisor_observation = Mock()
        app.launch_server = Mock()
        app.stop_server = Mock()
        app.log_to_terminal = Mock()
        return app

    @staticmethod
    def _command(command_type):
        return {"command_id": "command", "type": command_type}

    def test_web_start_uses_existing_launcher_start_on_tk_thread(self):
        app = self._app()
        app._camera_server_running = Mock(side_effect=[False, True])

        app._execute_supervisor_command(self._command("server.start"))

        app.launch_server.assert_called_once_with()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")

    def test_web_start_cannot_bypass_recording_dataset_confirmation(self):
        app = self._app(recording=True)
        app._camera_server_running = Mock(return_value=False)

        app._execute_supervisor_command(self._command("server.start"))

        app.launch_server.assert_not_called()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["reason_code"], "recording_start_requires_desktop")

    def test_web_stop_uses_existing_immediate_stop_path(self):
        app = self._app()
        app._camera_server_running = Mock(return_value=True)

        app._execute_supervisor_command(self._command("server.stop"))

        app.stop_server.assert_called_once_with()
        result = app._supervisor_commands.complete.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()

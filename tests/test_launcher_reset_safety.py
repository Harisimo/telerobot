import sys
import types
import unittest
from importlib import import_module
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

fake_ctk = types.ModuleType("customtkinter")
fake_ctk.CTk = object
fake_ctk.set_appearance_mode = lambda *_args: None
fake_ctk.set_default_color_theme = lambda *_args: None
sys.modules.setdefault("customtkinter", fake_ctk)
fake_tkinter = types.ModuleType("tkinter")
fake_tkinter.filedialog = types.SimpleNamespace()
sys.modules.setdefault("tkinter", fake_tkinter)

launcher_module = import_module("launcher")
websocket_server = import_module("telerobot.server.websocket_server")


class LauncherResetSafetyTests(unittest.TestCase):
    def test_reset_signature_matches_backend_verifier(self):
        launcher = object.__new__(launcher_module.TelerobotLauncher)
        launcher._action_secret = "s" * 64
        launcher._backend_lifecycle = launcher_module.BackendLifecycle()
        launcher._backend_lifecycle.begin()
        launcher._backend_lifecycle.attach_process(object(), "session")
        preview = {
            "current_state": [0.0] * 6,
            "target_state": [1.0] * 6,
        }
        with patch.object(launcher_module.secrets, "token_hex", return_value="c" * 32):
            with patch.object(launcher_module.time, "time", return_value=1234.5):
                request = launcher._create_signed_reset_request(preview)

        expected = websocket_server.create_reset_signature(
            launcher._action_secret,
            request["request_id"],
            request["issued_at"],
            request["prepared_state"],
            request["target_state"],
        )
        self.assertEqual(request["signature"], expected)
        self.assertEqual(request["type"], "execute_reset")


if __name__ == "__main__":
    unittest.main()

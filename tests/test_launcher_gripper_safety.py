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


class LauncherGripperSafetyTests(unittest.TestCase):
    def _launcher(self):
        launcher = object.__new__(launcher_module.TelerobotLauncher)
        launcher._action_secret = "s" * 64
        launcher._backend_session_id = "session"
        return launcher

    def _prepared(self):
        state = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
        target = 7.0
        action = {
            key: target if index == 5 else state[index]
            for index, key in enumerate(launcher_module.GRIPPER_JOINT_ORDER)
        }
        return {
            "action": action,
            "data": {"current_state": state, "final_gripper_target": target},
        }

    def test_launcher_signature_matches_backend_verifier(self):
        launcher = self._launcher()
        with patch.object(launcher_module.secrets, "token_hex", return_value="a" * 32):
            with patch.object(launcher_module.time, "time", return_value=1234.5):
                request = launcher._create_signed_gripper_request(self._prepared())

        expected = websocket_server.create_gripper_signature(
            launcher._action_secret,
            request["request_id"],
            request["issued_at"],
            request["gripper_target"],
            request["prepared_state"],
        )
        self.assertEqual(request["signature"], expected)
        self.assertEqual(
            set(request),
            {
                "type",
                "request_id",
                "issued_at",
                "gripper_target",
                "prepared_state",
                "signature",
            },
        )

    def test_confirmed_action_must_match_signed_state_and_target(self):
        prepared = self._prepared()
        prepared["action"]["shoulder_pan.pos"] += 0.1
        with self.assertRaisesRegex(ValueError, "does not match"):
            self._launcher()._create_signed_gripper_request(prepared)

    def test_delta_validation_is_finite_positive_and_backend_bounded(self):
        validate = launcher_module.TelerobotLauncher._validated_gripper_delta
        self.assertEqual(validate("10"), 10.0)
        for invalid in ("nan", "inf", "0", "-1", "10.1"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    validate(invalid)

    def _prepared_step(self):
        state = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
        targets = [1.5, 1.5, 3.25, 4.0, 4.25, 7.5]
        action = dict(zip(launcher_module.GRIPPER_JOINT_ORDER, targets))
        return {
            "action": action,
            "data": {
                "joints": [
                    {
                        "joint": key,
                        "observed_state": state[index],
                        "final_target": targets[index],
                    }
                    for index, key in enumerate(launcher_module.GRIPPER_JOINT_ORDER)
                ]
            },
        }

    def test_supervised_step_signature_matches_backend_verifier(self):
        launcher = self._launcher()
        with patch.object(launcher_module.secrets, "token_hex", return_value="b" * 32):
            with patch.object(launcher_module.time, "time", return_value=1234.5):
                request = launcher._create_signed_supervised_step_request(
                    self._prepared_step()
                )

        expected = websocket_server.create_supervised_step_signature(
            launcher._action_secret,
            request["request_id"],
            request["issued_at"],
            request["target_action"],
            request["prepared_state"],
        )
        self.assertEqual(request["signature"], expected)
        self.assertEqual(request["type"], "send_supervised_step")

    def test_launcher_rejects_tampered_or_over_limit_supervised_step(self):
        tampered = self._prepared_step()
        tampered["action"]["shoulder_pan.pos"] += 0.1
        with self.assertRaisesRegex(ValueError, "mismatched"):
            self._launcher()._create_signed_supervised_step_request(tampered)

        too_large = self._prepared_step()
        too_large["data"]["joints"][0]["final_target"] = 2.01
        too_large["action"]["shoulder_pan.pos"] = 2.01
        with self.assertRaisesRegex(ValueError, "safety cap"):
            self._launcher()._create_signed_supervised_step_request(too_large)

    def test_reset_signature_matches_backend_verifier(self):
        launcher = self._launcher()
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

import contextlib
import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location(
    "run_live_inference", PROJECT_ROOT / "scripts" / "run_live_inference.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class LiveInferenceSessionTests(unittest.TestCase):
    def test_single_policy_action_requires_one_six_joint_row(self):
        action = SimpleNamespace(shape=(1, 6))

        self.assertIs(
            MODULE.require_single_policy_action(action, "test policy"), action
        )

    def test_action_chunk_cannot_be_mistaken_for_a_single_action(self):
        with self.assertRaisesRegex(ValueError, r"expected \(1, 6\)"):
            MODULE.require_single_policy_action(
                SimpleNamespace(shape=(60, 6)), "test policy"
            )

    def test_persistent_session_runs_one_fresh_inference_per_request(self):
        requests = io.StringIO(
            json.dumps(
                {"type": "infer", "request_id": "one", "reset_policy": True}
            )
            + "\n"
            + json.dumps(
                {"type": "infer", "request_id": "two", "reset_policy": False}
            )
            + "\n"
            + json.dumps({"type": "quit"})
            + "\n"
        )
        calls = []

        def infer_once(reset_policy):
            calls.append(reset_policy)
            return {"passed": True, "motor_commands_sent": 0}

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            MODULE.run_persistent_session(infer_once, requests)

        self.assertEqual(calls, [True, False])
        text = output.getvalue()
        self.assertIn("__MANUAL_STEP_SESSION_READY__", text)
        self.assertIn('"manual_request_id": "one"', text)
        self.assertIn('"manual_request_id": "two"', text)
        self.assertEqual(text.count("__LIVE_JSON_START__"), 2)

    def test_persistent_session_rejects_malformed_request_without_inference(self):
        requests = io.StringIO('{"type":"infer","extra":true}\n')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            MODULE.run_persistent_session(
                lambda _reset: self.fail("inference must not run"), requests
            )

        self.assertIn("Invalid manual-step request", output.getvalue())
        self.assertIn('"motor_commands_sent": 0', output.getvalue())


if __name__ == "__main__":
    unittest.main()

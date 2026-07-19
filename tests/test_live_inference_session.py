import contextlib
import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location(
    "run_live_inference", PROJECT_ROOT / "scripts" / "run_live_inference.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class LiveInferenceSessionTests(unittest.TestCase):
    def test_action_chunk_preview_resets_once_then_advances(self):
        result = {
            "inference_passed": True,
            "safety_envelope": {
                "corrected_coordinate_count": 0,
                "rejected_coordinate_count": 0,
                "joints": [
                    {
                        "prediction_raw": 0.0,
                        "observed_state": 0.0,
                        "bounded_target": 0.0,
                    }
                    for _joint in MODULE.JOINT_ORDER
                ],
            },
        }
        with patch.object(MODULE, "run_one_inference", return_value=result) as infer:
            summary = MODULE.run_action_chunk_preview({}, 3)

        self.assertTrue(summary["passed"])
        self.assertEqual(
            [call.kwargs["reset_policy"] for call in infer.call_args_list],
            [True, False, False],
        )

    def test_action_chunk_summary_finds_first_actionable_safe_step(self):
        def result(raw_values, bounded_values, corrected=0, rejected=0):
            return {
                "safety_envelope": {
                    "corrected_coordinate_count": corrected,
                    "rejected_coordinate_count": rejected,
                    "joints": [
                        {
                            "prediction_raw": raw,
                            "observed_state": 0.0,
                            "bounded_target": bounded,
                        }
                        for raw, bounded in zip(raw_values, bounded_values)
                    ],
                }
            }

        results = [
            result([0.1] * 6, [0.1] * 6, corrected=1),
            result([0.2, 1.2, 0.2, 0.2, 0.2, 2.1], [0.2, 1.0, 0.2, 0.2, 0.2, 2.0]),
        ]

        summary = MODULE.summarize_action_chunk(results)

        self.assertTrue(summary["passed"])
        self.assertTrue(summary["preview_only"])
        self.assertEqual(summary["steps"], 2)
        self.assertEqual(summary["first_actionable_step"], 2)
        self.assertEqual(summary["corrected_coordinates"], 1)
        self.assertEqual(summary["motor_commands_sent"], 0)
        self.assertEqual(summary["joints"][1]["first_actionable_step"], 2)
        self.assertEqual(summary["joints"][5]["first_actionable_step"], 2)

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

import importlib.util
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


MODULE_PATH = Path(__file__).parents[1] / "scripts" / "_send_supervised_step.py"
SPEC = importlib.util.spec_from_file_location("supervised_step_helper", MODULE_PATH)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


class SupervisedStepHelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_motor_exchange_is_never_retried_after_unknown_result(self):
        request = {"request_id": "a" * 32}
        exchange = AsyncMock(side_effect=ConnectionError("ack lost"))
        with patch.object(helper, "_select_protocol", AsyncMock(return_value="ws")):
            with patch.object(helper, "_exchange", exchange):
                report = await helper._run(request)

        self.assertFalse(report["passed"])
        self.assertEqual(report["motor_commands_sent"], "unknown")
        exchange.assert_awaited_once_with("ws", request)

    async def test_exact_ack_and_matching_after_state_are_required(self):
        request_id = "b" * 32
        request = {"request_id": request_id, "signature": "signature"}
        ack = {
            "type": "supervised_step_sent",
            "status": "ok",
            "request_id": request_id,
            "motor_commands_sent": 1,
        }
        completion = {
            "type": "supervised_step_completed",
            "status": "ok",
            "request_id": request_id,
            "after_state": [float(index) for index in range(6)],
            "motor_commands_sent": 1,
        }
        exchange = AsyncMock(side_effect=[ack, completion])
        with patch.object(helper, "_select_protocol", AsyncMock(return_value="wss")):
            with patch.object(helper, "_exchange", exchange):
                with patch.object(helper.time, "sleep"):
                    report = await helper._run(request)

        self.assertTrue(report["passed"])
        self.assertEqual(report["motor_commands_sent"], 1)
        self.assertEqual(report["after_state"], [0.0, 1.0, 2.0, 3.0, 4.0, 5.0])
        exchange.assert_any_await(
            "wss",
            {
                "type": "complete_supervised_step",
                "request_id": request_id,
                "signature": "signature",
            },
        )

    async def test_extra_ack_fields_fail_closed(self):
        request_id = "c" * 32
        request = {"request_id": request_id}
        ack = {
            "type": "supervised_step_sent",
            "status": "ok",
            "request_id": request_id,
            "motor_commands_sent": 1,
            "unexpected": True,
        }
        with patch.object(helper, "_select_protocol", AsyncMock(return_value="ws")):
            with patch.object(helper, "_exchange", AsyncMock(return_value=ack)):
                report = await helper._run(request)

        self.assertFalse(report["passed"])
        self.assertEqual(report["motor_commands_sent"], 1)
        self.assertIn("exact one-command acknowledgement", report["error"])


if __name__ == "__main__":
    unittest.main()

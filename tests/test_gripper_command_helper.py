import importlib.util
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


MODULE_PATH = Path(__file__).parents[1] / "scripts" / "_send_gripper_command.py"
SPEC = importlib.util.spec_from_file_location("gripper_command_helper", MODULE_PATH)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


class GripperCommandHelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_exchange_is_not_retried_after_unknown_result(self):
        request = {"request_id": "a" * 32}
        exchange = AsyncMock(side_effect=ConnectionError("ack lost"))
        with patch.object(helper, "_select_protocol", AsyncMock(return_value="ws")):
            with patch.object(helper, "_exchange", exchange):
                report = await helper._run(request)

        self.assertFalse(report["passed"])
        self.assertEqual(report["motor_commands_sent"], "unknown")
        exchange.assert_awaited_once_with("ws", request)

    async def test_exact_ack_and_complete_after_state_are_required(self):
        request_id = "b" * 32
        request = {"request_id": request_id}
        ack = {
            "type": "gripper_action_sent",
            "status": "ok",
            "request_id": request_id,
            "motor_commands_sent": 1,
        }
        observation = {
            "data": {key: float(index) for index, key in enumerate(helper.JOINT_ORDER)}
        }
        exchange = AsyncMock(side_effect=[ack, observation])
        with patch.object(helper, "_select_protocol", AsyncMock(return_value="wss")):
            with patch.object(helper, "_exchange", exchange):
                with patch.object(helper.time, "sleep"):
                    report = await helper._run(request)

        self.assertTrue(report["passed"])
        self.assertEqual(report["motor_commands_sent"], 1)
        self.assertEqual(report["after_state"], [0.0, 1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertEqual(exchange.await_count, 2)

    async def test_extra_ack_fields_fail_closed(self):
        request_id = "c" * 32
        request = {"request_id": request_id}
        ack = {
            "type": "gripper_action_sent",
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

    def test_after_state_rejects_missing_and_non_finite_values(self):
        missing = {"data": {key: 0.0 for key in helper.JOINT_ORDER[:-1]}}
        with self.assertRaisesRegex(RuntimeError, "missing"):
            helper._extract_state(missing)

        non_finite = {"data": {key: 0.0 for key in helper.JOINT_ORDER}}
        non_finite["data"]["gripper.pos"] = float("nan")
        with self.assertRaisesRegex(RuntimeError, "non-finite"):
            helper._extract_state(non_finite)


if __name__ == "__main__":
    unittest.main()

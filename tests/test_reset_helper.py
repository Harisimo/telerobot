import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


MODULE_PATH = Path(__file__).parents[1] / "scripts" / "_request_server_reset.py"
sys.path.insert(0, str(MODULE_PATH.parent))
SPEC = importlib.util.spec_from_file_location("reset_helper", MODULE_PATH)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


class ResetHelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_execute_exchange_is_never_retried_after_unknown_result(self):
        request = {"request_id": "a" * 32}
        exchange = AsyncMock(side_effect=ConnectionError("lost"))
        with patch.object(helper, "_select_protocol", AsyncMock(return_value="wss")):
            with patch.object(helper, "_exchange", exchange):
                report = await helper._run(False, request)

        self.assertFalse(report["passed"])
        self.assertEqual(report["motor_commands_sent"], "unknown_sequence")
        exchange.assert_awaited_once_with("wss", request, timeout=20)

    async def test_preview_is_read_only(self):
        preview = {
            "type": "reset_preview",
            "status": "ok",
            "current_state": [0.0] * 6,
            "target_state": [1.0] * 6,
        }
        exchange = AsyncMock(return_value=preview)
        with patch.object(helper, "_select_protocol", AsyncMock(return_value="ws")):
            with patch.object(helper, "_exchange", exchange):
                report = await helper._run(True)

        self.assertTrue(report["passed"])
        self.assertEqual(report["motor_commands_sent"], 0)
        exchange.assert_awaited_once_with("ws", {"type": "get_reset_preview"})


if __name__ == "__main__":
    unittest.main()

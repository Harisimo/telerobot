import math
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


SCRIPTS_DIR = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import backend_client  # noqa: E402


class FakeWebSocket:
    def __init__(self, response='{"status":"ok"}'):
        self.response = response
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def send(self, message):
        self.sent.append(message)

    async def recv(self):
        return self.response


class BackendClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_exchange_preserves_ws_and_wss_connection_options(self):
        websocket = FakeWebSocket()
        connect = Mock(return_value=websocket)
        fake_module = types.SimpleNamespace(connect=connect)
        tls = object()

        with (
            patch.dict(sys.modules, {"websockets": fake_module}),
            patch.object(backend_client, "local_ssl_context", return_value=tls),
        ):
            response = await backend_client.exchange(
                "ws", {"type": "probe"}, timeout=3, open_timeout=2
            )
            self.assertEqual(response, {"status": "ok"})
            connect.assert_called_once_with(
                "ws://127.0.0.1:8080", ping_timeout=5, open_timeout=2
            )

            connect.reset_mock()
            await backend_client.exchange("wss", {"type": "probe"}, timeout=3)
            connect.assert_called_once_with(
                "wss://127.0.0.1:8080", ping_timeout=5, ssl=tls
            )

    async def test_exchange_rejects_non_json_and_propagates_connection_errors(self):
        websocket = FakeWebSocket()
        fake_module = types.SimpleNamespace(connect=Mock(return_value=websocket))
        with patch.dict(sys.modules, {"websockets": fake_module}):
            with self.assertRaises(ValueError):
                await backend_client.exchange(
                    "ws", {"value": math.nan}, timeout=3
                )

        failing_module = types.SimpleNamespace(
            connect=Mock(side_effect=ConnectionError("offline"))
        )
        with patch.dict(sys.modules, {"websockets": failing_module}):
            with self.assertRaises(ConnectionError):
                await backend_client.exchange("ws", {"type": "probe"}, timeout=3)


if __name__ == "__main__":
    unittest.main()

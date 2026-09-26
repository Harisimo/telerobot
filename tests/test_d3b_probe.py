"""D3 NTP-style clock probe server tests (no robot, no hardware)."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from telerobot.server.websocket_server import WebSocketServer  # noqa: E402


def make_server(diagnostics=True):
    with patch.dict(os.environ, {"TELEROBOT_D1B_DIAGNOSTICS": "1" if diagnostics else "0"}):
        return WebSocketServer(use_ssl=False)


def valid_probe(probe_id="d3-test-1", t1=1000.0):
    return {"type": "d3_probe", "probe_id": probe_id, "t1_perf_ms": t1}


class FakeSocket:
    """Async-iterable stand-in: _policy_messages iterates the socket itself."""

    def __init__(self, messages):
        self._messages = list(messages)
        self.sent = []
        self.remote_address = ("127.0.0.1", 5000)

    def __aiter__(self):
        async def gen():
            for message in self._messages:
                yield message

        return gen()

    async def send(self, text):
        self.sent.append(text)


def state_snapshot(server):
    with server._observation_lock:
        return {
            "owner": server._observation_owner,
            "observation": server.last_observation,
            "sequences": dict(server._controller_sequences),
            "rearm_generation": server._controller_rearm_generation,
            "rearm_required": server._teleop_rearm_required,
            "counters": dict(server._input_counters),
        }


class D3ProbeHelperTests(unittest.TestCase):
    def test_valid_probe_returns_pong_with_echoed_id_and_int_stamps(self):
        server = make_server()
        pong = server._handle_d3_probe(valid_probe(), 123456789)
        self.assertEqual(pong["type"], "d3_pong")
        self.assertEqual(pong["probe_id"], "d3-test-1")
        self.assertIs(type(pong["t2_perf_ns"]), int)
        self.assertIs(type(pong["t3_perf_ns"]), int)
        self.assertEqual(pong["t2_perf_ns"], 123456789)
        self.assertGreaterEqual(pong["t3_perf_ns"], pong["t2_perf_ns"])
        # A probe is not a controller observation and must not allocate state.
        self.assertFalse(WebSocketServer._is_controller_observation(valid_probe()))
        self.assertEqual(server._observation_owner, None)
        self.assertEqual(server.last_observation, None)
        self.assertEqual(server._controller_sequences, {})

    def test_malformed_probes_return_no_reply_without_exception(self):
        server = make_server()
        bad_ids = [None, "", "x" * 65, 7, b"d3", ["d3"]]
        bad_t1 = [None, "1000", True, False, float("nan"), float("inf"), [1]]
        for bad_id in bad_ids:
            self.assertIsNone(server._handle_d3_probe(valid_probe(probe_id=bad_id), 1))
        for bad in bad_t1:
            self.assertIsNone(server._handle_d3_probe(valid_probe(t1=bad), 1))
        self.assertIsNone(server._handle_d3_probe({"type": "d3_probe"}, 1))
        self.assertIsNone(server._handle_d3_probe({"type": "d3_probe", "probe_id": "ok"}, 1))
        self.assertIsNone(server._handle_d3_probe("not-a-dict", 1))
        self.assertIsNone(server._handle_d3_probe(None, 1))
        # No state touched by any malformed probe.
        self.assertEqual(server._observation_owner, None)
        self.assertEqual(server.last_observation, None)
        self.assertEqual(server._controller_sequences, {})
        self.assertEqual(server._input_counters["accepted"], 0)

    def test_diagnostics_disabled_ignores_probe(self):
        server = make_server(diagnostics=False)
        self.assertIsNone(server._handle_d3_probe(valid_probe(), 1))
        self.assertEqual(server._observation_owner, None)


class D3ProbeLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_probe_full_loop_sends_pong_without_ownership(self):
        server = make_server()
        before = state_snapshot(server)
        socket = FakeSocket([json.dumps(valid_probe("d3-loop-9", 42.5))])
        await server.on_observation_received(socket)
        self.assertEqual(len(socket.sent), 1)
        pong = json.loads(socket.sent[0])
        self.assertEqual(pong, {
            "type": "d3_pong",
            "probe_id": "d3-loop-9",
            "t2_perf_ns": pong["t2_perf_ns"],
            "t3_perf_ns": pong["t3_perf_ns"],
        })
        self.assertIs(type(pong["t2_perf_ns"]), int)
        self.assertIs(type(pong["t3_perf_ns"]), int)
        self.assertGreaterEqual(pong["t3_perf_ns"], pong["t2_perf_ns"])
        # No ownership claim, no rearm/sequence side effects.
        self.assertEqual(state_snapshot(server), before)
        self.assertFalse(any(
            json.loads(text).get("owner") is True for text in socket.sent
        ))

    async def test_probe_before_any_controller_packet_claims_no_ownership(self):
        server = make_server()
        socket = FakeSocket([json.dumps(valid_probe("d3-first", 7.0))])
        await server.on_observation_received(socket)
        self.assertEqual(server._observation_owner, None)
        self.assertEqual(server.last_observation, None)
        self.assertEqual(server._controller_sequences, {})
        self.assertEqual(
            server._input_counters,
            {"accepted": 0, "duplicate_or_stale": 0, "skipped": 0, "no_fresh": 0},
        )
        self.assertFalse(server._teleop_rearm_required)

    async def test_malformed_probe_full_loop_sends_nothing_and_raises_nothing(self):
        server = make_server()
        before = state_snapshot(server)
        socket = FakeSocket([json.dumps({"type": "d3_probe", "probe_id": "", "t1_perf_ms": "bad"})])
        await server.on_observation_received(socket)  # must not raise
        self.assertEqual(socket.sent, [])
        self.assertEqual(state_snapshot(server), before)

    async def test_disabled_diagnostics_full_loop_sends_nothing(self):
        server = make_server(diagnostics=False)
        before = state_snapshot(server)
        socket = FakeSocket([json.dumps(valid_probe())])
        await server.on_observation_received(socket)
        self.assertEqual(socket.sent, [])
        self.assertEqual(state_snapshot(server), before)


if __name__ == "__main__":
    unittest.main()

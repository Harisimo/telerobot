"""D3 capture-section upload tests (extends the D1 PC upload contract)."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer


class D3BPCUploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from telerobot.server import webxr_server

        self.webxr_server = webxr_server
        self.server = webxr_server.WebXRServer()
        self.temp = tempfile.TemporaryDirectory(prefix="d3b-pc-upload-")
        self.runtime_dir = Path(self.temp.name) / "_runtime"
        self.client = TestClient(TestServer(self.server.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    @staticmethod
    def d3_section(probes=1):
        return {
            "raw": {"count": 2, "intervals_ms": [13.875]},
            "admitted": {
                "left": {"count": 2, "intervals_ms": [27.75]},
                "right": {"count": 1, "intervals_ms": []},
            },
            "same_frame": {"send_count": 3, "same_frame_sends": 2},
            "frame_rate": [
                {"t_ms": 1000.0, "frame_rate": 72.0},
                {"t_ms": 2000.0, "frame_rate": None},
            ],
            "probes": [
                {
                    "probe_id": f"d3-abc-{index}",
                    "t1_ms": 1000.0,
                    "t2_ns": 2000000000,
                    "t3_ns": 2010000000,
                    "t4_ms": 1020.0,
                    "rtt_ms": 10.0,
                    "offset_ms": 995.0,
                }
                for index in range(probes)
            ],
            "probe_summary": {
                "n": probes,
                "rtt_min_ms": 10.0,
                "rtt_median_ms": 10.0,
                "rtt_p95_ms": 10.0,
                "offset_median_ms": 995.0,
                "offset_min_ms": 995.0,
                "offset_max_ms": 995.0,
            },
        }

    def capture(self, with_d3=True):
        payload = {
            "schema": "teleop_d1b_browser",
            "version": 1,
            "records": [{"sequence": 3, "send_performance_ms": 1000.0}],
        }
        if with_d3:
            payload["d3"] = self.d3_section()
        return payload

    async def post_capture(self, payload):
        with patch.dict(os.environ, {"TELEROBOT_D1B_DIAGNOSTICS": "1"}), patch.object(
            self.webxr_server, "D1B_RUNTIME_DIR", self.runtime_dir
        ):
            return await self.client.post("/api/d1b/capture", json=payload)

    async def test_payload_with_d3_is_accepted_and_persisted(self):
        payload = self.capture(with_d3=True)
        response = await self.post_capture(payload)
        self.assertEqual(response.status, 200)
        result = await response.json()
        self.assertTrue(result["ok"])
        saved = self.runtime_dir / result["filename"]
        stored = json.loads(saved.read_text(encoding="utf-8"))
        self.assertEqual(stored, payload)
        self.assertEqual(stored["d3"]["probe_summary"]["n"], 1)

    async def test_legacy_three_key_payload_still_accepted(self):
        response = await self.post_capture(self.capture(with_d3=False))
        self.assertEqual(response.status, 200)
        result = await response.json()
        self.assertTrue(result["ok"])
        saved = self.runtime_dir / result["filename"]
        self.assertNotIn("d3", json.loads(saved.read_text(encoding="utf-8")))

    async def test_unknown_top_level_key_still_rejected(self):
        payload = self.capture(with_d3=True)
        payload["filename"] = "../../outside.json"
        response = await self.post_capture(payload)
        self.assertEqual(response.status, 400)
        self.assertFalse(self.runtime_dir.exists())

    async def test_oversized_d3_probes_rejected(self):
        payload = self.capture(with_d3=True)
        payload["d3"] = self.d3_section(probes=257)
        payload["d3"]["probe_summary"]["n"] = 257
        response = await self.post_capture(payload)
        self.assertEqual(response.status, 400)
        self.assertFalse(self.runtime_dir.exists())

    async def test_malformed_d3_sections_rejected(self):
        bad_sections = [
            ["not-a-section"],
            {"probes": [{"probe_id": "d3-x"}]},
            {"probes": [dict(self.d3_section()["probes"][0], probe_id="x" * 65)]},
            {"raw": {"count": 1, "intervals_ms": [float("inf")]}},
            {"frame_rate": [{"t_ms": 1.0, "frame_rate": 72.0, "extra": 0}]},
            {"probe_summary": {"n": -1}},
            {"mystery": {}},
        ]
        for bad in bad_sections:
            payload = self.capture(with_d3=False)
            payload["d3"] = bad
            response = await self.post_capture(payload)
            self.assertEqual(response.status, 400, f"d3 section accepted: {bad!r}")
        self.assertFalse(self.runtime_dir.exists())


if __name__ == "__main__":
    unittest.main()

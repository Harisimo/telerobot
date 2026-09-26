import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer


class D1BPCUploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from telerobot.server import webxr_server

        self.webxr_server = webxr_server
        self.server = webxr_server.WebXRServer()
        self.temp = tempfile.TemporaryDirectory(prefix="d1b-pc-upload-")
        self.runtime_dir = Path(self.temp.name) / "_runtime"
        self.client = TestClient(TestServer(self.server.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    @staticmethod
    def capture(records=None):
        return {
            "schema": "teleop_d1b_browser",
            "version": 1,
            "records": records if records is not None else [{"sequence": 7, "sentAt": 1.25}],
        }

    async def test_normal_mode_rejects_upload(self):
        with patch.dict(os.environ, {}, clear=False), patch.object(
            self.webxr_server, "D1B_RUNTIME_DIR", self.runtime_dir
        ):
            os.environ.pop("TELEROBOT_D1B_DIAGNOSTICS", None)
            response = await self.client.post("/api/d1b/capture", json=self.capture())
        self.assertEqual(response.status, 404)
        self.assertFalse(self.runtime_dir.exists())

    async def test_valid_capture_saves_atomically_under_server_runtime_dir(self):
        payload = self.capture([{"sequence": index, "diagnosticPayload": "x" * 1024} for index in range(5000)])
        encoded = json.dumps(payload).encode("utf-8")
        self.assertGreater(len(encoded), 4 * 1024 * 1024)
        with patch.dict(os.environ, {"TELEROBOT_D1B_DIAGNOSTICS": "1"}), patch.object(
            self.webxr_server, "D1B_RUNTIME_DIR", self.runtime_dir
        ):
            response = await self.client.post(
                "/api/d1b/capture", data=encoded, headers={"Content-Type": "application/json"}
            )
        self.assertEqual(response.status, 200)
        result = await response.json()
        self.assertTrue(result["ok"])
        filename = result["filename"]
        self.assertRegex(filename, r"^teleop_trace_browser_\d{8}T\d{6}_\d{6}Z_[0-9a-f]{8}\.json$")
        saved = self.runtime_dir / filename
        self.assertEqual(saved.parent.resolve(), self.runtime_dir.resolve())
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), payload)
        self.assertEqual(list(self.runtime_dir.glob("*.tmp")), [])

    async def test_filename_path_injection_is_rejected(self):
        payload = self.capture()
        payload["filename"] = "../../outside.json"
        with patch.dict(os.environ, {"TELEROBOT_D1B_DIAGNOSTICS": "1"}), patch.object(
            self.webxr_server, "D1B_RUNTIME_DIR", self.runtime_dir
        ):
            response = await self.client.post("/api/d1b/capture", json=payload)
        self.assertEqual(response.status, 400)
        self.assertFalse(self.runtime_dir.exists())

    async def test_malformed_json_is_rejected(self):
        with patch.dict(os.environ, {"TELEROBOT_D1B_DIAGNOSTICS": "1"}), patch.object(
            self.webxr_server, "D1B_RUNTIME_DIR", self.runtime_dir
        ):
            response = await self.client.post(
                "/api/d1b/capture", data=b"{bad json", headers={"Content-Type": "application/json"}
            )
        self.assertEqual(response.status, 400)
        self.assertFalse(self.runtime_dir.exists())

    async def test_excessive_body_is_rejected_without_global_body_limit_change(self):
        async def body_chunks():
            yield b" " * 40
            yield b" " * 25

        with patch.dict(os.environ, {"TELEROBOT_D1B_DIAGNOSTICS": "1"}), patch.object(
            self.webxr_server, "D1B_RUNTIME_DIR", self.runtime_dir
        ), patch.object(self.webxr_server, "D1B_UPLOAD_MAX_BYTES", 64):
            response = await self.client.post(
                "/api/d1b/capture",
                data=body_chunks(),
                chunked=True,
                headers={"Content-Type": "application/json"},
            )
        self.assertEqual(response.status, 413)
        self.assertFalse(self.runtime_dir.exists())

    async def test_invalid_content_type_and_record_shape_are_rejected(self):
        with patch.dict(os.environ, {"TELEROBOT_D1B_DIAGNOSTICS": "1"}), patch.object(
            self.webxr_server, "D1B_RUNTIME_DIR", self.runtime_dir
        ):
            content_type = await self.client.post("/api/d1b/capture", data="{}")
            bad_record = await self.client.post(
                "/api/d1b/capture", json=self.capture(["not-a-record"])
            )
        self.assertEqual(content_type.status, 415)
        self.assertEqual(bad_record.status, 400)
        self.assertFalse(self.runtime_dir.exists())

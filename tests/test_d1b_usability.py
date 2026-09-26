import os
import unittest
from pathlib import Path
from unittest.mock import patch



ROOT = Path(__file__).resolve().parents[1]


class D1BWrapperRemovalTests(unittest.TestCase):
    def test_d1b_wrapper_does_not_exist_at_repo_root(self):
        self.assertFalse((ROOT / "Run_UI_D1B.bat").exists())

    def test_run_ui_bat_has_no_diagnostic_env_or_wrapper_reference(self):
        content = (ROOT / "Run_UI.bat").read_text(encoding="utf-8")
        self.assertNotIn("TELEROBOT_D1B_DIAGNOSTICS", content)
        self.assertNotIn("Run_UI_D1B", content)


class D1BConfigInjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_diagnostic_mode_is_read_only_page_config_and_defaults_off(self):
        from telerobot.server.webxr_server import WebXRServer

        server = WebXRServer(dataset_configured=True)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TELEROBOT_D1B_DIAGNOSTICS", None)
            disabled = await server.index(None)
        self.assertIn('"d1bDiagnosticsEnabled": false', disabled.text)
        self.assertIn('"datasetConfigured": true', disabled.text)

        with patch.dict(os.environ, {"TELEROBOT_D1B_DIAGNOSTICS": "1"}):
            enabled = await server.index(None)
        self.assertIn('"d1bDiagnosticsEnabled": true', enabled.text)
        self.assertEqual(disabled.text.count('"d1bDiagnosticsEnabled"'), 1)
        self.assertEqual(enabled.text.count('"d1bDiagnosticsEnabled"'), 1)
        # The flag is injected only into the HTML bootstrap config. Existing
        # WebSocket payload shape/FramePacket behavior is covered separately.
        self.assertNotIn("d1bDiagnosticsEnabled", WebXRServer.__dict__)

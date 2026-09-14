from pathlib import Path
import re
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_UI = PROJECT_ROOT / "src" / "telerobot" / "web_ui"


class WebXRRecordingCueAssetTests(unittest.TestCase):
    def test_webxr_loads_asset_free_recording_cues_before_unified_recording_controls(self):
        index = (WEB_UI / "index.html").read_text(encoding="utf-8")
        self.assertIn('src="js/recording-cues.js?v=2"', index)
        self.assertLess(
            index.index('src="js/recording-cues.js?v=2"'),
            index.index('src="js/components/websocket-panel.js'),
        )
        self.assertNotIn('src="js/components/dataset-panel.js', index)
        self.assertNotIn('id="dataset-panel"', index)

    def test_recording_cues_use_web_audio_and_do_not_require_media_assets(self):
        script = (WEB_UI / "js" / "recording-cues.js").read_text(encoding="utf-8")
        self.assertIn("AudioContext", script)
        self.assertIn("audio.resume()", script)
        self.assertIn("countdown(value)", script)
        self.assertIn("recordingStarted()", script)
        self.assertIn("recordingStopped()", script)
        self.assertNotIn("new Audio(", script)

    def test_unified_recording_controls_play_countdown_start_and_stop_cues(self):
        panel = (WEB_UI / "js" / "components" / "websocket-panel.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("telerobotRecordingCues?.countdown(this.countdownValue)", panel)
        self.assertIn("telerobotRecordingCues?.recordingStarted()", panel)
        self.assertIn("telerobotRecordingCues?.recordingStopped()", panel)
        self.assertIn("telerobot-recording-stop-requested", panel)

        websocket = (WEB_UI / "js" / "websocket-manager.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("this.datasetState", websocket)
        self.assertIn("action === 'reset' && this.datasetState.recording", websocket)
        self.assertIn("this.requestDatasetState()", websocket)
        self.assertIn("auto_return", websocket)
        self.assertIn("Auto-return", panel)
        self.assertIn("recordingGroup", panel)

    def test_disconnect_protocol_neutralizes_trigger_before_normal_close(self):
        manager = (WEB_UI / "js" / "websocket-manager.js").read_text(
            encoding="utf-8"
        )
        panel = (WEB_UI / "js" / "components" / "websocket-panel.js").read_text(
            encoding="utf-8"
        )
        button = (WEB_UI / "js" / "components" / "vr-button.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("prepareIntentionalDisconnect", manager)
        self.assertIn("type: 'disconnect'", manager)
        self.assertIn("neutralizeControllerData", manager)
        # Every UI button, including Disconnect, uses 0.5 to hold the current
        # gripper position rather than commanding open/close.
        self.assertGreaterEqual(manager.count("trigger: 0.5"), 2)
        self.assertNotIn("trigger: 0,", manager)
        self.assertIn("controllerData.trigger = 0.5", manager)
        self.assertIn("clearUiButtonInteractions", manager)
        self.assertIn("button-press", panel)
        self.assertIn("button-press", button)

    def test_connect_sends_explicit_sequence_zero_neutral_handshake(self):
        manager = (WEB_UI / "js" / "websocket-manager.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("sendNeutralControllerHandshake", manager)
        self.assertIn("this.sendNeutralControllerHandshake();", manager)
        self.assertIn("this.controllerSequence = 0;", manager)
        self.assertIn("sequence: this.controllerSequence", manager)
        self.assertIn("this.neutralizeControllerData();", manager)
        # Calibration owns the controller stream while the modal is active,
        # so the explicit reconnect handshake must opt into exactly one
        # neutral frame. Keep this scoped to the handshake body: it proves
        # sequence reset + neutralization + the calibration-safe send, rather
        # than merely accepting any occurrence of the option elsewhere.
        handshake = re.search(
            r"sendNeutralControllerHandshake\(\{ resetSequence = true \} = \{\}\)\s*\{(?P<body>.*?)\n  \}",
            manager,
            re.DOTALL,
        )
        self.assertIsNotNone(handshake)
        body = handshake.group("body")
        self.assertIn("if (resetSequence) this.controllerSequence = 0;", body)
        self.assertIn("this.neutralizeControllerData();", body)
        self.assertIn(
            "return this.sendControllerData({ allowCalibrationNeutral: true });",
            body,
        )

    def test_reconnect_and_policy_rearm_preserve_socket_and_sequence_identity(self):
        manager = (WEB_UI / "js" / "websocket-manager.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("if (this.socket !== socket) return;", manager)
        self.assertIn("if (this.socket !== socket) {", manager)
        self.assertIn("resetSequence = true", manager)
        self.assertIn("resetSequence: false", manager)
        self.assertIn("controller_rearm_required", manager)

    def test_all_vr_buttons_arbitrate_gripper_trigger_until_action_or_cancel(self):
        manager = (WEB_UI / "js" / "websocket-manager.js").read_text(
            encoding="utf-8"
        )
        button = (WEB_UI / "js" / "components" / "vr-button.js").read_text(
            encoding="utf-8"
        )
        # The reusable button component owns this lifecycle for every button;
        # individual panels should not need separate trigger workarounds.
        self.assertIn("this._uiButtonInteractions = new Set()", manager)
        self.assertIn("beginUiButtonInteraction(button)", manager)
        self.assertIn("endUiButtonInteraction(button)", manager)
        self.assertIn("controllerData.trigger = 0.5", manager)
        self.assertIn("this._beginUiInteraction()", button)
        self.assertIn("this._endUiInteraction()", button)
        # Disconnect uses the same neutral trigger policy and adds only its
        # explicit intentional protocol message.
        self.assertIn("prepareIntentionalDisconnect", manager)
        self.assertIn("type: 'disconnect'", manager)

    def test_camera_reconnect_and_window_controls_share_settings_panel(self):
        index = (WEB_UI / "index.html").read_text(encoding="utf-8")
        video = (WEB_UI / "js" / "components" / "video-panel.js").read_text(
            encoding="utf-8"
        )
        settings = (
            WEB_UI / "js" / "components" / "websocket-panel.js"
        ).read_text(encoding="utf-8")
        self.assertNotIn("panel-visibility.js", index)
        self.assertNotIn('id="panel-visibility"', index)
        self.assertIn('src="js/webrtc-manager.js?v=2"', index)
        self.assertIn('src="js/components/video-panel.js?v=6"', index)
        self.assertIn("checkCameraHealth", video)
        self.assertIn("WebRTCManager.disconnectAll()", video)
        self.assertIn("panel.refresh(true)", settings)
        self.assertIn("waitForVideoFrame", video)
        self.assertIn("expected === current", video)
        self.assertIn("Preserve the existing video elements", video)
        self.assertIn("stalledChecks >= 5", video)
        self.assertIn("now - this.lastRefreshAt < 8000", video)
        self.assertIn("Refresh Cameras", settings)
        self.assertIn("createWindowControls", settings)


if __name__ == "__main__":
    unittest.main()

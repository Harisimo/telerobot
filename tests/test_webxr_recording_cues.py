from pathlib import Path
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_UI = PROJECT_ROOT / "src" / "telerobot" / "web_ui"


class WebXRRecordingCueAssetTests(unittest.TestCase):
    def test_webxr_loads_asset_free_recording_cues_before_dataset_controls(self):
        index = (WEB_UI / "index.html").read_text(encoding="utf-8")
        self.assertIn('src="js/recording-cues.js?v=2"', index)
        self.assertLess(
            index.index('src="js/recording-cues.js?v=2"'),
            index.index('src="js/components/dataset-panel.js'),
        )
        self.assertIn('src="js/components/dataset-panel.js?v=7"', index)

    def test_recording_cues_use_web_audio_and_do_not_require_media_assets(self):
        script = (WEB_UI / "js" / "recording-cues.js").read_text(encoding="utf-8")
        self.assertIn("AudioContext", script)
        self.assertIn("audio.resume()", script)
        self.assertIn("countdown(value)", script)
        self.assertIn("recordingStarted()", script)
        self.assertIn("recordingStopped()", script)
        self.assertNotIn("new Audio(", script)

    def test_dataset_controls_play_countdown_start_and_stop_cues(self):
        panel = (WEB_UI / "js" / "components" / "dataset-panel.js").read_text(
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

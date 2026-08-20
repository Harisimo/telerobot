import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from runtime_telemetry import RuntimeTelemetry  # noqa: E402


class RuntimeTelemetryTests(unittest.TestCase):
    def test_reports_only_distinct_camera_rates_and_fixed_control_target(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(
            "⏱ Loop 2400 | camera: workspace 28.6fps, right_wrist 29.8fps | loop fps: 16894.7"
        )
        snapshot = telemetry.as_dict()
        self.assertEqual(snapshot["control_target_hz"], 30)
        self.assertEqual(snapshot["control_cadence_kind"], "fixed_scheduler_target")
        self.assertEqual(snapshot["loop_count"], 2400)
        self.assertEqual(
            snapshot["camera_distinct_fps"],
            {"workspace": 28.6, "right_wrist": 29.8},
        )
        self.assertNotIn("loop_fps", snapshot)

    def test_tracks_recording_and_saved_episode_quality(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume("🔴 Recording episode...")
        self.assertEqual(telemetry.recording_status, "recording")
        telemetry.consume("✅ Episode 5 saved (1959 total frames)")
        telemetry.consume(
            "Camera cadence: workspace 26.9 distinct FPS, right_wrist 29.7 distinct FPS"
        )
        telemetry.consume("📊 Total episodes recorded: 6")
        snapshot = telemetry.as_dict()
        self.assertEqual(snapshot["recording_status"], "finalized")
        self.assertEqual(snapshot["episode_index"], 5)
        self.assertEqual(snapshot["saved_episodes"], 6)
        self.assertEqual(snapshot["total_frames"], 1959)
        self.assertEqual(
            snapshot["last_saved_camera_fps"],
            {"workspace": 26.9, "right_wrist": 29.7},
        )

    def test_discard_and_unexpected_exit_are_truthful(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume("🔴 Recording episode...")
        telemetry.consume("Episode discarded. Previously saved episodes are unchanged.")
        self.assertEqual(telemetry.recording_status, "configured")
        telemetry.consume("🔴 Recording episode...")
        telemetry.end_session()
        self.assertEqual(telemetry.recording_status, "failed")
        self.assertFalse(telemetry.session_active)


if __name__ == "__main__":
    unittest.main()

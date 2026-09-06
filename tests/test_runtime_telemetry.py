import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.runtime_telemetry import RuntimeTelemetry  # noqa: E402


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
        telemetry.consume(
            "⏱ Loop 300 | camera: wrist reader 30.0fps | loop fps: 120.0"
        )
        self.assertEqual(telemetry.loop_count, 300)
        self.assertEqual(telemetry.camera_distinct_fps, {"wrist": 30.0})
        telemetry.end_session()
        self.assertEqual(telemetry.recording_status, "failed")
        self.assertFalse(telemetry.session_active)
        # An idle snapshot must stop serving the previous session's last
        # loop/camera samples.
        self.assertIsNone(telemetry.loop_count)
        self.assertEqual(telemetry.camera_distinct_fps, {})
        snapshot = telemetry.as_dict()
        self.assertIsNone(snapshot["loop_count"])
        self.assertEqual(snapshot["camera_distinct_fps"], {})

    def test_new_idle_visual_changes_label_parses_into_camera_rates(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(
            "⏱ Loop 2400 | visual changes: workspace 28.6 FPS, right_wrist 29.8 FPS "
            "| robot: 30.0 Hz"
        )
        snapshot = telemetry.as_dict()
        self.assertEqual(snapshot["loop_count"], 2400)
        # The stable dashboard key keeps its name even though the value is
        # now truthfully labeled a visual-change rate.
        self.assertEqual(
            snapshot["camera_distinct_fps"],
            {"workspace": 28.6, "right_wrist": 29.8},
        )

    def test_cadence_sampled_rate_is_saved_not_the_visual_change_rate(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(
            "Camera cadence: right_wrist 29.9 FPS sampled, "
            "16.7 FPS visually distinct (content-dependent)"
        )
        # Regression: the episode-end field previously captured the
        # content-dependent distinct rate and mislabeled it as the saved
        # rate.  It must now hold the dataset-sampling rate only.
        self.assertEqual(telemetry.last_saved_camera_fps, {"right_wrist": 29.9})

    def test_cadence_sampled_rate_wins_over_legacy_pattern_in_same_line(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(
            "Camera cadence: workspace 30.0 FPS sampled, 26.9 FPS visually distinct "
            "(content-dependent), right_wrist 29.8 FPS sampled"
        )
        self.assertEqual(
            telemetry.last_saved_camera_fps,
            {"workspace": 30.0, "right_wrist": 29.8},
        )

    def test_cadence_pending_line_and_recording_line_do_not_pollute_state(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume("Camera cadence: right_wrist sampling pending")
        self.assertEqual(telemetry.last_saved_camera_fps, {})
        telemetry.consume(
            "⏱ Recording loop 4500 | robot 30.0 Hz | Camera delivery: "
            "right_wrist 29.9 FPS | Visual changes: right_wrist 0.0 FPS"
        )
        # A durable recording line must never masquerade as the idle status
        # line whose values populate loop_count/camera rates.
        self.assertIsNone(telemetry.loop_count)
        self.assertEqual(telemetry.camera_distinct_fps, {})

    def test_legacy_idle_line_still_parses(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(
            "⏱ Loop 300 | camera: wrist reader 30.0fps | loop fps: 120.0"
        )
        self.assertEqual(telemetry.loop_count, 300)
        self.assertEqual(telemetry.camera_distinct_fps, {"wrist": 30.0})

    def test_live_capture_progress_is_coalesced_into_teleop_metrics(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(
            "⏱ Teleop metrics | target=30Hz | actual=30Hz | capture_active=1 "
            "| capture_samples=123 | capture_duration=4.2s"
        )
        self.assertEqual(telemetry.capture["status"], "capturing")
        self.assertEqual(telemetry.capture["samples"], 123)
        self.assertAlmostEqual(telemetry.capture["duration_s"], 4.2)
        telemetry.consume("Quest capture stopped: samples=123 path=captures/demo")
        self.assertEqual(telemetry.capture["status"], "stopped")
        self.assertEqual(telemetry.capture["samples"], 123)
        self.assertIsNone(telemetry.capture["duration_s"])


if __name__ == "__main__":
    unittest.main()

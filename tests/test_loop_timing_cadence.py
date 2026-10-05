"""Loop-cadence timing: rolling window math, emission formats, retention.

These tests import only stdlib-backed modules (``telerobot.logger``,
``launcher.log_filters``, ``launcher.runtime_telemetry``) plus the camera
cadence tracker and the bridge health window, so they run in the scratch
pytest environment without lerobot, hardware, threads, sleeps, or cameras.
All clocks are injected.
"""

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

_bridge_spec = importlib.util.spec_from_file_location(
    "camera_bridge_windows", PROJECT_ROOT / "launcher" / "camera_bridge_windows.py"
)
camera_bridge = importlib.util.module_from_spec(_bridge_spec)
_bridge_spec.loader.exec_module(camera_bridge)

from launcher.log_filters import (  # noqa: E402
    _LIVE_TELEMETRY_LINE,
    is_live_telemetry_line,
    should_hide_log_line,
)
from launcher.runtime_telemetry import RuntimeTelemetry  # noqa: E402
from launcher.windows_camera_bridge_pipeline import (  # noqa: E402
    format_windows_camera_health,
)
from telerobot.camera_runtime import (  # noqa: E402
    format_recording_camera_cadence,
    recording_camera_sampled_rates,
    update_recording_camera_cadence,
)
from telerobot.logger import (  # noqa: E402
    TIMING_INTERVAL,
    LoopTimingWindow,
    maybe_log_loop_timing,
    reset_metrics_emit_state,
)


_POSITIONAL_ARGS = {
    "loop_count",
    "t0",
    "t_control",
    "t_rerun",
    "t_camera",
    "camera_stats",
}

# Metrics-line emission is transition-triggered process-wide (first sample
# in a validity state, then only valid<->unavailable crossings, with a
# short anti-flap debounce), so metrics-asserting tests isolate their
# emission state instead of sharing it across cases.  ``now_monotonic``
# flows through ``_emit`` as an ordinary keyword-only logger argument.


def _emit(logger, **overrides):
    """Call the timing line through the legacy positional shape plus kwargs."""
    args = {
        "t0": 10.0,
        "t_control": None,
        "t_rerun": None,
        "t_camera": 10.0012,
        "camera_stats": None,
        "loop_count": 4500,
    }
    args.update({k: v for k, v in overrides.items() if k in _POSITIONAL_ARGS})
    kwargs = {k: v for k, v in overrides.items() if k not in _POSITIONAL_ARGS}
    maybe_log_loop_timing(
        logger,
        args["loop_count"],
        args["t0"],
        args["t_control"],
        args["t_rerun"],
        args["t_camera"],
        args["camera_stats"],
        **kwargs,
    )
    return logger.info.call_args.args[0]


class LoopTimingWindowMathTests(unittest.TestCase):
    def test_rolling_window_averages_injected_periods_and_work(self):
        window = LoopTimingWindow()
        for step in range(100):
            t0 = 1000.0 + step / 30.0
            window.begin(t0)
            if step:
                window.note(work_s=0.0012, camera_s=0.001)
        # Accumulate the final iteration through take(), as the loop does.
        averages = window.take(work_s=0.0012, camera_s=0.001)
        # 99 start-to-start periods because the first iteration has none.
        self.assertAlmostEqual(averages["avg_period_s"], 1 / 30.0, places=9)
        self.assertAlmostEqual(averages["avg_work_s"], 0.0012, places=9)
        self.assertAlmostEqual(averages["avg_camera_s"], 0.001, places=9)
        # Zero-count stages average to None so the line omits those segments.
        self.assertIsNone(averages["avg_control_s"])
        self.assertIsNone(averages["avg_record_s"])
        # take() clears the window but keeps cadence tracking alive.
        self.assertEqual(window.n_periods, 0)
        self.assertEqual(window.n_work, 0)
        self.assertAlmostEqual(window.prev_t0, 1000.0 + 99 / 30.0, places=9)
        # An emission with no new iterations reports no averages at all.
        empty = window.take(work_s=0.0005)
        self.assertIsNone(empty["avg_period_s"])

    def test_reset_drops_pre_reset_periods_from_emitted_cadence(self):
        window = LoopTimingWindow()
        # 50 idle iterations at 60 Hz start-to-start cadence.
        for step in range(50):
            window.begin(500.0 + step / 60.0)
            window.note(work_s=0.0012, camera_s=0.001)
        # Episode starts here: the window must reflect recording only.
        window.reset()
        for step in range(30):
            t0 = 600.0 + step / 30.0
            window.begin(t0)
            window.note(
                work_s=0.005,
                control_s=0.0012,
                record_s=0.0034,
                camera_s=0.0021,
            )
        averages = window.take(
            work_s=0.005, control_s=0.0012, record_s=0.0034, camera_s=0.0021
        )
        # No 1/60 s pre-reset period leaked in: cadence is exactly 30 Hz.
        self.assertAlmostEqual(averages["avg_period_s"], 1 / 30.0, places=9)
        logger = Mock()
        with patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"}):
            message = _emit(
                logger, recording=True, **averages, loop_count=100, t0=600.0,
                t_camera=600.0021,
            )
        self.assertIn("robot 30.0 Hz", message)
        # A 1/60 s leak would blend toward 43.7 Hz; the exact prefix proves
        # only post-reset periods were averaged.
        self.assertTrue(message.startswith("⏱ Recording loop 100 | robot 30.0 Hz |"))


class IdleBranchSilenceTests(unittest.TestCase):
    """The idle (non-recording) branch emits no ``⏱ Loop`` cadence line.

    Robot rate stays available via the recording line, the Teleop
    Performance metrics transitions, the trace, and the stop summary.
    Historical idle lines still parse and coalesce (see
    RetentionCompatTests); only the backend emission is gone.
    """

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_idle_branch_emits_no_cadence_line(self):
        logger = Mock()
        maybe_log_loop_timing(
            logger,
            4500,
            10.0,
            None,
            None,
            10.0012,
            None,
            avg_period_s=1 / 30.0,
            avg_work_s=0.0012,
        )
        logger.info.assert_not_called()

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_idle_branch_emits_no_camera_segment_line(self):
        logger = Mock()
        maybe_log_loop_timing(
            logger,
            4500,
            10.0,
            None,
            None,
            10.0012,
            {"overhead": {"reader_fps": 16.7}},
            avg_period_s=1 / 30.0,
        )
        logger.info.assert_not_called()

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_idle_branch_stays_silent_without_averages(self):
        logger = Mock()
        maybe_log_loop_timing(
            logger,
            4500,
            10.0,
            None,
            None,
            10.0012,
            None,
            avg_period_s=None,
            avg_work_s=0.0012,
        )
        logger.info.assert_not_called()

    @patch("telerobot.logger.time.perf_counter", return_value=10.0)
    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "1"})
    def test_debug_idle_branch_emits_no_legacy_segments(self, _clock):
        logger = Mock()
        # The legacy debug breakdown positionally mirrors the old call
        # shape; none of its segments are emitted anymore.
        maybe_log_loop_timing(
            logger,
            100,
            9.9,
            9.92,
            9.93,
            9.98,
            t_dataset=9.96,
            avg_period_s=1 / 30.0,
        )
        logger.info.assert_not_called()

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_idle_branch_still_emits_metrics_transitions(self):
        logger = Mock()
        reset_metrics_emit_state()
        try:
            maybe_log_loop_timing(
                logger,
                100,
                10.0,
                None,
                None,
                10.0012,
                None,
                teleop_metrics={
                    "target_hz": 30.0, "actual_hz": 30.0, "work_ms": 5.0,
                    "jitter_p95_ms": 0.2, "overruns": 0, "cycle_count": 100,
                    "control_attempts": 100, "control_completed": 100,
                    "input_stats": {},
                },
                now_monotonic=1000.0,
            )
        finally:
            reset_metrics_emit_state()
        # Exactly the one transition metrics line: no idle Loop line
        # alongside it.
        self.assertEqual(logger.info.call_count, 1)
        message = logger.info.call_args.args[0]
        self.assertTrue(message.startswith("⏱ Teleop metrics | "))
        self.assertNotIn("⏱ Loop", message)


class RecordingTimingLineTests(unittest.TestCase):
    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_recording_line_carries_every_segment_without_debug(self):
        logger = Mock()
        message = _emit(
            logger,
            recording=True,
            avg_period_s=1 / 30.0,
            avg_work_s=0.005,
            avg_control_s=0.0012,
            avg_record_s=0.0034,
            avg_camera_s=0.0021,
            camera_stats={"overhead": {"reader_fps": 16.7}},
            dataset_sampled_rates={"overhead": 30.0, "right_wrist": 30.0},
            camera_delivery_stats={
                "overhead": {"delivered_fps": 29.9, "transport_fps": 16.7},
                "right_wrist": {"delivered_fps": 29.8},
            },
        )
        # Segment order and wording are the truthful counter classification:
        # sensor delivery, MJPEG transport, dataset sampling, and content
        # changes are four different measurements.
        self.assertEqual(
            message,
            "⏱ Recording loop 4500 | robot 30.0 Hz | work 5.0 ms "
            "| robot/control 1.2 ms | recording 3.4 ms | camera/WebXR 2.1 ms "
            "| Camera delivery: overhead 29.9 FPS, right_wrist 29.8 FPS "
            "| Bridge transport: overhead 16.7 FPS "
            "| Dataset sampling: overhead 30.0 FPS, right_wrist 30.0 FPS "
            "| Cameras: overhead 16.7 FPS",
        )

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_recording_line_omits_unmeasured_segments(self):
        logger = Mock()
        message = _emit(
            logger,
            recording=True,
            avg_period_s=1 / 30.0,
            avg_work_s=0.005,
            avg_camera_s=0.0021,
        )
        # Delivery/transport/sampling/visual segments disappear entirely
        # until their counters have data; nothing defaults to a fake 0.
        self.assertEqual(
            message,
            "⏱ Recording loop 4500 | robot 30.0 Hz | work 5.0 ms "
            "| camera/WebXR 2.1 ms",
        )

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_recording_line_reuses_manual_camera_filtering_for_visual_rates(self):
        logger = Mock()
        # A manual (bridge/WSL) camera without reader_fps has no verifiable
        # visual-change estimate and must not fall back to interval timing
        # here either.
        message = _emit(
            logger,
            recording=True,
            avg_period_s=1 / 30.0,
            camera_stats={
                "overhead": {"reader_fps": 16.7},
                "right_wrist": {"interval_ema": 1 / 30},
            },
            manual_camera_names={"right_wrist"},
        )
        self.assertIn("Cameras: overhead 16.7 FPS", message)
        self.assertNotIn("right_wrist", message)

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_recording_keeps_existing_line_and_emits_coalesced_capture_metrics(self):
        logger = Mock()
        reset_metrics_emit_state()
        _emit(
            logger,
            now_monotonic=1000.0,
            recording=True,
            teleop_metrics={
                "target_hz": 30.0, "actual_hz": 30.0, "work_ms": 5.0,
                "jitter_p95_ms": 0.2, "overruns": 0, "cycle_count": 100,
                "quest_receive_age_ms": 2.0, "ik_ms": 1.0,
                "robot_read_ms": 1.0, "robot_send_ms": 1.0,
                "command_path_ms": 3.0, "control_attempts": 100,
                "control_completed": 100, "input_stats": {},
            },
            capture_active=True,
            capture_samples=42,
            capture_duration_s=3.5,
        )
        # The logger still emits the machine-readable source line; the
        # supervisor hides it only from normal presentation after parsing it.
        self.assertEqual(logger.info.call_count, 2)
        self.assertTrue(logger.info.call_args_list[0].args[0].startswith("⏱ Recording loop 4500 |"))
        metrics_line = logger.info.call_args_list[1].args[0]
        self.assertIn("capture_active=1", metrics_line)
        self.assertIn("capture_samples=42", metrics_line)
        self.assertIn("capture_duration=3.5s", metrics_line)

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "1"})
    def test_recording_metrics_remain_available_in_debug_logs(self):
        logger = Mock()
        reset_metrics_emit_state()
        _emit(
            logger,
            now_monotonic=1000.0,
            recording=True,
            teleop_metrics={
                "target_hz": 30.0, "actual_hz": 30.0, "work_ms": 5.0,
                "jitter_p95_ms": 0.2, "overruns": 0, "cycle_count": 100,
                "control_attempts": 100, "control_completed": 100,
                "input_stats": {},
            },
            capture_active=True,
            capture_samples=42,
            capture_duration_s=3.5,
        )
        self.assertEqual(logger.info.call_count, 2)
        metrics_line = logger.info.call_args_list[1].args[0]
        self.assertIn("capture_active=1", metrics_line)
        self.assertIn("capture_samples=42", metrics_line)

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_recording_second_window_with_steady_valid_stays_silent(self):
        logger = Mock()
        reset_metrics_emit_state()
        metrics = {
            "target_hz": 30.0, "actual_hz": 30.0, "work_ms": 5.0,
            "jitter_p95_ms": 0.2, "overruns": 0, "cycle_count": 100,
            "control_attempts": 100, "control_completed": 100,
            "input_stats": {},
        }
        _emit(
            logger,
            now_monotonic=1000.0,
            recording=True,
            teleop_metrics=metrics,
            capture_active=True,
            capture_samples=42,
            capture_duration_s=3.5,
        )
        # First valid window is a transition: recording line + metrics line.
        self.assertEqual(logger.info.call_count, 2)
        # Steady valid on the next window: recording line only, no periodic
        # metrics line.
        _emit(
            logger,
            now_monotonic=2000.0,
            recording=True,
            teleop_metrics=metrics,
            capture_active=True,
            capture_samples=84,
            capture_duration_s=7.0,
        )
        self.assertEqual(logger.info.call_count, 3)
        self.assertTrue(
            logger.info.call_args_list[2].args[0].startswith("⏱ Recording loop")
        )
        metrics_lines = [
            call.args[0]
            for call in logger.info.call_args_list
            if call.args[0].startswith("⏱ Teleop metrics")
        ]
        self.assertEqual(len(metrics_lines), 1)

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_recording_valid_to_unavailable_transition_still_emits(self):
        logger = Mock()
        reset_metrics_emit_state()
        valid = {
            "target_hz": 30.0, "actual_hz": 30.0, "work_ms": 5.0,
            "jitter_p95_ms": 0.2, "overruns": 0, "cycle_count": 100,
            "control_attempts": 100, "control_completed": 100,
            "input_stats": {},
        }
        empty = dict(valid, actual_hz=None, work_ms=None,
                     jitter_p95_ms=None, cycle_count=0,
                     control_attempts=0, control_completed=0)
        _emit(logger, now_monotonic=1000.0, recording=True, teleop_metrics=valid)
        # The terminal crossing carries active capture progress, so it still
        # emits (a progress-free terminal window would stay silent).
        _emit(
            logger,
            now_monotonic=1010.0,
            recording=True,
            teleop_metrics=empty,
            capture_active=True,
            capture_samples=11,
            capture_duration_s=2.5,
        )
        metrics_lines = [
            call.args[0]
            for call in logger.info.call_args_list
            if call.args[0].startswith("⏱ Teleop metrics")
        ]
        self.assertEqual(len(metrics_lines), 2)
        self.assertIn("actual=unavailable", metrics_lines[1])
        self.assertIn("capture_active=1", metrics_lines[1])

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_recording_terminal_window_without_capture_stays_silent(self):
        logger = Mock()
        reset_metrics_emit_state()
        valid = {
            "target_hz": 30.0, "actual_hz": 30.0, "work_ms": 5.0,
            "jitter_p95_ms": 0.2, "overruns": 0, "cycle_count": 100,
            "control_attempts": 100, "control_completed": 100,
            "input_stats": {},
        }
        empty = dict(valid, actual_hz=None, work_ms=None,
                     jitter_p95_ms=None, cycle_count=0,
                     control_attempts=0, control_completed=0)
        _emit(logger, now_monotonic=1000.0, recording=True, teleop_metrics=valid)
        _emit(logger, now_monotonic=1010.0, recording=True, teleop_metrics=empty)
        metrics_lines = [
            call.args[0]
            for call in logger.info.call_args_list
            if call.args[0].startswith("⏱ Teleop metrics")
        ]
        self.assertEqual(len(metrics_lines), 1)
        # The recording line itself still emits on every cadence tick.
        recording = [
            call.args[0]
            for call in logger.info.call_args_list
            if call.args[0].startswith("⏱ Recording loop")
        ]
        self.assertEqual(len(recording), 2)


class TeleopMetricsPresentationTests(unittest.TestCase):
    def test_normal_filter_hides_metrics_but_debug_keeps_them(self):
        line = "⏱ Teleop metrics | target=30Hz | actual=30Hz | control=100/100"
        self.assertTrue(should_hide_log_line(line, debug_enabled=False))
        self.assertFalse(should_hide_log_line(line, debug_enabled=True))


class DatasetSampledRateTests(unittest.TestCase):
    def test_sampled_rates_mirror_the_episode_end_cadence_math(self):
        reader = Mock()
        reader.get_frame_id.side_effect = [10, 10, 11, 12]
        wrist_only = Mock()
        wrist_only.get_frame_id.return_value = 1
        stats = {}

        for recorded_at in (10.0, 10.0 + 1 / 30, 10.0 + 2 / 30, 10.0 + 3 / 30):
            update_recording_camera_cadence(
                stats, {"right_wrist": reader}, recorded_at=recorded_at
            )
        # A single sample has no measurable cadence yet.
        update_recording_camera_cadence(
            stats, {"workspace": wrist_only}, recorded_at=10.0 + 3 / 30
        )

        # The live accessor reports the dataset sampling rate (every stored
        # tick, content-independent), never the fresh/content subset.
        rates = recording_camera_sampled_rates(stats)
        self.assertEqual(set(rates), {"right_wrist"})
        self.assertAlmostEqual(rates["right_wrist"], 30.0, places=6)
        # Consistency: the live accessor and the retained end report agree,
        # and the end report separates sampling from visual distinctness.
        self.assertIn(
            "right_wrist 30.0 FPS sampled, 22.5 FPS visually distinct "
            "(content-dependent)",
            format_recording_camera_cadence(stats),
        )
        self.assertIn("workspace sampling pending", format_recording_camera_cadence(stats))

    def test_empty_state_returns_no_rates(self):
        self.assertEqual(recording_camera_sampled_rates({}), {})


class BridgeDeliveredRateTests(unittest.TestCase):
    def _state_with_windows(self, delivery_times, content_times):
        state = camera_bridge.CameraState(0, 640, 480, 30, 50, backend="msmf")
        with state.lock:
            state.latest_ok = True
            state.frame_count = len(delivery_times)
            state._published_measurement_started_at = 100.0
            state._delivery_frame_times.extend(delivery_times)
            state._content_frame_times.extend(content_times)
            state._last_delivered_frame_at = delivery_times[-1]
        return state

    def test_health_reports_delivered_rate_alongside_distinct_visual_rate(self):
        state = self._state_with_windows(
            [100.0 + step / 30 for step in range(31)],
            [100.0 + step / 16.7 for step in range(17)],
        )
        with patch.object(camera_bridge.time, "perf_counter", return_value=101.0):
            health = state.health_snapshot()
        self.assertAlmostEqual(health["delivered_fps"], 30.0, places=6)
        self.assertAlmostEqual(health["capture_fps"], 16.7, places=1)
        self.assertTrue(health["capture_measurement_ready"])

    def test_delivered_rate_survives_a_duplicate_only_window(self):
        # Every delivered frame is visually identical: distinct content has
        # one timestamp (rate pending) while delivery is still measurable.
        state = self._state_with_windows(
            [100.0 + step / 30 for step in range(31)],
            [100.0],
        )
        with patch.object(camera_bridge.time, "perf_counter", return_value=101.0):
            health = state.health_snapshot()
        self.assertAlmostEqual(health["delivered_fps"], 30.0, places=6)
        self.assertEqual(health["capture_fps"], 0.0)

    def test_delivered_rate_is_zero_before_the_measurement_gate_opens(self):
        state = self._state_with_windows(
            [100.0, 100.05, 100.10, 100.15],
            [100.0],
        )
        with patch.object(camera_bridge.time, "perf_counter", return_value=100.16):
            health = state.health_snapshot()
        self.assertEqual(health["delivered_fps"], 0.0)

    def test_thirty_identical_callbacks_deliver_thirty_hz_with_zero_content(self):
        # A static scene: the bridge receives 30 callbacks/s and publishes
        # nothing new.  The delivery window keeps the full 30 Hz while the
        # single content timestamp leaves capture_fps at 0 (rate pending).
        state = self._state_with_windows(
            [100.0 + step / 30 for step in range(31)],
            [100.0],
        )
        with patch.object(camera_bridge.time, "perf_counter", return_value=101.0):
            health = state.health_snapshot()
        self.assertAlmostEqual(health["delivered_fps"], 30.0, places=6)
        self.assertEqual(health["capture_fps"], 0.0)
        self.assertTrue(health["capture_measurement_ready"])

    def test_thirty_changing_callbacks_deliver_and_capture_thirty_hz(self):
        # Every callback carries new pixels: both windows see the full rate.
        stamps = [100.0 + step / 30 for step in range(31)]
        state = self._state_with_windows(stamps, list(stamps))
        with patch.object(camera_bridge.time, "perf_counter", return_value=101.0):
            health = state.health_snapshot()
        self.assertAlmostEqual(health["delivered_fps"], 30.0, places=6)
        self.assertAlmostEqual(health["capture_fps"], 30.0, places=6)

    def test_half_duplicate_delivery_reports_thirty_delivered_fifteen_content(self):
        # 30 callbacks/s with the driver repeating every second frame: the
        # delivered window keeps 30 while the content window sees 15.
        state = self._state_with_windows(
            [100.0 + step / 30 for step in range(31)],
            [100.0 + step / 15 for step in range(16)],
        )
        with patch.object(camera_bridge.time, "perf_counter", return_value=101.0):
            health = state.health_snapshot()
        self.assertAlmostEqual(health["delivered_fps"], 30.0, places=6)
        self.assertAlmostEqual(health["capture_fps"], 15.0, places=6)

    def test_health_string_shows_delivered_and_distinct_rates(self):
        detail = format_windows_camera_health(
            {
                "ok": True,
                "frames": 91,
                "backend": "MSMF",
                "width": 640,
                "height": 480,
                "fps_target": 30,
                "capture_fps_target": 30,
                "actual_width": 640,
                "actual_height": 480,
                "actual_fps": 30.0,
                "actual_fourcc": "MJPG",
                "capture_fps": 16.7,
                "delivered_fps": 29.9,
            },
            30,
        )
        self.assertIn(
            "delivered=29.9 FPS; distinct visual rate=16.7 FPS", detail
        )

    def test_health_string_defaults_a_missing_delivered_rate(self):
        # Legacy bridge payloads without the new key render 0.0, not a crash.
        detail = format_windows_camera_health(
            {"ok": False, "frames": 0, "capture_fps": 0.0}, 30
        )
        self.assertIn("delivered=0.0 FPS; distinct visual rate=0.0 FPS", detail)


class RetentionCompatTests(unittest.TestCase):
    NEW_IDLE = (
        "⏱ Loop 4500 | visual changes: overhead 16.7 FPS, right_wrist 16.7 FPS "
        "| robot: 30.0 Hz"
    )
    RECORDING = (
        "⏱ Recording loop 4500 | robot 30.0 Hz | work 5.0 ms "
        "| robot/control 1.2 ms | recording 3.4 ms | camera/WebXR 2.1 ms "
        "| Camera delivery: overhead 29.9 FPS | Bridge transport: overhead 16.7 FPS "
        "| Dataset sampling: overhead 30.0 FPS | Visual changes: overhead 16.7 FPS"
    )

    def test_idle_line_still_coalesces_and_recording_line_is_retained(self):
        self.assertTrue(is_live_telemetry_line(self.NEW_IDLE))
        self.assertFalse(is_live_telemetry_line(self.RECORDING))
        # Legacy form keeps coalescing for older backends.
        self.assertTrue(
            is_live_telemetry_line(
                "⏱ Loop 100 | camera: wrist reader 30.0fps | loop fps: 120.0"
            )
        )

    def test_recording_line_is_not_hidden_in_normal_mode(self):
        for keyword in (
            "Camera delivery",
            "Bridge transport",
            "Dataset sampling",
            "Visual changes",
            "robot 30.0 Hz",
        ):
            self.assertIn(keyword, self.RECORDING)
        self.assertFalse(should_hide_log_line(self.RECORDING, debug_enabled=False))
        self.assertFalse(should_hide_log_line(self.NEW_IDLE, debug_enabled=False))

    def test_regex_anchor_narrowness_is_preserved(self):
        # Ordinary FPS-mentioning history lines must never be coalesced.
        self.assertFalse(
            is_live_telemetry_line("Camera cadence: overhead 22.5 distinct FPS")
        )
        self.assertFalse(
            is_live_telemetry_line(
                "Camera cadence: overhead 30.0 FPS sampled, 22.5 FPS visually "
                "distinct (content-dependent)"
            )
        )
        self.assertFalse(
            is_live_telemetry_line("Loop through the checklist before recording")
        )

    def test_runtime_telemetry_parses_the_modified_idle_line(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(self.NEW_IDLE)
        snapshot = telemetry.as_dict()
        self.assertEqual(snapshot["loop_count"], 4500)
        # The dashboard key name is a stable snapshot contract even though
        # the parsed rate is now truthfully labeled a visual-change rate.
        self.assertEqual(
            snapshot["camera_distinct_fps"],
            {"overhead": 16.7, "right_wrist": 16.7},
        )

    def test_runtime_telemetry_ignores_the_recording_line_without_chocking(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(self.NEW_IDLE)
        before = telemetry.as_dict()
        telemetry.consume(self.RECORDING)
        after = telemetry.as_dict()
        # Recording lines are durable log history, not a live status field;
        # telemetry keeps the last parsed idle-line values untouched, even
        # though the recording line now carries per-camera Hz segments.
        self.assertEqual(after["camera_distinct_fps"], before["camera_distinct_fps"])
        self.assertEqual(after["loop_count"], before["loop_count"])

    def test_idle_and_recording_line_shapes_are_disjoint(self):
        # The idle regex branch can never match the ⏱ Recording prefix.
        self.assertIsNone(_LIVE_TELEMETRY_LINE.match("⏱ Recording loop 100 | x"))
        self.assertIsNotNone(_LIVE_TELEMETRY_LINE.match("⏱ Loop 100 | actual: 1.0 Hz"))


class LoopTimingEmissionCadenceIntegrationTests(unittest.TestCase):
    """Faithful replay of the post-fix teleop-loop wiring.

    Production now calls ``begin`` + an accumulate step (``note`` on ordinary
    loops, ``take`` only on ``loop_count % TIMING_INTERVAL == 0`` loops).  The
    original defect inlined ``take`` in the always-executed
    ``maybe_log_loop_timing`` argument list, so the window was cleared every
    iteration and each emitted line reported the single last sample (a one-off
    ~0.25 s hiccup printed ``actual: 4 Hz``).  These tests drive the *real*
    :class:`LoopTimingWindow` and the *real* ``maybe_log_loop_timing`` with an
    injected clock so the averaging is asserted, not mocked.
    """

    HICCUP_LOOP = 200  # the slow iteration that enters the second emission

    def _replay_loop(self):
        """Run 250 iterations, returning captured emissions and the window."""
        window = LoopTimingWindow()
        logger = Mock()
        normal = 1 / 30.0
        hiccup = 0.25

        # Injected start-to-start schedule; the hiccup gap enters loop 200.
        t0s = [1000.0]
        for k in range(2, 251):
            t0s.append(t0s[-1] + (hiccup if k == self.HICCUP_LOOP else normal))

        # Independent bookkeeping of the samples accumulated in the segment
        # since the last emission/reset, so assertions never reuse the
        # window's own numbers.
        seg_periods: list[float] = []
        seg_work: list[float] = []
        seg_record: list[float] = []
        emissions = {}

        for loop_count, t0 in enumerate(t0s, start=1):
            # ``begin`` is the first thing the loop does every iteration; it
            # only records a period when a previous t0 exists.
            if window.prev_t0 is not None:
                seg_periods.append(t0 - window.prev_t0)
            window.begin(t0)

            # Per-iteration stage samples: recording present on even loops
            # only, control/camera never measured.
            work_s = 0.0012
            record_s = 0.003 if loop_count % 2 == 0 else None
            seg_work.append(work_s)
            if record_s is not None:
                seg_record.append(record_s)

            if loop_count % TIMING_INTERVAL == 0:
                averages = window.take(work_s=work_s, record_s=record_s)
                after_take = (window.n_periods, window.n_work, window.n_record)
                kept_prev_t0 = window.prev_t0
                with patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"}):
                    maybe_log_loop_timing(
                        logger,
                        loop_count,
                        t0,
                        None,
                        None,
                        t0 + work_s,
                        None,
                        recording=True,
                        **averages,
                    )
                emissions[loop_count] = {
                    "message": logger.info.call_args.args[0],
                    "averages": averages,
                    "periods": list(seg_periods),
                    "work": list(seg_work),
                    "record": list(seg_record),
                    "after_take": after_take,
                    "kept_prev_t0": kept_prev_t0,
                    "t0": t0,
                }
                # A fresh segment starts here; prev_t0 survives the emission so
                # the next iteration still measures a start-to-start period.
                seg_periods.clear()
                seg_work.clear()
                seg_record.clear()
            else:
                # Ordinary loops only accumulate; they must never consume.
                window.note(work_s=work_s, record_s=record_s)

        return window, emissions

    def test_hiccup_emission_averages_the_whole_window(self):
        _, emissions = self._replay_loop()
        self.assertIn(self.HICCUP_LOOP, emissions)
        emission = emissions[self.HICCUP_LOOP]
        averages = emission["averages"]

        # The window spanned 100 iterations and, because it followed an
        # earlier emission (prev_t0 kept), collected exactly 100 periods -- one
        # of which is the 0.25 s hiccup.
        self.assertEqual(len(emission["periods"]), 100)
        self.assertIn(0.25, emission["periods"])
        expected_avg_period = sum(emission["periods"]) / len(emission["periods"])
        self.assertAlmostEqual(
            averages["avg_period_s"], expected_avg_period, places=12
        )
        # The blended average is far from the single-sample outlier it would
        # have reported under the old take()-every-iteration wiring.
        self.assertAlmostEqual(averages["avg_period_s"], 0.0355, places=9)
        self.assertNotAlmostEqual(averages["avg_period_s"], 0.25, places=3)
        emitted_hz = 1.0 / averages["avg_period_s"]
        self.assertAlmostEqual(emitted_hz, 28.169, places=2)
        self.assertGreater(emitted_hz, 20.0)  # the ~4 Hz artifact is gone

        # Stage averages are taken only over the iterations that measured them.
        self.assertEqual(len(emission["record"]), 50)
        self.assertAlmostEqual(averages["avg_record_s"], 0.003, places=12)
        self.assertAlmostEqual(
            averages["avg_record_s"], sum(emission["record"]) / 50, places=12
        )
        self.assertAlmostEqual(averages["avg_work_s"], 0.0012, places=12)
        self.assertIsNone(averages["avg_control_s"])
        self.assertIsNone(averages["avg_camera_s"])

        # The emitted line reflects the multi-sample average, not the outlier.
        message = emission["message"]
        self.assertTrue(message.startswith("⏱ Recording loop 200 | "))
        self.assertIn("robot 28.2 Hz", message)
        self.assertIn("recording 3.0 ms", message)
        self.assertNotIn("4.0 Hz", message)

    def test_take_empties_the_window_for_the_next_segment(self):
        _, emissions = self._replay_loop()
        emission = emissions[self.HICCUP_LOOP]
        # ``take`` cleared every accumulated sample at the emission boundary,
        # so the next segment rebuilds from an empty window (n_work/n_record
        # only ever counted iterations since this take).
        self.assertEqual(emission["after_take"], (0, 0, 0))
        self.assertEqual(len(emission["periods"]), 100)
        # ``take`` kept the chained t0 so cadence keeps measuring start-to-
        # start across the emission seam (no period is lost at the boundary).
        self.assertAlmostEqual(emission["kept_prev_t0"], emission["t0"], places=12)

    def test_first_emission_averages_from_a_clean_reset_boundary(self):
        _, emissions = self._replay_loop()
        first = emissions[100]
        # The very first window starts from prev_t0 is None, so it holds 99
        # periods (off-by-one) yet still averages the whole segment cleanly.
        self.assertEqual(len(first["periods"]), 99)
        self.assertAlmostEqual(first["averages"]["avg_period_s"], 1 / 30, places=12)
        self.assertIn("robot 30.0 Hz", first["message"])


class LoopTimingSourceContractTests(unittest.TestCase):
    def test_take_is_gated_to_emission_iterations_in_cli(self):
        # Regression guard for the accumulators-cleared-every-iteration bug.
        # We assert on the essential *structure* of the teleop-loop wiring,
        # not exact whitespace, so the contract survives reformatting:
        #   * the rolling window is consumed (``take(``) exactly once, and
        #   * that single call sits behind the ``loop_count % TIMING_INTERVAL``
        #     emission guard the logger uses for its own early return, and
        #   * ordinary iterations still accumulate every loop via ``.note(``.
        cli_source = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
            encoding="utf-8"
        )
        self.assertEqual(cli_source.count("take("), 1)
        # The normal path notes once; two explicit exception-path notes keep
        # failed accepted control attempts in the completed-control metrics.
        self.assertEqual(cli_source.count(".note("), 3)
        self.assertIn("loop_count % TIMING_INTERVAL", cli_source)

        lines = cli_source.splitlines()
        guard_lines = [
            i for i, ln in enumerate(lines) if "loop_count % TIMING_INTERVAL" in ln
        ]
        take_lines = [i for i, ln in enumerate(lines) if "take(" in ln]
        self.assertEqual(len(guard_lines), 1)
        self.assertEqual(len(take_lines), 1)
        guard_idx, take_idx = guard_lines[0], take_lines[0]
        # The emission guard immediately precedes the only take() call, inside
        # one tight guarded block -- proving take never runs between emissions.
        self.assertLess(guard_idx, take_idx)
        self.assertLess(take_idx - guard_idx, 30)


if __name__ == "__main__":
    unittest.main()

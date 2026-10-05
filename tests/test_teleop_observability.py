"""No-hardware regression tests for passive Quest teleop observability."""

import sys
import unittest
import json
import tempfile
import time
from pathlib import Path

from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from launcher.runtime_telemetry import RuntimeTelemetry  # noqa: E402
from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor  # noqa: E402
from telerobot.controller.controller import SingleController  # noqa: E402
from telerobot.logger import LoopTimingWindow  # noqa: E402
from telerobot.quest_motion_capture import (  # noqa: E402
    QuestMotionCapture,
    ReplayError,
    capture_context,
    replay_capture,
    robot_state_observation,
)
from telerobot.cli import clear_stale_quest_capture_command  # noqa: E402
from telerobot.server.websocket_server import WebSocketServer  # noqa: E402


class FakeClock:
    def __init__(self, value=100.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def frame(sequence):
    packet = {
        "pos": [0.0, 0.0, 0.0],
        "rot": [0.0, 0.0, 0.0, 1.0],
        "joystickX": 0.0,
        "trigger": 0.5,
        "enabled": False,
    }
    return {"sequence": sequence, "action": "none", "left": dict(packet)}


class LoopTelemetryTests(unittest.TestCase):
    def test_metrics_use_target_and_completed_periods_and_exclude_sleep(self):
        window = LoopTimingWindow(target_hz=30.0, telemetry_enabled=True)
        window.begin(0.0)
        window.note(work_s=0.040, quest_age_s=0.002, ik_s=0.001)
        window.begin(1.0 / 30.0)
        result = window.take(
            work_s=0.010,
            robot_read_s=0.002,
            robot_send_s=0.003,
            command_path_s=0.020,
            input_stats={"duplicate_or_stale": 2, "skipped": 1, "no_fresh": 4},
        )
        metrics = result["teleop_metrics"]
        self.assertEqual(metrics["target_hz"], 30.0)
        self.assertAlmostEqual(metrics["actual_hz"], 30.0, places=6)
        self.assertAlmostEqual(metrics["work_ms"], 25.0, places=6)
        self.assertEqual(metrics["overruns"], 1)
        self.assertEqual(metrics["cycle_count"], 2)
        self.assertEqual(metrics["input_stats"]["skipped"], 1)
        self.assertAlmostEqual(metrics["quest_receive_age_ms"], 2.0, places=6)

    def test_metric_sample_storage_is_bounded_and_empty_stages_are_unavailable(self):
        window = LoopTimingWindow(target_hz=50.0, telemetry_enabled=True)
        for index in range(150):
            window.begin(index / 50.0)
            window.note(work_s=0.001)
        result = window.take(work_s=0.001)
        self.assertLessEqual(len(window.period_samples), 100)
        self.assertLessEqual(len(window.work_samples), 100)
        self.assertIsNone(result["teleop_metrics"]["ik_ms"])
        self.assertIsNone(result["teleop_metrics"]["quest_receive_age_ms"])

    def test_actual_rate_and_overrun_denominator_exclude_failed_attempts(self):
        window = LoopTimingWindow(target_hz=30.0, telemetry_enabled=True)
        window.begin(0.0)
        window.note(work_s=0.040, control_attempted=True, control_completed=False)
        window.begin(1.0 / 30.0)
        window.note(work_s=0.010, control_attempted=True, control_completed=True)
        window.begin(2.0 / 30.0)
        result = window.take(
            work_s=0.040, control_attempted=True, control_completed=True
        )
        metrics = result["teleop_metrics"]
        self.assertAlmostEqual(metrics["actual_hz"], 30.0, places=6)
        self.assertEqual(metrics["control_attempts"], 3)
        self.assertEqual(metrics["control_completed"], 2)
        self.assertEqual(metrics["control_failures"], 1)
        self.assertEqual(metrics["overruns"], 1)
        self.assertEqual(metrics["cycle_count"], 2)
        # Inactive/failed work is not part of the completed-control window
        # shown alongside cadence and jitter.
        self.assertAlmostEqual(metrics["work_ms"], 25.0, places=6)

    def test_release_gap_isolated_and_resumed_window_is_compatible(self):
        """A release/reset gap cannot manufacture a mixed telemetry tuple.

        Before the session-boundary reset, the old accounting could retain
        active completed-control cadence while also averaging the long
        release/reset work.  That made actual/work/jitter/overruns describe
        different populations.  Model the physical sequence explicitly:
        active 30 Hz controls, a long inactive gap, an unavailable emission,
        then a fresh active 30 Hz window.
        """
        window = LoopTimingWindow(target_hz=30.0, telemetry_enabled=True)
        period = 1.0 / 30.0

        # Reconstruct the incompatible legacy populations seen in the
        # physical log: only two controls straddle a ~110 ms release gap,
        # while the rolling loop/work samples continue through many normal
        # cadence iterations with long inactive work.  The old presentation
        # combined these unrelated populations into one line.
        mixed = LoopTimingWindow(target_hz=30.0, telemetry_enabled=True)
        mixed.begin(0.0)
        mixed.note(work_s=0.002, control_attempted=True, control_completed=True)
        mixed.begin(0.110)
        mixed.note(work_s=0.002, control_attempted=True, control_completed=True)
        for index in range(96):
            mixed.begin(0.110 + (index + 1) * period)
            mixed.note(work_s=0.0779, control_attempted=False, control_completed=False)
        legacy_actual_hz = 1.0 / (sum(mixed.control_period_samples) / len(mixed.control_period_samples))
        legacy_work_ms = sum(mixed.work_samples) / len(mixed.work_samples) * 1000
        legacy_jitter_p95_ms = sorted(
            abs(value - period) for value in mixed.period_samples
        )[int((len(mixed.period_samples) - 1) * 0.95)] * 1000
        legacy_overruns = sum(
            work > period for work in mixed.control_work_samples
        )
        self.assertAlmostEqual(legacy_actual_hz, 9.1, places=1)
        self.assertAlmostEqual(legacy_work_ms, 76.3, delta=0.1)
        self.assertLessEqual(legacy_jitter_p95_ms, 0.1)
        self.assertEqual(legacy_overruns, 0)

        # Pre-release active session: many normal completed controls.
        for index in range(29):
            window.begin(index * period)
            window.note(work_s=0.002, control_attempted=True, control_completed=True)
        window.begin(29 * period)
        active = window.take(work_s=0.002, control_attempted=True, control_completed=True)
        active_metrics = active["teleop_metrics"]
        self.assertAlmostEqual(active_metrics["actual_hz"], 30.0, places=6)
        self.assertAlmostEqual(active_metrics["work_ms"], 2.0, places=6)
        self.assertEqual(active_metrics["overruns"], 0)

        # Controller release/reset is a session boundary.  The long work is
        # intentionally not a completed control and must not be reported as
        # active teleop telemetry.
        window.reset()
        window.begin(10.0)
        inactive = window.take(
            work_s=0.076,
            control_attempted=False,
            control_completed=False,
        )
        inactive_metrics = inactive["teleop_metrics"]
        self.assertIsNone(inactive_metrics["actual_hz"])
        self.assertIsNone(inactive_metrics["work_ms"])
        self.assertIsNone(inactive_metrics["jitter_p95_ms"])
        self.assertEqual(inactive_metrics["overruns"], 0)
        self.assertEqual(inactive_metrics["cycle_count"], 0)
        self.assertEqual(inactive_metrics["control_attempts"], 0)

        # After input resumes, another fresh completed-control window is
        # coherent again; the prior 76 ms transition cannot leak into it.
        for index in range(29):
            window.begin(20.0 + index * period)
            window.note(work_s=0.002, control_attempted=True, control_completed=True)
        window.begin(20.0 + 29 * period)
        resumed = window.take(
            work_s=0.002,
            control_attempted=True,
            control_completed=True,
        )
        resumed_metrics = resumed["teleop_metrics"]
        self.assertAlmostEqual(resumed_metrics["actual_hz"], 30.0, places=6)
        self.assertAlmostEqual(resumed_metrics["work_ms"], 2.0, places=6)
        self.assertAlmostEqual(resumed_metrics["jitter_p95_ms"], 0.0, places=6)
        self.assertEqual(resumed_metrics["overruns"], 0)
        self.assertEqual(resumed_metrics["cycle_count"], 30)


class RuntimeTelemetryTests(unittest.TestCase):
    def test_teleop_metrics_line_is_serialized_for_dashboard(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        telemetry.consume(
            "⏱ Teleop metrics | target=30.0Hz | actual=29.8Hz | work=4.2ms "
            "| jitter_p95=1.1ms | overruns=2/100 | receive_age=3.0ms "
            "| ik=0.7ms | read=1.0ms | send=0.4ms | command_path=2.5ms "
            "| duplicate_or_stale=3 | skipped=1 | no_fresh=4"
        )
        metrics = telemetry.as_dict()["teleop_metrics"]
        self.assertEqual(metrics["target"], 30)
        self.assertEqual(metrics["actual"], 29.8)
        self.assertEqual(metrics["overruns"], "2/100")
        self.assertEqual(metrics["command_path"], 2.5)

    def test_capture_start_and_stop_logs_are_projected(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        telemetry.consume("Quest capture started: captures/quest_motion_demo")
        self.assertEqual(telemetry.as_dict()["capture"]["status"], "capturing")
        telemetry.consume("Quest capture stopped: samples=8 path=captures/quest_motion_demo")
        capture = telemetry.as_dict()["capture"]
        self.assertEqual(capture["status"], "stopped")
        self.assertEqual(capture["samples"], 8)


class LastValidTeleopMetricsTests(unittest.TestCase):
    """Last-valid retention in ``launcher/runtime_telemetry.py``.

    The backend keeps the last VALID teleop sample per session so a
    completed session keeps presenting its last valid values instead of a
    trailing all-``unavailable`` snapshot.  These tests drive the module's
    real ``consume``/``begin_session``/``end_session`` paths, not copies.
    """

    VALID_LINE = (
        "⏱ Teleop metrics | target=30.0Hz | actual=29.8Hz | work=4.2ms "
        "| jitter_p95=1.1ms | overruns=2/100 | receive_age=3.0ms "
        "| ik=0.7ms | read=1.0ms | send=0.4ms | command_path=2.5ms "
        "| control=100/100 | duplicate_or_stale=3 | skipped=1 | no_fresh=4 "
        "| capture_active=0"
    )
    # A trailing all-``unavailable`` snapshot: every measurement is
    # ``unavailable`` while the ``...=0`` counters still parse as ints.
    # Counter-only keys must not count as a valid control sample.
    UNAVAILABLE_LINE = (
        "⏱ Teleop metrics | target=unavailable | actual=unavailable "
        "| work=unavailable | jitter_p95=unavailable | overruns=unavailable "
        "| receive_age=unavailable | ik=unavailable | read=unavailable "
        "| send=unavailable | command_path=unavailable | control=0/0 "
        "| duplicate_or_stale=0 | skipped=0 | no_fresh=0 | capture_active=0"
    )

    def test_valid_sample_is_recorded_as_last_valid(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        telemetry.consume(self.VALID_LINE)
        self.assertAlmostEqual(telemetry.teleop_metrics["actual"], 29.8)
        self.assertAlmostEqual(
            telemetry.last_valid_teleop_metrics["actual"], 29.8
        )
        self.assertAlmostEqual(telemetry.last_valid_teleop_metrics["work"], 4.2)

    def test_trailing_unavailable_snapshot_does_not_erase_last_valid(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        telemetry.consume(self.VALID_LINE)
        telemetry.consume(self.UNAVAILABLE_LINE)
        # The live snapshot follows the trailing line...
        self.assertIsNone(telemetry.teleop_metrics["actual"])
        self.assertIsNone(telemetry.teleop_metrics["work"])
        # ...while the last valid sample is retained.
        self.assertAlmostEqual(
            telemetry.last_valid_teleop_metrics["actual"], 29.8
        )
        self.assertAlmostEqual(
            telemetry.last_valid_teleop_metrics["work"], 4.2
        )

    def test_end_session_backfills_last_session_when_trailing_is_invalid(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        telemetry.consume(self.VALID_LINE)
        telemetry.consume(self.UNAVAILABLE_LINE)
        telemetry.end_session()
        last = telemetry.as_dict()["last_session"]
        self.assertIsNotNone(last)
        self.assertAlmostEqual(last["teleop_metrics"]["actual"], 29.8)
        self.assertAlmostEqual(last["teleop_metrics"]["work"], 4.2)
        self.assertFalse(telemetry.session_active)
        # The idle snapshot serves no stale live metrics afterwards.
        self.assertIsNone(telemetry.teleop_metrics)

    def test_end_session_without_trailing_snapshot_keeps_current(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        telemetry.consume(self.VALID_LINE)
        telemetry.end_session()
        last = telemetry.as_dict()["last_session"]
        self.assertAlmostEqual(last["teleop_metrics"]["actual"], 29.8)

    def test_begin_session_clears_per_session_state(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        telemetry.consume(self.VALID_LINE)
        telemetry.begin_session(recording_enabled=True)
        self.assertIsNone(telemetry.teleop_metrics)
        self.assertIsNone(telemetry.last_valid_teleop_metrics)
        # A fresh session that ends without samples backfills nothing.
        telemetry.end_session()
        last = telemetry.as_dict()["last_session"]
        self.assertIsNone(last["teleop_metrics"])

    def test_never_valid_session_stays_none_and_unavailable(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        telemetry.consume(self.UNAVAILABLE_LINE)
        self.assertIsNone(telemetry.last_valid_teleop_metrics)
        telemetry.end_session()
        self.assertIsNone(telemetry.last_valid_teleop_metrics)
        last = telemetry.as_dict()["last_session"]
        self.assertIsNone(last["teleop_metrics"]["actual"])
        self.assertIsNone(last["teleop_metrics"]["work"])

    def test_logger_produced_transition_line_preserves_last_valid(self):
        """A realistic capture-carrying trailing transition keeps last-valid.

        The real ``⏱ Teleop metrics`` no-samples line echoes the scheduler
        constant (``target=30.0Hz``) alongside ``actual=unavailable``.  A
        plain initial/terminal invalid window emits nothing at all now, so
        the trailing line that still carries information is the
        valid->unavailable crossing with active capture progress
        (``capture_active``/``capture_samples``): consuming such a line
        through the real logger -> ``consume`` -> ``end_session`` path must
        neither overwrite the retained last valid sample nor defeat the
        completed-session backfill.
        """
        from telerobot.logger import (  # noqa: E402
            maybe_log_loop_timing,
            reset_metrics_emit_state,
        )

        reset_metrics_emit_state()
        try:
            logger = Mock()
            valid = {
                "target_hz": 30.0, "actual_hz": 29.8, "work_ms": 4.2,
                "jitter_p95_ms": 1.1, "overruns": 2, "cycle_count": 100,
                "control_completed": 100, "control_attempts": 100,
                "control_failures": 0, "quest_receive_age_ms": 3.0,
                "ik_ms": 0.7, "robot_read_ms": 1.0, "robot_send_ms": 0.4,
                "command_path_ms": 2.5, "input_stats": {},
            }
            empty = {
                "target_hz": 30.0, "actual_hz": None, "work_ms": None,
                "jitter_p95_ms": None, "overruns": 0, "cycle_count": 0,
                "control_completed": 0, "control_attempts": 0,
                "control_failures": 0, "quest_receive_age_ms": None,
                "ik_ms": None, "robot_read_ms": None, "robot_send_ms": None,
                "command_path_ms": None, "input_stats": {},
            }
            with patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"}):
                maybe_log_loop_timing(
                    logger, 100, 10.0, None, None, 10.001, None,
                    teleop_metrics=valid, now_monotonic=900.0,
                )
                self.assertEqual(logger.info.call_count, 1)
                # A terminal invalid window without capture progress is
                # suppressed: it carries no information beyond the
                # transition itself.
                maybe_log_loop_timing(
                    logger, 200, 10.0, None, None, 10.001, None,
                    teleop_metrics=empty, now_monotonic=910.0,
                )
                self.assertEqual(logger.info.call_count, 1)
        finally:
            reset_metrics_emit_state()

        reset_metrics_emit_state()
        try:
            logger = Mock()
            with patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"}):
                maybe_log_loop_timing(
                    logger, 100, 10.0, None, None, 10.001, None,
                    teleop_metrics=valid, now_monotonic=900.0,
                )
                # The valid->unavailable crossing that carries active
                # capture progress still emits: RuntimeTelemetry updates
                # the dashboard capture slice from it.
                maybe_log_loop_timing(
                    logger, 200, 10.0, None, None, 10.001, None,
                    teleop_metrics=empty,
                    capture_active=True,
                    capture_samples=8,
                    capture_duration_s=1.5,
                    now_monotonic=910.0,
                )
                self.assertEqual(logger.info.call_count, 2)
            line = logger.info.call_args_list[-1].args[0]
            self.assertIn("target=30.0Hz", line)
            self.assertIn("actual=unavailable", line)
            self.assertIn("capture_active=1", line)
            telemetry = RuntimeTelemetry()
            telemetry.begin_session(recording_enabled=False)
            telemetry.consume(self.VALID_LINE)
            telemetry.consume(line)
            self.assertIsNone(telemetry.teleop_metrics["actual"])
            self.assertAlmostEqual(
                telemetry.last_valid_teleop_metrics["actual"], 29.8
            )
            telemetry.end_session()
            last = telemetry.as_dict()["last_session"]
            self.assertAlmostEqual(last["teleop_metrics"]["actual"], 29.8)
            self.assertAlmostEqual(last["teleop_metrics"]["work"], 4.2)
        finally:
            reset_metrics_emit_state()


class InputAgeTests(unittest.TestCase):
    def test_receive_age_uses_one_server_monotonic_clock_and_counts_stale(self):
        clock = FakeClock()
        server = WebSocketServer(use_ssl=False, monotonic_clock=clock)
        owner = object()
        self.assertTrue(server._store_controller_observation(frame(10), owner))
        clock.advance(0.004)
        self.assertIsNotNone(server.get_fresh_observation())
        metadata = server.get_last_consumed_input_metadata()
        self.assertAlmostEqual(metadata["receive_age_s"], 0.004, places=9)
        self.assertFalse(server._store_controller_observation(frame(10), owner))
        self.assertTrue(server._store_controller_observation(frame(12), owner))
        server.get_fresh_observation()
        server.get_fresh_observation()
        counters = server.get_input_counters()
        self.assertEqual(counters["duplicate_or_stale"], 1)
        self.assertEqual(counters["skipped"], 1)
        self.assertEqual(counters["no_fresh"], 1)

    def test_d1b_receive_accept_records_are_opt_in_and_retrievable(self):
        with patch.dict("os.environ", {"TELEROBOT_D1B_DIAGNOSTICS": "1"}):
            server = WebSocketServer(use_ssl=False)
        owner = object()
        receive_ns = time.perf_counter_ns() - 3_000_000
        parsed_ns = receive_ns + 1_000_000
        self.assertTrue(server._store_controller_observation(
            frame(3), owner, receive_perf_ns=receive_ns, parsed_perf_ns=parsed_ns
        ))
        records = server.get_d1b_diagnostic_snapshot()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["sequence"], 3)
        self.assertGreaterEqual(records[0]["receive_to_parse_ms"], 1.0)
        self.assertGreaterEqual(records[0]["receive_to_accept_ms"], records[0]["receive_to_parse_ms"])

    def test_d1b_receive_ring_is_absent_when_disabled(self):
        with patch.dict("os.environ", {"TELEROBOT_D1B_DIAGNOSTICS": "0"}):
            server = WebSocketServer(use_ssl=False)
        self.assertIsNone(server._d1b_diagnostic_ring)
        self.assertEqual(server.get_d1b_diagnostic_snapshot(), [])


class ControllerBoundaryTests(unittest.TestCase):
    def test_single_controller_timing_wraps_existing_one_read_one_send(self):
        robot = Mock()
        robot.get_observation.return_value = {"joint": 0.0}
        processor = Mock(return_value={"joint": 0.1})
        controller = SingleController.__new__(SingleController)
        controller.robot = robot
        controller.arm_name = "left"
        controller.processor = processor
        controller._last_teleop_timing_ns = None
        result = controller.process_vr_observation(
            {"left": frame(1)["left"]}
        )
        self.assertEqual(result, ({"joint": 0.0}, {"joint": 0.1}))
        robot.get_observation.assert_called_once_with()
        robot.send_action.assert_called_once_with({"joint": 0.1})
        self.assertEqual(len(controller.last_teleop_timing_ns()), 3)


class CaptureReplayTests(unittest.TestCase):
    def test_legacy_bi_controller_metadata_collects_each_arm_bus(self):
        arm = lambda names: type("Arm", (), {"bus": type("Bus", (), {"motors": {name: {} for name in names}})()})()
        robot = type("LegacyRobot", (), {"left_arm": arm(["left_joint"]), "right_arm": arm(["right_joint"])})()
        cfg = type("Cfg", (), {
            "id": "duo", "fps": 30,
            "arms": {"left": type("ArmCfg", (), {"type": "so101", "regularization": 1e-3, "end_effector_step_sizes": {}, "end_effector_bounds": {}, "max_ee_step_m": 0.2, "gripper_speed_factor": 20.0})(),
                      "right": type("ArmCfg", (), {"type": "so101", "regularization": 1e-3, "end_effector_step_sizes": {}, "end_effector_bounds": {}, "max_ee_step_m": 0.2, "gripper_speed_factor": 20.0})()},
            "teleop": type("Teleop", (), {})(),
        })()
        with patch.dict("os.environ", {"TELEROBOT_COMMIT_SHA": "test"}):
            context = capture_context(cfg, type("Controller", (), {"robot": robot})())
        self.assertEqual(context["motor_names_by_arm"], {"left": ["left_joint"], "right": ["right_joint"]})
        self.assertEqual(context["motor_names"], ["left_joint", "right_joint"])

    def test_unified_bi_controller_metadata_selects_each_arm_by_prefix(self):
        robot = type("UnifiedRobot", (), {
            "motor_names": ["left_shoulder_pan", "left_gripper", "right_shoulder_pan", "right_gripper"],
        })()
        arm_cfg = lambda: type("ArmCfg", (), {
            "type": "so101", "regularization": 1e-3,
            "end_effector_step_sizes": {}, "end_effector_bounds": {},
            "max_ee_step_m": 0.2, "gripper_speed_factor": 20.0,
        })()
        cfg = type("Cfg", (), {
            "id": "duo", "fps": 30, "arms": {"left": arm_cfg(), "right": arm_cfg()},
            "teleop": type("Teleop", (), {})(),
        })()
        with patch.dict("os.environ", {"TELEROBOT_COMMIT_SHA": "test"}):
            context = capture_context(cfg, type("Controller", (), {"robot": robot})())
        self.assertEqual(
            context["motor_names_by_arm"],
            {
                "left": ["left_shoulder_pan", "left_gripper"],
                "right": ["right_shoulder_pan", "right_gripper"],
            },
        )

    def test_real_placo_replay_is_pure_and_hardware_free(self):
        try:
            import placo  # noqa: F401
        except ImportError as exc:
            self.skipTest(f"real Placo dependency unavailable: {exc}")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"]
            metadata = {
                "format": "telerobot.quest_motion_capture", "schema_version": 1,
                "started_at_utc": "2026-09-06T00:00:00+00:00", "started_monotonic": 1.0,
                "ended_at_utc": "2026-09-06T00:00:01+00:00", "duration_s": 1.0, "sample_count": 2,
                "capture": {
                    "schema_version": 1, "commit_sha": "test", "fps": 30, "robot_id": "so101",
                    "motor_names": names, "motor_names_by_arm": {"left": names},
                    "arms": {"left": {"type": "so101", "regularization": 0.001,
                        "end_effector_step_sizes": {"x": 0.8, "y": 0.8, "z": 0.8},
                        "end_effector_bounds": {"min": [-1, -1, -1], "max": [1, 1, 1]},
                        "max_ee_step_m": 0.2, "gripper_speed_factor": 20.0}},
                    "teleop": {"position_scale": 1.0, "rotation_scale": 1.0,
                        "gripper_trigger_mode": "Press Trigger to Open", "motion_smoothing": "Balanced",
                        "gripper_speed_mode": "Normal"},
                },
            }
            observation = {f"{name}.pos": 0.0 for name in names}
            packet = {"enabled": False, "pos": [0, 0, 0], "rot": [0, 0, 0, 1], "joystickX": 0, "trigger": 0.5}
            input_sample = {"schema_version": 1, "kind": "input", "sample_id": 1,
                "controller_observation": {"action": "none", "left": packet},
                "input_metadata": {"sequence": 1, "received_at": 1.0, "consumed_at": 1.01, "fresh": True, "receive_age_s": 0.01},
                "action": packet}
            result_sample = {"schema_version": 1, "kind": "result", "sample_id": 1, "sequence": 1,
                "replay_time_s": 1.01, "side": "left", "controller_observation": packet,
                "robot_observation": observation, "live_action": observation,
                "timing_s": {"robot_read": 0.001, "processor": 0.002, "robot_send": 0.001, "command_path": 0.004}}
            (root / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
            (root / "samples.jsonl").write_text(json.dumps(input_sample) + "\n" + json.dumps(result_sample) + "\n", encoding="utf-8")
            with patch("telerobot.config.load_robot", side_effect=AssertionError("robot loading is forbidden")):
                output = replay_capture(root)
                second = replay_capture(root, root / "replay-second.jsonl")
            first_payload = json.loads(output.read_text(encoding="utf-8"))
            second_payload = json.loads(second.read_text(encoding="utf-8"))
            self.assertEqual(first_payload["status"], "succeeded")
            self.assertEqual(first_payload["action"], second_payload["action"])
            self.assertGreaterEqual(first_payload["solver_retargeting_duration_ms"], 0.0)

    def test_robot_state_capture_excludes_camera_frames(self):
        state = robot_state_observation({"joint": 0.3, "observation.images.wrist": [[1, 2]], "camera": [3, 4]})
        self.assertEqual(state, {"joint": 0.3})

    def test_capture_writes_separate_metadata_and_jsonl_without_dataset_side_effects(self):
        with tempfile.TemporaryDirectory() as directory:
            clock = FakeClock()
            capture = QuestMotionCapture(
                directory,
                monotonic_clock=clock,
                wall_clock=lambda: __import__("datetime").datetime(2026, 9, 6, tzinfo=__import__("datetime").timezone.utc),
            )
            self.assertFalse(capture.record({"kind": "input"}))
            path = capture.start({"motor_names": ["joint"], "arms": {"left": {}}, "teleop": {}})
            capture.record({"kind": "input", "sequence": 4, "controller_observation": {"left": {"enabled": False}}})
            clock.advance(0.25)
            capture.stop()
            metadata = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
            lines = (path / "samples.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(metadata["sample_count"], 1)
            self.assertEqual(metadata["duration_s"], 0.25)
            self.assertEqual(json.loads(lines[0])["sequence"], 4)

    def test_capture_off_has_no_serialization_or_write_and_bounded_overhead(self):
        with tempfile.TemporaryDirectory() as directory:
            capture = QuestMotionCapture(directory)
            sample_count = 1000
            with patch("telerobot.quest_motion_capture.json.dumps", wraps=json.dumps) as dumps, \
                    patch("pathlib.Path.write_text", wraps=Path.write_text) as write_text:
                started = time.perf_counter_ns()
                for sample_id in range(sample_count):
                    self.assertFalse(capture.record({"sample_id": sample_id, "value": 1.0}))
                elapsed_off_ns = time.perf_counter_ns() - started
                self.assertEqual(dumps.call_count, 0)
                self.assertEqual(write_text.call_count, 0)
            self.assertLess(elapsed_off_ns / sample_count, 1_000_000)

            path = capture.start({"motor_names": ["joint"], "arms": {"left": {}}, "teleop": {}})
            started = time.perf_counter_ns()
            for sample_id in range(sample_count):
                self.assertTrue(capture.record({"sample_id": sample_id, "value": 1.0}))
            elapsed_on_ns = time.perf_counter_ns() - started
            capture.stop()
            self.assertTrue((path / "samples.jsonl").exists())
            print(
                f"CAPTURE_BENCHMARK off_ns_per={elapsed_off_ns / sample_count:.1f} "
                f"on_ns_per={elapsed_on_ns / sample_count:.1f} samples={sample_count}"
            )

    def test_replay_uses_fresh_pure_processors_and_never_loads_robot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = {
                "format": "telerobot.quest_motion_capture",
                "schema_version": 1,
                "started_at_utc": "2026-09-06T00:00:00+00:00",
                "started_monotonic": 1.0,
                "ended_at_utc": "2026-09-06T00:00:01+00:00",
                "duration_s": 1.0,
                "sample_count": 2,
                "capture": {
                    "schema_version": 1, "commit_sha": "test", "fps": 30,
                    "robot_id": "so101", "motor_names": ["joint"],
                    "motor_names_by_arm": {"left": ["joint"]},
                    "arms": {"left": {"type": "so101", "regularization": 0.001, "end_effector_step_sizes": {}, "end_effector_bounds": {}, "max_ee_step_m": 0.2, "gripper_speed_factor": 20.0}},
                    "teleop": {"position_scale": 1.0, "rotation_scale": 1.0, "gripper_trigger_mode": "Press Trigger to Open", "motion_smoothing": "Balanced", "gripper_speed_mode": "Normal"},
                },
            }
            (root / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
            input_sample = {
                "schema_version": 1, "kind": "input", "sample_id": 3,
                "controller_observation": {"action": "none", "left": {"enabled": False, "pos": [0, 0, 0], "rot": [0, 0, 0, 1], "joystickX": 0, "trigger": 0.5}},
                "input_metadata": {"sequence": 7, "received_at": 1.0, "consumed_at": 1.01, "fresh": True, "receive_age_s": 0.01},
                "action": "none",
            }
            result_sample = {
                "schema_version": 1,
                "kind": "result",
                "sample_id": 3,
                "sequence": 7,
                "replay_time_s": 1.01,
                "side": "left",
                "controller_observation": {"enabled": False, "pos": [0, 0, 0], "rot": [0, 0, 0, 1], "joystickX": 0, "trigger": 0.5},
                "robot_observation": {"joint": 0.0},
                "live_action": {"joint": 0.2},
                "timing_s": {"robot_read": 0.001, "processor": 0.002, "robot_send": 0.001, "command_path": 0.004},
            }
            (root / "samples.jsonl").write_text(
                json.dumps(input_sample) + "\n" + json.dumps(result_sample) + "\n", encoding="utf-8"
            )
            class PureFakeProcessor:
                def __init__(self):
                    self.calls = 0

                def __call__(self, transition):
                    self.calls += 1
                    controller_obs, robot_obs = transition
                    import telerobot.controller.vr_processor as vr_processor
                    return {"joint": robot_obs["joint"] + controller_obs["pos"][0] + self.calls * 0.01 + (vr_processor.time.time() - 1.0)}

            processors = []
            def make_processor(*_args, **_kwargs):
                processor = PureFakeProcessor()
                processors.append(processor)
                return processor

            with patch("telerobot.quest_motion_capture.build_kinematics", return_value=object()) as solver, \
                    patch("telerobot.quest_motion_capture.build_vr_to_arm_processor", side_effect=make_processor), \
                    patch("telerobot.config.load_robot", side_effect=AssertionError("robot loading is forbidden")):
                output = replay_capture(root)
                second = replay_capture(root, root / "replay-second.jsonl")
            self.assertEqual(solver.call_count, 2)
            self.assertEqual(len(processors), 2)
            self.assertEqual([processor.calls for processor in processors], [1, 1])
            payload = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(payload["sequence"], 7)
            self.assertEqual(payload["sample_id"], 3)
            self.assertAlmostEqual(payload["action"]["joint"], 0.02, places=9)
            self.assertEqual(payload["status"], "succeeded")
            self.assertIn("solver_retargeting_duration_ms", payload)
            self.assertIsNone(payload["error"])
            self.assertIn("discontinuity", payload)
            second_payload = json.loads(second.read_text(encoding="utf-8"))
            for key in ("sample_id", "sequence", "side", "status", "action", "discontinuity"):
                self.assertEqual(payload[key], second_payload[key])
            with patch("telerobot.quest_motion_capture.build_kinematics", return_value=object()), \
                    patch("telerobot.quest_motion_capture.build_vr_to_arm_processor", return_value=lambda _transition: (_ for _ in ()).throw(RuntimeError("solver unavailable"))):
                with self.assertRaises(ReplayError):
                    replay_capture(root, root / "failed-replay.jsonl")
            failed = json.loads((root / "failed-replay.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(failed["status"], "failed")
            self.assertIn("solver unavailable", failed["error"])

    def test_replay_rejects_malformed_or_incomplete_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = {
                "format": "telerobot.quest_motion_capture",
                "schema_version": 1,
                "started_at_utc": "2026-09-06T00:00:00+00:00", "started_monotonic": 1.0,
                "ended_at_utc": None, "duration_s": None, "sample_count": 1,
                "capture": {
                    "schema_version": 1, "commit_sha": "test", "fps": 30, "robot_id": "so101",
                    "motor_names": ["joint"], "motor_names_by_arm": {"left": ["joint"]},
                    "arms": {"left": {"type": "so101", "regularization": 0.001, "end_effector_step_sizes": {}, "end_effector_bounds": {}, "max_ee_step_m": 0.2, "gripper_speed_factor": 20.0}}, "teleop": {"position_scale": 1.0, "rotation_scale": 1.0, "gripper_trigger_mode": "Press Trigger to Open", "motion_smoothing": "Balanced", "gripper_speed_mode": "Normal"}
                },
            }
            (root / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
            (root / "samples.jsonl").write_text(json.dumps({
                "schema_version": 1, "kind": "result", "side": "left",
                "controller_observation": {},
            }) + "\n", encoding="utf-8")
            with patch("telerobot.quest_motion_capture.build_kinematics", return_value=object()), \
                    patch("telerobot.quest_motion_capture.build_vr_to_arm_processor", return_value=Mock()):
                with self.assertRaises(ValueError):
                    replay_capture(root)
            (root / "metadata.json").write_text(json.dumps({"format": "wrong", "schema_version": 1}), encoding="utf-8")
            (root / "samples.jsonl").write_text("", encoding="utf-8")
            with self.assertRaises(ValueError):
                replay_capture(root)

    def test_supervisor_capture_command_is_atomic_and_running_only(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda *_args: None,
            )
            supervisor.backend.lifecycle.snapshot = Mock(return_value={"status": "running"})
            result = supervisor._set_teleop_capture({"enabled": True})
            self.assertEqual(result["status"], "succeeded")
            command = json.loads(
                (Path(directory) / ".quest_motion_capture_command.json").read_text(encoding="utf-8")
            )
            self.assertTrue(command["enabled"])

    def test_startup_clears_unconsumed_capture_command(self):
        with tempfile.TemporaryDirectory() as directory:
            command_path = Path(directory) / ".quest_motion_capture_command.json"
            command_path.write_text(json.dumps({"enabled": True}), encoding="utf-8")
            self.assertTrue(clear_stale_quest_capture_command(command_path))
            self.assertFalse(command_path.exists())
            self.assertTrue(clear_stale_quest_capture_command(command_path))

    def test_dashboard_capture_controls_use_authoritative_endpoint(self):
        html = (PROJECT_ROOT / "launcher" / "web_dashboard" / "index.html").read_text(encoding="utf-8")
        app = (PROJECT_ROOT / "launcher" / "web_dashboard" / "app.js").read_text(encoding="utf-8")
        # The single Diagnostic Capture pair on the Testing tab is the only
        # desktop capture control; every quest-capture id is gone.
        self.assertIn('id="diagnostic-capture-start"', html)
        self.assertIn('id="diagnostic-capture-stop"', html)
        self.assertIn('id="diagnostic-capture-status"', html)
        self.assertNotIn("quest-capture-", html)
        self.assertIn('/api/v1/teleop/capture', app)
        self.assertEqual(app.count("/api/v1/teleop/capture"), 1)
        view = (PROJECT_ROOT / "launcher" / "web_dashboard" / "dashboard_view.js").read_text(encoding="utf-8")
        # The merged status template carries the session state on one row.
        self.assertIn("Diagnostics: enabled · Capture: recording", view)
        self.assertIn("Diagnostics: enabled · Capture: stopped", view)
        self.assertIn("Last capture:", view)


if __name__ == "__main__":
    unittest.main()

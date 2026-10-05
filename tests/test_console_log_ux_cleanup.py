"""Console/log UX cleanup: transition-only metrics, stop summary, delta logging.

Covers the ``telerobot.logger`` emission rules and the
``telerobot.cli`` runtime-settings debug dumps:

* the ``⏱ Teleop metrics`` line emits once per validity-state
  transition only (first valid sample, then only
  valid<->unavailable crossings that carry information): initial and
  terminal invalid windows emit nothing, while an invalid window that
  carries active capture progress still emits so the dashboard capture
  slice stays live; steady valid or steady unavailable windows emit
  nothing, so there is no periodic steady-state line;
* a short ``METRICS_TRANSITION_DEBOUNCE_S`` debounce drops flapping
  transitions while still tracking state, via an injectable clock;
* at teleop stop exactly one display-only ``Teleop summary`` line is
  emitted from the last valid sample (ignored by the telemetry parser
  by design);
* unchanged runtime-settings applies log no dict; changed applies log
  only the changed fields (delta);
* warnings/errors/lifecycle paths are never gated;
* the transition metrics line keeps the prefix/shape (including the
  ``capture_active={0|1}`` suffix) that ``launcher/runtime_telemetry.py``
  parses.
"""

import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from launcher.runtime_telemetry import RuntimeTelemetry  # noqa: E402
from telerobot.logger import (  # noqa: E402
    METRICS_TRANSITION_DEBOUNCE_S,
    format_teleop_summary,
    maybe_log_loop_timing,
    reset_metrics_emit_state,
    teleop_metrics_have_samples,
)
from tests.test_cli_startup_cancellation import (  # noqa: E402
    _IMPORT_SURFACE,
    _stub_if_missing,
)

# Step name registered at import time by
# ``src/telerobot/controller/vr_processor.py`` via the external lerobot
# ``ProcessorStepRegistry``. The registry is process-global and survives
# ``sys.modules`` eviction, so re-executing the module collides.
_VR_PROCESSOR_STEP_NAME = "map_vr_action_to_robot_action"


def _safe_stub_if_missing(name):
    """Stub *name* only when it cannot really be imported (test-local fix).

    The shared ``_stub_if_missing`` marks the ``lerobot`` root as stubbed
    as soon as one genuinely-missing child (e.g. ``lerobot.constants``)
    is stubbed, after which EVERY later ``lerobot.*`` name is shadowed —
    including real modules such as ``lerobot.robots.utils`` that
    ``test_b1_joint_clamp.py`` needs in the same process.  This wrapper
    tries the real import first and only delegates to the stub helper
    when the import genuinely fails (missing spec or import-time error
    such as the ``datasets``/``feetech`` extras), so combined runs keep
    working modules real while ``import telerobot.cli`` stays possible on
    minimal hosts.  Never raises.
    """
    if name in sys.modules:
        return
    try:
        importlib.import_module(name)
    except Exception:
        _stub_if_missing(name)



def _processor_step_registry():
    """Return the real lerobot step registry, or None if unavailable."""
    try:
        from lerobot.processor.pipeline import ProcessorStepRegistry
    except Exception:
        return None
    return ProcessorStepRegistry


def _empty_metrics(**overrides):
    """A no-samples window: ``actual=unavailable``, ``control=0/0``."""
    metrics = {
        "target_hz": 30.0,
        "actual_hz": None,
        "work_ms": None,
        "jitter_p95_ms": None,
        "overruns": 0,
        "cycle_count": 0,
        "control_completed": 0,
        "control_attempts": 0,
        "control_failures": 0,
        "quest_receive_age_ms": None,
        "ik_ms": None,
        "robot_read_ms": None,
        "robot_send_ms": None,
        "command_path_ms": None,
        "input_stats": {},
    }
    metrics.update(overrides)
    return metrics


def _valid_metrics(**overrides):
    metrics = {
        "target_hz": 30.0,
        "actual_hz": 29.8,
        "work_ms": 4.2,
        "jitter_p95_ms": 1.1,
        "overruns": 2,
        "cycle_count": 100,
        "control_completed": 100,
        "control_attempts": 100,
        "control_failures": 0,
        "quest_receive_age_ms": 3.0,
        "ik_ms": 0.7,
        "robot_read_ms": 1.0,
        "robot_send_ms": 0.4,
        "command_path_ms": 2.5,
        "input_stats": {"duplicate_or_stale": 3, "skipped": 1, "no_fresh": 4},
    }
    metrics.update(overrides)
    return metrics


def _metrics_lines(logger):
    return [
        call.args[0]
        for call in logger.info.call_args_list
        if call.args[0].startswith("⏱ Teleop metrics")
    ]


def _emit(logger, loop_count, metrics, now, recording=False, **kwargs):
    with patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"}):
        maybe_log_loop_timing(
            logger,
            loop_count,
            10.0,
            None,
            None,
            10.001,
            None,
            recording=recording,
            teleop_metrics=metrics,
            now_monotonic=now,
            **kwargs,
        )


class MetricsHaveSamplesTests(unittest.TestCase):
    def test_empty_window_has_no_samples(self):
        self.assertFalse(teleop_metrics_have_samples(_empty_metrics()))
        self.assertFalse(teleop_metrics_have_samples(None))
        self.assertFalse(teleop_metrics_have_samples({}))

    def test_active_window_has_samples(self):
        self.assertTrue(teleop_metrics_have_samples(_valid_metrics()))
        # A bare completed-control count still counts as samples even
        # when the rate itself is missing.
        self.assertTrue(teleop_metrics_have_samples(_empty_metrics(cycle_count=3)))


class UnavailableTransitionTests(unittest.TestCase):
    def setUp(self):
        reset_metrics_emit_state()

    def test_initial_invalid_window_is_silent_but_tracks_state(self):
        logger = Mock()
        _emit(logger, 100, _empty_metrics(), now=1000.0)
        _emit(logger, 200, _empty_metrics(), now=1001.0)
        _emit(logger, 300, _empty_metrics(), now=1002.0)
        # Initial/steady invalid windows carry no samples and no capture
        # progress: no terminal spam.  The idle cadence line itself is gone
        # too, so the backend emits nothing at all here.
        self.assertEqual(_metrics_lines(logger), [])
        self.assertEqual(logger.info.call_count, 0)
        # State was still tracked: the first valid window emits as the
        # unavailable->valid transition.
        _emit(logger, 400, _valid_metrics(), now=1010.0)
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 1)
        self.assertIn("actual=29.8Hz", lines[0])

    def test_post_stop_repetition_uses_the_same_mechanism(self):
        logger = Mock()
        _emit(logger, 100, _empty_metrics(), now=1000.0, recording=True)
        _emit(logger, 200, _empty_metrics(), now=1001.0, recording=True)
        self.assertEqual(_metrics_lines(logger), [])
        # Durable recording lines still emit on every cadence tick.
        recording = [
            call.args[0]
            for call in logger.info.call_args_list
            if call.args[0].startswith("⏱ Recording loop")
        ]
        self.assertEqual(len(recording), 2)

    def test_terminal_invalid_after_valid_is_silent(self):
        logger = Mock()
        _emit(logger, 100, _empty_metrics(), now=1000.0)
        _emit(logger, 200, _empty_metrics(), now=1001.0)
        _emit(logger, 300, _valid_metrics(), now=1010.0)
        _emit(logger, 400, _empty_metrics(), now=1020.0)
        _emit(logger, 500, _empty_metrics(), now=1021.0)
        # Only the first valid window emits; the initial and terminal
        # invalid windows are suppressed.
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 1)
        self.assertIn("actual=29.8Hz", lines[0])

    def test_invalid_window_with_capture_progress_still_emits(self):
        logger = Mock()
        _emit(logger, 100, _valid_metrics(), now=1000.0)
        self.assertEqual(len(_metrics_lines(logger)), 1)
        # Valid->unavailable crossing that carries active capture progress
        # still emits: RuntimeTelemetry updates the dashboard capture slice
        # from it.
        _emit(
            logger,
            200,
            _empty_metrics(),
            now=1010.0,
            capture_active=True,
            capture_samples=9,
            capture_duration_s=2.0,
        )
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 2)
        self.assertIn("actual=unavailable", lines[1])
        self.assertIn("capture_active=1", lines[1])
        self.assertIn("capture_samples=9", lines[1])
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(lines[1])
        self.assertEqual(telemetry.capture["status"], "capturing")
        self.assertEqual(telemetry.capture["samples"], 9)
        self.assertAlmostEqual(telemetry.capture["duration_s"], 2.0)
        # Steady capture-carrying invalid afterwards: silent again.
        _emit(
            logger,
            300,
            _empty_metrics(),
            now=1020.0,
            capture_active=True,
            capture_samples=10,
            capture_duration_s=3.0,
        )
        self.assertEqual(len(_metrics_lines(logger)), 2)


class TransitionPolicyTests(unittest.TestCase):
    """Steady-state silence: no periodic metrics line in either state."""

    def setUp(self):
        reset_metrics_emit_state()

    def tearDown(self):
        reset_metrics_emit_state()

    def test_debounce_constant_is_five_seconds(self):
        self.assertEqual(METRICS_TRANSITION_DEBOUNCE_S, 5.0)

    def test_steady_valid_emits_exactly_once_never_periodic(self):
        logger = Mock()
        _emit(logger, 100, _valid_metrics(), now=1000.0)
        self.assertEqual(len(_metrics_lines(logger)), 1)
        # Every later tick is steady valid: silent, however far apart --
        # including well past the old ~10 s periodic window.
        for loop_count, now in (
            (200, 1001.7),
            (300, 1004.9),
            (400, 1005.1),
            (500, 1009.9),
            (600, 1010.1),
            (700, 1100.0),
            (800, 2000.0),
        ):
            _emit(logger, loop_count, _valid_metrics(), now=now)
            self.assertEqual(len(_metrics_lines(logger)), 1)
        # The idle ``⏱ Loop`` cadence line is gone: the only emission across
        # all eight ticks is the single metrics transition line.
        idle = [
            call.args[0]
            for call in logger.info.call_args_list
            if call.args[0].startswith("⏱ Loop")
        ]
        self.assertEqual(idle, [])
        self.assertEqual(logger.info.call_count, 1)

    def test_unavailable_to_valid_emits_once(self):
        logger = Mock()
        # The initial invalid window is silent (but tracked)...
        _emit(logger, 100, _empty_metrics(), now=1000.0)
        self.assertEqual(_metrics_lines(logger), [])
        # ...so the first valid window emits as the transition.
        _emit(logger, 200, _valid_metrics(), now=1010.0)
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 1)
        self.assertIn("actual=29.8Hz", lines[0])
        # Steady valid afterwards: silent.
        _emit(logger, 300, _valid_metrics(), now=1020.0)
        self.assertEqual(len(_metrics_lines(logger)), 1)

    def test_valid_to_unavailable_is_silent_terminal(self):
        logger = Mock()
        _emit(logger, 100, _valid_metrics(), now=1000.0)
        # The terminal invalid window carries no samples and no capture
        # progress: suppressed, not a second transition line.
        _emit(logger, 200, _empty_metrics(), now=1010.0)
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 1)
        self.assertIn("actual=29.8Hz", lines[0])
        # Steady unavailable afterwards: silent.
        _emit(logger, 300, _empty_metrics(), now=1020.0)
        self.assertEqual(len(_metrics_lines(logger)), 1)

    def test_steady_unavailable_never_emits(self):
        logger = Mock()
        for loop_count, now in ((100, 1000.0), (200, 1001.0), (300, 1100.0)):
            _emit(logger, loop_count, _empty_metrics(), now=now)
        self.assertEqual(_metrics_lines(logger), [])
        self.assertEqual(logger.info.call_count, 0)

    def test_rapid_flap_is_debounced_but_settled_state_emits(self):
        logger = Mock()
        _emit(logger, 100, _valid_metrics(), now=1000.0)
        self.assertEqual(len(_metrics_lines(logger)), 1)
        # Flapping faster than the debounce: crossings tracked, lines
        # dropped.
        _emit(logger, 200, _empty_metrics(), now=1001.0)
        _emit(logger, 300, _valid_metrics(), now=1002.0)
        self.assertEqual(len(_metrics_lines(logger)), 1)
        # The settled invalid state persists past the debounce but carries
        # no capture progress: still silent (terminal, not a transition).
        _emit(logger, 400, _empty_metrics(), now=1010.0)
        self.assertEqual(len(_metrics_lines(logger)), 1)
        # A settled valid->unavailable crossing WITH capture progress emits
        # once: the dashboard capture slice must stay live.  Flapping
        # capture-carrying crossings are still debounced first.
        reset_metrics_emit_state()
        settled = Mock()
        _emit(settled, 100, _valid_metrics(), now=2000.0)
        self.assertEqual(len(_metrics_lines(settled)), 1)
        _emit(
            settled,
            200,
            _empty_metrics(),
            now=2001.0,
            capture_active=True,
            capture_samples=5,
            capture_duration_s=1.0,
        )
        _emit(settled, 300, _valid_metrics(), now=2002.0)
        self.assertEqual(len(_metrics_lines(settled)), 1)
        _emit(
            settled,
            400,
            _empty_metrics(),
            now=2010.0,
            capture_active=True,
            capture_samples=6,
            capture_duration_s=2.0,
        )
        lines = _metrics_lines(settled)
        self.assertEqual(len(lines), 2)
        self.assertIn("actual=unavailable", lines[1])
        self.assertIn("capture_active=1", lines[1])

    def test_recording_line_stays_durable_while_metrics_silent(self):
        logger = Mock()
        _emit(logger, 100, _valid_metrics(), now=1000.0, recording=True)
        _emit(logger, 200, _valid_metrics(), now=1001.0, recording=True)
        recording = [
            call.args[0]
            for call in logger.info.call_args_list
            if call.args[0].startswith("⏱ Recording loop")
        ]
        self.assertEqual(len(recording), 2)
        self.assertEqual(len(_metrics_lines(logger)), 1)


class RuntimeSettingsDeltaLoggingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cached = sys.modules.get("telerobot.cli")
        if (
            cached is not None
            and hasattr(cached, "log_runtime_settings_applied")
            and hasattr(cached, "runtime_settings_delta")
        ):
            # Import once per process and reuse: re-executing
            # ``telerobot.cli`` would re-run vr_processor's ``@register``
            # decorator against the external lerobot registry and collide
            # with the still-registered step.
            cls.log_runtime_settings_applied = staticmethod(
                cached.log_runtime_settings_applied
            )
            cls.runtime_settings_delta = staticmethod(
                cached.runtime_settings_delta
            )
            return
        registry = _processor_step_registry()
        if registry is not None:
            try:
                table = registry._registry
            except Exception:
                table = None
            if table is not None and (
                "telerobot.controller.vr_processor" not in sys.modules
                and _VR_PROCESSOR_STEP_NAME in table
            ):
                # Stale entry left by a suite that imported vr_processor and
                # then evicted ``telerobot.*`` without clearing the external
                # registry: the owning module is gone, so the entry is dead
                # and must be dropped before this process's single re-import.
                try:
                    del table[_VR_PROCESSOR_STEP_NAME]
                except Exception:
                    pass
        # ``telerobot.cli`` needs its third-party import surface stubbed on
        # minimal hosts (same pattern as test_logging_presentation); the
        # stubs never carry behavior into the delta/logging assertions.
        # ``_safe_stub_if_missing`` keeps genuinely importable modules
        # real so later suites in the same process (e.g. b1's
        # InstalledLeRobotTests) still see them.
        for name in _IMPORT_SURFACE:
            _safe_stub_if_missing(name)
        from telerobot.cli import (  # noqa: E402
            log_runtime_settings_applied,
            runtime_settings_delta,
        )

        cls.log_runtime_settings_applied = staticmethod(log_runtime_settings_applied)
        cls.runtime_settings_delta = staticmethod(runtime_settings_delta)

    @classmethod
    def tearDownClass(cls):
        # Deliberately no ``sys.modules`` eviction: this suite imports
        # ``telerobot.cli`` once per process and reuses it, so vr_processor's
        # ``@register`` decorator never re-executes and no later suite can
        # collide with a stale entry of ours. (Evicting ``telerobot.*`` while
        # the external lerobot registry keeps the registration is what broke
        # batch-C ordering.)
        pass

    def test_delta_reports_only_changed_fields(self):
        baseline = {"a": 1, "b": 2, "c": {"x": 1}}
        settings = {"a": 1, "b": 3, "c": {"x": 1}}
        self.assertEqual(self.runtime_settings_delta(settings, baseline), {"b": 3})

    def test_delta_empty_when_unchanged(self):
        settings = {"a": 1, "b": 2}
        self.assertEqual(
            self.runtime_settings_delta(settings, dict(settings)), {}
        )

    def test_delta_handles_non_dict_inputs(self):
        self.assertEqual(self.runtime_settings_delta(None, {}), {})
        self.assertEqual(self.runtime_settings_delta({}, None), {})

    def test_unchanged_apply_logs_no_dict(self):
        logger = Mock()
        self.log_runtime_settings_applied(
            logger,
            phase="pre-connect",
            source="persisted",
            changed=False,
            settings={"workspace_scale": "2:1 (Delicate)"},
            baseline={"workspace_scale": "1:1 (Normal)"},
        )
        logger.debug.assert_called_once()
        fmt, args = logger.debug.call_args.args[0], logger.debug.call_args.args[1:]
        self.assertIn("phase=%s", fmt)
        self.assertIn("changed=", fmt)
        self.assertNotIn("values=", fmt)
        self.assertNotIn("delta=", fmt)
        self.assertIn("pre-connect", args)
        for arg in args:
            self.assertNotIsInstance(arg, dict)

    def test_changed_apply_logs_delta_not_full_dict(self):
        logger = Mock()
        settings = {
            "workspace_scale": "2:1 (Delicate)",
            "motion_smoothing": "Balanced",
        }
        baseline = {
            "workspace_scale": "1:1 (Normal)",
            "motion_smoothing": "Balanced",
        }
        self.log_runtime_settings_applied(
            logger,
            phase="post-connect",
            source="persisted",
            changed=True,
            settings=settings,
            baseline=baseline,
        )
        logger.debug.assert_called_once()
        fmt, args = logger.debug.call_args.args[0], logger.debug.call_args.args[1:]
        self.assertIn("phase=%s", fmt)
        self.assertIn("delta=", fmt)
        self.assertNotIn("values=", fmt)
        self.assertIn("post-connect", args)
        delta = args[-1]
        self.assertEqual(delta, {"workspace_scale": "2:1 (Delicate)"})
        self.assertNotIn("motion_smoothing", delta)

    def test_startup_loaded_summary_still_records_the_full_tuple(self):
        cli_source = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
            encoding="utf-8"
        )
        # The ONE startup summary keeps the full dict at debug level.
        self.assertIn("runtime settings loaded source=%s", cli_source)
        # The connect-boundary applies never dump the whole dict anymore.
        self.assertNotIn("changed=%s values=%s", cli_source)
        self.assertIn("delta=%s", cli_source)


class WarningsErrorsUnaffectedTests(unittest.TestCase):
    def setUp(self):
        reset_metrics_emit_state()

    def test_warning_and_error_emit_immediately_despite_suppression(self):
        logger = Mock()
        # Drive the metrics line into its suppressed state first.
        _emit(logger, 100, _empty_metrics(), now=1000.0)
        _emit(logger, 200, _empty_metrics(), now=1001.0)
        self.assertEqual(len(_metrics_lines(logger)), 0)
        logger.warning("Controller input lost; holding last command.")
        logger.error("Dataset record error: disk full")
        logger.warning("Quest capture failed: device unreachable")
        self.assertEqual(logger.warning.call_count, 2)
        self.assertEqual(logger.error.call_count, 1)
        self.assertIn(
            "Controller input lost", logger.warning.call_args_list[0].args[0]
        )
        self.assertIn(
            "Dataset record error", logger.error.call_args_list[0].args[0]
        )


class MetricsFormatTelemetryContractTests(unittest.TestCase):
    def setUp(self):
        reset_metrics_emit_state()

    def test_valid_line_shape_and_capture_suffix_parse(self):
        logger = Mock()
        _emit(
            logger,
            100,
            _valid_metrics(),
            now=1000.0,
            capture_active=True,
            capture_samples=42,
            capture_duration_s=3.5,
            ee_clamp_events=7,
        )
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertTrue(line.startswith("⏱ Teleop metrics | "))
        for segment in (
            "target=",
            "actual=",
            "work=",
            "jitter_p95=",
            "overruns=",
            "receive_age=",
            "ik=",
            "read=",
            "send=",
            "command_path=",
            "control=100/100",
            "ee_clamp_events=7",
            "capture_active=1",
            "capture_samples=42",
            "capture_duration=3.5s",
        ):
            self.assertIn(segment, line)
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(line)
        self.assertEqual(telemetry.capture["status"], "capturing")
        self.assertEqual(telemetry.capture["samples"], 42)
        self.assertAlmostEqual(telemetry.capture["duration_s"], 3.5)
        metrics = telemetry.as_dict()["teleop_metrics"]
        self.assertEqual(metrics["target"], 30)
        self.assertAlmostEqual(metrics["actual"], 29.8)
        self.assertEqual(metrics["capture_active"], 1)

    def test_unavailable_line_still_parses_without_capture_flip(self):
        # The backend no longer emits a plain initial invalid line, but the
        # parser contract for such lines (old logs, hand-written snapshots)
        # is unchanged: ``actual`` reads unavailable, counters stay 0, and
        # the capture slice is untouched.
        logger = Mock()
        _emit(logger, 100, _empty_metrics(), now=1000.0)
        self.assertEqual(_metrics_lines(logger), [])
        line = (
            "⏱ Teleop metrics | target=30Hz | actual=unavailable "
            "| work=unavailable | control=0/0 | capture_active=0"
        )
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(line)
        metrics = telemetry.as_dict()["teleop_metrics"]
        self.assertIsNone(metrics["actual"])
        self.assertEqual(metrics["capture_active"], 0)
        self.assertEqual(telemetry.capture["status"], "stopped")


class TeleopSummaryTests(unittest.TestCase):
    """The teleop-stop ``Teleop summary`` line: format and parser contract."""

    def test_full_sample_formats_exactly(self):
        metrics = {
            "target_hz": 60.0,
            "actual_hz": 59.5,
            "work_ms": 3.3,
            "jitter_p95_ms": 0.2,
            "overruns": 0,
            "cycle_count": 100,
            "control_completed": 100,
            "control_attempts": 100,
            "quest_receive_age_ms": 6.2,
            "ik_ms": 0.4,
            "robot_read_ms": 1.8,
            "robot_send_ms": 0.5,
            "command_path_ms": 2.9,
        }
        self.assertEqual(
            format_teleop_summary(metrics),
            "Teleop summary | actual=59.5Hz | work=3.3ms | jitter_p95=0.2ms | "
            "overruns=0 | quest_age=6.2ms | ik=0.4ms | read=1.8ms | "
            "send=0.5ms | command_path=2.9ms",
        )

    def test_partial_sample_omits_fields_without_data(self):
        self.assertEqual(
            format_teleop_summary(
                {
                    "target_hz": 30.0,
                    "actual_hz": 29.8,
                    "work_ms": None,
                    "jitter_p95_ms": None,
                    "overruns": 2,
                    "cycle_count": 50,
                    "control_completed": 50,
                    "control_attempts": 50,
                    "quest_receive_age_ms": None,
                    "ik_ms": None,
                    "robot_read_ms": None,
                    "robot_send_ms": None,
                    "command_path_ms": None,
                }
            ),
            "Teleop summary | actual=29.8Hz | overruns=2",
        )

    def test_no_valid_sample_returns_none(self):
        self.assertIsNone(format_teleop_summary(None))
        self.assertIsNone(format_teleop_summary({}))
        self.assertIsNone(format_teleop_summary(_empty_metrics()))

    def test_summary_line_is_ignored_by_the_telemetry_parser(self):
        summary = format_teleop_summary(_valid_metrics())
        self.assertTrue(summary.startswith("Teleop summary | "))
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        before = telemetry.as_dict()
        telemetry.consume(summary)
        after = telemetry.as_dict()
        # Ignored by design: no live state changes.
        self.assertEqual(after["teleop_metrics"], before["teleop_metrics"])
        self.assertEqual(after["capture"], before["capture"])
        self.assertEqual(after["loop_count"], before["loop_count"])

    def test_transition_line_still_updates_dashboard_and_capture(self):
        reset_metrics_emit_state()
        try:
            logger = Mock()
            _emit(
                logger,
                100,
                _valid_metrics(),
                now=1000.0,
                capture_active=True,
                capture_samples=42,
                capture_duration_s=3.5,
                ee_clamp_events=7,
            )
            line = _metrics_lines(logger)[0]
            telemetry = RuntimeTelemetry()
            telemetry.begin_session(recording_enabled=True)
            telemetry.consume(line)
            self.assertEqual(telemetry.capture["status"], "capturing")
            self.assertEqual(telemetry.capture["samples"], 42)
            self.assertAlmostEqual(telemetry.capture["duration_s"], 3.5)
            metrics = telemetry.as_dict()["teleop_metrics"]
            self.assertAlmostEqual(metrics["actual"], 29.8)
            self.assertEqual(metrics["capture_active"], 1)
        finally:
            reset_metrics_emit_state()


class TeleopStopSummaryExitContractTests(unittest.TestCase):
    """Source contract for the ``cli.py`` finally-path stop summary.

    A full teleop loop cannot run in this environment, so these tests
    pin the wiring structure instead: the last valid sample is retained
    from each emission-tick window, and the ``finally:`` block emits the
    display-only summary exactly once, after the capture-stop section
    and before teardown, without touching the WebXR push cadence.
    """

    @classmethod
    def _cli_source(cls):
        return (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
            encoding="utf-8"
        )

    def test_last_valid_sample_is_retained_from_emission_windows(self):
        source = self._cli_source()
        self.assertIn("last_valid_teleop_metrics = None", source)
        self.assertIn(
            "if teleop_metrics_have_samples(_take_metrics):", source
        )
        self.assertIn("last_valid_teleop_metrics = dict(_take_metrics)", source)
        # Retention sits inside the single emission-tick branch, right
        # after the window is consumed and before the log call.
        take_idx = source.index("timing_take = loop_timing.take(")
        retain_idx = source.index("last_valid_teleop_metrics = dict(_take_metrics)")
        log_idx = source.index("maybe_log_loop_timing(", take_idx)
        self.assertLess(take_idx, retain_idx)
        self.assertLess(retain_idx, log_idx)
        guard_idx = source.index("if loop_count % TIMING_INTERVAL == 0:")
        self.assertLess(guard_idx, take_idx)

    def test_finally_emits_the_summary_exactly_once_after_capture_stop(self):
        source = self._cli_source()
        # Anchor the process-exit convergence point: the ``finally:``
        # paired with the main loop's ``except KeyboardInterrupt:``.
        kb_idx = source.index("    except KeyboardInterrupt:")
        finally_idx = source.index("    finally:", kb_idx)
        guard = "if teleop_loop_started and last_valid_teleop_metrics is not None:"
        self.assertIn(guard, source)
        guard_idx = source.index(guard)
        self.assertGreater(guard_idx, finally_idx)
        capture_stop_idx = source.index("Quest capture stopped", finally_idx)
        self.assertGreater(guard_idx, capture_stop_idx)
        # Teardown starts here; the summary precedes it.
        teardown_idx = source.index(
            "# Also runs when startup was cancelled", guard_idx
        )
        self.assertGreater(teardown_idx, guard_idx)
        summary_idx = source.index(
            "format_teleop_summary(last_valid_teleop_metrics)", guard_idx
        )
        self.assertLess(summary_idx, teardown_idx)
        # Exactly one summary emission path (plus the import line, which
        # carries no call parens).
        self.assertEqual(source.count("format_teleop_summary("), 1)
        # The only other "Teleop summary" mention is the by-design-ignore
        # note in the finally comment; the literal line lives in logger.py.
        self.assertEqual(source.count("Teleop summary"), 1)

    def test_webxr_push_keeps_its_own_cadence_and_data_source(self):
        source = self._cli_source()
        # The headset push still fires from the same emission-tick window
        # and still reads the raw window, not the retained sample.
        self.assertEqual(source.count("publish_teleop_telemetry"), 1)
        self.assertIn('_telemetry_metrics = (timing_take.get("teleop_metrics")', source)
        # Loop-window contracts are untouched: one take, three notes.
        self.assertEqual(source.count("take("), 1)
        self.assertEqual(source.count(".note("), 3)


class TeleopTraceNamingTests(unittest.TestCase):
    """User-facing D1B strings now read ``Teleop Trace``.

    Internal identifiers (``TELEROBOT_D1B_DIAGNOSTICS``, ``d1b_ring``,
    ``/api/d1b/capture``, ``teleop_d1b_*`` schemas,
    ``d1bDiagnosticsEnabled``) are untouched; only the four terminal/export
    message templates changed to operator-facing wording.
    """

    def test_cli_trace_messages_say_teleop_trace_not_d1b(self):
        source = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
            encoding="utf-8"
        )
        self.assertEqual(source.count("Teleop trace saved:"), 2)
        self.assertEqual(source.count("Teleop trace export failed:"), 2)
        self.assertNotIn("D1B diagnostics saved:", source)
        self.assertNotIn("D1B diagnostics export failed:", source)
        for identifier in (
            "TELEROBOT_D1B_DIAGNOSTICS",
            "d1b_ring",
            "teleop_d1b_diagnostics",
            "get_d1b_diagnostic_snapshot",
        ):
            self.assertIn(identifier, source)

    def test_webxr_capture_errors_say_teleop_not_d1(self):
        source = (
            PROJECT_ROOT / "src" / "telerobot" / "server" / "webxr_server.py"
        ).read_text(encoding="utf-8")
        self.assertIn("Invalid teleop capture:", source)
        self.assertIn(
            "expected a teleop browser capture with a records list", source
        )
        self.assertNotIn("Invalid D1 capture:", source)
        self.assertNotIn(
            "expected a D1B browser capture with a records list", source
        )
        for identifier in (
            "TELEROBOT_D1B_DIAGNOSTICS",
            "/api/d1b/capture",
            "teleop_d1b_browser",
            "d1bDiagnosticsEnabled",
        ):
            self.assertIn(identifier, source)


class JointClampDebugCoalescingTests(unittest.TestCase):
    """E2.3: launcher debug mode coalesces the vendor joint-clamp dump.

    The vendor emits one ``logging.warning`` per ``send_action`` while
    clamps bind (header + pprint dict body across physical lines).  Debug
    mode treats each complete logical record once: one concise line on
    streak start, then at most one summary per ~5 s window.  The dict body
    is never emitted; normal-mode suppression is pinned in
    ``test_b1_joint_clamp.py``.
    """

    HEADER = "WARNING:root:Relative goal position magnitude had to be clamped to be safe."
    DICT_SINGLE = (
        "{'shoulder_pan': {'original goal_pos': 25.0, 'safe goal_pos': 12.5}}"
    )
    DICT_MULTI = [
        "{'shoulder_pan': {",
        "    'original goal_pos': 25.0,",
        "    'safe goal_pos': 12.5},",
        "}",
    ]

    def _compactor(self):
        from launcher.log_filters import NormalModeLogCompactor

        return NormalModeLogCompactor()

    def _feed_record(self, compactor, payload_lines, now):
        displayed = []
        for raw in [self.HEADER, *payload_lines]:
            displayed += compactor.feed(raw, debug_enabled=True, now_monotonic=now)
        return displayed

    def test_first_sustained_clamp_emits_one_concise_line(self):
        displayed = self._feed_record(self._compactor(), [self.DICT_SINGLE], now=1000.0)
        self.assertEqual(len(displayed), 1)
        self.assertTrue(displayed[0].startswith("⚠️ Joint clamp active | "))
        self.assertIn("shoulder_pan", displayed[0])
        # The pprint dict body never leaks into the concise line.
        self.assertNotIn("original goal_pos", displayed[0])
        self.assertNotIn("safe goal_pos", displayed[0])

    def test_repeated_per_frame_hits_do_not_spam(self):
        compactor = self._compactor()
        displayed = []
        for tick in range(10):
            displayed += self._feed_record(
                compactor, [self.DICT_SINGLE], now=1000.0 + tick * 0.033
            )
        self.assertEqual(len(displayed), 1)

    def test_summary_cadence_is_about_five_seconds(self):
        from launcher.log_filters import JOINT_CLAMP_SUMMARY_INTERVAL_S

        self.assertEqual(JOINT_CLAMP_SUMMARY_INTERVAL_S, 5.0)
        compactor = self._compactor()
        first = self._feed_record(compactor, [self.DICT_SINGLE], now=1000.0)
        self.assertEqual(len(first), 1)
        # Still inside the window: suppressed.
        suppressed = self._feed_record(compactor, [self.DICT_SINGLE], now=1004.9)
        self.assertEqual(suppressed, [])
        # Past the window: exactly one summary carrying the window count.
        summary = self._feed_record(compactor, [self.DICT_SINGLE], now=1005.1)
        self.assertEqual(len(summary), 1)
        self.assertIn("events=2/5s", summary[0])
        self.assertNotIn("original goal_pos", summary[0])

    def test_multiline_vendor_record_coalesces_without_orphans(self):
        compactor = self._compactor()
        displayed = self._feed_record(compactor, self.DICT_MULTI, now=1000.0)
        self.assertEqual(len(displayed), 1)
        # A following unrelated warning passes through with no leftover
        # dict continuation lines attached.
        trailing = compactor.feed(
            "WARNING:root:unrelated root warning {'keep': True}",
            debug_enabled=True,
            now_monotonic=1000.1,
        )
        self.assertEqual(
            trailing, ["WARNING:root:unrelated root warning {'keep': True}"]
        )

    def test_different_warnings_and_errors_still_pass_through(self):
        compactor = self._compactor()
        self._feed_record(compactor, [self.DICT_SINGLE], now=1000.0)
        warning = compactor.feed(
            "WARNING:root:Controller input lost; holding last command.",
            debug_enabled=True,
            now_monotonic=1000.1,
        )
        error = compactor.feed(
            "ERROR:root:Dataset record error: disk full",
            debug_enabled=True,
            now_monotonic=1000.2,
        )
        self.assertEqual(
            warning, ["WARNING:root:Controller input lost; holding last command."]
        )
        self.assertEqual(error, ["ERROR:root:Dataset record error: disk full"])

    def test_streak_end_emits_one_settled_summary(self):
        compactor = self._compactor()
        self._feed_record(compactor, [self.DICT_SINGLE], now=1000.0)
        self._feed_record(compactor, [self.DICT_SINGLE], now=1000.1)
        # Still within the quiet threshold: plain passthrough, no summary.
        plain = compactor.feed("INFO:root:tick", debug_enabled=True, now_monotonic=1002.0)
        self.assertEqual(plain, ["INFO:root:tick"])
        # Past the quiet threshold: one settled summary, then passthrough.
        settled = compactor.feed(
            "INFO:root:tick", debug_enabled=True, now_monotonic=1006.0
        )
        self.assertEqual(len(settled), 2)
        self.assertTrue(settled[0].startswith("⚠️ Joint clamp settled | "))
        self.assertIn("events=2 total", settled[0])
        self.assertEqual(settled[1], "INFO:root:tick")
        # The streak reset: only the passthrough remains afterwards.
        again = compactor.feed("INFO:root:tick", debug_enabled=True, now_monotonic=1007.0)
        self.assertEqual(again, ["INFO:root:tick"])

    def test_telemetry_counter_unaffected_by_debug_suppression(self):
        compactor = self._compactor()
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        displayed = []
        for tick in range(5):
            raw_lines = [self.HEADER, self.DICT_SINGLE]
            for raw in raw_lines:
                telemetry.consume(raw)
            displayed += self._feed_record(
                compactor, [self.DICT_SINGLE], now=1000.0 + tick * 0.033
            )
        # Raw pre-filter consumption still counts every clamp event...
        self.assertEqual(telemetry.as_dict()["clamp_events"], 5)
        # ...while the debug console shows exactly one coalesced line.
        self.assertEqual(len(displayed), 1)

    def test_orphan_header_without_dict_passes_through_raw(self):
        compactor = self._compactor()
        header = compactor.feed(self.HEADER, debug_enabled=True, now_monotonic=1000.0)
        self.assertEqual(header, [])
        trailing = compactor.feed(
            "WARNING:root:unrelated warning",
            debug_enabled=True,
            now_monotonic=1000.1,
        )
        # Nothing is swallowed and no partial dict can leak on its own.
        self.assertEqual(
            trailing, [self.HEADER, "WARNING:root:unrelated warning"]
        )


class EeClampVendorCoalescingTests(unittest.TestCase):
    """E2.3A: launcher debug mode coalesces the vendor EE rate-limit record.

    The vendor emits ONE single-line WARNING per frame while the EE target
    is rate-limited (``EE jump <n>m > <limit>m; rate-limited to the
    per-frame step (...)``).  Debug mode treats each record once: one
    concise line on streak start, then at most one summary per ~5 s window.
    The raw vendor line is never emitted while coalescing; normal mode
    drops the record entirely.  The removed E2.3 passive notice path must
    not emit a second summary family.
    """

    # Exact observed vendor shape, including the second sentence (console
    # soft-wrap of the same single physical line is not a second record).
    RECORD_003 = (
        "WARNING:lerobot.robots.so_follower.robot_kinematic_processor:"
        "EE jump 0.031m > 0.003m; rate-limited to the per-frame step "
        "(likely a transient tracking glitch; if it recurs every frame the "
        "commanded target is systematically out of workspace)."
    )
    RECORD_003125 = (
        "WARNING:lerobot.robots.so_follower.robot_kinematic_processor:"
        "EE jump 0.0125m > 0.003125m; rate-limited to the per-frame step "
        "(likely a transient tracking glitch; if it recurs every frame the "
        "commanded target is systematically out of workspace)."
    )
    OTHER_FROM_SAME_LOGGER = (
        "WARNING:lerobot.robots.so_follower.robot_kinematic_processor:"
        "Some other kinematic warning without the rate-limit signature."
    )

    def setUp(self):
        reset_metrics_emit_state()

    def tearDown(self):
        reset_metrics_emit_state()

    def _compactor(self):
        from launcher.log_filters import NormalModeLogCompactor

        return NormalModeLogCompactor()

    def _feed_one(self, compactor, record, now):
        return compactor.feed(record, debug_enabled=True, now_monotonic=now)

    def test_exact_observed_record_matches_reality(self):
        from launcher.log_filters import _parse_ee_jump_line

        parsed = _parse_ee_jump_line(self.RECORD_003)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed[0], 0.031, places=9)
        self.assertAlmostEqual(parsed[1], 0.003, places=9)
        parsed2 = _parse_ee_jump_line(self.RECORD_003125)
        self.assertIsNotNone(parsed2)
        self.assertAlmostEqual(parsed2[0], 0.0125, places=9)
        self.assertAlmostEqual(parsed2[1], 0.003125, places=9)
        # A different warning from the SAME logger is not a record.
        self.assertIsNone(_parse_ee_jump_line(self.OTHER_FROM_SAME_LOGGER))
        self.assertIsNone(_parse_ee_jump_line("INFO:root:tick"))

    def test_first_record_emits_one_concise_line(self):
        displayed = self._feed_one(self._compactor(), self.RECORD_003125, now=1000.0)
        self.assertEqual(len(displayed), 1)
        self.assertEqual(
            displayed[0],
            "⚠️ EE clamp active | events=1 | limit=3.125mm/tick | max_requested=12.5mm",
        )
        # The raw vendor line never leaks while coalescing.
        self.assertNotIn("EE jump", displayed[0])
        self.assertNotIn("rate-limited", displayed[0])

    def test_first_record_limit_mm_g_formatting(self):
        displayed = self._feed_one(self._compactor(), self.RECORD_003, now=1000.0)
        self.assertEqual(len(displayed), 1)
        self.assertIn("limit=3mm/tick", displayed[0])
        self.assertIn("max_requested=31mm", displayed[0])

    def test_hundred_plus_consecutive_records_stay_bounded(self):
        from launcher.log_filters import JOINT_CLAMP_SUMMARY_INTERVAL_S

        self.assertEqual(JOINT_CLAMP_SUMMARY_INTERVAL_S, 5.0)
        compactor = self._compactor()
        displayed = []
        total = 150
        step = 0.033
        for tick in range(total):
            displayed += self._feed_one(
                compactor, self.RECORD_003, now=1000.0 + tick * step
            )
        duration = (total - 1) * step
        expected = 1 + int(duration // JOINT_CLAMP_SUMMARY_INTERVAL_S)
        self.assertEqual(len(displayed), expected)
        self.assertTrue(displayed[0].startswith("⚠️ EE clamp active | "))
        self.assertIn("events=1 | ", displayed[0])

    def test_sustained_summaries_carry_window_counts_and_max(self):
        compactor = self._compactor()
        first = self._feed_one(compactor, self.RECORD_003, now=1000.0)
        self.assertEqual(len(first), 1)
        # Still inside the window: suppressed.
        suppressed = self._feed_one(compactor, self.RECORD_003, now=1004.9)
        self.assertEqual(suppressed, [])
        # Past the window: exactly one summary carrying the window count.
        summary = self._feed_one(compactor, self.RECORD_003125, now=1005.1)
        self.assertEqual(len(summary), 1)
        self.assertIn("events=2/5s", summary[0])
        self.assertIn("limit=3.125mm/tick", summary[0])
        # Window max is the larger request seen since the previous emit.
        self.assertIn("max_requested=31mm", summary[0])
        self.assertNotIn("EE jump", summary[0])

    def test_streak_end_emits_one_settled_summary(self):
        compactor = self._compactor()
        self._feed_one(compactor, self.RECORD_003, now=1000.0)
        self._feed_one(compactor, self.RECORD_003125, now=1000.1)
        # Still within the quiet threshold: plain passthrough, no summary.
        plain = compactor.feed("INFO:root:tick", debug_enabled=True, now_monotonic=1002.0)
        self.assertEqual(plain, ["INFO:root:tick"])
        # Past the quiet threshold: one settled summary, then passthrough.
        settled = compactor.feed(
            "INFO:root:tick", debug_enabled=True, now_monotonic=1006.0
        )
        self.assertEqual(len(settled), 2)
        self.assertEqual(
            settled[0], "⚠️ EE clamp settled | events=2 | max_requested=31mm"
        )
        self.assertEqual(settled[1], "INFO:root:tick")
        # The streak reset: only the passthrough remains afterwards.
        again = compactor.feed("INFO:root:tick", debug_enabled=True, now_monotonic=1007.0)
        self.assertEqual(again, ["INFO:root:tick"])

    def test_different_warning_from_same_logger_passes_through(self):
        compactor = self._compactor()
        self._feed_one(compactor, self.RECORD_003, now=1000.0)
        passthrough = compactor.feed(
            self.OTHER_FROM_SAME_LOGGER, debug_enabled=True, now_monotonic=1000.1
        )
        self.assertEqual(passthrough, [self.OTHER_FROM_SAME_LOGGER])

    def test_normal_mode_drops_vendor_record(self):
        compactor = self._compactor()
        self.assertEqual(
            compactor.feed(self.RECORD_003, debug_enabled=False, now_monotonic=1000.0),
            [],
        )
        self.assertEqual(
            compactor.feed(self.RECORD_003125, debug_enabled=False, now_monotonic=1000.1),
            [],
        )
        # An unrelated line from the same logger still passes through.
        self.assertEqual(
            compactor.feed(
                self.OTHER_FROM_SAME_LOGGER, debug_enabled=False, now_monotonic=1000.2
            ),
            [self.OTHER_FROM_SAME_LOGGER],
        )

    def test_no_duplicate_passive_summary_source(self):
        import telerobot.logger as backend_logger

        self.assertFalse(hasattr(backend_logger, "maybe_log_ee_clamp_notice"))
        self.assertFalse(hasattr(backend_logger, "reset_ee_clamp_notice_state"))
        self.assertFalse(hasattr(backend_logger, "EE_CLAMP_NOTICE_INTERVAL_S"))
        self.assertFalse(hasattr(backend_logger, "_ee_clamp_detail_pair"))
        import inspect

        self.assertNotIn(
            "ee_clamp_detail",
            inspect.signature(backend_logger.maybe_log_loop_timing).parameters,
        )
        logger_source = (
            (PROJECT_ROOT / "src" / "telerobot" / "logger.py").read_text(encoding="utf-8")
        )
        self.assertNotIn("maybe_log_ee_clamp_notice", logger_source)
        self.assertNotIn("EE clamp active", logger_source)
        cli_source = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("_ee_clamp_notice_detail", cli_source)
        self.assertNotIn("ee_clamp_detail", cli_source)
        # The loop path keeps exactly one EE summary family: the metrics
        # counter field.  No passive notice line is emitted alongside it.
        reset_metrics_emit_state()
        logger = Mock()
        _emit(logger, 100, _valid_metrics(), now=1000.0, ee_clamp_events=7)
        notices = [
            call.args[0]
            for call in logger.info.call_args_list
            if "EE clamp" in call.args[0]
        ]
        self.assertEqual(notices, [])
        self.assertIn("ee_clamp_events=7", _metrics_lines(logger)[0])

    def test_telemetry_and_metrics_counters_unaffected(self):
        compactor = self._compactor()
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        header = (
            "WARNING:root:Relative goal position magnitude had to be clamped "
            "to be safe."
        )
        displayed = []
        for tick in range(5):
            telemetry.consume(header)
            displayed += compactor.feed(
                header, debug_enabled=True, now_monotonic=1000.0 + tick * 0.033
            )
            displayed += compactor.feed(
                "{'shoulder_pan': {'original goal_pos': 25.0, 'safe goal_pos': 12.5}}",
                debug_enabled=True,
                now_monotonic=1000.0 + tick * 0.033,
            )
            # The EE vendor record touches no telemetry counter.
            telemetry.consume(self.RECORD_003)
        self.assertEqual(telemetry.as_dict()["clamp_events"], 5)
        joint_lines = [line for line in displayed if "Joint clamp" in line]
        self.assertEqual(len(joint_lines), 1)
        # The metrics line still carries the controller EE counter field.
        reset_metrics_emit_state()
        logger = Mock()
        _emit(logger, 100, _valid_metrics(), now=2000.0, ee_clamp_events=7)
        self.assertIn("ee_clamp_events=7", _metrics_lines(logger)[0])


class RuntimeControlsDedupTests(unittest.TestCase):
    """E2.3: runtime-controls lines carry clamp state and dedup repeats."""

    @classmethod
    def setUpClass(cls):
        cached = sys.modules.get("telerobot.cli")
        wanted = (
            "_runtime_controls_signature",
            "_format_runtime_clamp_suffix",
            "_should_emit_runtime_controls",
            "reset_runtime_controls_log_state",
        )
        if cached is not None and all(hasattr(cached, name) for name in wanted):
            for name in wanted:
                setattr(cls, name, staticmethod(getattr(cached, name)))
            return
        registry = _processor_step_registry()
        if registry is not None:
            try:
                table = registry._registry
            except Exception:
                table = None
            if table is not None and (
                "telerobot.controller.vr_processor" not in sys.modules
                and _VR_PROCESSOR_STEP_NAME in table
            ):
                try:
                    del table[_VR_PROCESSOR_STEP_NAME]
                except Exception:
                    pass
        for name in _IMPORT_SURFACE:
            _safe_stub_if_missing(name)
        from telerobot.cli import (  # noqa: E402
            _format_runtime_clamp_suffix,
            _runtime_controls_signature,
            _should_emit_runtime_controls,
            reset_runtime_controls_log_state,
        )

        cls._runtime_controls_signature = staticmethod(_runtime_controls_signature)
        cls._format_runtime_clamp_suffix = staticmethod(_format_runtime_clamp_suffix)
        cls._should_emit_runtime_controls = staticmethod(_should_emit_runtime_controls)
        cls.reset_runtime_controls_log_state = staticmethod(
            reset_runtime_controls_log_state
        )

    def setUp(self):
        self.reset_runtime_controls_log_state()

    def tearDown(self):
        self.reset_runtime_controls_log_state()

    def _signature(self, settings, **overrides):
        values = {
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "wrist_roll_speed_mode": "Normal",
        }
        values.update(overrides)
        return self._runtime_controls_signature(settings=settings, **values)

    def test_identical_updates_are_deduplicated(self):
        settings = {
            "joint_movement_clamp": "Medium",
            "end_effector_movement_clamp": "High",
        }
        signature = self._signature(settings)
        self.assertTrue(self._should_emit_runtime_controls("desktop", signature))
        self.assertFalse(self._should_emit_runtime_controls("desktop", signature))
        # Desktop and VR channels dedup independently.
        self.assertTrue(self._should_emit_runtime_controls("vr", signature))
        self.assertFalse(self._should_emit_runtime_controls("vr", signature))

    def test_clamp_only_change_is_distinguishable(self):
        baseline = {
            "joint_movement_clamp": "Medium",
            "end_effector_movement_clamp": "High",
        }
        changed = {
            "joint_movement_clamp": "Off",
            "end_effector_movement_clamp": "High",
        }
        self.assertTrue(
            self._should_emit_runtime_controls("desktop", self._signature(baseline))
        )
        # A clamp-only change is a new signature, so it still logs once...
        self.assertTrue(
            self._should_emit_runtime_controls("desktop", self._signature(changed))
        )
        # ...and an exact repeat of it is then suppressed.
        self.assertFalse(
            self._should_emit_runtime_controls("desktop", self._signature(changed))
        )

    def test_changed_controls_still_log(self):
        settings = {"joint_movement_clamp": "Medium"}
        self.assertTrue(
            self._should_emit_runtime_controls("desktop", self._signature(settings))
        )
        self.assertTrue(
            self._should_emit_runtime_controls(
                "desktop", self._signature(settings, motion_smoothing="Precise")
            )
        )

    def test_suffix_includes_clamp_state(self):
        suffix = self._format_runtime_clamp_suffix(
            {
                "joint_movement_clamp": "Medium",
                "end_effector_movement_clamp": "High",
            },
            None,
        )
        self.assertIn("joint_clamp=Medium", suffix)
        self.assertIn("ee_clamp=High", suffix)
        custom = self._format_runtime_clamp_suffix(
            {
                "joint_movement_clamp": "Custom",
                "joint_movement_clamp_custom_deg": 7.5,
                "end_effector_movement_clamp": "Custom",
                "end_effector_movement_clamp_custom_cm": 2.5,
            },
            None,
        )
        self.assertIn("joint_clamp=Custom(7.5deg)", custom)
        self.assertIn("ee_clamp=Custom(2.5cm)", custom)

    def test_emitters_carry_clamp_info_and_dedup(self):
        cli_source = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
            encoding="utf-8"
        )
        # Both emitters keep their lines, now with clamp state appended.
        self.assertIn("⚙️ Runtime controls updated:", cli_source)
        self.assertIn("⚙️ VR runtime controls updated:", cli_source)
        self.assertIn("_format_runtime_clamp_suffix(runtime_settings, cfg)", cli_source)
        self.assertIn(
            "_format_runtime_clamp_suffix(runtime_for_apply, cfg)", cli_source
        )
        self.assertIn('_should_emit_runtime_controls("desktop",', cli_source)
        self.assertIn('_should_emit_runtime_controls("vr",', cli_source)

    def test_failure_and_warning_paths_unchanged(self):
        cli_source = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
            encoding="utf-8"
        )
        # Failures/warnings never route through the dedup predicate.
        self.assertIn("Ignored invalid live clamp settings", cli_source)
        self.assertIn("Failed to sync VR runtime settings file", cli_source)


if __name__ == "__main__":
    unittest.main()

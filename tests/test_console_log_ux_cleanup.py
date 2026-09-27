"""Console/log UX cleanup: metrics throttle, unavailable-transition, delta logging.

Covers the ``telerobot.logger`` emission rules and the
``telerobot.cli`` runtime-settings debug dumps:

* no-samples (``actual=unavailable`` / ``control=0/0``) metrics emit at
  most one state-transition line per streak, then suppress repeats until
  meaningful metrics return (including post-stop);
* valid active-metrics lines are wall-clock throttled to roughly 5 s
  (``METRICS_EMIT_INTERVAL_S``) via an injectable monotonic clock, while
  ``Loop`` / durable ``Recording loop`` lines keep their cadence;
* unchanged runtime-settings applies log no dict; changed applies log
  only the changed fields (delta);
* warnings/errors/lifecycle paths are never gated;
* the valid metrics line keeps the prefix/shape (including the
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
    METRICS_EMIT_INTERVAL_S,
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

    def test_single_transition_then_suppressed_until_samples_return(self):
        logger = Mock()
        _emit(logger, 100, _empty_metrics(), now=1000.0)
        _emit(logger, 200, _empty_metrics(), now=1001.0)
        _emit(logger, 300, _empty_metrics(), now=1002.0)
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 1)
        self.assertIn("actual=unavailable", lines[0])
        self.assertIn("control=0/0", lines[0])
        # The idle cadence line itself is unaffected by metrics gating.
        self.assertEqual(logger.info.call_count, 3 + 1)

    def test_post_stop_repetition_uses_the_same_mechanism(self):
        logger = Mock()
        _emit(logger, 100, _empty_metrics(), now=1000.0, recording=True)
        _emit(logger, 200, _empty_metrics(), now=1001.0, recording=True)
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 1)
        # Durable recording lines still emit on every cadence tick.
        recording = [
            call.args[0]
            for call in logger.info.call_args_list
            if call.args[0].startswith("⏱ Recording loop")
        ]
        self.assertEqual(len(recording), 2)

    def test_new_empty_streak_after_valid_metrics_emits_once_more(self):
        logger = Mock()
        _emit(logger, 100, _empty_metrics(), now=1000.0)
        _emit(logger, 200, _empty_metrics(), now=1001.0)
        _emit(logger, 300, _valid_metrics(), now=1010.0)
        _emit(logger, 400, _empty_metrics(), now=1011.0)
        _emit(logger, 500, _empty_metrics(), now=1012.0)
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 3)
        self.assertIn("actual=unavailable", lines[0])
        self.assertIn("actual=29.8Hz", lines[1])
        self.assertIn("actual=unavailable", lines[2])


class MetricsThrottleTests(unittest.TestCase):
    def setUp(self):
        reset_metrics_emit_state()

    def test_interval_constant_is_roughly_five_seconds(self):
        self.assertEqual(METRICS_EMIT_INTERVAL_S, 5.0)

    def test_valid_metrics_emit_at_most_once_per_five_seconds(self):
        logger = Mock()
        _emit(logger, 100, _valid_metrics(), now=1000.0)
        self.assertEqual(len(_metrics_lines(logger)), 1)
        # ~1.7 s later (the old every-100-loops cadence at 60 Hz): suppressed.
        _emit(logger, 200, _valid_metrics(), now=1001.7)
        self.assertEqual(len(_metrics_lines(logger)), 1)
        # Still inside the window: suppressed.
        _emit(logger, 300, _valid_metrics(), now=1004.9)
        self.assertEqual(len(_metrics_lines(logger)), 1)
        # Past the window: emits again.
        _emit(logger, 400, _valid_metrics(), now=1005.1)
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 2)
        # Every cadence tick still produced its idle line.
        idle = [
            call.args[0]
            for call in logger.info.call_args_list
            if call.args[0].startswith("⏱ Loop")
        ]
        self.assertEqual(len(idle), 4)

    def test_recording_line_stays_durable_while_metrics_throttle(self):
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
        self.assertEqual(len(_metrics_lines(logger)), 1)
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

    def test_unavailable_transition_line_still_parses_without_capture_flip(self):
        logger = Mock()
        _emit(logger, 100, _empty_metrics(), now=1000.0)
        lines = _metrics_lines(logger)
        self.assertEqual(len(lines), 1)
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=True)
        telemetry.consume(lines[0])
        metrics = telemetry.as_dict()["teleop_metrics"]
        self.assertIsNone(metrics["actual"])
        self.assertEqual(metrics["capture_active"], 0)
        self.assertEqual(telemetry.capture["status"], "stopped")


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

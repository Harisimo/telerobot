import logging
import os
import time
from collections import deque

TIMING_INTERVAL = 100  # Log detailed timing every N loops

# Wall-clock throttle for the coalesced ``⏱ Teleop metrics`` health line.
# The ``⏱ Loop`` / ``⏱ Recording loop`` cadence lines keep their existing
# every-100-loops semantics (recording lines are durable history); only the
# metrics line is time-gated so an active 60 Hz loop emits roughly every 5 s
# instead of every ~1.7 s.
METRICS_EMIT_INTERVAL_S = 5.0

# Emission state for the metrics line.  ``_last_metrics_emit_monotonic`` is
# the last wall-clock emission of a *valid* (has-samples) metrics line;
# ``_metrics_unavailable_emitted`` records whether the single
# state-transition line for the current no-samples streak was already
# emitted.  Both are reset by ``reset_metrics_emit_state`` (test hook) and
# whenever a valid line is emitted.
_last_metrics_emit_monotonic: float | None = None
_metrics_unavailable_emitted = False

def reset_metrics_emit_state() -> None:
    """Reset the metrics-line emission state (test hook).

    Production never calls this; it exists so deterministic tests can
    isolate throttle/transition assertions from process-wide state.
    """
    global _last_metrics_emit_monotonic, _metrics_unavailable_emitted
    _last_metrics_emit_monotonic = None
    _metrics_unavailable_emitted = False


def teleop_metrics_have_samples(metrics: dict | None) -> bool:
    """Return True when a metrics dict carries meaningful control samples.

    A window with no completed-control samples reports ``actual_hz`` None
    (rendered ``actual=unavailable``) with ``control=0/0``.  Such windows
    occur pre-teleop and post-stop; they carry no information beyond the
    state transition itself.
    """
    if not isinstance(metrics, dict):
        return False
    if metrics.get("actual_hz") is not None:
        return True
    for key in ("control_completed", "cycle_count"):
        value = metrics.get(key)
        if isinstance(value, int) and value > 0:
            return True
    return False


def get_logger() -> logging.Logger:
    logger = logging.getLogger("telerobot.cli")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        # INFO remains the normal lifecycle verbosity.  The existing
        # TELEROBOT_DEBUG switch promotes this same logger to DEBUG so
        # diagnostic messages can be retained without polluting normal runs.
        logger.setLevel(
            logging.DEBUG if os.getenv("TELEROBOT_DEBUG", "0") == "1" else logging.INFO
        )
        logger.propagate = False
    return logger


def log_message(logger: logging.Logger, message: str) -> None:
    logger.info(message)


def _p95(values: list[float]) -> float | None:
    """Return an interpolated 95th percentile for a small bounded sample."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * 0.95
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


class LoopTimingWindow:
    """Rolling accumulation of teleop-loop timing samples.

    ``maybe_log_loop_timing`` stays stateless; the teleop loop owns one
    instance of this class, calls ``begin`` at each iteration start,
    ``take`` at each emission, and ``reset`` whenever recording starts or
    stops so an emitted average never mixes recording and idle iterations.
    """

    def __init__(self, *, target_hz: float = 30.0, telemetry_enabled: bool = False) -> None:
        self.target_hz = float(target_hz)
        self.telemetry_enabled = bool(telemetry_enabled)
        self.prev_t0: float | None = None
        self._current_t0: float | None = None
        self._last_completed_control_t0: float | None = None
        self.n_periods = 0
        self.sum_periods = 0.0
        self.n_work = 0
        self.sum_work = 0.0
        self.n_control = 0
        self.sum_control = 0.0
        self.n_record = 0
        self.sum_record = 0.0
        self.n_camera = 0
        self.sum_camera = 0.0
        self.control_attempts = 0
        self.control_completions = 0
        self.period_samples: deque[float] = deque(maxlen=100)
        self.work_samples: deque[float] = deque(maxlen=100)
        self.control_samples: deque[float] = deque(maxlen=100)
        self.record_samples: deque[float] = deque(maxlen=100)
        self.camera_samples: deque[float] = deque(maxlen=100)
        self.quest_age_samples: deque[float] = deque(maxlen=100)
        self.ik_samples: deque[float] = deque(maxlen=100)
        self.robot_read_samples: deque[float] = deque(maxlen=100)
        self.robot_send_samples: deque[float] = deque(maxlen=100)
        self.command_path_samples: deque[float] = deque(maxlen=100)
        self.control_period_samples: deque[float] = deque(maxlen=100)
        self.control_work_samples: deque[float] = deque(maxlen=100)
        self.input_stats: dict[str, int] = {}

    def reset(self) -> None:
        """Discard all samples; the next iteration starts a fresh window."""
        self.prev_t0 = None
        self._current_t0 = None
        self._last_completed_control_t0 = None
        self.n_periods = 0
        self.sum_periods = 0.0
        self.n_work = 0
        self.sum_work = 0.0
        self.n_control = 0
        self.sum_control = 0.0
        self.n_record = 0
        self.sum_record = 0.0
        self.n_camera = 0
        self.sum_camera = 0.0
        self.control_attempts = 0
        self.control_completions = 0
        for samples in (
            self.period_samples,
            self.work_samples,
            self.control_samples,
            self.record_samples,
            self.camera_samples,
            self.quest_age_samples,
            self.ik_samples,
            self.robot_read_samples,
            self.robot_send_samples,
            self.command_path_samples,
            self.control_period_samples,
            self.control_work_samples,
        ):
            samples.clear()
        self.input_stats = {}

    def begin(self, t0: float) -> None:
        """Accumulate the start-to-start period and remember this ``t0``.

        The first iteration after a reset has no previous ``t0``, so it
        contributes a period sample of nothing but never a stale pre-reset
        period.
        """
        self._current_t0 = t0
        if self.prev_t0 is not None:
            self.n_periods += 1
            period = t0 - self.prev_t0
            self.sum_periods += period
            self.period_samples.append(period)
        self.prev_t0 = t0

    def note(
        self,
        *,
        work_s: float,
        control_s: float | None = None,
        record_s: float | None = None,
        camera_s: float | None = None,
        quest_age_s: float | None = None,
        ik_s: float | None = None,
        robot_read_s: float | None = None,
        robot_send_s: float | None = None,
        command_path_s: float | None = None,
        input_stats: dict[str, int] | None = None,
        control_attempted: bool = True,
        control_completed: bool = True,
    ) -> None:
        """Accumulate this iteration's work and per-stage durations (seconds)."""
        self.n_work += 1
        self.sum_work += work_s
        self.work_samples.append(work_s)
        if control_attempted:
            self.control_attempts += 1
        if control_completed:
            self.control_completions += 1
            if self._current_t0 is not None:
                if self._last_completed_control_t0 is not None:
                    self.control_period_samples.append(
                        self._current_t0 - self._last_completed_control_t0
                    )
                self._last_completed_control_t0 = self._current_t0
            self.control_work_samples.append(work_s)
        if control_s is not None:
            self.control_samples.append(control_s)
        if record_s is not None:
            self.record_samples.append(record_s)
        if camera_s is not None:
            self.camera_samples.append(camera_s)
        if quest_age_s is not None:
            self.quest_age_samples.append(quest_age_s)
        if ik_s is not None:
            self.ik_samples.append(ik_s)
        if robot_read_s is not None:
            self.robot_read_samples.append(robot_read_s)
        if robot_send_s is not None:
            self.robot_send_samples.append(robot_send_s)
        if command_path_s is not None:
            self.command_path_samples.append(command_path_s)
        if input_stats is not None:
            self.input_stats = dict(input_stats)
        for count_attr, sum_attr, value in (
            ("n_control", "sum_control", control_s),
            ("n_record", "sum_record", record_s),
            ("n_camera", "sum_camera", camera_s),
        ):
            if value is not None:
                setattr(self, count_attr, getattr(self, count_attr) + 1)
                setattr(self, sum_attr, getattr(self, sum_attr) + value)

    def take(
        self,
        *,
        work_s: float,
        control_s: float | None = None,
        record_s: float | None = None,
        camera_s: float | None = None,
        quest_age_s: float | None = None,
        ik_s: float | None = None,
        robot_read_s: float | None = None,
        robot_send_s: float | None = None,
        command_path_s: float | None = None,
        input_stats: dict[str, int] | None = None,
        control_attempted: bool = True,
        control_completed: bool = True,
    ) -> dict:
        """Accumulate the current iteration and return window averages.

        The returned dict is splatted directly into
        ``maybe_log_loop_timing``.  Averaged samples are cleared for the
        next window; ``prev_t0`` is kept because loop cadence continues to
        be measured start-to-start across emissions.
        """
        self.note(
            work_s=work_s,
            control_s=control_s,
            record_s=record_s,
            camera_s=camera_s,
            quest_age_s=quest_age_s,
            ik_s=ik_s,
            robot_read_s=robot_read_s,
            robot_send_s=robot_send_s,
            command_path_s=command_path_s,
            input_stats=input_stats,
            control_attempted=control_attempted,
            control_completed=control_completed,
        )
        # The performance panel presents these fields as one control-session
        # window.  Use the same completed-control sample set for work,
        # cadence, jitter, and overruns.  ``work_samples`` includes idle,
        # no-fresh-input, and reset-transition iterations, so averaging it
        # here could pair a control-only cadence with unrelated work time.
        period_samples = list(self.control_period_samples)
        completed_work_samples = list(self.control_work_samples)
        target_period = 1.0 / self.target_hz if self.target_hz > 0 else None
        telemetry = None
        if self.telemetry_enabled:
            jitter_samples = (
                [abs(period - target_period) for period in period_samples]
                if target_period is not None
                else []
            )

            def average(samples: deque[float]) -> float | None:
                return sum(samples) / len(samples) if samples else None

            telemetry = {
                "target_hz": self.target_hz if self.target_hz > 0 else None,
                "actual_hz": (1.0 / (sum(period_samples) / len(period_samples))
                               if period_samples and sum(period_samples) > 0 else None),
                "work_ms": (sum(completed_work_samples) / len(completed_work_samples) * 1000
                             if completed_work_samples else None),
                "jitter_p95_ms": (_p95(jitter_samples) * 1000
                                  if jitter_samples else None),
                "overruns": (
                    sum(1 for work in completed_work_samples if target_period is not None and work > target_period)
                    if target_period is not None else None
                ),
                "cycle_count": self.control_completions,
                "control_completed": self.control_completions,
                "control_attempts": self.control_attempts,
                "control_failures": max(0, self.control_attempts - self.control_completions),
                "quest_receive_age_ms": (self.quest_age_samples[-1] * 1000
                                          if self.quest_age_samples else None),
                "ik_ms": (average(self.ik_samples) * 1000 if self.ik_samples else None),
                "robot_read_ms": (average(self.robot_read_samples) * 1000
                                   if self.robot_read_samples else None),
                "robot_send_ms": (average(self.robot_send_samples) * 1000
                                   if self.robot_send_samples else None),
                "command_path_ms": (average(self.command_path_samples) * 1000
                                     if self.command_path_samples else None),
                "input_stats": dict(self.input_stats),
            }
        averages = {
            "avg_period_s": (
                self.sum_periods / self.n_periods if self.n_periods else None
            ),
            "avg_work_s": self.sum_work / self.n_work if self.n_work else None,
            "avg_control_s": (
                self.sum_control / self.n_control if self.n_control else None
            ),
            "avg_record_s": (
                self.sum_record / self.n_record if self.n_record else None
            ),
            "avg_camera_s": (
                self.sum_camera / self.n_camera if self.n_camera else None
            ),
            "teleop_metrics": telemetry,
        }
        prev_t0 = self.prev_t0
        last_completed_control_t0 = self._last_completed_control_t0
        self.reset()
        self.prev_t0 = prev_t0
        self._last_completed_control_t0 = last_completed_control_t0
        return averages


def _camera_content_rates(
    camera_stats: dict | None,
    manual_camera_names: set | None,
) -> list[tuple[str, float]]:
    """Return (name, FPS) for cameras with a distinct-content rate estimate.

    ``reader_fps`` is calculated only from exact distinct images; fallback
    content timing uses the same comparison.  An explicitly measured zero is
    surfaced as 0.0 FPS: no pixel change was detected in the window, which is
    a truthful visual-change reading and must never be read as the camera
    delivery/source rate.
    """
    rates = []
    for name, stat in (camera_stats or {}).items():
        reader_fps = stat.get("reader_fps")
        interval = stat.get("interval_ema")
        if reader_fps is not None:
            content_fps = float(reader_fps)
        elif (
            interval
            and interval > 0
            and name not in (manual_camera_names or set())
        ):
            content_fps = 1.0 / interval
        else:
            content_fps = None
        if content_fps is not None:
            rates.append((name, content_fps))
    return rates


def _log_teleop_metrics(
    logger: logging.Logger,
    metrics: dict | None,
    *,
    capture_active: bool,
    capture_samples: int,
    capture_duration_s: float | None,
    ee_clamp_events: int | None = None,
    now_monotonic: float | None = None,
) -> None:
    """Emit one coalesced metrics line for both idle and recording windows.

    Emission rules (console/log UX cleanup):

    * No samples (``actual=unavailable`` / ``control=0/0``): emit at most
      one state-transition line per no-samples streak, then suppress
      repeats until meaningful metrics return.  The transition line keeps
      the standard prefix/shape so ``launcher/runtime_telemetry.py``
      parsing is unaffected.
    * Valid metrics: emit at most once per ``METRICS_EMIT_INTERVAL_S``
      wall-clock seconds (default 5 s), not on every 100-loop cadence
      tick.  ``now_monotonic`` injects the clock deterministically for
      tests; production defaults to ``time.monotonic()``.
    * Errors/warnings are never gated here; lifecycle lines are untouched.
    """
    if not metrics:
        return
    global _last_metrics_emit_monotonic, _metrics_unavailable_emitted
    now = now_monotonic if now_monotonic is not None else time.monotonic()
    if not teleop_metrics_have_samples(metrics):
        if _metrics_unavailable_emitted:
            return
        _metrics_unavailable_emitted = True
    else:
        _metrics_unavailable_emitted = False
        if (
            _last_metrics_emit_monotonic is not None
            and (now - _last_metrics_emit_monotonic) < METRICS_EMIT_INTERVAL_S
        ):
            return
        _last_metrics_emit_monotonic = now

    def fmt(name: str, suffix: str = "") -> str:
        value = metrics.get(name)
        return f"{value:.1f}{suffix}" if isinstance(value, (int, float)) else "unavailable"

    overruns = metrics.get("overruns")
    cycles = metrics.get("cycle_count")
    overrun_text = (
        f"{overruns}/{cycles}" if isinstance(overruns, int) and isinstance(cycles, int) else "unavailable"
    )
    input_stats = metrics.get("input_stats") or {}
    control_attempts = metrics.get("control_attempts")
    control_completions = metrics.get("control_completed", metrics.get("cycle_count"))
    logger.info(
        "⏱ Teleop metrics | "
        f"target={fmt('target_hz', 'Hz')} | actual={fmt('actual_hz', 'Hz')} | "
        f"work={fmt('work_ms', 'ms')} | jitter_p95={fmt('jitter_p95_ms', 'ms')} | "
        f"overruns={overrun_text} | receive_age={fmt('quest_receive_age_ms', 'ms')} | "
        f"ik={fmt('ik_ms', 'ms')} | read={fmt('robot_read_ms', 'ms')} | "
        f"send={fmt('robot_send_ms', 'ms')} | command_path={fmt('command_path_ms', 'ms')} | "
        f"control={control_completions}/{control_attempts} | "
        f"duplicate_or_stale={input_stats.get('duplicate_or_stale', 0)} | "
        f"skipped={input_stats.get('skipped', 0)} | no_fresh={input_stats.get('no_fresh', 0)}"
        + (f" | ee_clamp_events={int(ee_clamp_events)}" if ee_clamp_events is not None else "")
        + (
            f" | capture_active={1 if capture_active else 0}"
            f" | capture_samples={int(capture_samples)}"
            f" | capture_duration={capture_duration_s:.1f}s"
            if capture_active and capture_duration_s is not None
            else f" | capture_active={1 if capture_active else 0}"
        )
    )


def maybe_log_loop_timing(
    logger: logging.Logger,
    loop_count: int,
    t0: float,
    t_control: float | None,
    t_rerun: float | None,
    t_camera: float,
    camera_stats: dict | None = None,
    manual_camera_names: set | None = None,
    t_dataset: float | None = None,
    *,
    avg_period_s: float | None = None,
    avg_work_s: float | None = None,
    avg_control_s: float | None = None,
    avg_record_s: float | None = None,
    avg_camera_s: float | None = None,
    recording: bool = False,
    dataset_sampled_rates: dict | None = None,
    camera_delivery_stats: dict | None = None,
    teleop_metrics: dict | None = None,
    capture_active: bool = False,
    capture_samples: int = 0,
    capture_duration_s: float | None = None,
    ee_clamp_events: int | None = None,
    now_monotonic: float | None = None,
) -> None:
    if loop_count % TIMING_INTERVAL != 0:
        return

    debug_logs = os.getenv("TELEROBOT_DEBUG", "0") == "1"
    if recording:
        # Recording keeps the same 1-per-100-loops cadence but replaces the
        # coalesced status line with a retained, fully attributed line: the
        # window averages come from recording-period iterations only, and the
        # stage segments are deliberately not TELEROBOT_DEBUG-gated.  Each
        # camera segment names exactly what it measures: the bridge's sensor
        # callback rate, the MJPEG transport arrival rate, the fixed dataset
        # sampling rate, and the content-dependent visual-change rate.
        parts = []
        if avg_period_s:
            parts.append(f"robot {1.0 / avg_period_s:.1f} Hz")
        if avg_work_s is not None:
            parts.append(f"work {avg_work_s * 1000:.1f} ms")
        if avg_control_s is not None:
            parts.append(f"robot/control {avg_control_s * 1000:.1f} ms")
        if avg_record_s is not None:
            parts.append(f"recording {avg_record_s * 1000:.1f} ms")
        if avg_camera_s is not None:
            parts.append(f"camera/WebXR {avg_camera_s * 1000:.1f} ms")
        delivery_parts = []
        transport_parts = []
        for name, stats in (camera_delivery_stats or {}).items():
            if not isinstance(stats, dict):
                continue
            delivered = stats.get("delivered_fps")
            transport = stats.get("transport_fps")
            if delivered is not None:
                delivery_parts.append(f"{name} {float(delivered):.1f} FPS")
            if transport is not None:
                transport_parts.append(f"{name} {float(transport):.1f} FPS")
        if delivery_parts:
            parts.append("Camera delivery: " + ", ".join(delivery_parts))
        if transport_parts:
            parts.append("Bridge transport: " + ", ".join(transport_parts))
        if dataset_sampled_rates:
            parts.append(
                "Dataset sampling: "
                + ", ".join(
                    f"{name} {fps:.1f} FPS"
                    for name, fps in dataset_sampled_rates.items()
                )
            )
        visual_rates = _camera_content_rates(camera_stats, manual_camera_names)
        if visual_rates:
            parts.append(
                "Cameras: "
                + ", ".join(f"{name} {fps:.1f} FPS" for name, fps in visual_rates)
            )
        logger.info(f"⏱ Recording loop {loop_count} | " + " | ".join(parts))
        # Keep emitting the machine-readable line.  The supervisor consumes
        # it before applying normal-log presentation filtering, so the
        # desktop performance panel remains live without terminal spam.
        # The metrics line itself is wall-clock throttled (~5 s) with
        # no-samples repeats suppressed; the recording line above stays
        # durable at every 100-loop tick.
        _log_teleop_metrics(
            logger,
            teleop_metrics,
            capture_active=capture_active,
            capture_samples=capture_samples,
            capture_duration_s=capture_duration_s,
            ee_clamp_events=ee_clamp_events,
            now_monotonic=now_monotonic,
        )
        # E2.3A: the only console summary for EE rate-limit events is the
        # launcher vendor-record coalescer (``launcher/log_filters.py``);
        # the metrics line above keeps ``ee_clamp_events=N`` and no second
        # passive notice is emitted here.
        return

    parts = []

    if debug_logs:
        total = time.perf_counter() - t0
        if t_control is not None:
            parts.append(f"control+IK: {(t_control - t0) * 1000:.1f}ms")
        if t_rerun is not None and t_control is not None:
            parts.append(f"rerun: {(t_rerun - t_control) * 1000:.1f}ms")

        if t_dataset is not None:
            dataset_start = t_rerun or t_control or t0
            parts.append(f"recording: {(t_dataset - dataset_start) * 1000:.1f}ms")

        camera_start = t_dataset or t_rerun or t_control or t0
        parts.append(f"frame update: {(t_camera - camera_start) * 1000:.1f}ms")

    # This segment is explicitly the rate of distinct pixel content, never a
    # camera delivery/source rate: an unmoving scene legitimately reads low.
    summaries = [
        f"{name} {fps:.1f} FPS"
        for name, fps in _camera_content_rates(camera_stats, manual_camera_names)
    ]
    if summaries:
        parts.append("cameras: " + ", ".join(summaries))

    if debug_logs:
        parts.append(f"total: {total * 1000:.1f}ms")

    if avg_period_s:
        # Real loop cadence: the window average of start-to-start periods,
        # replacing the old work-rate ``loop fps:`` suffix (1/time-since-t0
        # measured before the final sleep is not the loop rate).
        parts.append(f"robot: {1.0 / avg_period_s:.1f} Hz")
    logger.info(f"⏱ Loop {loop_count} | " + " | ".join(parts))

    # RuntimeTelemetry consumes this line before the supervisor's normal-log
    # filter.  Technical/debug mode therefore keeps the detailed dump while
    # normal presentation can hide it without losing live dashboard state.
    # The metrics line itself is wall-clock throttled (~5 s) with
    # no-samples repeats suppressed; the idle line above keeps its
    # 100-loop cadence.
    _log_teleop_metrics(
        logger,
        teleop_metrics,
        capture_active=capture_active,
        capture_samples=capture_samples,
        capture_duration_s=capture_duration_s,
        ee_clamp_events=ee_clamp_events,
        now_monotonic=now_monotonic,
    )
    # E2.3A: no passive EE notice here either (see the recording branch
    # above); the launcher coalescer is the single console summary source.

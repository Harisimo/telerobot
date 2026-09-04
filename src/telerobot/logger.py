import logging
import os
import time

TIMING_INTERVAL = 100  # Log detailed timing every N loops


def get_logger() -> logging.Logger:
    logger = logging.getLogger("telerobot.cli")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def log_message(logger: logging.Logger, message: str) -> None:
    logger.info(message)


class LoopTimingWindow:
    """Rolling accumulation of teleop-loop timing samples.

    ``maybe_log_loop_timing`` stays stateless; the teleop loop owns one
    instance of this class, calls ``begin`` at each iteration start,
    ``take`` at each emission, and ``reset`` whenever recording starts or
    stops so an emitted average never mixes recording and idle iterations.
    """

    def __init__(self) -> None:
        self.prev_t0: float | None = None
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

    def reset(self) -> None:
        """Discard all samples; the next iteration starts a fresh window."""
        self.prev_t0 = None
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

    def begin(self, t0: float) -> None:
        """Accumulate the start-to-start period and remember this ``t0``.

        The first iteration after a reset has no previous ``t0``, so it
        contributes a period sample of nothing but never a stale pre-reset
        period.
        """
        if self.prev_t0 is not None:
            self.n_periods += 1
            self.sum_periods += t0 - self.prev_t0
        self.prev_t0 = t0

    def note(
        self,
        *,
        work_s: float,
        control_s: float | None = None,
        record_s: float | None = None,
        camera_s: float | None = None,
    ) -> None:
        """Accumulate this iteration's work and per-stage durations (seconds)."""
        self.n_work += 1
        self.sum_work += work_s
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
        )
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
        }
        prev_t0 = self.prev_t0
        self.reset()
        self.prev_t0 = prev_t0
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
) -> None:
    if loop_count % TIMING_INTERVAL != 0:
        return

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
                "Visual changes: "
                + ", ".join(f"{name} {fps:.1f} FPS" for name, fps in visual_rates)
            )
        logger.info(f"⏱ Recording loop {loop_count} | " + " | ".join(parts))
        return

    debug_logs = os.getenv("TELEROBOT_DEBUG", "0") == "1"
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
        parts.append("visual changes: " + ", ".join(summaries))

    if debug_logs:
        parts.append(f"total: {total * 1000:.1f}ms")

    if avg_period_s:
        # Real loop cadence: the window average of start-to-start periods,
        # replacing the old work-rate ``loop fps:`` suffix (1/time-since-t0
        # measured before the final sleep is not the loop rate).
        parts.append(f"robot: {1.0 / avg_period_s:.1f} Hz")
    logger.info(f"⏱ Loop {loop_count} | " + " | ".join(parts))

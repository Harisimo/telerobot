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


def maybe_log_loop_timing(
    logger: logging.Logger,
    loop_count: int,
    t0: float,
    t_control: float | None,
    t_rerun: float | None,
    t_camera: float,
    camera_stats: dict | None = None,
    manual_camera_names: set | None = None,
    recording_camera_stats: dict | None = None,
) -> None:
    if loop_count % TIMING_INTERVAL != 0:
        return

    debug_logs = os.getenv("TELEROBOT_DEBUG", "0") == "1"
    total = time.perf_counter() - t0
    parts = []

    if debug_logs:
        if t_control is not None:
            parts.append(f"control+IK: {(t_control - t0) * 1000:.1f}ms")
        if t_rerun is not None and t_control is not None:
            parts.append(f"rerun: {(t_rerun - t_control) * 1000:.1f}ms")

        camera_start = t_rerun or t_control or t0
        parts.append(f"frame update: {(t_camera - camera_start) * 1000:.1f}ms")

    if camera_stats:
        summaries = []
        for name, stat in camera_stats.items():
            reader_fps = stat.get("reader_fps")
            interval = stat.get("interval_ema")
            # ``reader_fps`` is calculated only from exact distinct images;
            # fallback content timing uses the same comparison. Never surface
            # callback/delivery or fixed dataset cadence as a camera FPS.
            content_fps = (
                float(reader_fps)
                if reader_fps and reader_fps > 0
                else (
                    1.0 / interval
                    if interval and interval > 0 and name not in (manual_camera_names or set())
                    else None
                )
            )
            if content_fps is not None:
                summaries.append(f"{name} {content_fps:.1f}fps")

        if summaries:
            parts.append("camera: " + ", ".join(summaries))

    if debug_logs:
        parts.append(f"total: {total * 1000:.1f}ms")

    parts.append(f"loop fps: {1 / total:.1f}")
    logger.info(f"⏱ Loop {loop_count} | " + " | ".join(parts))

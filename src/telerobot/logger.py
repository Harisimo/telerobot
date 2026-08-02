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
            recording_stat = (recording_camera_stats or {}).get(name)

            if debug_logs:
                bits = []

                if reader_fps and reader_fps > 0:
                    bits.append(f"ingress {reader_fps:.1f}fps")

                if recording_stat:
                    saved_fps = recording_stat.get("saved_fps")
                    fresh_fps = recording_stat.get("fresh_fps")
                    fresh_pct = float(recording_stat.get("fresh_pct", 0.0))
                    repeated_pct = float(recording_stat.get("repeated_pct", 0.0))
                    if saved_fps is not None:
                        bits.append(
                            f"saved {saved_fps:.1f}fps, fresh {fresh_fps:.1f}fps "
                            f"({fresh_pct:.0f}%), "
                            f"repeat {repeated_pct:.0f}%"
                        )

                if interval and interval > 0 and name not in (manual_camera_names or set()):
                    fps = 1.0 / interval
                    ms = interval * 1000.0
                    bits.append(f"content {fps:.1f}fps/{ms:.0f}ms")

                if bits:
                    summaries.append(f"{name}: " + ", ".join(bits))
            else:
                if recording_stat:
                    saved_fps = recording_stat.get("saved_fps")
                    fresh_fps = recording_stat.get("fresh_fps")
                    fresh_pct = float(recording_stat.get("fresh_pct", 0.0))
                    if saved_fps is not None:
                        ingress_note = (
                            f", ingress {reader_fps:.1f}fps"
                            if reader_fps and reader_fps > 0
                            else ""
                        )
                        source_samples = int(
                            recording_stat.get("source_fps_samples", 0)
                        )
                        source_note = ""
                        if source_samples > 0:
                            source_fps = float(
                                recording_stat.get("source_fps_sum", 0.0)
                            ) / source_samples
                            source_note = f", bridge {source_fps:.1f}fps"
                        summaries.append(
                            f"{name} saved {saved_fps:.1f}fps "
                            f"({fresh_fps:.1f} fresh fps, {fresh_pct:.0f}% fresh"
                            f"{ingress_note}{source_note})"
                        )
                        continue
                if reader_fps and reader_fps > 0:
                    summaries.append(f"{name} ingress {reader_fps:.1f}fps")
                elif interval and interval > 0 and name not in (manual_camera_names or set()):
                    summaries.append(f"{name} content {1.0 / interval:.1f}fps")

        if summaries:
            label = "camera estimate" if debug_logs else "camera"
            parts.append(label + ": " + ", ".join(summaries))

    if debug_logs:
        parts.append(f"total: {total * 1000:.1f}ms")

    parts.append(f"loop fps: {1 / total:.1f}")
    logger.info(f"⏱ Loop {loop_count} | " + " | ".join(parts))

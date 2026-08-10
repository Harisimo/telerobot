"""Minimal Windows MediaCapture reader for the native camera bridge."""

from __future__ import annotations

import asyncio
import queue
import threading
import time

import cv2
import numpy as np


def winrt_available():
    try:
        import winrt.windows.media.capture  # noqa: F401
        import winrt.windows.media.capture.frames  # noqa: F401
        import winrt.windows.storage.streams  # noqa: F401
    except ImportError:
        return False
    return True


def run_media_capture(
    *,
    device_vidpid,
    width,
    height,
    output_fps,
    powerline_hz,
    running,
    on_open,
    on_frame,
    on_error,
    on_powerline,
):
    """Run one MediaFrameReader until ``running`` returns false.

    The frame-arrival callback deliberately does no pixel conversion. WinRT
    serializes slow callbacks, which can reduce a 60 FPS camera to roughly
    16 FPS. It only retains a bounded set of frames; conversion happens on a
    separate worker.
    """
    asyncio.run(
        _run_media_capture_async(
            device_vidpid=str(device_vidpid),
            width=int(width),
            height=int(height),
            output_fps=max(1, int(output_fps)),
            powerline_hz=int(powerline_hz or 0),
            running=running,
            on_open=on_open,
            on_frame=on_frame,
            on_error=on_error,
            on_powerline=on_powerline,
        )
    )


async def _run_media_capture_async(**options):
    from winrt.windows.media.capture import (
        MediaCapture,
        MediaCaptureInitializationSettings,
        MediaCaptureMemoryPreference,
        StreamingCaptureMode,
        PowerlineFrequency,
    )
    from winrt.windows.media.capture.frames import (
        MediaFrameReaderStartStatus,
        MediaFrameSourceGroup,
    )
    from winrt.windows.storage.streams import Buffer

    device_vidpid = options["device_vidpid"].upper().replace(":", "&PID_")
    if not device_vidpid.startswith("VID_"):
        device_vidpid = "VID_" + device_vidpid
    groups = await MediaFrameSourceGroup.find_all_async()
    group = next(
        (item for item in groups if device_vidpid in item.id.upper()),
        None,
    )
    if group is None:
        raise RuntimeError(f"Windows MediaCapture device {device_vidpid} was not found")

    settings = MediaCaptureInitializationSettings()
    settings.source_group = group
    settings.streaming_capture_mode = StreamingCaptureMode.VIDEO
    settings.memory_preference = MediaCaptureMemoryPreference.CPU
    capture = MediaCapture()
    reader = None
    worker = None
    stop_worker = threading.Event()
    pending = queue.Queue(maxsize=4)

    try:
        await capture.initialize_with_settings_async(settings)
        requested_hz = options["powerline_hz"]
        powerline_status = {
            "requested_hz": requested_hz or None,
            "supported": None,
            "applied": False,
            "value": None,
        }
        try:
            controller = capture.video_device_controller
            supported, previous = controller.try_get_powerline_frequency()
            powerline_status["supported"] = bool(supported)
            if supported:
                powerline_status["value"] = int(previous)
            if requested_hz in (50, 60):
                requested = (
                    PowerlineFrequency.FIFTY_HERTZ
                    if requested_hz == 50
                    else PowerlineFrequency.SIXTY_HERTZ
                )
                powerline_status["applied"] = bool(
                    controller.try_set_powerline_frequency(requested)
                )
                after_supported, after = controller.try_get_powerline_frequency()
                powerline_status["supported"] = bool(after_supported)
                if after_supported:
                    powerline_status["value"] = int(after)
        except Exception as exc:
            powerline_status["error"] = f"{type(exc).__name__}: {exc}"
        options["on_powerline"](powerline_status)
        source = next(iter(capture.frame_sources.values()))
        formats = [
            item
            for item in source.supported_formats
            if item.video_format.width == options["width"]
            and item.video_format.height == options["height"]
        ]
        if not formats:
            raise RuntimeError(
                f"MediaCapture has no {options['width']}x{options['height']} format"
            )

        up_to_sixty = [
            item
            for item in formats
            if item.frame_rate.numerator / (item.frame_rate.denominator or 1) <= 60.5
        ]
        if up_to_sixty:
            formats = up_to_sixty

        def format_key(item):
            denominator = item.frame_rate.denominator or 1
            fps = item.frame_rate.numerator / denominator
            subtype_rank = {"MJPG": 0, "NV12": 1, "YUY2": 2}.get(
                item.subtype.upper(), 9
            )
            # Prefer the fastest native mode. The callback below samples that
            # stream down to the configured dataset/camera rate.
            return (-fps, subtype_rank)

        selected = min(formats, key=format_key)
        await source.set_format_async(selected)
        native_fps = selected.frame_rate.numerator / (
            selected.frame_rate.denominator or 1
        )
        reader = await capture.create_frame_reader_async(source)
        def arrived(sender, _args):
            frame = sender.try_acquire_latest_frame()
            if frame is None:
                return
            try:
                pending.put_nowait(frame)
            except queue.Full:
                try:
                    pending.get_nowait().close()
                except queue.Empty:
                    pass
                try:
                    pending.put_nowait(frame)
                except queue.Full:
                    frame.close()

        def process_frames():
            while not stop_worker.is_set() or not pending.empty():
                try:
                    frame = pending.get(timeout=0.1)
                except queue.Empty:
                    continue
                try:
                    bitmap = frame.video_media_frame.software_bitmap
                    if bitmap is None:
                        continue
                    pixel_width = bitmap.pixel_width
                    pixel_height = bitmap.pixel_height
                    capacity = pixel_width * pixel_height * 4
                    buffer = Buffer(capacity)
                    buffer.length = capacity
                    bitmap.copy_to_buffer(buffer)
                    raw = bytes(memoryview(buffer))
                    if len(raw) == pixel_width * pixel_height * 3 // 2:
                        nv12 = np.frombuffer(raw, np.uint8).reshape(
                            pixel_height * 3 // 2, pixel_width
                        )
                        image = cv2.cvtColor(nv12, cv2.COLOR_YUV2BGR_NV12)
                    elif len(raw) == pixel_width * pixel_height * 4:
                        bgra = np.frombuffer(raw, np.uint8).reshape(
                            pixel_height, pixel_width, 4
                        )
                        image = np.ascontiguousarray(bgra[:, :, :3])
                    else:
                        options["on_error"](
                            f"Unsupported MediaCapture frame size: {len(raw)} bytes"
                        )
                        continue
                    options["on_frame"](image)
                except Exception as exc:
                    options["on_error"](
                        f"MediaCapture frame conversion failed: {type(exc).__name__}: {exc}"
                    )
                finally:
                    frame.close()

        token = reader.add_frame_arrived(arrived)
        worker = threading.Thread(
            target=process_frames,
            name="telerobot-mediacapture-converter",
            daemon=True,
        )
        worker.start()
        status = await reader.start_async()
        if status != MediaFrameReaderStartStatus.SUCCESS:
            raise RuntimeError(f"MediaFrameReader start failed: {status}")
        options["on_open"](
            group.display_name,
            int(selected.video_format.width),
            int(selected.video_format.height),
            float(native_fps),
            selected.subtype,
        )
        while options["running"]():
            await asyncio.sleep(0.1)
        await reader.stop_async()
        reader.remove_frame_arrived(token)
    finally:
        stop_worker.set()
        if worker is not None:
            worker.join(timeout=3)
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass
        capture.close()

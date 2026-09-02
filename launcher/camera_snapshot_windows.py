"""Capture bounded still images for stopped-server camera identification."""

from __future__ import annotations

import argparse
import re
import time
from pathlib import Path

import cv2

from windows_camera_indices import windows_camera_preview_id


class _UnavailableCapture:
    """Minimal closed capture used only when a non-Windows cv2 stub is imported."""

    def isOpened(self):
        return False

    def release(self):
        return None


def _ensure_capture_api():
    """Keep this Windows-only helper importable under minimal OpenCV builds."""
    constants = {
        "CAP_MSMF": 1400,
        "CAP_ANY": 0,
        "CAP_PROP_FRAME_WIDTH": 3,
        "CAP_PROP_FRAME_HEIGHT": 4,
        "CAP_PROP_FOURCC": 6,
    }
    for name, value in constants.items():
        if not hasattr(cv2, name):
            setattr(cv2, name, value)
    if not callable(getattr(cv2, "VideoCapture", None)):
        cv2.VideoCapture = lambda *_args, **_kwargs: _UnavailableCapture()
    if not callable(getattr(cv2, "VideoWriter_fourcc", None)):
        cv2.VideoWriter_fourcc = lambda *_args: 0
    if not callable(getattr(cv2, "imwrite", None)):
        cv2.imwrite = lambda *_args, **_kwargs: False


_ensure_capture_api()


def _capture_preview_frame(index: int, width: int, height: int, backend: int):
    """Return one frame from a single Windows backend attempt, if available."""
    cap = cv2.VideoCapture(index, backend)
    try:
        if not cap.isOpened():
            return None
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        frame = None
        for _attempt in range(25):
            ok, candidate = cap.read()
            if ok and candidate is not None:
                frame = candidate
                if _attempt >= 2:
                    break
            time.sleep(0.04)
        return frame
    finally:
        cap.release()


def capture_preview(index: int, output: Path, width: int, height: int) -> bool:
    """Capture a preview using the same bounded fallback order as the bridge."""
    # Keep stopped-server camera identification aligned with production
    # capture.  DirectShow is intentionally not a fallback: it has produced
    # unreliable devices/formats in this setup.
    backends = (cv2.CAP_MSMF, cv2.CAP_ANY)
    frame = None
    for backend in backends:
        frame = _capture_preview_frame(index, width, height, backend)
        if frame is not None:
            break

    if frame is None:
        return False
    if frame.shape[1] != width or frame.shape[0] != height:
        frame = cv2.resize(frame, (width, height))
    output.parent.mkdir(parents=True, exist_ok=True)
    return bool(cv2.imwrite(str(output), frame))


def probe_camera_index(index: int) -> bool:
    """Return whether an OpenCV index currently delivers camera frames.

    ``VideoCapture.isOpened()`` only proves that a backend accepted the index;
    Windows may still return no frames (or leave a stale device handle).  The
    saved-role fast path must use the same stronger admission signal as the
    preview path, while remaining read-only and avoiding a JPEG write.  Both
    backends are tried because MSMF can transiently reject a just-released
    camera while the generic OpenCV backend succeeds.
    """
    for backend in (cv2.CAP_MSMF, cv2.CAP_ANY):
        cap = cv2.VideoCapture(index, backend)
        try:
            if not cap.isOpened():
                continue
            for _attempt in range(3):
                ok, frame = cap.read()
                if ok and frame is not None:
                    return True
                time.sleep(0.04)
        finally:
            cap.release()
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--width", type=int, required=True)
    parser.add_argument("--height", type=int, required=True)
    parser.add_argument("--camera", action="append", default=[])
    parser.add_argument(
        "--scan-indices",
        type=int,
        default=0,
        help="Capture bounded previews for numeric OpenCV indices 0..N-1.",
    )
    parser.add_argument(
        "--probe-indices",
        type=int,
        default=0,
        help="List currently openable numeric OpenCV indexes without snapshots.",
    )
    args = parser.parse_args()

    output_dir = Path(args.output_dir).resolve()
    if not 160 <= args.width <= 1920 or not 120 <= args.height <= 1920:
        return 2

    success = 0
    if args.probe_indices:
        if not 1 <= args.probe_indices <= 8:
            return 2
        for index in range(args.probe_indices):
            if probe_camera_index(index):
                print(f"AVAILABLE\t{index}", flush=True)
        return 0

    if args.scan_indices:
        if not 1 <= args.scan_indices <= 8:
            return 2
        for index in range(args.scan_indices):
            if capture_preview(
                index,
                output_dir / f"{windows_camera_preview_id(index)}.jpg",
                args.width,
                args.height,
            ):
                success += 1
        return 0 if success else 1

    for specification in args.camera[:8]:
        try:
            index_text, preview_id = specification.split(":", 1)
            index = int(index_text)
        except (TypeError, ValueError):
            continue
        if index < 0 or re.fullmatch(r"[0-9a-f]{16}", preview_id) is None:
            continue
        if capture_preview(
            index,
            output_dir / f"{preview_id}.jpg",
            args.width,
            args.height,
        ):
            success += 1
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())

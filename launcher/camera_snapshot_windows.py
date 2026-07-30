"""Capture bounded still images for stopped-server camera identification."""

from __future__ import annotations

import argparse
import re
import time
from pathlib import Path

import cv2


def capture_preview(index: int, output: Path, width: int, height: int) -> bool:
    cap = cv2.VideoCapture(index, cv2.CAP_MSMF)
    try:
        if not cap.isOpened():
            return False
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
        if frame is None:
            return False
        if frame.shape[1] != width or frame.shape[0] != height:
            frame = cv2.resize(frame, (width, height))
        output.parent.mkdir(parents=True, exist_ok=True)
        return bool(cv2.imwrite(str(output), frame))
    finally:
        cap.release()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--width", type=int, required=True)
    parser.add_argument("--height", type=int, required=True)
    parser.add_argument("--camera", action="append", default=[])
    args = parser.parse_args()

    output_dir = Path(args.output_dir).resolve()
    if not 160 <= args.width <= 1920 or not 120 <= args.height <= 1920:
        return 2

    success = 0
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

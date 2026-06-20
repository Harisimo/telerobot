import json
import sys
import time
from pathlib import Path

import cv2


def can_open_camera(spec):
    import time

    raw_index = spec["index"]
    width = int(spec.get("width", 640))
    height = int(spec.get("height", 480))
    fps = int(spec.get("fps", 30))
    fourcc = str(spec.get("fourcc", "MJPG"))
    backend = str(spec.get("backend", "V4L2")).upper()

    # Windows Camera Bridge uses an HTTP MJPEG URL instead of a numeric /dev/video index.
    # Give the bridge a few seconds to produce its first frames.
    if isinstance(raw_index, str) and raw_index.startswith(("http://", "https://")):
        deadline = time.time() + 10.0

        while time.time() < deadline:
            cap = cv2.VideoCapture(raw_index)

            if cap.isOpened():
                for _ in range(10):
                    ok, frame = cap.read()
                    if ok and frame is not None:
                        cap.release()
                        return True, 0.0
                    time.sleep(0.1)

            cap.release()
            time.sleep(0.3)

        return False, 0.0

    index = int(raw_index)
    cap_backend = cv2.CAP_V4L2 if backend == "V4L2" else cv2.CAP_ANY
    cap = cv2.VideoCapture(index, cap_backend)

    if not cap.isOpened():
        return False, 0.0

    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    cap.set(cv2.CAP_PROP_FPS, fps)
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*fourcc))

    ok, frame = cap.read()
    actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    actual_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
    cap.release()

    ok_flags = bool(
        ok and frame is not None
        and actual_w == width
        and actual_h == height
        and abs(actual_fps - fps) <= 1.0
    )

    return ok_flags, actual_fps


def main():
    if len(sys.argv) < 2:
        print("ERROR\tmissing camera specs JSON path")
        return 2

    specs_path = Path(sys.argv[1])
    camera_specs = json.loads(specs_path.read_text(encoding="utf-8"))

    all_ok = True

    for spec in camera_specs:
        name = spec.get("name", "camera")
        index = spec.get("index", "?")

        ok, actual_fps = can_open_camera(spec)
        if ok:
            print(f"OK\t{name}\t{index}")
        else:
            print(f"FAIL\t{name}\t{index}\t(actual_fps={actual_fps:.1f})")
            all_ok = False

    return 0 if all_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())

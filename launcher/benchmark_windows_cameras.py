"""Bounded MSMF-only Windows camera throughput diagnostic.

This script is deliberately separate from the launcher and camera bridge.  It
never touches usbipd, WSL, or robot hardware; it only opens the requested
Windows OpenCV camera indices and always releases them.  Run it with all other
camera-consuming applications (including TeLeRobot) closed.

Example (the focused diagnostic):
    py launcher/benchmark_windows_cameras.py --quick \
        --output _runtime/camera_msmf_benchmark.json
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable

import cv2


SCRIPT_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = (SCRIPT_ROOT / "_runtime").resolve()
QUICK_RESOLUTIONS = ((640, 480), (320, 240))
FULL_RESOLUTIONS = ((640, 480), (640, 360), (320, 240))
QUICK_PROPERTY_ORDERS = ("size-fps-fourcc", "fourcc-size-fps")
FULL_PROPERTY_ORDERS = (
    "size-fps-fourcc",
    "fourcc-size-fps",
    "fps-size-fourcc",
    "fps-fourcc-size",
)


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _fourcc_text(value: Any) -> str:
    try:
        integer = int(value or 0)
    except (TypeError, ValueError):
        return ""
    return "".join(chr((integer >> (8 * offset)) & 0xFF) for offset in range(4)).rstrip("\0")


def _requested_fourcc() -> int:
    return int(cv2.VideoWriter_fourcc(*"MJPG"))


def _apply_properties(
    capture: Any, width: int, height: int, fps: int, order: str
) -> list[dict[str, Any]]:
    """Apply a deliberately small, reproducible set of property orders."""
    steps = {
        "size": (
            ("width", cv2.CAP_PROP_FRAME_WIDTH, width),
            ("height", cv2.CAP_PROP_FRAME_HEIGHT, height),
        ),
        "fps": (("fps", cv2.CAP_PROP_FPS, fps),),
        "fourcc": (("fourcc", cv2.CAP_PROP_FOURCC, _requested_fourcc()),),
    }
    try:
        names = tuple(order.split("-"))
    except AttributeError as exc:
        raise ValueError("property order must be text") from exc
    if set(names) != {"size", "fps", "fourcc"} or len(names) != 3:
        raise ValueError(f"unsupported property order: {order!r}")

    results: list[dict[str, Any]] = []
    for name in names:
        for property_name, property_id, requested in steps[name]:
            try:
                accepted = bool(capture.set(property_id, requested))
                error = ""
            except Exception as exc:  # OpenCV backends sometimes throw here.
                accepted = False
                error = f"{type(exc).__name__}: {exc}"
            results.append(
                {
                    "property": property_name,
                    "requested": requested if property_name != "fourcc" else "MJPG",
                    "accepted": accepted,
                    "error": error,
                }
            )
    try:
        capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except Exception:
        pass
    return results


def _reported_properties(capture: Any) -> dict[str, Any]:
    def read(property_id: int, cast: Callable[[Any], Any], fallback: Any) -> Any:
        try:
            return cast(capture.get(property_id) or 0)
        except Exception:
            return fallback

    fourcc_value = read(cv2.CAP_PROP_FOURCC, int, 0)
    return {
        "width": read(cv2.CAP_PROP_FRAME_WIDTH, int, 0),
        "height": read(cv2.CAP_PROP_FRAME_HEIGHT, int, 0),
        "fps": read(cv2.CAP_PROP_FPS, float, 0.0),
        "fourcc": _fourcc_text(fourcc_value),
    }


def _warmup(capture: Any, seconds: float, clock: Callable[[], float]) -> dict[str, int]:
    deadline = clock() + seconds
    frames = failures = 0
    while clock() < deadline:
        ok, frame = capture.read()
        if ok and frame is not None:
            frames += 1
        else:
            failures += 1
    return {"frames": frames, "failures": failures}


def _measure_phase(
    capture: Any,
    seconds: float,
    encode: bool,
    jpeg_quality: int,
    clock: Callable[[], float],
) -> dict[str, Any]:
    """Measure either raw reads or bridge-like read+JPEG work over one window."""
    started = clock()
    deadline = started + seconds
    frames = failures = encoded = 0
    read_ms: list[float] = []
    encode_ms: list[float] = []
    jpeg_sizes: list[int] = []
    while clock() < deadline:
        read_started = clock()
        ok, frame = capture.read()
        read_ms.append((clock() - read_started) * 1000.0)
        if not ok or frame is None:
            failures += 1
            continue
        frames += 1
        if encode:
            encode_started = clock()
            jpeg_ok, buffer = cv2.imencode(
                ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(jpeg_quality)]
            )
            encode_ms.append((clock() - encode_started) * 1000.0)
            if jpeg_ok:
                encoded += 1
                try:
                    jpeg_sizes.append(len(buffer))
                except TypeError:
                    pass
    elapsed = max(clock() - started, 0.000001)
    return {
        "elapsed_seconds": elapsed,
        "frames": frames,
        "failures": failures,
        "fps": frames / elapsed,
        "read_latency_ms_p50": _percentile(read_ms, 0.50),
        "read_latency_ms_p95": _percentile(read_ms, 0.95),
        "encoded_frames": encoded if encode else None,
        "encode_fps": encoded / elapsed if encode else None,
        "encode_latency_ms_p50": _percentile(encode_ms, 0.50),
        "encode_latency_ms_p95": _percentile(encode_ms, 0.95),
        "jpeg_bytes_average": (sum(jpeg_sizes) / len(jpeg_sizes)) if jpeg_sizes else None,
    }


def measure_case(
    index: int,
    width: int,
    height: int,
    target_fps: int,
    property_order: str,
    *,
    warmup_seconds: float,
    raw_seconds: float,
    encode_seconds: float,
    jpeg_quality: int = 70,
    capture_factory: Callable[[int, int], Any] | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    """Run one configuration, releasing its MSMF capture under every outcome."""
    factory = capture_factory or cv2.VideoCapture
    result: dict[str, Any] = {
        "index": index,
        "backend": "MSMF",
        "requested": {
            "width": width,
            "height": height,
            "fps": target_fps,
            "fourcc": "MJPG",
            "property_order": property_order,
            "jpeg_quality": jpeg_quality,
        },
        "opened": False,
        "settings": [],
        "reported": {},
        "warmup": {},
        "raw": {},
        "encode": {},
        "error": "",
    }
    capture = None
    try:
        capture = factory(index, cv2.CAP_MSMF)
        if not capture.isOpened():
            result["error"] = "Could not open MSMF capture"
            return result
        result["opened"] = True
        result["settings"] = _apply_properties(
            capture, width, height, target_fps, property_order
        )
        result["warmup"] = _warmup(capture, warmup_seconds, clock)
        result["reported"] = _reported_properties(capture)
        result["raw"] = _measure_phase(
            capture, raw_seconds, False, jpeg_quality, clock
        )
        result["encode"] = _measure_phase(
            capture, encode_seconds, True, jpeg_quality, clock
        )
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if capture is not None:
            try:
                capture.release()
            except Exception:
                pass
    return result


def build_matrix(quick: bool) -> Iterable[tuple[int, int, int, str]]:
    resolutions = QUICK_RESOLUTIONS if quick else FULL_RESOLUTIONS
    orders = QUICK_PROPERTY_ORDERS if quick else FULL_PROPERTY_ORDERS
    for width, height in resolutions:
        for target_fps in (30, 60):
            for order in orders:
                yield width, height, target_fps, order


def _is_usable(result: dict[str, Any]) -> bool:
    return bool(result.get("opened")) and float(result.get("raw", {}).get("fps") or 0) > 0


def select_best_case(results: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """Prefer a functioning 60-FPS request, then measured raw/encode throughput."""
    usable = [result for result in results if _is_usable(result)]
    if not usable:
        return None
    return max(
        usable,
        key=lambda result: (
            int(result["requested"]["fps"] == 60),
            float(result["raw"].get("fps") or 0),
            float(result["encode"].get("encode_fps") or 0),
        ),
    )


def _open_for_concurrent_case(
    result: dict[str, Any], capture_factory: Callable[[int, int], Any]
) -> tuple[Any | None, str]:
    requested = result["requested"]
    capture = capture_factory(int(result["index"]), cv2.CAP_MSMF)
    if not capture.isOpened():
        try:
            capture.release()
        except Exception:
            pass
        return None, "Could not open MSMF capture"
    try:
        _apply_properties(
            capture,
            int(requested["width"]),
            int(requested["height"]),
            int(requested["fps"]),
            str(requested["property_order"]),
        )
    except Exception as exc:
        try:
            capture.release()
        except Exception:
            pass
        return None, f"{type(exc).__name__}: {exc}"
    return capture, ""


def measure_concurrent_best(
    best_cases: list[dict[str, Any]],
    *,
    warmup_seconds: float,
    total_seconds: float,
    jpeg_quality: int = 70,
    capture_factory: Callable[[int, int], Any] | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    """Measure selected configurations concurrently to expose shared-resource limits."""
    factory = capture_factory or cv2.VideoCapture
    response: dict[str, Any] = {
        "attempted": [
            {"index": case["index"], "requested": case["requested"]}
            for case in best_cases
        ],
        "warmup_seconds": warmup_seconds,
        "raw_seconds": total_seconds * 0.4,
        "encode_seconds": total_seconds * 0.6,
        "results": [],
        "error": "",
    }
    if len(best_cases) < 2:
        response["error"] = "Two usable camera configurations are required"
        return response

    opened: list[tuple[dict[str, Any], Any]] = []
    try:
        for case in best_cases:
            capture, error = _open_for_concurrent_case(case, factory)
            if capture is None:
                response["error"] = f"Camera index {case['index']}: {error}"
                return response
            opened.append((case, capture))

        with ThreadPoolExecutor(max_workers=len(opened)) as executor:
            list(
                executor.map(
                    lambda item: _warmup(item[1], warmup_seconds, clock), opened
                )
            )
            raw_futures = [
                executor.submit(
                    _measure_phase,
                    capture,
                    total_seconds * 0.4,
                    False,
                    jpeg_quality,
                    clock,
                )
                for _case, capture in opened
            ]
            raw = [future.result() for future in raw_futures]
            encode_futures = [
                executor.submit(
                    _measure_phase,
                    capture,
                    total_seconds * 0.6,
                    True,
                    jpeg_quality,
                    clock,
                )
                for _case, capture in opened
            ]
            encoded = [future.result() for future in encode_futures]

        response["results"] = [
            {
                "index": case["index"],
                "requested": case["requested"],
                "reported": _reported_properties(capture),
                "raw": raw[position],
                "encode": encoded[position],
            }
            for position, (case, capture) in enumerate(opened)
        ]
    except Exception as exc:
        response["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        for _case, capture in opened:
            try:
                capture.release()
            except Exception:
                pass
    return response


def _output_path(value: str) -> Path:
    candidate = Path(value).expanduser().resolve()
    try:
        candidate.relative_to(RUNTIME_ROOT)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--output must be under {RUNTIME_ROOT}"
        ) from exc
    if candidate.suffix.lower() != ".json":
        raise argparse.ArgumentTypeError("--output must end in .json")
    return candidate


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Run the focused 0/1, 640x480/320x240 matrix in about 90 seconds.",
    )
    parser.add_argument("--indices", nargs="+", type=int, default=[0, 1])
    parser.add_argument("--output", required=True, type=_output_path)
    parser.add_argument("--jpeg-quality", type=int, default=70)
    args = parser.parse_args(argv)
    if not args.indices or len(args.indices) > 8 or len(set(args.indices)) != len(args.indices):
        parser.error("--indices must contain one to eight unique camera indices")
    if any(index < 0 or index > 7 for index in args.indices):
        parser.error("--indices must be between 0 and 7")
    if not 1 <= args.jpeg_quality <= 100:
        parser.error("--jpeg-quality must be between 1 and 100")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    matrix = list(build_matrix(args.quick))
    # In quick mode: 16 cases x (1s warmup + 2s raw + 2s encode) plus the
    # concurrent 1s warmup + 5s mixed phase: approximately 86 seconds.
    warmup_seconds = 1.0
    raw_seconds = 2.0
    encode_seconds = 2.0
    concurrent_seconds = 5.0
    cases: list[dict[str, Any]] = []
    for index in args.indices:
        for width, height, fps, order in matrix:
            result = measure_case(
                index,
                width,
                height,
                fps,
                order,
                warmup_seconds=warmup_seconds,
                raw_seconds=raw_seconds,
                encode_seconds=encode_seconds,
                jpeg_quality=args.jpeg_quality,
            )
            cases.append(result)
            raw_fps = float(result.get("raw", {}).get("fps") or 0)
            encode_fps = float(result.get("encode", {}).get("encode_fps") or 0)
            print(
                f"index {index} {width}x{height}@{fps} {order}: "
                f"raw={raw_fps:.1f} encode={encode_fps:.1f} {result['error']}",
                flush=True,
            )

    best = [
        case
        for index in args.indices
        if (case := select_best_case(item for item in cases if item["index"] == index))
        is not None
    ]
    concurrent = measure_concurrent_best(
        best,
        warmup_seconds=warmup_seconds,
        total_seconds=concurrent_seconds,
        jpeg_quality=args.jpeg_quality,
    )
    output = {
        "schema_version": 1,
        "purpose": "MSMF-only camera capture and JPEG throughput diagnostic",
        "started_at_epoch_seconds": time.time(),
        "platform": platform.platform(),
        "python": sys.version,
        "opencv_version": getattr(cv2, "__version__", "unknown"),
        "quick": bool(args.quick),
        "indices": args.indices,
        "timing": {
            "warmup_seconds": warmup_seconds,
            "raw_seconds": raw_seconds,
            "encode_seconds": encode_seconds,
            "concurrent_seconds": concurrent_seconds,
        },
        "cases": cases,
        "selected_best_cases": best,
        "concurrent_best": concurrent,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2, sort_keys=True), encoding="utf-8")
    print(f"Wrote diagnostic JSON: {args.output}", flush=True)
    return 0 if all(case["opened"] for case in cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())

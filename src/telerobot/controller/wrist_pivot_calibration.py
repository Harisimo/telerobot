"""Validation and persistence helpers for B6.1 wrist-pivot calibration."""
from __future__ import annotations
from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any, Mapping
import yaml
from telerobot.controller.teleop_math import solve_wrist_pivot

CALIBRATION_SCHEMA_VERSION = 1
CALIBRATION_KEY = "wrist_pivot_calibration"
HANDS = ("left", "right")

def _finite_vector(value: Any, size: int, name: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != size:
        raise ValueError(f"{name} must contain {size} values")
    result = [float(item) for item in value]
    if not all(math.isfinite(item) for item in result):
        raise ValueError(f"{name} must contain only finite values")
    return result

def validate_pose_samples(payload: Mapping[str, Any]) -> tuple[str, list[list[float]], list[list[float]]]:
    if not isinstance(payload, Mapping):
        raise ValueError("calibration payload must be an object")
    hand = payload.get("hand")
    if hand not in HANDS:
        raise ValueError("hand must be left or right")
    positions, rotations = payload.get("positions"), payload.get("rotations")
    if not isinstance(positions, list) or not isinstance(rotations, list):
        raise ValueError("positions and rotations must be arrays")
    if len(positions) != len(rotations):
        raise ValueError("positions and rotations must contain the same number of samples")
    if len(positions) > 600:
        raise ValueError("calibration capture is too large")
    if len(positions) < 3:
        raise ValueError(f"insufficient samples: got {len(positions)}, require at least 3")
    return hand, [_finite_vector(v, 3, "position") for v in positions], [_finite_vector(v, 4, "rotation") for v in rotations]

def solve_pose_samples(payload: Mapping[str, Any]) -> dict[str, Any]:
    hand, positions, rotations = validate_pose_samples(payload)
    result = solve_wrist_pivot(positions, rotations)
    metrics = result.metrics
    return {"hand": hand, "valid": True, "offset_m": [float(v) for v in result.offset_m],
            "world_pivot_m": [float(v) for v in result.world_pivot_m], "sample_count": metrics.sample_count,
            "matrix_rank": metrics.matrix_rank, "condition_indicator": float(metrics.condition_indicator),
            "condition_number": float(metrics.condition_number), "residual_rms_m": float(metrics.residual_rms_m),
            "residual_max_m": float(metrics.residual_max_m)}

def calibration_record(result: Mapping[str, Any], *, timestamp: str | None = None) -> dict[str, Any]:
    hand = result.get("hand")
    if hand not in HANDS:
        raise ValueError("hand must be left or right")
    record = {"schema_version": CALIBRATION_SCHEMA_VERSION, "handedness": hand,
              "offset_m": _finite_vector(result.get("offset_m"), 3, "offset_m"),
              "sample_count": int(result.get("sample_count")), "matrix_rank": int(result.get("matrix_rank")),
              "condition_indicator": float(result.get("condition_indicator")),
              "condition_number": float(result.get("condition_number", result.get("condition_indicator"))),
              "residual_rms_m": float(result.get("residual_rms_m")), "residual_max_m": float(result.get("residual_max_m")),
              "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
              "provenance": "WebXR raw tracked controller pose; B6.0 solve_wrist_pivot"}
    if not all(math.isfinite(record[k]) for k in ("condition_indicator", "condition_number", "residual_rms_m", "residual_max_m")):
        raise ValueError("calibration metrics must be finite")
    if record["sample_count"] < 1 or record["matrix_rank"] < 6:
        raise ValueError("calibration metrics are invalid")
    return record

def load_calibrations(path: str | Path) -> dict[str, dict[str, Any]]:
    path = Path(path)
    if not path.exists(): return {}
    try: raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError): return {}
    value = raw.get(CALIBRATION_KEY) if isinstance(raw, Mapping) else None
    if not isinstance(value, Mapping): return {}
    result = {}
    for hand in HANDS:
        item = value.get(hand)
        if not isinstance(item, Mapping): continue
        if item.get("handedness", hand) != hand: continue
        try:
            record = calibration_record({"hand": hand, **dict(item)}, timestamp=item.get("timestamp"))
            if isinstance(item.get("provenance"), str):
                record["provenance"] = item["provenance"]
            result[hand] = record
        except (TypeError, ValueError): pass
    return result

def save_calibrations(path: str | Path, calibrations: Mapping[str, Mapping[str, Any]]) -> None:
    """Write the dedicated calibration sidecar.

    This file is deliberately not the runtime-settings document.  Calibration
    is session-independent metadata and must not be merged with, or rewritten
    by, the live teleoperation settings loop.
    """
    path = Path(path)
    clean = {h: dict(calibrations[h]) for h in HANDS if isinstance(calibrations.get(h), Mapping)}
    raw = {CALIBRATION_KEY: clean} if clean else {CALIBRATION_KEY: {}}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    temporary.replace(path)

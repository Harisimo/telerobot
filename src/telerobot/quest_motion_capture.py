"""Explicit, offline-safe capture and replay of consumed Quest teleop input.

This module is deliberately separate from LeRobot dataset recording.  Capture
is a diagnostic artifact: one JSON metadata document and one JSONL stream.  A
replay rebuilds only the existing pure VR-to-arm processor chain and never
loads, connects, reads, or commands a robot.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from telerobot.config import (
    gripper_speed_scale_for_mode,
    normalize_gripper_speed_mode,
    normalize_wrist_roll_speed_mode,
    wrist_roll_speed_scale_for_mode,
)
from telerobot.controller.kinematics import build_kinematics
from telerobot.controller.controller import get_arm_motor_names
from telerobot.controller.vr_processor import build_vr_to_arm_processor


CAPTURE_SCHEMA_VERSION = 1
ACTION_COMPARISON_TOLERANCE = 1e-6


class ReplayError(ValueError):
    """A validated replay failed; any output artifact is explicitly failed."""


def _json_safe(value: Any) -> Any:
    """Convert packet/observation values to strict JSON primitives."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        return _json_safe(tolist())
    item = getattr(value, "item", None)
    if callable(item):
        return _json_safe(item())
    raise TypeError(f"capture value is not JSON serializable: {type(value).__name__}")


def robot_state_observation(value: Any) -> dict[str, Any]:
    """Keep only the numeric robot state needed by the pure IK processor."""
    def one(item: Any) -> Any:
        if isinstance(item, Mapping):
            return {
                str(key): one(child)
                for key, child in item.items()
                if "image" not in str(key).lower() and "camera" not in str(key).lower()
            }
        converted = item
        tolist = getattr(converted, "tolist", None)
        if callable(tolist):
            converted = tolist()
        if isinstance(converted, (list, tuple)):
            # Camera frames are nested arrays; the IK state is scalar/flat.
            if any(isinstance(child, (list, tuple)) for child in converted):
                return None
            return [_json_safe(child) for child in converted]
        if isinstance(converted, (int, float)) and not isinstance(converted, bool):
            return converted
        return None

    result = one(value)
    return result if isinstance(result, dict) else {}


def action_clamp_summary(
    requested: Any,
    sent: Any,
    *,
    tolerance: float = ACTION_COMPARISON_TOLERANCE,
) -> tuple[bool, list[str]]:
    """Identify meaningful differences between requested and sent actions.

    The comparison is diagnostic-only: it never clamps, reads the robot, or
    changes either action. Missing or unequal values are treated as a
    difference so malformed boundary results cannot be reported as unchanged.
    """
    if not isinstance(requested, Mapping):
        return False, []
    if not isinstance(sent, Mapping):
        return bool(requested), sorted((str(key) for key in requested), key=str)
    changed: list[str] = []
    for key in sorted(set(requested) | set(sent), key=str):
        if key not in requested or key not in sent:
            changed.append(str(key))
            continue
        left, right = requested[key], sent[key]
        try:
            different = not math.isclose(
                float(left), float(right), rel_tol=0.0, abs_tol=tolerance
            )
        except (TypeError, ValueError, OverflowError):
            different = left != right
        if different:
            changed.append(str(key))
    return bool(changed), changed


def joint_clamp_delta(requested: Any, sent: Any) -> dict[str, float] | None:
    """Per-motor sent-minus-requested deltas over the numeric intersection.

    Diagnostic-only companion to :func:`action_clamp_summary`: both actions
    are already-fetched locals, so this performs zero robot/bus reads and
    changes nothing. Returns None unless both sides are mappings; keys
    present on both sides with finite numeric values map to
    ``float(sent) - float(requested)`` (non-finite/non-numeric entries are
    filtered per key). An empty intersection yields an empty dict.
    """
    if not isinstance(requested, Mapping) or not isinstance(sent, Mapping):
        return None
    deltas: dict[str, float] = {}
    for key in requested:
        if key not in sent:
            continue
        try:
            left = float(requested[key])
            right = float(sent[key])
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(left) or not math.isfinite(right):
            continue
        delta = right - left
        if math.isfinite(delta):
            deltas[str(key)] = delta
    return deltas


def _commit_identity() -> str:
    """Return an explicit build identity without shelling out in the loop."""
    configured = os.getenv("TELEROBOT_COMMIT_SHA")
    if configured:
        return configured
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=True,
            timeout=1.0,
        )
        identity = result.stdout.strip()
        return identity or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def capture_context(cfg: Any, controller: Any) -> dict[str, Any]:
    """Build replay metadata from already-loaded runtime objects."""
    arms: dict[str, Any] = {}
    for name, arm in getattr(cfg, "arms", {}).items():
        resolved_step = getattr(cfg, "resolved_max_ee_step_m", getattr(arm, "max_ee_step_m", 0.0125))
        finite_step = float(resolved_step) if math.isfinite(float(resolved_step)) else None
        arms[name] = {
            "type": getattr(arm, "type", "so101"),
            "regularization": getattr(arm, "regularization", 1e-3),
            "end_effector_step_sizes": _json_safe(getattr(arm, "end_effector_step_sizes", {})),
            "end_effector_bounds": _json_safe(getattr(arm, "end_effector_bounds", {})),
            # Keep this historical per-arm field JSON-finite.  The explicit
            # safety metadata below carries the disabled (infinite) state.
            "max_ee_step_m": finite_step,
            "gripper_speed_factor": getattr(arm, "gripper_speed_factor", 20.0),
        }
    robot = getattr(controller, "robot", None)
    motor_names = list(getattr(robot, "motor_names", ()) or ())
    motor_names_by_arm: dict[str, list[str]] = {}
    if len(arms) > 1:
        for name in arms:
            try:
                motor_names_by_arm[name] = get_arm_motor_names(robot, name)
            except (AttributeError, TypeError):
                motor_names_by_arm[name] = []
        missing = [name for name, names in motor_names_by_arm.items() if not names]
        if missing:
            raise ValueError(
                "Cannot derive per-arm motor names for capture: "
                + ", ".join(missing)
            )
        if not motor_names:
            motor_names = [motor for names in motor_names_by_arm.values() for motor in names]
    elif not motor_names and hasattr(robot, "bus"):
        motor_names = list(getattr(robot.bus, "motors", {}).keys())
    if len(arms) <= 1:
        motor_names_by_arm = {name: list(motor_names) for name in arms}
    resolved_step = getattr(cfg, "resolved_max_ee_step_m", None)
    if resolved_step is None:
        values = [getattr(arm, "max_ee_step_m", 0.0125) for arm in getattr(cfg, "arms", {}).values()]
        resolved_step = values[0] if values else 0.0125
    resolved_step = float(resolved_step)
    joint_mode = getattr(cfg, "joint_movement_clamp", "Medium")
    # Absolute per-send cap in degrees (frequency-independent); the resolved
    # vendor dict is the authoritative envelope, this is the preset reference.
    # E2.3 references are +25% (Low 6.25 / Medium 12.5 / High 25.0 deg).
    joint_reference = {
        "Off": None, "Low": 6.25, "Medium": 12.5, "High": 25.0,
    }.get(joint_mode, float(getattr(cfg, "joint_movement_clamp_custom_deg", 10.0)))
    ee_mode = getattr(cfg, "end_effector_movement_clamp", "Medium")
    # E2.3 references are +25% (Low 6.25 / Medium 12.5 / High 25.0 mm @30Hz).
    ee_reference = {
        "Off": None, "Low": 6.25, "Medium": 12.5, "High": 25.0,
    }.get(ee_mode, float(getattr(cfg, "end_effector_movement_clamp_custom_cm", 10.0)) * 10.0)
    resolved_relative_target = _json_safe(getattr(cfg, "max_relative_target", None))
    return {
        "schema_version": CAPTURE_SCHEMA_VERSION,
        "commit_sha": _commit_identity(),
        "fps": getattr(cfg, "fps", None),
        "robot_id": getattr(cfg, "id", None),
        "config": {
            "fps": getattr(cfg, "fps", None),
            "robot_id": getattr(cfg, "id", None),
            "arm_names": list(arms),
        },
        "calibration": {
            "path": str(getattr(robot, "calibration_path", "")) or None,
            "note": "Runtime robot calibration was applied before capture; no calibration file is copied.",
        },
        "arms": arms,
        "motor_names": motor_names,
        "motor_names_by_arm": motor_names_by_arm,
        "teleop": {
            "position_scale": getattr(getattr(cfg, "teleop", None), "position_scale", 1.0),
            "rotation_scale": getattr(getattr(cfg, "teleop", None), "rotation_scale", 1.0),
            "gripper_trigger_mode": getattr(getattr(cfg, "teleop", None), "gripper_trigger_mode", "Press Trigger to Open"),
            "motion_smoothing": getattr(getattr(cfg, "teleop", None), "motion_smoothing", "Balanced"),
            "gripper_speed_mode": getattr(getattr(cfg, "teleop", None), "gripper_speed_mode", "Normal"),
            "wrist_roll_speed_mode": getattr(getattr(cfg, "teleop", None), "wrist_roll_speed_mode", "Normal"),
        },
        "safety": {
            "joint_movement_clamp": joint_mode,
            "joint_reference_deg": joint_reference,
            "resolved_max_relative_target": resolved_relative_target,
            "max_relative_target": resolved_relative_target,
            "configured_hz": getattr(cfg, "fps", None),
            "configured_robot_frequency": getattr(cfg, "fps", None),
            "end_effector_movement_clamp": ee_mode,
            "end_effector_reference_mm_at_30hz": ee_reference,
            "resolved_max_ee_step_m": resolved_step if math.isfinite(resolved_step) else None,
        },
    }


class QuestMotionCapture:
    """Buffered JSONL writer with a near-no-op inactive path."""

    def __init__(
        self,
        root: str | Path,
        *,
        monotonic_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.root = Path(root)
        self.monotonic_clock = monotonic_clock
        self.wall_clock = wall_clock
        self._file = None
        self._metadata: dict[str, Any] | None = None
        self.path: Path | None = None
        self.sample_count = 0
        self.started_monotonic: float | None = None

    @property
    def active(self) -> bool:
        return self._file is not None

    def _write_metadata(self) -> None:
        assert self.path is not None and self._metadata is not None
        temporary = self.path / "metadata.json.tmp"
        temporary.write_text(
            json.dumps(self._metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        temporary.replace(self.path / "metadata.json")

    def start(self, context: Mapping[str, Any] | None = None) -> Path:
        if self.active:
            raise RuntimeError("Quest capture is already active")
        stamp = self.wall_clock().strftime("%Y%m%d_%H%M%S")
        path = self.root / "captures" / f"quest_motion_{stamp}"
        suffix = 1
        while path.exists():
            suffix += 1
            path = self.root / "captures" / f"quest_motion_{stamp}_{suffix}"
        path.mkdir(parents=True, exist_ok=False)
        self.path = path
        self.started_monotonic = self.monotonic_clock()
        self.sample_count = 0
        self._metadata = {
            "format": "telerobot.quest_motion_capture",
            "schema_version": CAPTURE_SCHEMA_VERSION,
            "started_at_utc": self.wall_clock().isoformat(),
            "started_monotonic": self.started_monotonic,
            "ended_at_utc": None,
            "duration_s": None,
            "sample_count": 0,
            "capture": dict(context or {}),
        }
        self._write_metadata()
        self._file = (path / "samples.jsonl").open("w", encoding="utf-8", buffering=1)
        return path

    def record(self, sample: Mapping[str, Any]) -> bool:
        if not self.active:
            return False
        payload = {"schema_version": CAPTURE_SCHEMA_VERSION, **dict(sample)}
        try:
            encoded = json.dumps(_json_safe(payload), separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            # Capture must never terminate or perturb live teleoperation when
            # an optional diagnostic value is not serializable.
            return False
        self._file.write(encoded + "\n")
        self.sample_count += 1
        return True

    def stop(self) -> Path | None:
        if not self.active:
            return self.path
        ended = self.monotonic_clock()
        self._file.flush()
        self._file.close()
        self._file = None
        assert self.path is not None
        assert self._metadata is not None
        self._metadata.update(
            {
                "ended_at_utc": self.wall_clock().isoformat(),
                "duration_s": max(0.0, ended - float(self.started_monotonic or ended)),
                "sample_count": self.sample_count,
            }
        )
        self._write_metadata()
        return self.path


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"capture {name} must be an object")
    return value


def _finite(value: Any, name: str, *, allow_none: bool = False) -> None:
    if value is None and allow_none:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"capture {name} must contain finite numbers")
    if not math.isfinite(float(value)):
        raise ValueError(f"capture {name} contains a non-finite number")


def _validate_finite_tree(value: Any, name: str, *, allow_none: bool = False) -> None:
    if value is None:
        if allow_none:
            return
        raise ValueError(f"capture {name} cannot be null")
    if isinstance(value, Mapping):
        for key, child in value.items():
            _validate_finite_tree(child, f"{name}.{key}", allow_none=allow_none)
        return
    if isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            _validate_finite_tree(child, f"{name}[{index}]", allow_none=allow_none)
        return
    if isinstance(value, bool) or isinstance(value, str):
        return
    _finite(value, name, allow_none=allow_none)


def _validate_controller_packet(packet: Any, name: str) -> None:
    packet = _require_mapping(packet, name)
    required = {"enabled", "pos", "rot", "joystickX", "trigger"}
    if not required.issubset(packet) or not isinstance(packet["enabled"], bool):
        raise ValueError(f"{name} is missing required controller fields")
    if not isinstance(packet["pos"], list) or len(packet["pos"]) != 3:
        raise ValueError(f"{name}.pos must contain three values")
    if not isinstance(packet["rot"], list) or len(packet["rot"]) != 4:
        raise ValueError(f"{name}.rot must contain four values")
    for key in ("pos", "rot", "joystickX", "trigger"):
        _validate_finite_tree(packet[key], f"{name}.{key}")


def _validate_input_observation(value: Any, name: str) -> None:
    value = _require_mapping(value, name)
    if not isinstance(value.get("action"), str):
        raise ValueError(f"{name}.action must be a string")
    sides = [key for key in value if key in {"left", "right"}]
    if not sides:
        raise ValueError(f"{name} must contain a left or right controller packet")
    for side in sides:
        _validate_controller_packet(value[side], f"{name}.{side}")


def _validate_metadata(metadata: Any) -> Mapping[str, Any]:
    metadata = _require_mapping(metadata, "metadata")
    required = {
        "format", "schema_version", "started_at_utc", "started_monotonic",
        "ended_at_utc", "duration_s", "sample_count", "capture",
    }
    if set(metadata) != required:
        raise ValueError("capture metadata has an unexpected schema-v1 field set")
    if metadata["format"] != "telerobot.quest_motion_capture" or metadata["schema_version"] != CAPTURE_SCHEMA_VERSION:
        raise ValueError("unsupported Quest capture format/schema")
    if not isinstance(metadata["started_at_utc"], str) or not metadata["started_at_utc"]:
        raise ValueError("capture started_at_utc must be a non-empty string")
    _finite(metadata["started_monotonic"], "started_monotonic")
    if metadata["ended_at_utc"] is not None and not isinstance(metadata["ended_at_utc"], str):
        raise ValueError("capture ended_at_utc must be a string or null")
    if metadata["duration_s"] is not None:
        _finite(metadata["duration_s"], "duration_s")
        if metadata["duration_s"] < 0:
            raise ValueError("capture duration_s cannot be negative")
    if not isinstance(metadata["sample_count"], int) or isinstance(metadata["sample_count"], bool) or metadata["sample_count"] < 0:
        raise ValueError("capture sample_count must be a non-negative integer")
    capture = _require_mapping(metadata["capture"], "metadata.capture")
    for key in ("schema_version", "commit_sha", "fps", "robot_id", "arms", "motor_names", "motor_names_by_arm", "teleop"):
        if key not in capture:
            raise ValueError(f"capture metadata missing {key}")
    if capture["schema_version"] != CAPTURE_SCHEMA_VERSION or not isinstance(capture["commit_sha"], str):
        raise ValueError("capture identity metadata is invalid")
    _finite(capture["fps"], "capture.fps")
    if capture["fps"] <= 0 or not isinstance(capture["robot_id"], str):
        raise ValueError("capture robot/fps metadata is invalid")
    arms = _require_mapping(capture["arms"], "capture.arms")
    if not arms:
        raise ValueError("capture must contain at least one arm")
    for arm_name, arm in arms.items():
        arm = _require_mapping(arm, f"capture.arms.{arm_name}")
        required_arm = {
            "type", "regularization", "end_effector_step_sizes", "end_effector_bounds",
            "max_ee_step_m", "gripper_speed_factor",
        }
        if set(arm) != required_arm or not isinstance(arm["type"], str):
            raise ValueError(f"capture arm metadata for {arm_name} is incomplete")
        _finite(arm["regularization"], f"capture.arms.{arm_name}.regularization")
        if arm["max_ee_step_m"] is not None:
            _finite(arm["max_ee_step_m"], f"capture.arms.{arm_name}.max_ee_step_m")
        _finite(arm["gripper_speed_factor"], f"capture.arms.{arm_name}.gripper_speed_factor")
        _require_mapping(arm["end_effector_step_sizes"], f"capture.arms.{arm_name}.end_effector_step_sizes")
        _require_mapping(arm["end_effector_bounds"], f"capture.arms.{arm_name}.end_effector_bounds")
    motor_names = capture["motor_names"]
    if not isinstance(motor_names, list) or not motor_names or any(not isinstance(name, str) or not name for name in motor_names):
        raise ValueError("capture motor_names must be a non-empty string list")
    by_arm = _require_mapping(capture["motor_names_by_arm"], "capture.motor_names_by_arm")
    if set(by_arm) != set(arms):
        raise ValueError("capture motor_names_by_arm must match arms")
    for name, values in by_arm.items():
        if not isinstance(values, list) or not values or any(not isinstance(item, str) for item in values):
            raise ValueError(f"capture motor names for {name} are invalid")
    teleop = _require_mapping(capture["teleop"], "capture.teleop")
    for key in ("position_scale", "rotation_scale", "gripper_trigger_mode", "motion_smoothing", "gripper_speed_mode"):
        if key not in teleop:
            raise ValueError(f"capture teleop metadata missing {key}")
    # E1: old captures predate the wrist roll speed setting; missing means
    # the Normal default (backward compatible).
    if "wrist_roll_speed_mode" not in teleop:
        teleop["wrist_roll_speed_mode"] = "Normal"
    _finite(teleop["position_scale"], "capture.teleop.position_scale")
    _finite(teleop["rotation_scale"], "capture.teleop.rotation_scale")
    for key in ("gripper_trigger_mode", "motion_smoothing", "gripper_speed_mode", "wrist_roll_speed_mode"):
        if not isinstance(teleop[key], str):
            raise ValueError(f"capture.teleop.{key} must be a string")
    safety = capture.get("safety")
    if safety is not None:
        safety = _require_mapping(safety, "capture.safety")
        for key in ("joint_movement_clamp", "end_effector_movement_clamp", "configured_hz"):
            if key not in safety:
                raise ValueError(f"capture safety metadata missing {key}")
        if not isinstance(safety["joint_movement_clamp"], str) or not isinstance(safety["end_effector_movement_clamp"], str):
            raise ValueError("capture safety clamp modes must be strings")
        _finite(safety["configured_hz"], "capture.safety.configured_hz")
        if safety.get("resolved_max_ee_step_m") is not None:
            _finite(safety["resolved_max_ee_step_m"], "capture.safety.resolved_max_ee_step_m")
        if safety.get("max_relative_target") is not None:
            _validate_finite_tree(safety["max_relative_target"], "capture.safety.max_relative_target")
        for key in ("resolved_max_relative_target",):
            if safety.get(key) is not None:
                _validate_finite_tree(safety[key], f"capture.safety.{key}")
        for key in (
            "joint_reference_deg",
            # Pre-fix captures named the joint reference after the old (wrong)
            # 30 Hz scaling assumption; the stored value was and remains the
            # absolute degree cap, so it stays readable under the legacy key.
            "joint_reference_deg_at_30hz",
            "end_effector_reference_mm_at_30hz",
            # Schema-v1 captures created before the mm correction remain
            # readable; their value is explicitly still centimetres.
            "end_effector_reference_cm_at_30hz",
        ):
            if safety.get(key) is not None:
                _finite(safety[key], f"capture.safety.{key}")
        if "configured_robot_frequency" in safety:
            _finite(safety["configured_robot_frequency"], "capture.safety.configured_robot_frequency")
    return metadata


def _validate_sample(sample: Any, index: int) -> dict[str, Any]:
    sample = dict(_require_mapping(sample, f"sample[{index}]"))
    if sample.get("schema_version") != CAPTURE_SCHEMA_VERSION:
        raise ValueError(f"sample[{index}] has unsupported schema")
    kind = sample.get("kind")
    if kind not in {"input", "result", "event"}:
        raise ValueError(f"sample[{index}] kind is invalid")
    sample_id = sample.get("sample_id")
    if not isinstance(sample_id, int) or isinstance(sample_id, bool) or sample_id < 1:
        raise ValueError(f"sample[{index}] sample_id must be positive")
    if kind == "input":
        _validate_input_observation(sample.get("controller_observation"), f"sample[{index}].controller_observation")
        metadata = _require_mapping(sample.get("input_metadata"), f"sample[{index}].input_metadata")
        for key in ("sequence", "received_at", "consumed_at", "fresh", "receive_age_s"):
            if key not in metadata:
                raise ValueError(f"sample[{index}] input metadata missing {key}")
        if metadata["sequence"] is not None and (not isinstance(metadata["sequence"], int) or isinstance(metadata["sequence"], bool)):
            raise ValueError(f"sample[{index}] sequence is invalid")
        for key in ("received_at", "consumed_at", "receive_age_s"):
            if metadata[key] is not None:
                _finite(metadata[key], f"sample[{index}].input_metadata.{key}")
        if not isinstance(metadata["fresh"], bool):
            raise ValueError(f"sample[{index}] fresh must be boolean")
        # Packet validation above also proves every numeric field is finite.
    elif kind == "result":
        for key in ("sequence", "replay_time_s", "side", "controller_observation", "robot_observation", "live_action", "timing_s"):
            if key not in sample:
                raise ValueError(f"sample[{index}] result missing {key}")
        if not isinstance(sample["side"], str) or not sample["side"]:
            raise ValueError(f"sample[{index}] side is invalid")
        if sample["sequence"] is not None and (not isinstance(sample["sequence"], int) or isinstance(sample["sequence"], bool)):
            raise ValueError(f"sample[{index}] result sequence is invalid")
        _finite(sample["replay_time_s"], f"sample[{index}].replay_time_s")
        for key in ("robot_observation", "live_action", "timing_s"):
            _require_mapping(sample[key], f"sample[{index}].{key}")
        _validate_controller_packet(sample["controller_observation"], f"sample[{index}].controller_observation")
        _validate_finite_tree(sample["robot_observation"], f"sample[{index}].robot_observation", allow_none=True)
        _validate_finite_tree(sample["live_action"], f"sample[{index}].live_action", allow_none=True)
        if "sent_action" in sample:
            # A controller may legitimately report no native return at a
            # boundary or malformed-return diagnostic. Preserve that explicit
            # null instead of rejecting an otherwise valid capture row.
            if sample["sent_action"] is not None:
                _require_mapping(sample["sent_action"], f"sample[{index}].sent_action")
                _validate_finite_tree(sample["sent_action"], f"sample[{index}].sent_action", allow_none=True)
        if "clamped" in sample and not isinstance(sample["clamped"], bool):
            raise ValueError(f"sample[{index}] clamped must be boolean")
        if "clamped_joints" in sample:
            joints = sample["clamped_joints"]
            if not isinstance(joints, list) or any(not isinstance(item, str) for item in joints):
                raise ValueError(f"sample[{index}] clamped_joints must be a string list")
        if "ee_clamped" in sample and sample["ee_clamped"] is not None and not isinstance(sample["ee_clamped"], bool):
            raise ValueError(f"sample[{index}] ee_clamped must be boolean or null")
        for key in ("ee_target_before", "ee_target_after"):
            if key in sample and sample[key] is not None:
                target = sample[key]
                if not isinstance(target, (list, tuple)) or len(target) != 3:
                    raise ValueError(f"sample[{index}] {key} must be a 3-vector or null")
                _validate_finite_tree(target, f"sample[{index}].{key}")
        if "ee_clamped_distance_m" in sample and sample["ee_clamped_distance_m"] is not None:
            _finite(sample["ee_clamped_distance_m"], f"sample[{index}].ee_clamped_distance_m")
        _validate_finite_tree(sample["timing_s"], f"sample[{index}].timing_s", allow_none=True)
    else:
        if not isinstance(sample.get("event"), str) or not sample["event"]:
            raise ValueError(f"sample[{index}] event is invalid")
    return sample


def _load_capture(path: str | Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    root = Path(path)
    metadata = _validate_metadata(json.loads((root / "metadata.json").read_text(encoding="utf-8")))
    samples: list[dict[str, Any]] = []
    for line in (root / "samples.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        samples.append(_validate_sample(json.loads(line), len(samples)))
    if metadata["sample_count"] != len(samples):
        raise ValueError("capture metadata sample_count does not match samples.jsonl")
    inputs = {sample["sample_id"]: sample for sample in samples if sample["kind"] == "input"}
    input_samples = [sample for sample in samples if sample["kind"] == "input"]
    if len(inputs) != len(input_samples):
        raise ValueError("capture contains duplicate input sample_id values")
    results = [sample for sample in samples if sample["kind"] == "result"]
    if any(sample["sample_id"] not in inputs for sample in results):
        raise ValueError("capture result has no matching consumed input sample")
    arms = metadata["capture"]["arms"]
    for sample in results:
        input_sample = inputs[sample["sample_id"]]
        if sample["side"] not in arms:
            raise ValueError(f"capture result references unknown arm {sample['side']!r}")
        if sample["sequence"] != input_sample["input_metadata"]["sequence"]:
            raise ValueError(f"capture result sequence mismatches input sample {sample['sample_id']}")
    return metadata, samples


def replay_capture(path: str | Path, output: str | Path | None = None) -> Path:
    """Replay captured packets through pure processors, never robot I/O."""
    metadata, samples = _load_capture(path)
    capture = _require_mapping(metadata.get("capture"), "metadata")
    arms = _require_mapping(capture.get("arms"), "arms")
    motor_names = list(capture.get("motor_names") or [])
    motor_names_by_arm = capture.get("motor_names_by_arm") or {}
    result_samples = [sample for sample in samples if sample["kind"] == "result"]
    if not result_samples:
        raise ValueError("capture contains no replayable result samples")
    if not motor_names or not arms:
        raise ValueError("capture lacks processor metadata")
    teleop = _require_mapping(capture.get("teleop"), "teleop")
    safety = capture.get("safety") or {}
    processors: dict[str, Any] = {}
    for side, arm in arms.items():
        arm = _require_mapping(arm, f"arm {side}")
        side_motor_names = list(motor_names_by_arm.get(side) or motor_names)
        solver = build_kinematics(
            arm_type=str(arm.get("type", "so101")),
            motor_names=side_motor_names,
            regularization=float(arm.get("regularization", 1e-3)),
        )
        processors[side] = build_vr_to_arm_processor(
            motor_names=side_motor_names,
            kinematics_solver=solver,
            end_effector_step_sizes=arm.get("end_effector_step_sizes", {}),
            end_effector_bounds=arm.get("end_effector_bounds", {}),
            max_ee_step_m=(
                math.inf
                if safety.get("resolved_max_ee_step_m") is None and safety
                else float(safety["resolved_max_ee_step_m"])
                if safety
                else float(arm.get("max_ee_step_m", 0.0125))
            ),
            gripper_speed_factor=float(arm.get("gripper_speed_factor", 20.0)),
            position_scale=float(teleop.get("position_scale", 1.0)),
            rotation_scale=float(teleop.get("rotation_scale", 1.0)),
            gripper_trigger_mode=str(teleop.get("gripper_trigger_mode", "Press Trigger to Open")),
            motion_smoothing=str(teleop.get("motion_smoothing", "Balanced")),
            gripper_speed_scale=gripper_speed_scale_for_mode(
                normalize_gripper_speed_mode(teleop.get("gripper_speed_mode"))
            ),
            wrist_roll_speed_scale=wrist_roll_speed_scale_for_mode(
                normalize_wrist_roll_speed_mode(teleop.get("wrist_roll_speed_mode"))
            ),
        )
    if output is None:
        output = Path(path) / "replay.jsonl"
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = output_path.with_name(output_path.name + ".tmp")
    temporary_path.unlink(missing_ok=True)
    # MapVRActionToRobotAction historically reads time.time() for wrist-roll
    # integration.  Replace only that clock during this offline function, using
    # the server's recorded consumed timestamp when available, then restore it
    # before returning.  Live teleop keeps its existing wall-clock semantics.
    from unittest.mock import patch
    import telerobot.controller.vr_processor as vr_processor_module

    replay_clock = [0.0]

    def clock() -> float:
        return replay_clock[0]

    previous: dict[str, dict[str, Any]] = {}
    try:
        with temporary_path.open("w", encoding="utf-8") as stream, patch.object(
            vr_processor_module.time, "time", side_effect=clock
        ):
            for index, sample in enumerate(result_samples):
                side = sample["side"]
                prior = previous.get(side)
                recorded_time = float(sample["replay_time_s"])
                replay_clock[0] = recorded_time
                discontinuity = {
                    "sample_id_gap": (sample["sample_id"] - prior["sample_id"] - 1) if prior else None,
                    "sequence_gap": (sample["sequence"] - prior["sequence"] - 1)
                    if prior and sample["sequence"] is not None and prior["sequence"] is not None
                    else None,
                    "clock_gap_s": (recorded_time - prior["replay_time_s"]) if prior else None,
                    "clock_non_monotonic": bool(prior and recorded_time < prior["replay_time_s"]),
                }
                started_ns = time.perf_counter_ns()
                error: str | None = None
                replay_action = None
                status = "succeeded"
                try:
                    controller_obs = _require_mapping(sample["controller_observation"], "controller_observation")
                    robot_obs = _require_mapping(sample["robot_observation"], "robot_observation")
                    replay_action = processors[side]((dict(controller_obs), dict(robot_obs)))
                    _validate_finite_tree(replay_action, f"replay sample {sample['sample_id']} action")
                except Exception as exc:
                    status = "failed"
                    error = f"{type(exc).__name__}: {exc}"
                duration_ms = (time.perf_counter_ns() - started_ns) / 1_000_000.0
                evidence = {
                    "schema_version": CAPTURE_SCHEMA_VERSION,
                    "sample_id": sample["sample_id"],
                    "sequence": sample["sequence"],
                    "side": side,
                    "status": status,
                    "solver_retargeting_duration_ms": duration_ms,
                    "error": error,
                    "discontinuity": discontinuity,
                }
                if status == "succeeded":
                    evidence["action"] = _json_safe(replay_action)
                stream.write(json.dumps(evidence, separators=(",", ":")) + "\n")
                previous[side] = {
                    "sample_id": sample["sample_id"],
                    "sequence": sample["sequence"],
                    "replay_time_s": recorded_time,
                }
                if status == "failed":
                    stream.flush()
                    temporary_path.replace(output_path)
                    raise ReplayError(
                        f"replay failed at sample {sample['sample_id']}: {error}"
                    )
        temporary_path.replace(output_path)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
    return output_path

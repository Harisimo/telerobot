"""Bounded in-memory telemetry ring for teleop outage diagnosis (B6.2).

The teleop loop appends ONE compact, JSON-safe snapshot per successful
control frame.  No filesystem writes happen per frame, no extra robot
reads/FK/IK are issued, and nothing is logged per frame.

On the FIRST new robot-communication outage the loop dumps the ring once
to ``_runtime/teleop_outage_<UTC-timestamp>.json``.  Retries and later
outages never re-dump (one ``telemetry_dump_written`` flag per process).

This module is intentionally dependency-free (stdlib only) so the focused
tests can import it without numpy/lerobot.
"""

from __future__ import annotations

import json
import math
import time
from collections import deque
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

#: Bounded ring capacity: ~3 s at 30 Hz.
TELEMETRY_RING_CAPACITY = 90

#: Sides mirrored from the VR FramePacket.
TELEMETRY_SIDES = ("left", "right")

#: VR packet fields copied per side when cheaply available.
TELEMETRY_VR_FIELDS = ("pos", "rot", "enabled", "joystickX", "trigger")

#: Mapper action targets copied when cheaply available.
TELEMETRY_MAPPER_FIELDS = (
    "target_x",
    "target_y",
    "target_z",
    "target_wx",
    "target_wy",
    "target_wz",
    "gripper_vel",
    "enabled",
)


def _json_safe_copy(value):
    """Deep-copy a value into strict JSON primitives without ever raising."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe_copy(item) for item in value]
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        try:
            return _json_safe_copy(tolist())
        except Exception:
            return repr(value)
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return _json_safe_copy(item())
        except Exception:
            return repr(value)
    return repr(value)


def _pick(mapping, keys):
    """Copy whitelisted keys from a mapping; non-mappings yield {}."""
    if not isinstance(mapping, Mapping):
        return {}
    out = {}
    for key in keys:
        if key in mapping:
            try:
                out[str(key)] = _json_safe_copy(mapping[key])
            except Exception:
                out[str(key)] = repr(mapping.get(key))
    return out


def _safe_call(reader):
    """Call an optional zero-arg reader; return None instead of raising."""
    if not callable(reader):
        return None
    try:
        return reader()
    except Exception:
        return None


def _normalize_pivot_mode(value):
    """Mirror ``normalize_wrist_pivot_mode`` without importing numpy/lerobot.

    Canonical tokens: "Off", "On" (default "Off").
    Aliases True/"On"/"Full" (any case) map to "On"; False/None/"Roll Only"
    (any case)/unknown map to "Off".
    """
    if isinstance(value, bool):
        return "On" if value else "Off"
    if value is None or not isinstance(value, str):
        return "Off"
    text = value.strip()
    if text in ("Off", "On"):
        return text
    lowered = text.lower()
    if lowered in ("true", "on", "full"):
        return "On"
    return "Off"


def _normalize_arc_mode(value):
    """Mirror the Natural Wrist Arc canonical token without extra imports."""
    if isinstance(value, bool):
        return "On" if value else "Off"
    if not isinstance(value, str):
        return "Off"
    return "On" if value.strip().lower() == "on" else "Off"


def _compensation_snapshot(controller):
    """Read pivot-compensation/latch state without touching the robot.

    Requested/effective values are Off/On tokens with mutual exclusion
    applied: when Natural Arc is On the effective pivot is Off.
    """
    info = {
        "requested": None,
        "mode": None,
        "effective": None,
        "natural_wrist_arc": "Off",
        "selected_hand": None,
        "hands": {},
    }
    if controller is None:
        return info
    try:
        arc_raw = getattr(controller, "_runtime_natural_wrist_arc", False)
    except Exception:
        arc_raw = False
    arc_on = _normalize_arc_mode(arc_raw) == "On"
    info["natural_wrist_arc"] = "On" if arc_on else "Off"
    try:
        # Current Off/On mode first; legacy attr only as a fallback for
        # older in-memory controllers.
        raw_mode = getattr(controller, "_runtime_wrist_pivot_mode", None)
        if raw_mode is None:
            raw_mode = getattr(controller, "_runtime_wrist_pivot_compensation", None)
    except Exception:
        raw_mode = None
    mode = _normalize_pivot_mode(raw_mode)
    info["mode"] = mode
    info["requested"] = "On" if mode != "Off" else "Off"
    info["effective"] = "Off" if arc_on or mode == "Off" else "On"
    try:
        iterator = getattr(controller, "_iter_vr_processors", None)
        processors = list(iterator()) if callable(iterator) else []
    except Exception:
        processors = []
    if not processors and isinstance(getattr(controller, "processors", None), Mapping):
        try:
            processors = list(controller.processors.values())
        except Exception:
            processors = []
    for processor in processors:
        try:
            steps = getattr(processor, "steps", ())
        except Exception:
            continue
        for step in steps or ():
            try:
                hand = getattr(step, "wrist_pivot_hand", None)
                step_requested = getattr(step, "wrist_pivot_mode", None)
                if step_requested is None:
                    step_requested = getattr(step, "wrist_pivot_compensation", None)
                offset = getattr(step, "wrist_pivot_offset", None)
            except Exception:
                continue
            if hand not in ("left", "right"):
                continue
            try:
                pending = bool(getattr(step, "_pending_latch", False))
                has_pos = getattr(step, "_pos_reference", None) is not None
                has_rot = getattr(step, "_rotvec_reference", None) is not None
                enabled_prev = bool(getattr(step, "_enabled_prev", False))
            except Exception:
                pending, has_pos, has_rot, enabled_prev = False, False, False, False
            step_mode = _normalize_pivot_mode(step_requested)
            step_on = step_mode != "Off"
            # Effective honors calibration presence and mutual exclusion:
            # Natural Arc On forces the effective pivot Off.
            effective = step_on and offset is not None and not arc_on
            info["hands"][str(hand)] = {
                "requested": "On" if step_on else "Off",
                "mode": step_mode,
                "effective": "On" if effective else "Off",
                "offset": _json_safe_copy(offset),
                "pending_latch": pending,
                "has_pos_reference": has_pos,
                "has_rotvec_reference": has_rot,
                "enabled_prev": enabled_prev,
            }
    hands = info["hands"]
    if len(hands) == 1:
        sole = next(iter(hands))
        info["selected_hand"] = sole
        info["effective"] = hands[sole]["effective"]
    return info


def _clamp_snapshot(cfg):
    """Copy active clamp presets/values without validation side effects."""
    if cfg is None:
        return {}
    out = {}
    for key in (
        "joint_movement_clamp",
        "joint_movement_clamp_custom_deg",
        "end_effector_movement_clamp",
        "end_effector_movement_clamp_custom_cm",
        "resolved_max_ee_step_m",
        "max_relative_target",
    ):
        try:
            value = getattr(cfg, key, None)
        except Exception:
            continue
        if value is not None:
            out[key] = _json_safe_copy(value)
    # Legacy alias used by older configs; harmless when absent.
    try:
        legacy = getattr(cfg, "max_ee_step_m", None)
    except Exception:
        legacy = None
    if legacy is not None and "resolved_max_ee_step_m" not in out:
        out["resolved_max_ee_step_m"] = _json_safe_copy(legacy)
    return out


def build_frame_snapshot(
    *,
    frame_index=None,
    vr_obs=None,
    input_metadata=None,
    controller=None,
    cfg=None,
    action=None,
    timing_s=None,
    monotonic_s=None,
):
    """Build ONE compact JSON-safe snapshot dict (no I/O, no logging).

    Every argument is optional; unreadable/missing pieces are recorded as
    ``None``/``{}`` rather than raising, so per-frame telemetry can never
    break the control loop.  Containers are deep-copied: the caller must
    never hold references (EE clamp observations are cleared on release).
    """
    sides = {}
    for side in TELEMETRY_SIDES:
        packet = None
        try:
            if isinstance(vr_obs, Mapping):
                packet = vr_obs.get(side)
        except Exception:
            packet = None
        sides[side] = _pick(packet, TELEMETRY_VR_FIELDS)
    try:
        sequence = input_metadata.get("sequence") if isinstance(input_metadata, Mapping) else None
    except Exception:
        sequence = None
    snapshot = {
        "monotonic_s": monotonic_s if monotonic_s is not None else time.monotonic(),
        "frame_index": frame_index,
        "input_sequence": _json_safe_copy(sequence),
        "input_fresh": None,
        "input_age_s": None,
        "vr": sides,
        "compensation": _compensation_snapshot(controller),
        "mapper_action": _pick(action, TELEMETRY_MAPPER_FIELDS),
        "sent_action": _json_safe_copy(_safe_call(getattr(controller, "last_sent_action", None))),
        "ee_clamp_observations": _json_safe_copy(
            _safe_call(getattr(controller, "last_ee_clamp_observations", None)) or {}
        ),
        "clamps": _clamp_snapshot(cfg),
        "timing_s": _json_safe_copy(timing_s or {}),
        "input_metadata": _json_safe_copy(
            {k: input_metadata[k] for k in ("sequence", "fresh", "receive_age_s", "consumed_at") if isinstance(input_metadata, Mapping) and k in input_metadata}
        ),
    }
    if isinstance(input_metadata, Mapping):
        try:
            snapshot["input_fresh"] = _json_safe_copy(input_metadata.get("fresh"))
        except Exception:
            pass
        try:
            snapshot["input_age_s"] = _json_safe_copy(input_metadata.get("receive_age_s"))
        except Exception:
            pass
    return snapshot


class FrameTelemetryRing:
    """Bounded deque of per-frame snapshots with snapshot + dump helpers."""

    def __init__(self, maxlen=TELEMETRY_RING_CAPACITY):
        self._frames = deque(maxlen=int(maxlen) if maxlen else TELEMETRY_RING_CAPACITY)

    def __len__(self):
        return len(self._frames)

    @property
    def capacity(self):
        return self._frames.maxlen

    def append(self, frame):
        """Append one JSON-safe copy; never raises, never logs."""
        try:
            self._frames.append(_json_safe_copy(dict(frame) if isinstance(frame, Mapping) else frame))
        except Exception:
            try:
                self._frames.append({"unserializable": repr(frame)})
            except Exception:
                pass

    def snapshot(self):
        """Return an independent list copy (mutating it cannot affect the ring)."""
        try:
            return [_json_safe_copy(frame) for frame in list(self._frames)]
        except Exception:
            return []

    def clear(self):
        try:
            self._frames.clear()
        except Exception:
            pass

    def dump(self, path):
        """Write ``{"frames": [...]}`` JSON to *path*; may raise on I/O errors."""
        target = Path(path)
        payload = {
            "schema": "teleop_outage_telemetry",
            "version": 1,
            "capacity": self._frames.maxlen,
            "frame_count": len(self._frames),
            "frames": self.snapshot(),
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, default=repr)
        return target


def outage_dump_path(*, runtime_dir="_runtime", now=None):
    """Return the dump path ``_runtime/teleop_outage_<UTC-timestamp>.json``."""
    moment = now if now is not None else datetime.now(timezone.utc)
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    return Path(runtime_dir) / f"teleop_outage_{stamp}.json"


def write_outage_dump(ring, *, runtime_dir="_runtime", extra=None, now=None):
    """Dump *ring* once to a timestamped JSON file; may raise on I/O errors."""
    path = outage_dump_path(runtime_dir=runtime_dir, now=now)
    frames = ring.snapshot() if hasattr(ring, "snapshot") else []
    payload = {
        "schema": "teleop_outage_telemetry",
        "version": 1,
        "capacity": getattr(ring, "capacity", TELEMETRY_RING_CAPACITY),
        "frame_count": len(frames),
        "frames": frames,
        "extra": _json_safe_copy(dict(extra) if isinstance(extra, Mapping) else {}),
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, default=repr)
    return target


def try_write_outage_dump_once(
    ring,
    state,
    *,
    runtime_dir="_runtime",
    extra=None,
    now=None,
    writer=None,
    logger=None,
):
    """Write the outage dump at most once per process; never raises.

    *state* is a mutable mapping holding the ``telemetry_dump_written`` flag
    (the teleop loop owns one per process).  The flag is set before the write
    attempt, so retries and later outages never re-dump even when the first
    write fails.  Returns the dump path, or ``None`` when skipped/failed.
    """
    try:
        if isinstance(state, Mapping) and state.get("telemetry_dump_written"):
            return None
    except Exception:
        pass
    try:
        if isinstance(state, dict):
            state["telemetry_dump_written"] = True
        elif hasattr(state, "__setitem__"):
            state["telemetry_dump_written"] = True
    except Exception:
        pass
    try:
        dump = writer or write_outage_dump
        return dump(ring, runtime_dir=runtime_dir, extra=extra, now=now)
    except Exception as exc:
        try:
            if logger is not None:
                logger.debug(
                    "teleop outage telemetry dump failed: %s: %s",
                    type(exc).__name__,
                    exc,
                )
        except Exception:
            pass
        return None

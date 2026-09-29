"""VR teleop controllers for unified modular robot configurations."""

import copy
import time
import os
import math
from collections.abc import Mapping, Sequence
from abc import ABC, abstractmethod

from lerobot.processor import RobotAction, RobotObservation
from lerobot.robots.robot import Robot  # Unified Robot interface in v0.5+

from telerobot.config import (
    ArmConfig,
    RobotConfig,
    gripper_speed_scale_for_mode,
    normalize_gripper_speed_mode,
    normalize_natural_wrist_arc,
    normalize_wrist_roll_speed_mode,
    resolve_max_ee_step_m,
    resolve_max_relative_target,
    wrist_roll_speed_scale_for_mode,
)
from telerobot.control_bindings import (
    effective_control_config,
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from telerobot.controller.vr_processor import (
    EEBoundsAndSafety,
    KinematicsNumericalFailure,
    MapVRActionToRobotAction,
    build_vr_to_arm_processor,
)
from telerobot.controller.kinematics import build_kinematics
from telerobot.logger import get_logger
from telerobot.lerobot_present_pos_reuse import (
    PRESENT_POS_REUSE_MAX_AGE_MS,
    extract_present_pos,
)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _numeric_keys(obs: dict) -> list[str]:
    """Return keys that look like scalar motor/joint values."""
    return [k for k, v in obs.items() if _is_number(v)]


def _distance(a: dict, b: dict, keys: list[str]) -> float:
    """Mean absolute distance over numeric keys."""
    if not keys:
        return 0.0
    return sum(abs(float(a.get(k, 0.0)) - float(b.get(k, 0.0))) for k in keys) / len(keys)


def _interpolate_action(start: dict, target: dict, keys: list[str], alpha: float) -> dict:
    """Build a small interpolated action from start observation to target observation."""
    action = {}
    for k in keys:
        sv = float(start[k])
        tv = float(target[k])
        action[k] = sv + (tv - sv) * alpha
    return action


def get_arm_motor_names(robot: Robot, side: str) -> list[str]:
    """Return the exact per-arm motor selection used by BiController."""
    if hasattr(robot, "motor_names"):
        # V0.5+ unified namespace (for example, ``left_shoulder_pan``).
        return [motor for motor in robot.motor_names if motor.startswith(side)]
    # Legacy modular robots expose each arm's bus independently.
    arm = getattr(robot, f"{side}_arm")
    return list(arm.bus.motors.keys())


def _d4c_single_present_pos(obs, action):
    """Derive bare-motor positions for one arm; return (present_pos, reason).

    Reason is None on success, else "missing" (a required ``{motor}.pos``
    key is absent) or "invalid" (action shape unusable or a value missing /
    non-finite). No state is kept; everything comes from this call's args.
    """
    try:
        required = {
            key[: -len(".pos")]
            for key in action
            if isinstance(key, str) and key.endswith(".pos")
        }
    except Exception:
        return None, "invalid"
    if not required:
        return None, "invalid"
    present = extract_present_pos(obs, required=required)
    if present is not None:
        return present, None
    if not isinstance(obs, dict):
        return None, "missing"
    for name in required:
        key = f"{name}.pos"
        if key not in obs:
            return None, "missing"
        value = obs[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, "invalid"
        try:
            finite = math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            return None, "invalid"
        if not finite:
            return None, "invalid"
    return None, "invalid"


def _d4c_side_present_pos(full_obs, combined_action, side):
    """Derive bare-motor positions for one Bi side; return (present_pos, reason)."""
    prefix = f"{side}_"
    try:
        required = {
            key[len(prefix): -len(".pos")]
            for key in combined_action
            if isinstance(key, str)
            and key.startswith(prefix)
            and key.endswith(".pos")
        }
    except Exception:
        return None, "invalid"
    if not required:
        return None, "invalid"
    present = extract_present_pos(full_obs, prefix=prefix, required=required)
    if present is not None:
        return present, None
    if not isinstance(full_obs, dict):
        return None, "missing"
    for name in required:
        key = f"{prefix}{name}.pos"
        if key not in full_obs:
            return None, "missing"
        value = full_obs[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, "invalid"
        try:
            finite = math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            return None, "invalid"
        if not finite:
            return None, "invalid"
    return None, "invalid"


class Controller(ABC):
    """Base class for VR teleop controllers that manage processors and arm dispatch."""

    def __init__(self, robot: Robot, cfg: RobotConfig):
        self.robot = robot
        self.cfg = cfg
        self.has_initial_position = True

        # Latest live runtime settings. Processor rebuilds after reset must use
        # these values, not the original config.yaml values.
        self._runtime_position_scale = getattr(self.cfg.teleop, "position_scale", 1.0)
        self._runtime_rotation_scale = getattr(self.cfg.teleop, "rotation_scale", 1.0)
        self._runtime_gripper_trigger_mode = getattr(
            self.cfg.teleop,
            "gripper_trigger_mode",
            "Press Trigger to Open",
        )
        self._runtime_motion_smoothing = getattr(self.cfg.teleop, "motion_smoothing", "Balanced")
        # E1 universal speeds: the persisted modes resolve through the
        # canonical tables; the scales are what the mapper consumes.
        self._runtime_gripper_speed_mode = normalize_gripper_speed_mode(
            getattr(self.cfg.teleop, "gripper_speed_mode", "Normal")
        )
        self._runtime_gripper_speed_scale = gripper_speed_scale_for_mode(
            self._runtime_gripper_speed_mode
        )
        self._runtime_wrist_roll_speed_mode = normalize_wrist_roll_speed_mode(
            getattr(self.cfg.teleop, "wrist_roll_speed_mode", "Normal")
        )
        self._runtime_wrist_roll_speed_scale = wrist_roll_speed_scale_for_mode(
            self._runtime_wrist_roll_speed_mode
        )
        self._runtime_natural_wrist_arc = False
        # E1 last-observed session-global precision level per hand (wire
        # truth for telemetry; the mapper owns motion application).
        self._last_precision_by_side: dict[str, bool] = {}
        # B7 stored control mapping (a normalized draft; semantic invalidity
        # is allowed here).  The EFFECTIVE config is derived at apply time
        # and falls back to the Standard preset for invalid drafts.  The
        # initial state is Standard so the first Standard apply is a no-op
        # (no release) and pre-existing installs behave exactly as before.
        self._runtime_control_scheme = "Standard"
        self._runtime_control_bindings = standard_control_bindings()
        # Passive timing from the existing read -> processor -> send path.
        # The tuple is replaced only after a successful teleop cycle.
        self._last_teleop_timing_ns = None
        self._d1b_diagnostics_enabled = os.getenv("TELEROBOT_D1B_DIAGNOSTICS", "0") == "1"
        self._last_d1b_processor_timings_ns = None
        # Exact action returned by the robot boundary on the last successful
        # teleop cycle.  Diagnostic capture reads this value without issuing
        # any additional robot I/O.
        self._last_sent_action = None
        # F8 IK fail-safe hold: containment counters for per-tick pipeline
        # failures (a corrupt joint read reaching the EE-reference/IK
        # stages).  Updated only on the failure/success paths below; never
        # touched by reset()/release_teleop_input().
        self._ik_failure_total = 0
        self._ik_failure_consecutive = 0
        self._ik_failure_active = False
        self._ik_failure_suppressed = 0
        self._ik_failure_window_start = None
        self._last_ik_failure = None
        # D4C same-tick Present_Position reuse outcome of the last teleop
        # cycle. Single-arm: {"reused", "age_ms", "fallback_reason"}; Bi:
        # {"left": {...}, "right": {...}}. Replaced only after a send.
        self._last_present_pos_reuse = None
        self._ee_clamp_observations: dict[str, dict] = {}
        self._ee_clamp_event_count = 0
        # Optional browser feedback only. The sink is outside the motion
        # pipeline so unavailable/failed haptics cannot affect control.
        self._haptic_event_sink = None
        self._last_haptic_event_at: dict[str, float] = {}
        self._haptic_cycle_active = False
        self._pending_haptic_events: dict[str, dict[str, dict]] = {}

    def last_teleop_timing_ns(self):
        """Return (robot_read, processor, robot_send) durations in nanoseconds."""
        return self._last_teleop_timing_ns

    def last_d1b_processor_timings_ns(self):
        """Return opt-in timings around existing processor stages."""
        return dict(self._last_d1b_processor_timings_ns or {})

    def last_sent_action(self):
        """Return the exact action returned by the last robot send."""
        return self._last_sent_action

    def last_present_pos_reuse(self):
        """Return the D4C reuse outcome recorded for the last teleop send."""
        try:
            value = self._last_present_pos_reuse
        except AttributeError:
            return None
        if isinstance(value, dict):
            return {
                key: (dict(entry) if isinstance(entry, dict) else entry)
                for key, entry in value.items()
            }
        return value

    def _d4c_clamp_active(self) -> bool:
        """True when the joint movement clamp can issue a redundant read."""
        try:
            return getattr(self.cfg, "max_relative_target", None) is not None
        except Exception:
            return False

    def _d4c_reuse_supported(self) -> bool:
        """True when the live robot instance carries the D4C extension."""
        try:
            return bool(getattr(self.robot, "_d4c_present_pos_supported", False))
        except Exception:
            return False

    def _clear_ee_clamp_diagnostics(self) -> None:
        self._ee_clamp_observations.clear()
        self._ee_clamp_event_count = 0

    @staticmethod
    def _bounded_ee_target(target: tuple[float, float, float], bounds: Mapping | None) -> tuple[float, float, float]:
        """Mirror EEBoundsAndSafety's position clip for diagnostics only."""
        try:
            lower = tuple(float(value) for value in bounds["min"])
            upper = tuple(float(value) for value in bounds["max"])
            if len(lower) != 3 or len(upper) != 3:
                raise ValueError
            return tuple(min(max(value, lower[index]), upper[index]) for index, value in enumerate(target))
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            return target

    def _observe_ee_target(
        self,
        side: str,
        phase: str,
        action: Mapping,
        bounds: Mapping | None = None,
    ) -> None:
        try:
            target = tuple(float(action[key]) for key in ("ee.x", "ee.y", "ee.z"))
            if not all(math.isfinite(value) for value in target):
                return
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        if phase == "before":
            self._ee_clamp_observations[side] = {
                "target_before": target,
                "bounded_before": self._bounded_ee_target(target, bounds),
            }
            return
        prior = self._ee_clamp_observations.get(side)
        if not prior or "target_before" not in prior:
            return
        before = prior["target_before"]
        bounded_before = prior.get("bounded_before", before)
        distance = math.sqrt(
            sum((after - bounded_before[index]) ** 2 for index, after in enumerate(target))
        )
        clamped = distance > 1e-9
        self._ee_clamp_observations[side] = {
            "ee_clamped": clamped,
            "target_before": before,
            "target_after": target,
            "clamped_distance_m": distance,
        }
        if clamped:
            self._ee_clamp_event_count += 1
            cfg = getattr(self, "cfg", None)
            arm_cfg = getattr(cfg, "arms", {}).get(side)
            max_step = getattr(arm_cfg, "max_ee_step_m", float("inf"))
            ee_mode = getattr(cfg, "end_effector_movement_clamp", None)
            # The existing before/after comparison has already removed pure
            # workspace clipping. A finite configured step is the remaining
            # proof that this was the B2 step clamp.
            try:
                step_enabled = ee_mode != "Off" and math.isfinite(float(max_step))
            except (TypeError, ValueError, OverflowError):
                step_enabled = False
            if step_enabled:
                event = {
                    "event": "ee_clamp",
                    "kind": "step",
                    "pattern": "ee",
                    "depth_m": round(distance, 6),
                    "intensity": min(0.45, max(0.18, distance / 0.20)),
                    "hand": side,
                }
                if getattr(self, "_haptic_cycle_active", False):
                    getattr(self, "_pending_haptic_events", {}).setdefault(side, {})["ee"] = event
                else:
                    self._publish_haptic_event(event, key=f"ee_clamp:{side}")

    def last_ee_clamp_observations(self) -> dict[str, dict]:
        return {side: dict(value) for side, value in self._ee_clamp_observations.items()}

    def ee_clamp_event_count(self) -> int:
        return self._ee_clamp_event_count

    def set_haptic_event_sink(self, sink) -> None:
        """Attach an optional best-effort sink for actual clamp events."""
        self._haptic_event_sink = sink if callable(sink) else None

    def _publish_haptic_event(self, event: dict, *, key: str, interval_s: float = 0.25) -> bool:
        """Publish one rate-limited diagnostic event without affecting motion."""
        sink = getattr(self, "_haptic_event_sink", None)
        if not callable(sink) or not isinstance(event, dict):
            return False
        now = time.monotonic()
        last = getattr(self, "_last_haptic_event_at", {}).get(key, -float("inf"))
        if now - last < interval_s:
            return False
        self._last_haptic_event_at[key] = now
        try:
            sink(event)
            return True
        except Exception:
            # Browser feedback is a convenience channel, never a control
            # dependency.
            pass
            return False

    def _begin_haptic_cycle(self) -> None:
        self._haptic_cycle_active = True
        self._pending_haptic_events = {}

    def _flush_haptic_cycle(self) -> None:
        pending = self._pending_haptic_events
        self._pending_haptic_events = {}
        self._haptic_cycle_active = False
        for hand, events in pending.items():
            joint = events.get("joint")
            ee = events.get("ee")
            if joint is not None and ee is not None:
                self._publish_haptic_event(
                    {
                        "event": "clamp",
                        "pattern": "combined",
                        "intensity": max(joint.get("intensity", 0.22), ee.get("intensity", 0.22)),
                        "hand": hand,
                    },
                    key=f"clamp:{hand}",
                )
            elif joint is not None:
                self._publish_haptic_event(joint, key=f"joint_clamp:{hand}")
            elif ee is not None:
                self._publish_haptic_event(ee, key=f"ee_clamp:{hand}")

    def _joint_clamp_feedback_enabled(self) -> bool:
        mode = getattr(getattr(self, "cfg", None), "joint_movement_clamp", None)
        return mode != "Off"

    def _publish_joint_clamp_feedback(
        self, requested: Mapping, sent: Mapping, *, hand: str | None = None
    ) -> bool:
        """Report only a proven requested-versus-sent native clamp."""
        if not self._joint_clamp_feedback_enabled():
            return False
        if not isinstance(requested, Mapping) or not isinstance(sent, Mapping):
            return False
        changed = []
        max_delta = 0.0
        for key, value in requested.items():
            actual = sent.get(key)
            if not _is_number(value) or not _is_number(actual):
                continue
            delta = abs(float(value) - float(actual))
            if delta > 1e-6:
                changed.append(str(key))
                max_delta = max(max_delta, delta)
        if not changed:
            return False
        event = {
            "event": "joint_clamp",
            "pattern": "joint",
            "intensity": min(0.45, max(0.18, max_delta / 40.0)),
            "joints": changed[:12],
            "hand": hand,
        }
        if getattr(self, "_haptic_cycle_active", False):
            getattr(self, "_pending_haptic_events", {}).setdefault(hand or "all", {})["joint"] = event
            return True
        return self._publish_haptic_event(event, key=f"joint_clamp:{hand or 'all'}")

    # F8 IK fail-safe hold: at most one containment warning per window
    # while failures persist, so a 60 Hz fault cannot spam the log.
    _IK_FAILURE_WARN_WINDOW_S = 5.0
    _IK_FAILURE_MAX_MESSAGE_CHARS = 300

    @staticmethod
    def _finite_action(action) -> bool:
        """True when every value of a candidate hold action is finite."""
        try:
            items = list(action.items())
        except AttributeError:
            return False
        if not items:
            return False
        for key, value in items:
            if not isinstance(key, str):
                return False
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False
            try:
                if not math.isfinite(float(value)):
                    return False
            except (TypeError, ValueError, OverflowError):
                return False
        return True

    def _ik_failure_hold_action(self, obs, side=None):
        """Build a fail-safe hold action after a per-tick pipeline failure.

        Source (a): a copy of ``_last_sent_action`` (per-side ``f"{side}_"``
        slice for Bi), else source (b): the finite joint ``.pos`` values of
        the same-tick ``obs`` (already fetched; zero extra reads).  Returns
        ``(action, source)`` with source ``"hold-last"``/``"measured-hold"``,
        or ``(None, None)`` when neither source is finite (fail closed: the
        caller must skip the send).  Never fabricates zeros; never includes
        non-finite values.  Legacy Bi per-arm buses use bare ``{motor}.pos``
        keys shared by both arms, so the accumulated ``_last_sent_action``
        cannot be attributed per-side there and the same-tick per-arm read
        is the only safe source.
        """
        prefix = f"{side}_" if side is not None else None
        last = getattr(self, "_last_sent_action", None)
        last_slice = {}
        if isinstance(last, Mapping):
            try:
                if prefix is not None:
                    last_slice = {
                        key: value
                        for key, value in last.items()
                        if isinstance(key, str) and key.startswith(prefix)
                    }
                else:
                    last_slice = {
                        key: value for key, value in last.items() if isinstance(key, str)
                    }
            except Exception:
                last_slice = {}
        if last_slice and self._finite_action(last_slice):
            return dict(last_slice), "hold-last"
        if isinstance(obs, Mapping):
            if last_slice:
                expected = list(last_slice)
            elif prefix is not None:
                try:
                    expected = [
                        key
                        for key in obs
                        if isinstance(key, str)
                        and key.startswith(prefix)
                        and key.endswith(".pos")
                    ]
                except Exception:
                    expected = []
                if not expected:
                    expected = [
                        key
                        for key in obs
                        if isinstance(key, str)
                        and key.endswith(".pos")
                        and not key.startswith("left_")
                        and not key.startswith("right_")
                    ]
            else:
                try:
                    expected = [
                        key for key in obs if isinstance(key, str) and key.endswith(".pos")
                    ]
                except Exception:
                    expected = []
            hold = {}
            try:
                for key in expected:
                    value = obs[key]
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        return None, None
                    number = float(value)
                    if not math.isfinite(number):
                        return None, None
                    hold[key] = number
            except (KeyError, TypeError, ValueError, OverflowError):
                return None, None
            if hold and self._finite_action(hold):
                return hold, "measured-hold"
        return None, None

    def _report_ik_failure(self, side, exc, hold_source) -> None:
        """Count a contained pipeline failure and log it with a rate limit."""
        total = int(getattr(self, "_ik_failure_total", 0) or 0) + 1
        self._ik_failure_total = total
        self._ik_failure_consecutive = int(getattr(self, "_ik_failure_consecutive", 0) or 0) + 1
        self._ik_failure_active = True
        # F8.1: the contained failure is always the KinematicsNumericalFailure
        # marker, so the record names the ORIGINAL numerical error class
        # (keeps the pre-F8.1 "RuntimeError"/"ValueError" contract) while the
        # message carries the marker stage ("ik"/"ee_reference").
        original = getattr(exc, "original", exc)
        error_name = type(original).__name__
        message = str(exc)[: self._IK_FAILURE_MAX_MESSAGE_CHARS].replace("\r", " ").replace("\n", " ")
        self._last_ik_failure = {
            "side": side,
            "error": error_name,
            "message": message,
            "hold": hold_source,
        }
        now = time.monotonic()
        window_start = getattr(self, "_ik_failure_window_start", None)
        if window_start is None or (now - window_start) >= self._IK_FAILURE_WARN_WINDOW_S:
            suppressed = int(getattr(self, "_ik_failure_suppressed", 0) or 0)
            self._ik_failure_window_start = now
            self._ik_failure_suppressed = 0
            suffix = f" suppressed={suppressed}" if suppressed else ""
            hold_text = hold_source if hold_source is not None else "none(send skipped)"
            try:
                get_logger().warning(
                    "IK pipeline failure contained "
                    "(side=%s error=%s hold=%s failures=%d%s): %s",
                    side,
                    error_name,
                    hold_text,
                    total,
                    suffix,
                    message,
                )
            except Exception:
                pass
        else:
            self._ik_failure_suppressed = int(getattr(self, "_ik_failure_suppressed", 0) or 0) + 1

    def _note_ik_pipeline_success(self) -> None:
        """Log recovery once after contained failures stop."""
        if getattr(self, "_ik_failure_active", False):
            self._ik_failure_active = False
            consecutive = int(getattr(self, "_ik_failure_consecutive", 0) or 0)
            self._ik_failure_consecutive = 0
            try:
                get_logger().info(
                    "IK pipeline recovered after %d contained failure(s); resuming normal commands.",
                    consecutive,
                )
            except Exception:
                pass

    def ik_failure_count(self) -> int:
        """Return the cumulative count of contained per-tick IK failures."""
        try:
            return int(self._ik_failure_total)
        except (AttributeError, TypeError, ValueError):
            return 0

    def last_ik_failure(self):
        """Return the last contained failure (side/error/message/hold)."""
        try:
            record = self._last_ik_failure
        except AttributeError:
            return None
        return dict(record) if isinstance(record, dict) else None

    def _discard_haptic_cycle(self, side=None) -> None:
        """Drop failed-tick pending haptic events without publishing them.

        A side drops only that side's entries, so a healthy Bi side keeps
        its same-tick feedback and the salvaged tick still flushes
        normally.  A full discard deactivates the cycle and is used when
        the tick returns early and never reaches ``_flush_haptic_cycle``.
        """
        if side is None:
            self._pending_haptic_events = {}
            self._haptic_cycle_active = False
        else:
            try:
                getattr(self, "_pending_haptic_events", {}).pop(side, None)
            except Exception:
                pass

    def _build_processor(self, motor_names: list[str], arm_cfg: ArmConfig, arm_name: str):
        """Create a kinematics solver and VR-to-arm processor pipeline."""
        kinematics_solver = build_kinematics(
            arm_type=arm_cfg.type,
            motor_names=motor_names,
            regularization=arm_cfg.regularization,
        )
        return build_vr_to_arm_processor(
            motor_names=motor_names,
            kinematics_solver=kinematics_solver,
            end_effector_step_sizes=arm_cfg.end_effector_step_sizes,
            end_effector_bounds=arm_cfg.end_effector_bounds,
            max_ee_step_m=arm_cfg.max_ee_step_m,
            gripper_speed_factor=arm_cfg.gripper_speed_factor,
            position_scale=self._runtime_position_scale,
            rotation_scale=self._runtime_rotation_scale,
            gripper_trigger_mode=self._runtime_gripper_trigger_mode,
            motion_smoothing=self._runtime_motion_smoothing,
            gripper_speed_scale=self._runtime_gripper_speed_scale,
            # E1: tolerant read so hand-built probe controllers (which set
            # the historical runtime attrs piecemeal) keep the D-equivalent
            # default instead of raising inside the control loop.
            wrist_roll_speed_scale=getattr(
                self, "_runtime_wrist_roll_speed_scale", 1.0
            ),
            natural_wrist_arc=self._runtime_natural_wrist_arc,
            ee_observer=lambda phase, action: self._observe_ee_target(
                arm_name, phase, action, arm_cfg.end_effector_bounds
            ),
        )

    def _iter_vr_processors(self):
        """Yield active VR processor pipelines without rebuilding them."""
        if hasattr(self, "processor"):
            yield self.processor

        if hasattr(self, "processors"):
            for processor in self.processors.values():
                yield processor

    def update_runtime_settings(
        self,
        position_scale: float | None = None,
        rotation_scale: float | None = None,
        gripper_trigger_mode: str | None = None,
        motion_smoothing: str | None = None,
        gripper_speed_scale: float | None = None,
        gripper_speed_mode: str | None = None,
        wrist_roll_speed_scale: float | None = None,
        wrist_roll_speed_mode: str | None = None,
        natural_wrist_arc: bool | None = None,
        control_scheme: str | None = None,
        control_bindings: dict | None = None,
        **_legacy,
    ) -> bool:
        """Apply and remember live teleop settings.

        Remembered values are used when reset/soft_reset rebuilds the processor
        pipeline, so runtime settings survive reset.  The B7 control mapping
        is stored as the (normalized) requested draft while the EFFECTIVE
        config falls back to the Standard preset for invalid drafts; only an
        EFFECTIVE change releases teleop input (coalesced with natural-arc
        releases into exactly one release per transaction).

        Abandoned wrist-pivot keys (``wrist_pivot_mode`` /
        ``wrist_pivot_compensation``) are ignored when present in legacy
        callers; they can never become active.
        """
        if position_scale is not None:
            self._runtime_position_scale = float(position_scale)

        if rotation_scale is not None:
            self._runtime_rotation_scale = float(rotation_scale)

        if gripper_trigger_mode is not None:
            if gripper_trigger_mode not in ("Press Trigger to Close", "Press Trigger to Open"):
                gripper_trigger_mode = "Press Trigger to Open"
            self._runtime_gripper_trigger_mode = gripper_trigger_mode

        if motion_smoothing is not None:
            self._runtime_motion_smoothing = str(motion_smoothing or "Balanced")

        if gripper_speed_scale is not None:
            self._runtime_gripper_speed_scale = float(gripper_speed_scale)

        # E1 universal speeds: a provided mode is canonical (scale derived
        # from the single table); a bare scale still applies directly for
        # older callers. Both apply live with no latch reset.
        if gripper_speed_mode is not None:
            self._runtime_gripper_speed_mode = normalize_gripper_speed_mode(
                gripper_speed_mode
            )
            self._runtime_gripper_speed_scale = gripper_speed_scale_for_mode(
                self._runtime_gripper_speed_mode
            )

        if wrist_roll_speed_scale is not None:
            self._runtime_wrist_roll_speed_scale = float(wrist_roll_speed_scale)

        if wrist_roll_speed_mode is not None:
            self._runtime_wrist_roll_speed_mode = normalize_wrist_roll_speed_mode(
                wrist_roll_speed_mode
            )
            self._runtime_wrist_roll_speed_scale = wrist_roll_speed_scale_for_mode(
                self._runtime_wrist_roll_speed_mode
            )

        # A shelved reduced_wrist_orientation key and any abandoned
        # wrist-pivot keys are ignored, never applied.
        _legacy.pop("wrist_pivot_mode", None)
        _legacy.pop("wrist_pivot_compensation", None)
        if natural_wrist_arc is not None:
            requested_arc = normalize_natural_wrist_arc(natural_wrist_arc)
        else:
            requested_arc = (
                "On"
                if getattr(self, "_runtime_natural_wrist_arc", False)
                else "Off"
            )
        natural_mode_changed = (
            getattr(self, "_runtime_natural_wrist_arc", False)
            != (requested_arc == "On")
        )
        self._runtime_natural_wrist_arc = requested_arc == "On"

        # B7 effective mapping.  The requested draft is stored verbatim
        # (conservatively normalized); effectiveness is what matters for
        # change detection, so a draft-only edit that leaves the EFFECTIVE
        # config unchanged never releases input.  Unknown schemes stay
        # conservative (-> Standard) and invalid Custom drafts fall back to
        # the ENTIRE Standard preset (logged once per invalid signature).
        if control_scheme is None and "control_scheme" in _legacy:
            control_scheme = _legacy["control_scheme"]
        if control_bindings is None and "control_bindings" in _legacy:
            control_bindings = _legacy["control_bindings"]
        if control_scheme is not None:
            requested_scheme = normalize_control_scheme(control_scheme)
        else:
            requested_scheme = normalize_control_scheme(
                getattr(self, "_runtime_control_scheme", "Standard")
            )
        if control_bindings is not None:
            requested_bindings = normalize_control_bindings(control_bindings)
            if requested_bindings is None:
                requested_bindings = standard_control_bindings()
            else:
                requested_bindings = dict(requested_bindings)
        else:
            requested_bindings = dict(
                normalize_control_bindings(
                    getattr(self, "_runtime_control_bindings", None)
                )
                or standard_control_bindings()
            )
        previous_effective = effective_control_config(
            getattr(self, "_runtime_control_scheme", "Standard"),
            getattr(self, "_runtime_control_bindings", None),
        )
        requested_effective = effective_control_config(
            requested_scheme, requested_bindings
        )
        mapping_changed = (
            previous_effective[0], previous_effective[1]
        ) != (
            requested_effective[0], requested_effective[1]
        )
        self._runtime_control_scheme = requested_scheme
        self._runtime_control_bindings = requested_bindings

        any_changed = False

        for processor in self._iter_vr_processors():
            for step in getattr(processor, "steps", []):
                if isinstance(step, MapVRActionToRobotAction):
                    changed = step.update_runtime_settings(
                        position_scale=self._runtime_position_scale,
                        rotation_scale=self._runtime_rotation_scale,
                        gripper_trigger_mode=self._runtime_gripper_trigger_mode,
                        motion_smoothing=self._runtime_motion_smoothing,
                        gripper_speed_scale=self._runtime_gripper_speed_scale,
                        # E1: tolerant read (see _build_processor) for
                        # hand-built probe controllers.
                        wrist_roll_speed_scale=getattr(
                            self, "_runtime_wrist_roll_speed_scale", 1.0
                        ),
                        # Natural-arc mode changes are a single
                        # controller transaction.  Defer the mapper-local reset
                        # so the one release below resets mapper, smoother, and
                        # all downstream EE state coherently (one transaction,
                        # not an immediate reset plus a trailing release).
                        defer_reset=natural_mode_changed,
                    )
                    any_changed = any_changed or changed

                if hasattr(step, "set_natural_wrist_arc"):
                    changed = step.set_natural_wrist_arc(
                        getattr(self, "_runtime_natural_wrist_arc", False)
                    )
                    any_changed = any_changed or changed

        if natural_mode_changed or mapping_changed:
            # A positional source switch must invalidate downstream EE
            # references too; the next valid frame re-arms the complete path.
            # Natural-arc and mapping changes share one transaction:
            # exactly one release, never a reset plus a trailing release.
            self.release_teleop_input()
            any_changed = True
        return any_changed

    def runtime_settings_snapshot(self):
        """Capture live mapping state for an apply transaction rollback."""
        controller_state = {
            key: getattr(
                self,
                key,
                False if key == "_runtime_natural_wrist_arc" else None,
            )
            for key in (
                "_runtime_position_scale", "_runtime_rotation_scale",
                "_runtime_gripper_trigger_mode", "_runtime_motion_smoothing",
                "_runtime_gripper_speed_scale",
                "_runtime_gripper_speed_mode",
                "_runtime_wrist_roll_speed_scale",
                "_runtime_wrist_roll_speed_mode",
                "_runtime_natural_wrist_arc",
                "_runtime_control_scheme",
                "_runtime_control_bindings",
            )
        }
        # The stored bindings draft is mutable state: snapshot a private copy
        # so a later apply cannot mutate the rollback record in place.
        if isinstance(controller_state.get("_runtime_control_bindings"), dict):
            controller_state["_runtime_control_bindings"] = dict(
                controller_state["_runtime_control_bindings"]
            )
        return {
            "controller": controller_state,
            "processors": [
                (step, copy.deepcopy(vars(step)))
                for processor in self._iter_vr_processors()
                for step in getattr(processor, "steps", [])
                if isinstance(step, MapVRActionToRobotAction)
            ],
            # The Natural Wrist Arc flag lives on the EE reference stage
            # (EEReferenceAndDelta.set_natural_wrist_arc), not on the mapper
            # above.  A rejected/failed apply must roll that stage back too,
            # or the EE stage would keep emitting arc targets while the
            # controller/file state reads OFF.  Only the four natural-state
            # fields are captured so the shared kinematics object is never
            # deep-copied.
            # The LeRobot base latch history (reference_ee_pose, _prev_enabled,
            # _command_when_disabled) is captured alongside: a failed apply
            # releases downstream state and resumed traffic re-latches at a
            # (possibly moved) TCP, so restoring only the arc geometry would
            # leave a half-restored stage aimed at the post-apply reference.
            "ee_natural_wrist": [
                (
                    step,
                    {
                        "natural_wrist_arc": copy.deepcopy(step.natural_wrist_arc),
                        "pivot_world": copy.deepcopy(step._natural_wrist_pivot_world),
                        "pivot_to_tcp_local": copy.deepcopy(
                            step._natural_pivot_to_tcp_local
                        ),
                        "relatch_required": copy.deepcopy(
                            step._natural_relatch_required
                        ),
                        "reference_ee_pose": copy.deepcopy(
                            getattr(step, "reference_ee_pose", None)
                        ),
                        "prev_enabled": copy.deepcopy(
                            getattr(step, "_prev_enabled", False)
                        ),
                        "command_when_disabled": copy.deepcopy(
                            getattr(step, "_command_when_disabled", None)
                        ),
                    },
                )
                for processor in self._iter_vr_processors()
                for step in getattr(processor, "steps", [])
                if hasattr(step, "set_natural_wrist_arc")
            ],
            # The EE safety step's last commanded position is the rate-limit
            # anchor.  The clamp apply path deliberately preserves it, but a
            # failed settings apply releases downstream state first; capture
            # it so the restore is symmetric and no stale anchor survives.
            "ee_safety": [
                (
                    step,
                    {
                        "_last_pos": copy.deepcopy(
                            getattr(step, "_last_pos", None)
                        ),
                    },
                )
                for processor in self._iter_vr_processors()
                for step in getattr(processor, "steps", [])
                if isinstance(step, EEBoundsAndSafety)
            ],
        }

    def restore_runtime_settings(self, snapshot) -> None:
        """Restore a prior live mapping transaction without rebuilding state."""
        if not isinstance(snapshot, dict):
            return
        for key, value in snapshot.get("controller", {}).items():
            # Copy the mutable bindings draft so restored live state never
            # aliases the snapshot record.
            if key == "_runtime_control_bindings" and isinstance(value, dict):
                value = dict(value)
            setattr(self, key, value)
        for step, state in snapshot.get("processors", []):
            if isinstance(state, dict):
                step.__dict__.clear()
                step.__dict__.update(copy.deepcopy(state))
        for step, state in snapshot.get("ee_natural_wrist", []):
            if isinstance(state, dict) and hasattr(step, "set_natural_wrist_arc"):
                # Deep-copy again so restored arrays never share mutable state
                # with the snapshot.  Writing the flag directly (rather than
                # via the setter) restores the exact prior transaction state;
                # an OFF value here genuinely disables the EE arc behavior.
                if "natural_wrist_arc" in state:
                    step.natural_wrist_arc = copy.deepcopy(state["natural_wrist_arc"])
                if "pivot_world" in state:
                    step._natural_wrist_pivot_world = copy.deepcopy(state["pivot_world"])
                if "pivot_to_tcp_local" in state:
                    step._natural_pivot_to_tcp_local = copy.deepcopy(
                        state["pivot_to_tcp_local"]
                    )
                if "relatch_required" in state:
                    step._natural_relatch_required = copy.deepcopy(
                        state["relatch_required"]
                    )
                # Base latch history is written directly, like the natural
                # fields above: no setter/reset call, so the restore cannot
                # double-reset state the release already cleared.
                if "reference_ee_pose" in state:
                    step.reference_ee_pose = copy.deepcopy(
                        state["reference_ee_pose"]
                    )
                if "prev_enabled" in state:
                    step._prev_enabled = copy.deepcopy(state["prev_enabled"])
                if "command_when_disabled" in state:
                    step._command_when_disabled = copy.deepcopy(
                        state["command_when_disabled"]
                    )
        for step, state in snapshot.get("ee_safety", []):
            if (
                isinstance(state, dict)
                and isinstance(step, EEBoundsAndSafety)
                and "_last_pos" in state
            ):
                # Direct write, symmetric with the snapshot capture: the
                # rate-limit anchor is restored exactly, never rebuilt.
                step._last_pos = copy.deepcopy(state["_last_pos"])

    def update_runtime_clamps(
        self,
        *,
        joint_movement_clamp: str | None = None,
        joint_movement_clamp_custom_deg: float | None = None,
        end_effector_movement_clamp: str | None = None,
        end_effector_movement_clamp_custom_cm: float | None = None,
    ) -> bool:
        """Atomically update existing clamp state without rebuilding processors.

        The caller holds the shared robot-action lock.  All derived limits are
        validated before any live object is mutated; processor state such as
        ``EEBoundsAndSafety._last_pos`` therefore survives the update.
        """
        cfg = self.cfg
        joint_mode = joint_movement_clamp if joint_movement_clamp is not None else cfg.joint_movement_clamp
        joint_custom = (
            float(joint_movement_clamp_custom_deg)
            if joint_movement_clamp_custom_deg is not None
            else float(cfg.joint_movement_clamp_custom_deg)
        )
        ee_mode = (
            end_effector_movement_clamp
            if end_effector_movement_clamp is not None
            else cfg.end_effector_movement_clamp
        )
        ee_custom = (
            float(end_effector_movement_clamp_custom_cm)
            if end_effector_movement_clamp_custom_cm is not None
            else float(cfg.end_effector_movement_clamp_custom_cm)
        )
        if joint_mode != "Off" and any(
            not bool(getattr(arm_cfg, "use_degrees", True))
            for arm_cfg in cfg.arms.values()
        ):
            raise ValueError(
                "joint_movement_clamp requires use_degrees: true for every arm"
            )
        # Resolve the complete candidate first.  The joint clamp resolves to
        # absolute per-send degree caps (frequency-independent); only the EE
        # step keeps its per-tick frequency normalization.  Nothing here
        # changes any active processor or robot state.
        new_relative_target = resolve_max_relative_target(
            joint_mode, joint_custom, float(cfg.fps)
        )
        new_ee_step = resolve_max_ee_step_m(ee_mode, ee_custom, float(cfg.fps))

        changed = (
            joint_mode != cfg.joint_movement_clamp
            or joint_custom != cfg.joint_movement_clamp_custom_deg
            or ee_mode != cfg.end_effector_movement_clamp
            or ee_custom != cfg.end_effector_movement_clamp_custom_cm
        )
        # LeRobot reads this field at every send. Replace the mapping as one
        # assignment; never mutate the existing dict in place. Bi robots keep
        # the active limits on their child arm configs. Re-apply even when the
        # cfg tuple is unchanged: a robot reconnect may reconstruct its arm
        # config, and the current persisted settings must be copied back onto
        # that fresh object before control resumes.
        arm_objects = []
        has_child_arms = any(
            getattr(self.robot, f"{side}_arm", None) is not None
            for side in ("left", "right")
        )
        if not has_child_arms and hasattr(self.robot, "config"):
            arm_objects.append(self.robot)
        for side in ("left", "right"):
            arm = getattr(self.robot, f"{side}_arm", None)
            if arm is not None and hasattr(arm, "config"):
                arm_objects.append(arm)
        for arm in arm_objects:
            arm.config.max_relative_target = (
                dict(new_relative_target) if new_relative_target is not None else None
            )

        cfg.max_relative_target = (
            dict(new_relative_target) if new_relative_target is not None else None
        )
        cfg.joint_movement_clamp = joint_mode
        cfg.joint_movement_clamp_custom_deg = joint_custom
        cfg.end_effector_movement_clamp = ee_mode
        cfg.end_effector_movement_clamp_custom_cm = ee_custom
        cfg.resolved_max_ee_step_m = new_ee_step
        for arm_cfg in cfg.arms.values():
            arm_cfg.max_ee_step_m = new_ee_step
        for processor in self._iter_vr_processors():
            for step in getattr(processor, "steps", ()):
                if isinstance(step, EEBoundsAndSafety):
                    step.max_ee_step_m = new_ee_step
        return changed

    def runtime_clamp_snapshot(self) -> dict:
        """Capture live clamp state for rollback if owner ACK is lost."""
        cfg = self.cfg
        return {
            "joint_movement_clamp": cfg.joint_movement_clamp,
            "joint_movement_clamp_custom_deg": cfg.joint_movement_clamp_custom_deg,
            "end_effector_movement_clamp": cfg.end_effector_movement_clamp,
            "end_effector_movement_clamp_custom_cm": cfg.end_effector_movement_clamp_custom_cm,
        }

    def restore_runtime_clamps(self, snapshot: Mapping) -> bool:
        """Restore a previously applied clamp tuple without rebuilding state."""
        if not isinstance(snapshot, Mapping):
            return False
        return self.update_runtime_clamps(
            joint_movement_clamp=snapshot.get("joint_movement_clamp"),
            joint_movement_clamp_custom_deg=snapshot.get("joint_movement_clamp_custom_deg"),
            end_effector_movement_clamp=snapshot.get("end_effector_movement_clamp"),
            end_effector_movement_clamp_custom_cm=snapshot.get("end_effector_movement_clamp_custom_cm"),
        )

    def release_teleop_input(self) -> None:
        """Clear controller-only latches while preserving robot connections."""
        for processor in self._iter_vr_processors():
            for step in getattr(processor, "steps", []):
                if isinstance(step, MapVRActionToRobotAction):
                    step.reset_input_state()
                elif hasattr(step, "reset") and callable(step.reset):
                    # B5.1 — invalidate stateful downstream references on
                    # continuity loss so the first post-rearm frame re-latches
                    # from the CURRENT robot/EE state.
                    step.reset()
        # E1: a release is a backend precision reset to OFF (the mapper
        # latch above is cleared; this record follows it). The next valid
        # packet re-establishes the wire level.
        try:
            self._last_precision_by_side.clear()
        except Exception:
            pass
        self._clear_ee_clamp_diagnostics()

    @staticmethod
    def _finite_controller_number(value) -> bool:
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
        ):
            return False
        try:
            return math.isfinite(float(value))
        except (OverflowError, ValueError):
            return False

    @staticmethod
    def _valid_controller_observation(value) -> bool:
        """Accept only complete, finite controller packets from the transport.

        WebSocket disconnects and malformed browser frames are represented as
        ``None``/partial mappings.  They must be treated as input loss before
        reaching the motion mapper, rather than becoming a runtime exception.
        """
        if not isinstance(value, Mapping):
            return False
        if not isinstance(value.get("enabled"), bool):
            return False
        for key, size in (("pos", 3), ("rot", 4)):
            vector = value.get(key)
            if isinstance(vector, (str, bytes)) or not isinstance(vector, Sequence):
                return False
            if len(vector) != size or any(
                not Controller._finite_controller_number(item)
                for item in vector
            ):
                return False
        rotation = value["rot"]
        rotation_norm = math.hypot(*(float(item) for item in rotation))
        if not 0.5 <= rotation_norm <= 1.5:
            return False
        # These fields are mandatory in the FramePacket contract.  In
        # particular, a missing trigger must not fall through to the mapper's
        # default and become a full-speed gripper command.
        for key in ("joystickX", "trigger"):
            if key not in value or not Controller._finite_controller_number(value[key]):
                return False
        if not -1.0 <= float(value["joystickX"]) <= 1.0:
            return False
        if not 0.0 <= float(value["trigger"]) <= 1.0:
            return False
        # E1 precision is an OPTIONAL session-global mode flag (missing in
        # old captures/replay means OFF). A present non-bool is malformed
        # under the same strict policy as every other field.
        if "precision" in value and not isinstance(value["precision"], bool):
            return False
        return True

    def _controller_observation(self, vr_obs, side: str):
        """Return a safe packet, or clear mapper latches on malformed input."""
        if not isinstance(vr_obs, Mapping):
            self.release_teleop_input()
            return None
        packet = vr_obs.get(side)
        if not self._valid_controller_observation(packet):
            self.release_teleop_input()
            return None
        # E1 wire truth for telemetry: the session-global level as observed
        # on this side (missing means OFF). Motion application stays in the
        # mapper, which reads the same packet field.
        try:
            self._last_precision_by_side[side] = packet.get("precision", False) is True
        except Exception:
            pass
        return copy.deepcopy(packet)

    def _controller_observations(self, vr_obs, sides):
        """Validate all required sides before any controller action is made."""
        if not isinstance(vr_obs, Mapping) or any(
            not self._valid_controller_observation(vr_obs.get(side)) for side in sides
        ):
            self.release_teleop_input()
            return None
        for side in sides:
            try:
                packet = vr_obs[side]
                self._last_precision_by_side[side] = packet.get("precision", False) is True
            except Exception:
                pass
        return {side: copy.deepcopy(vr_obs[side]) for side in sides}

    def last_precision_by_side(self) -> dict[str, bool]:
        """Return the last-observed precision level per hand (telemetry)."""
        try:
            return dict(self._last_precision_by_side)
        except Exception:
            return {}


    def _apply_base_button_control(
        self,
        joint_action: RobotAction,
        obs: RobotObservation,
        controller_obs: dict,
    ) -> RobotAction:
        """A/B base rotation intentionally disabled per project policy. Do not re-enable without a full redesign. Enabling this would fight the IK/sculpting pipeline and cause unsafe snap-back behavior. If redesigning, do NOT blindly use the first joint key — that could move the wrong motor."""
        return joint_action

    @abstractmethod
    def _build_processors(self) -> None:
        """Create VR-to-arm processor pipelines."""

    @abstractmethod
    def capture_initial_observations(self) -> None:
        """Capture the initial arm observations used for reset."""

    @abstractmethod
    def reset(self) -> None:
        """Controlled soft reset only; hard one-shot removed in B5."""

    @abstractmethod
    def get_arm_observations(self) -> dict[str, RobotObservation]:
        """Return per-arm observations keyed by arm name."""

    @abstractmethod
    def process_vr_observation(self, vr_obs: dict) -> tuple[RobotObservation, RobotAction] | None:
        """Dispatch a VR observation to the appropriate arms.

        Returns:
            A (observation, action) tuple for dataset recording, or None.
        """


class SingleController(Controller):
    """Controller for a single-arm modular robot."""

    def __init__(self, robot: Robot, cfg: RobotConfig):
        super().__init__(robot, cfg)
        self.arm_name = next(iter(cfg.arms))  # "left" or "right" — matches VR controller side
        self._build_processors()

    def _build_processors(self) -> None:
        self._clear_ee_clamp_diagnostics()
        arm_cfg = self.cfg.arms[self.arm_name]
        # Handle unified motor naming in v0.5+
        motor_names = list(self.robot.motor_names) if hasattr(self.robot, "motor_names") else list(self.robot.bus.motors.keys())
        self.processor = self._build_processor(
            motor_names,
            arm_cfg=arm_cfg,
            arm_name=self.arm_name,
        )

    def capture_initial_observations(self) -> None:
        self.initial_obs = self.robot.get_observation()

    def soft_reset(
        self,
        duration_s: float = 5.0,
        steps: int = 60,
        stall_window: int = 8,
        min_progress: float = 0.0005,
        remaining_error_threshold: float = 0.01,
    ) -> None:
        """Slowly return the robot to the captured initial pose.

        This avoids the harsh one-shot reset. If the arm appears stalled
        while still far from the target, the reset stops early.
        """
        print("Soft resetting robot to initial position...")

        if not hasattr(self, "initial_obs"):
            print("Soft reset skipped: no initial observation captured.")
            return

        try:
            start_obs = self.robot.get_observation()
        except Exception as e:
            print(f"Soft reset skipped: could not read current observation: {e}")
            return

        target_obs = self.initial_obs
        keys = [k for k in _numeric_keys(target_obs) if k in start_obs and _is_number(start_obs[k])]

        if not keys:
            print("Soft reset skipped: no numeric motor keys found.")
            return

        initial_error = _distance(start_obs, target_obs, keys)
        if initial_error < remaining_error_threshold:
            print("Soft reset skipped: robot is already near initial pose.")
            self._build_processors()
            self.has_initial_position = True
            return

        sleep_s = max(duration_s / max(steps, 1), 0.02)
        last_obs = start_obs
        # Monitor each materially moving joint independently. An aggregate
        # movement check lets five moving joints hide one stalled gripper.
        stall_tracking_error_threshold = 1.0
        stall_counts = {
            key: 0
            for key in keys
            if abs(float(target_obs[key]) - float(start_obs[key]))
            >= stall_tracking_error_threshold
        }

        for i in range(1, steps + 1):
            alpha = i / steps
            action = _interpolate_action(start_obs, target_obs, keys, alpha)

            self.robot.send_action(action)
            time.sleep(sleep_s)

            try:
                current_obs = self.robot.get_observation()
            except Exception as e:
                print(f"Soft reset stopped: could not read observation: {e}")
                break

            remaining_error = _distance(current_obs, target_obs, keys)
            stalled_key = None
            for key in stall_counts:
                tracking_error = abs(float(current_obs[key]) - float(action[key]))
                key_progress = abs(float(current_obs[key]) - float(last_obs[key]))
                if (
                    tracking_error >= stall_tracking_error_threshold
                    and key_progress < min_progress
                ):
                    stall_counts[key] += 1
                else:
                    stall_counts[key] = 0
                if stall_counts[key] >= stall_window:
                    stalled_key = key
                    break

            if stalled_key is not None:
                print(
                    "Soft reset stopped early: "
                    f"{stalled_key} appears stalled or resisted."
                )
                break

            if remaining_error <= remaining_error_threshold:
                print("Soft reset complete.")
                break

            last_obs = current_obs

        self._build_processors()
        self.has_initial_position = True

    def reset(self) -> None:
        """Controlled soft reset only; hard one-shot removed in B5."""
        self.soft_reset()

    def get_arm_observations(self) -> dict[str, RobotObservation]:
        return {self.arm_name: self.robot.get_observation()}

    def process_vr_observation(self, vr_obs: dict) -> tuple[RobotObservation, RobotAction] | None:
        controller_obs = self._controller_observation(vr_obs, self.arm_name)
        if controller_obs is None:
            return None

        self._begin_haptic_cycle()
        if controller_obs["enabled"]:
            self.has_initial_position = False

        read_started = time.perf_counter_ns()
        obs = self.robot.get_observation()
        read_finished = time.perf_counter_ns()
        processor_started = read_finished
        pipeline_ok = True
        try:
            joint_action = self.processor((controller_obs, obs))
        except KinematicsNumericalFailure as exc:
            # F8/F8.1 fail-safe hold: only the narrowed kinematics marker is
            # contained -- a corrupt robot joint read surfacing either as the
            # EE-reference numerical ValueError (stage "ee_reference") or as
            # the placo IK solver RuntimeError/ValueError (stage "ik").  Any
            # other RuntimeError/ValueError/TypeError (mapper, smoother,
            # Natural Arc outside its fallback guard, safety, gripper)
            # propagates exactly as pre-F8.  Mapper latches, smoother, refs
            # and cadence are left intact (no re-latch, no reset, no
            # release_teleop_input); only the failed tick's pending haptic
            # events are dropped.
            pipeline_ok = False
            joint_action, hold_source = self._ik_failure_hold_action(obs)
            self._discard_haptic_cycle(self.arm_name)
            self._report_ik_failure(self.arm_name, exc, hold_source)
            if joint_action is None:
                # Fail closed: no finite hold source (first tick and the
                # same-tick read is non-finite too).  Return None, which
                # callers already treat as a no-action tick (same as a
                # rejected controller packet); the loop stays alive.
                self._discard_haptic_cycle()
                return None
        processor_finished = time.perf_counter_ns()
        if getattr(self, "_d1b_diagnostics_enabled", False):
            stage_state = getattr(self.processor, "_d1b_stage_state", None)
            self._last_d1b_processor_timings_ns = (
                dict(stage_state.get("timings_ns", {})) if isinstance(stage_state, dict) else {}
            )
            self._last_d1b_processor_timings_ns["processor_total"] = max(
                0, processor_finished - processor_started
            )
            try:
                self._last_d1b_processor_timings_ns["arc_gain"] = dict(self.processor.steps[1]._d1b_gain_diagnostic)
            except (AttributeError, TypeError, ValueError):
                self._last_d1b_processor_timings_ns["arc_gain"] = {}
        joint_action = self._apply_base_button_control(joint_action, obs, controller_obs)
        send_started = time.perf_counter_ns()
        self._last_sent_action, self._last_present_pos_reuse = self._d4c_single_send(
            joint_action, obs, read_finished, send_started
        )
        self._publish_joint_clamp_feedback(
            joint_action, self._last_sent_action, hand=self.arm_name
        )
        self._flush_haptic_cycle()
        if pipeline_ok:
            self._note_ik_pipeline_success()
        send_finished = time.perf_counter_ns()
        self._last_teleop_timing_ns = (
            read_finished - read_started,
            processor_finished - processor_started,
            send_finished - send_started,
        )
        return obs, joint_action

    def _d4c_single_send(self, joint_action, obs, read_finished_ns, send_started_ns):
        """D4C gated single-arm send.

        Reuses the same-cycle observation for the vendor clamp read only
        when the clamp is active, the live instance supports ``present_pos``,
        and the observation is at most ``PRESENT_POS_REUSE_MAX_AGE_MS`` old.
        Every other case (and any validation failure) takes the plain
        ``send_action(joint_action)`` vendor path. No positions are stored.
        """
        reuse = {"reused": False, "age_ms": None, "fallback_reason": "unsupported"}
        if not (self._d4c_clamp_active() and self._d4c_reuse_supported()):
            return self.robot.send_action(joint_action), reuse
        age_ms = (send_started_ns - read_finished_ns) / 1e6
        reuse["age_ms"] = age_ms
        if age_ms > PRESENT_POS_REUSE_MAX_AGE_MS:
            reuse["fallback_reason"] = "too_old"
            return self.robot.send_action(joint_action), reuse
        present_pos, reason = _d4c_single_present_pos(obs, joint_action)
        if reason is not None:
            reuse["fallback_reason"] = reason
            return self.robot.send_action(joint_action), reuse
        try:
            sent = self.robot.send_action(joint_action, present_pos=present_pos)
        except TypeError:
            reuse["fallback_reason"] = "unsupported"
            return self.robot.send_action(joint_action), reuse
        result = getattr(self.robot, "_d4c_last_reuse_result", None)
        if result == "reused":
            reuse["reused"] = True
            reuse["fallback_reason"] = None
        else:
            reuse["fallback_reason"] = result if isinstance(result, str) else "fallback_invalid"
        return sent, reuse


class BiController(Controller):
    """Controller for a dual-arm modular robot."""

    def __init__(self, robot: Robot, cfg: RobotConfig):
        super().__init__(robot, cfg)
        self._build_processors()

    def _get_arm_motors(self, side: str) -> list[str]:
        """Extract motor names for a specific arm from the namespace."""
        return get_arm_motor_names(self.robot, side)

    def _build_processors(self) -> None:
        self._clear_ee_clamp_diagnostics()
        self.processors = {
            "left": self._build_processor(
                self._get_arm_motors("left"),
                arm_cfg=self.cfg.arms["left"],
                arm_name="left",
            ),
            "right": self._build_processor(
                self._get_arm_motors("right"),
                arm_cfg=self.cfg.arms["right"],
                arm_name="right",
            ),
        }

    def capture_initial_observations(self) -> None:
        if hasattr(self.robot, "get_observation"):
            # Unified observation dictionary in v0.5+
            self.initial_obs = self.robot.get_observation()
        else:
            self.initial_left_obs = self.robot.left_arm.get_observation()
            self.initial_right_obs = self.robot.right_arm.get_observation()

    def soft_reset(
        self,
        duration_s: float = 5.0,
        steps: int = 60,
        stall_window: int = 8,
        min_progress: float = 0.0005,
        remaining_error_threshold: float = 0.01,
    ) -> None:
        """Slowly return dual-arm/unified robot to captured initial pose."""
        print("Soft resetting robot to initial position...")

        if not hasattr(self, "initial_obs"):
            print("Soft reset skipped: no initial observation captured.")
            return

        try:
            start_obs = self.robot.get_observation()
        except Exception as e:
            print(f"Soft reset skipped: could not read current observation: {e}")
            return

        target_obs = self.initial_obs
        keys = [k for k in _numeric_keys(target_obs) if k in start_obs and _is_number(start_obs[k])]

        if not keys:
            print("Soft reset skipped: no numeric motor keys found.")
            return

        initial_error = _distance(start_obs, target_obs, keys)
        if initial_error < remaining_error_threshold:
            print("Soft reset skipped: robot is already near initial pose.")
            self._build_processors()
            self.has_initial_position = True
            return

        sleep_s = max(duration_s / max(steps, 1), 0.02)
        last_obs = start_obs
        stall_tracking_error_threshold = 1.0
        stall_counts = {
            key: 0
            for key in keys
            if abs(float(target_obs[key]) - float(start_obs[key]))
            >= stall_tracking_error_threshold
        }

        for i in range(1, steps + 1):
            alpha = i / steps
            action = _interpolate_action(start_obs, target_obs, keys, alpha)

            self.robot.send_action(action)
            time.sleep(sleep_s)

            try:
                current_obs = self.robot.get_observation()
            except Exception as e:
                print(f"Soft reset stopped: could not read observation: {e}")
                break

            remaining_error = _distance(current_obs, target_obs, keys)
            stalled_key = None
            for key in stall_counts:
                tracking_error = abs(float(current_obs[key]) - float(action[key]))
                key_progress = abs(float(current_obs[key]) - float(last_obs[key]))
                if (
                    tracking_error >= stall_tracking_error_threshold
                    and key_progress < min_progress
                ):
                    stall_counts[key] += 1
                else:
                    stall_counts[key] = 0
                if stall_counts[key] >= stall_window:
                    stalled_key = key
                    break

            if stalled_key is not None:
                print(
                    "Soft reset stopped early: "
                    f"{stalled_key} appears stalled or resisted."
                )
                break

            if remaining_error <= remaining_error_threshold:
                print("Soft reset complete.")
                break

            last_obs = current_obs

        self._build_processors()
        self.has_initial_position = True

    def reset(self) -> None:
        """Controlled soft reset only; hard one-shot removed in B5."""
        self.soft_reset()

    def get_arm_observations(self) -> dict[str, RobotObservation]:
        if hasattr(self.robot, "get_observation"):
            full_obs = self.robot.get_observation()
            return {"left": full_obs, "right": full_obs}
        return {
            "left": self.robot.left_arm.get_observation(),
            "right": self.robot.right_arm.get_observation(),
        }

    @staticmethod
    def _align_legacy_sent_action(
        side: str,
        requested: Mapping,
        returned: Mapping,
    ) -> dict:
        """Align a legacy arm's returned keys to the combined action shape."""
        aligned = {}
        for key, value in returned.items():
            candidate = key
            if candidate not in requested:
                prefixed = f"{side}_{key}"
                if prefixed in requested:
                    candidate = prefixed
                elif isinstance(key, str) and key.startswith(f"{side}_"):
                    unprefixed = key[len(side) + 1 :]
                    if unprefixed in requested:
                        candidate = unprefixed
            if candidate in requested:
                aligned[candidate] = value
        return aligned

    def process_vr_observation(self, vr_obs: dict) -> tuple[RobotObservation, RobotAction] | None:
        controller_observations = self._controller_observations(vr_obs, ("right", "left"))
        if controller_observations is None:
            return None

        self._begin_haptic_cycle()
        combined_obs: RobotObservation = {}
        combined_action: RobotAction = {}
        sent_action: RobotAction = {}

        # Handle both unified robot and legacy sub-arm dispatch seamlessly
        is_unified = hasattr(self.robot, "get_observation")

        read_started = time.perf_counter_ns()
        if is_unified:
            full_obs = self.robot.get_observation()
        read_finished = time.perf_counter_ns()
        processor_started = read_finished
        if is_unified:
            combined_obs.update(full_obs)
        if getattr(self, "_d1b_diagnostics_enabled", False):
            self._last_d1b_processor_timings_ns = {}

        tick_pipeline_ok = True
        for side in ("right", "left"):
            controller_obs = controller_observations[side]

            if controller_obs["enabled"]:
                self.has_initial_position = False
                if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                    print(f"{side.capitalize()} Arm VR Position: {controller_obs['pos']}")
            else:
                if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                    print(f"{side.capitalize()} controller not enabled.")

            if is_unified:
                obs = full_obs
            else:
                arm = getattr(self.robot, f"{side}_arm")
                obs = arm.get_observation()
                combined_obs.update(obs)

            side_processor_started = time.perf_counter_ns()
            side_pipeline_ok = True
            try:
                joint_action = self.processors[side]((controller_obs, obs))
            except KinematicsNumericalFailure as exc:
                # F8/F8.1 fail-safe hold (same narrowed boundary as Single):
                # contain only the kinematics marker.  The healthy side keeps
                # its freshly computed action; the failed side gets a hold
                # slice (last-sent ``f"{side}_"`` slice, else the same-tick
                # obs side slice).  No re-latch/reset.
                side_pipeline_ok = False
                tick_pipeline_ok = False
                joint_action, hold_source = self._ik_failure_hold_action(obs, side=side)
                self._discard_haptic_cycle(side)
                self._report_ik_failure(side, exc, hold_source)
                if joint_action is None:
                    # Fail closed.  Unified: skip the whole combined send
                    # (a unified send_action cannot command one arm only,
                    # and any send would carry non-finite/fabricated
                    # values).  Legacy: an earlier healthy side may already
                    # have been sent inside the loop (cannot be undone);
                    # the failed side is left unsent and None keeps the
                    # caller from recording a partial combined action.
                    self._discard_haptic_cycle()
                    return None
            if side_pipeline_ok and getattr(self, "_d1b_diagnostics_enabled", False):
                state = getattr(self.processors[side], "_d1b_stage_state", None)
                side_times = dict(state.get("timings_ns", {})) if isinstance(state, dict) else {}
                side_times["processor_total"] = max(0, time.perf_counter_ns() - side_processor_started)
                gain = getattr(self.processors[side].steps[1], "_d1b_gain_diagnostic", {})
                side_times["arc_gain"] = dict(gain) if isinstance(gain, dict) else {}
                self._last_d1b_processor_timings_ns = dict(self._last_d1b_processor_timings_ns or {})
                self._last_d1b_processor_timings_ns[side] = side_times
            joint_action = self._apply_base_button_control(joint_action, obs, controller_obs)

            if not is_unified:
                returned_action = arm.send_action(joint_action)
                if isinstance(returned_action, Mapping):
                    aligned = self._align_legacy_sent_action(
                        side, joint_action, returned_action
                    )
                    sent_action.update(aligned)
                    self._publish_joint_clamp_feedback(
                        joint_action, aligned, hand=side
                    )

            combined_action.update(joint_action)

        processor_finished = time.perf_counter_ns()
        send_started = processor_finished
        if is_unified:
            self._last_sent_action, self._last_present_pos_reuse = self._d4c_bi_send(
                combined_action, full_obs, read_finished, send_started
            )
            if isinstance(self._last_sent_action, Mapping):
                for side in ("right", "left"):
                    prefix = f"{side}_"
                    requested_side = {
                        key: value
                        for key, value in combined_action.items()
                        if isinstance(key, str) and key.startswith(prefix)
                    }
                    sent_side = {
                        key: value
                        for key, value in self._last_sent_action.items()
                        if isinstance(key, str) and key.startswith(prefix)
                    }
                    self._publish_joint_clamp_feedback(
                        requested_side, sent_side, hand=side
                    )
        else:
            self._last_sent_action = sent_action
            self._last_present_pos_reuse = {
                side: {"reused": False, "age_ms": None, "fallback_reason": "unsupported"}
                for side in ("left", "right")
            }
        send_finished = time.perf_counter_ns()

        # Merge any full-system observations (e.g. cameras) missing from combined_obs
        if not is_unified and hasattr(self.robot, "get_observation"):
            full_obs = self.robot.get_observation()
            for key in full_obs:
                if key not in combined_obs:
                    combined_obs[key] = full_obs[key]

        self._last_teleop_timing_ns = (
            (
                read_finished - read_started,
                processor_finished - processor_started,
                send_finished - send_started,
            )
            if is_unified
            else None
        )
        self._flush_haptic_cycle()
        if tick_pipeline_ok:
            self._note_ik_pipeline_success()
        return combined_obs, combined_action

    def _d4c_bi_send(self, combined_action, full_obs, read_finished_ns, send_started_ns):
        """D4C gated dual-arm send over the unified robot boundary.

        Fail-closed: the unified Bi boundary always takes the plain vendor
        ``send_action(combined_action)`` path (no ``present_pos`` fan-out
        from the controller). Per-side telemetry reports
        ``{"reused": False, "age_ms": None, "fallback_reason": "unsupported"}``.
        No positions are stored.
        """
        sides = ("left", "right")
        reuse = {
            side: {"reused": False, "age_ms": None, "fallback_reason": "unsupported"}
            for side in sides
        }
        return self.robot.send_action(combined_action), reuse


def build_controller(robot: Robot, cfg: RobotConfig) -> Controller:
    """Create the appropriate controller dynamically based on the configuration."""
    num_arms = len(cfg.arms)
    
    if num_arms == 1:
        return SingleController(robot, cfg)
    elif num_arms == 2:
        return BiController(robot, cfg)
        
    raise ValueError(f"Unsupported number of arms in configuration: {num_arms}")

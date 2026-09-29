from dataclasses import dataclass, field
import logging
import time
import math
import os
from collections.abc import Callable, Mapping

import numpy as np
from lerobot.configs.types import FeatureType, PipelineFeatureType, PolicyFeature
from lerobot.model.kinematics import RobotKinematics
from lerobot.processor import (
    ProcessorStepRegistry,
    RobotAction,
    RobotActionProcessorStep,
    RobotObservation,
    RobotProcessorPipeline,
)
from lerobot.processor.converters import (
    robot_action_observation_to_transition,
    transition_to_robot_action,
)

try:
    from lerobot.robots.so_follower.robot_kinematic_processor import (
        EEBoundsAndSafety,
        EEReferenceAndDelta as _LeRobotEEReferenceAndDelta,
        GripperVelocityToJoint,
        InverseKinematicsEEToJoints,
    )
except ImportError:
    # v0.5+ sometimes renames this directory
    from lerobot.robots.so100_follower.robot_kinematic_processor import (
        EEBoundsAndSafety,
        EEReferenceAndDelta as _LeRobotEEReferenceAndDelta,
        GripperVelocityToJoint,
        InverseKinematicsEEToJoints,
    )
from lerobot.utils.rotation import Rotation
from telerobot.controller.smoothing.motion_smoother import MotionSmoother
from telerobot.controller.teleop_math import (
    natural_wrist_arc_position,
    quaternion_conjugate,
    quaternion_multiply,
    quaternion_to_rotation_vector,
    shared_wrist_pivot,
    unwrap_rotation_vector,
)
from telerobot.logger import get_logger


# F8.1 narrowed containment seam: only the two justified per-tick numerical
# failure origins are contained by the controller (a corrupt joint read
# reaching the EE-reference numerics, or the placo IK solver).  The marker
# below is raised ONLY around those two sub-calls; every other stage's
# RuntimeError/ValueError/TypeError propagates exactly as pre-F8.
class KinematicsNumericalFailure(Exception):
    """Marker for a proven per-tick kinematics numerical failure.

    ``stage`` is ``"ee_reference"`` (LeRobot numerical reference/quaternion
    path inside ``EEReferenceAndDelta.super().action``) or ``"ik"`` (the
    placo solver invocation inside the IK step); ``original`` is the
    underlying ``RuntimeError``/``ValueError``.  The controller contains
    only this marker, so unrelated programming errors from mapper/smoothing,
    Natural Arc, safety, or gripper stages can never be converted into the
    safe-hold path.
    """

    def __init__(self, stage: str, original: BaseException):
        self.stage = stage
        self.original = original
        super().__init__(f"[{stage}] {original!r}")


# Runtime failure classes for which a single natural-arc frame degrades to
# the legacy fixed-TCP path (malformed FK/observation numerics, missing
# observation keys, transient solver glitches).  Genuinely unexpected
# programming errors (e.g. AttributeError) are deliberately excluded so they
# still raise instead of being hidden at 30 Hz.
_NATURAL_ARC_FALLBACK_ERRORS = (
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    ArithmeticError,
    RuntimeError,
)


# E1 Temporary Precision Mode multiplier, defined once in this module: when
# the session-global precision flag is ON, every user-commanded manipulation
# motion (translation, rotation, wrist roll accumulation, gripper velocity)
# is scaled by exactly this factor relative to the configured
# workspace/speed values. OFF applies exactly 1.0, so D behavior is
# bit-identical when precision is off. No other 0.5 literal in this module
# implements precision scaling.
PRECISION_MULTIPLIER = 0.5


@dataclass
class EEReferenceRotation:
    """Shared latched EE reference rotation (mapper <- EE reference stage).

    WHY this exists: the controller orientation delta is world/spatial, while
    LeRobot's EE reference stage applies a reference-local delta
    (``R_desired = R_ee_ref @ Rodrigues(target_w)``). The mapper must therefore
    conjugate its world-frame delta through the latched EE reference rotation
    ``R`` before emitting ``target_w``. The EE stage publishes its already
    latched ``reference_ee_pose[:3, :3]`` here after the base step latches, so
    the mapper reads exactly the reference the downstream stage uses. No new
    robot reads: this only forwards an already-latched pose.
    """

    rotation: np.ndarray | None = None


def _rotvec_to_quat_xyzw(rotvec: np.ndarray) -> tuple[float, float, float, float]:
    """Exponential map: rotation vector (rad) -> ``[x, y, z, w]`` quaternion."""
    quat = Rotation.from_rotvec(np.asarray(rotvec, dtype=float)).as_quat()
    return (float(quat[0]), float(quat[1]), float(quat[2]), float(quat[3]))


@dataclass
class EEReferenceAndDelta(_LeRobotEEReferenceAndDelta):
    """LeRobot EE reference stage with the optional Natural Wrist Arc target.

    Natural Arc is deliberately implemented at the Cartesian reference
    boundary: the normal EE safety, clamp, and IK stages remain unchanged.  In
    the default mode this class delegates directly to LeRobot's implementation
    so B6.2/B6.3 fixed-TCP behavior is byte-for-byte equivalent at the action
    contract.  The robot wrist geometry is read from the same production
    Placo robot used by ``SORobotKinematics``; no wrist-calibration
    values are involved.
    """

    natural_wrist_arc: bool = False
    _natural_wrist_pivot_world: np.ndarray | None = field(default=None, init=False, repr=False)
    _natural_pivot_to_tcp_local: np.ndarray | None = field(default=None, init=False, repr=False)
    _natural_relatch_required: bool = field(default=False, init=False, repr=False)
    _d1b_gain_diagnostic: dict = field(default_factory=dict, init=False, repr=False)
    _d1b_diagnostics_enabled: bool = field(
        default_factory=lambda: os.getenv("TELEROBOT_D1B_DIAGNOSTICS", "0") == "1",
        init=False,
        repr=False,
    )
    # Shared holder the mapper reads for the spatial-world orientation path.
    # Wired once by build_vr_to_arm_processor (constructor injection); the
    # stage publishes its latched reference rotation here after every base
    # step so the mapper sees the same reference the delta is applied to.
    ee_reference: EEReferenceRotation | None = field(default=None, repr=False)

    def publish_ee_reference(self) -> None:
        """Publish the latched EE reference rotation to the shared holder.

        Called after the base step has run (which is where the latch
        happens), on every return path. A missing/unusable reference is
        published as None; the mapper then holds orientation (zero delta).
        """
        holder = self.ee_reference
        if holder is None:
            return
        reference = getattr(self, "reference_ee_pose", None)
        if reference is None:
            holder.rotation = None
            return
        matrix = np.asarray(reference, dtype=float)
        if matrix.shape != (4, 4) or not np.all(np.isfinite(matrix)):
            holder.rotation = None
            return
        holder.rotation = np.asarray(matrix[:3, :3], dtype=float)

    def _action_and_publish(self, action):
        """Run the base EE reference step, publish the latched reference, return.

        F8.1: only this ``super().action`` delegation (the LeRobot numerical
        reference/quaternion path, where a corrupt joint read surfaces as
        the ``Rotation.from_matrix`` ValueError from
        ``lerobot/utils/rotation.py``) is guarded.  The Natural Arc code,
        frame lookups, and fallback logic in ``action()`` stay outside the
        guard and keep their pre-F8 propagation behavior.
        """
        try:
            result = super().action(action)
        except (RuntimeError, ValueError) as exc:
            raise KinematicsNumericalFailure("ee_reference", exc) from exc
        self.publish_ee_reference()
        return result

    @staticmethod
    def _transition_observation(step):
        transition = getattr(step, "transition", None)
        if transition is None:
            return None
        observation = transition.get("observation")
        if observation is not None:
            return observation
        # Newer LeRobot releases use TransitionKey; importing it lazily keeps
        # this fork compatible with the older processor API used by B6.2.
        try:
            from lerobot.processor import TransitionKey

            return transition.get(TransitionKey.OBSERVATION)
        except (ImportError, AttributeError):
            return None

    def _latch_natural_geometry(
        self, t_curr: np.ndarray, reference_rotation: np.ndarray | None = None
    ) -> None:
        """Latch the pivot-centered arc geometry for this engagement.

        The offset is expressed in the frame the EE reference stage will use
        this frame (``reference_rotation``): ``d = R_used^T (p_curr - C0)``.
        On the normal path the used reference is the current TCP itself, so
        this is exactly the spec formula ``d_local = R0^T (p0 - C0)``.
        """
        robot = getattr(self.kinematics, "robot", None)
        get_frame = getattr(robot, "get_T_world_frame", None)
        if not callable(get_frame):
            # Test doubles and old kinematics wrappers may expose only TCP FK.
            # Falling back to the current TCP gives a bounded zero-length arc,
            # while production SORobotKinematics always supplies both frames.
            flex = np.asarray(t_curr, dtype=float)
            roll = np.asarray(t_curr, dtype=float)
        else:
            try:
                flex = np.asarray(get_frame("wrist_link"), dtype=float)
                roll = np.asarray(get_frame("gripper_link"), dtype=float)
            except (KeyError, RuntimeError, TypeError, ValueError):
                flex = np.asarray(t_curr, dtype=float)
                roll = np.asarray(t_curr, dtype=float)
        if flex.shape != (4, 4) or roll.shape != (4, 4):
            flex = np.asarray(t_curr, dtype=float)
            roll = np.asarray(t_curr, dtype=float)
        tcp_position = np.asarray(t_curr[:3, 3], dtype=float)
        if reference_rotation is None:
            tcp_rotation = np.asarray(t_curr[:3, :3], dtype=float)
        else:
            tcp_rotation = np.asarray(reference_rotation, dtype=float)
        flex_origin = np.asarray(flex[:3, 3], dtype=float)
        roll_origin = np.asarray(roll[:3, 3], dtype=float)
        flex_axis = np.asarray(flex[:3, :3], dtype=float) @ np.array((0.0, 0.0, 1.0))
        roll_axis = np.asarray(roll[:3, :3], dtype=float) @ np.array((0.0, 0.0, 1.0))
        if not (
            np.all(np.isfinite(tcp_position))
            and np.all(np.isfinite(tcp_rotation))
            and np.all(np.isfinite(flex_origin))
            and np.all(np.isfinite(roll_origin))
            and np.all(np.isfinite(flex_axis))
            and np.all(np.isfinite(roll_axis))
        ):
            # A non-finite latch input (e.g. a transient NaN/Inf FK result)
            # must fail before any state is stored: the caller degrades this
            # frame to the legacy path and the next valid frame re-latches.
            raise ValueError("natural_wrist_arc latch inputs must be finite")
        try:
            pivot, axis_gap = shared_wrist_pivot(flex_origin, flex_axis, roll_origin, roll_axis)
        except ValueError:
            # The axes are degenerate/parallel only for a malformed or
            # unsupported frame (or a test double without wrist frames);
            # retain the wrist-flex frame origin as a bounded fallback.
            # The gap sentinel stays finite (inf, never NaN) so it cannot
            # leak NaN into logs or downstream consumers.
            pivot = flex_origin.copy()
            axis_gap = float("inf")
        self._natural_wrist_pivot_world = np.asarray(pivot, dtype=float)
        self._natural_pivot_to_tcp_local = tcp_rotation.T @ (
            tcp_position - self._natural_wrist_pivot_world
        )
        if get_logger().isEnabledFor(logging.DEBUG):
            get_logger().debug(
                "natural_wrist_arc geometry latched wrist_pivot=%s "
                "pivot_to_tcp_offset=%s axis_gap_m=%.6g",
                tuple(float(value) for value in self._natural_wrist_pivot_world),
                tuple(float(value) for value in self._natural_pivot_to_tcp_local),
                float(axis_gap),
            )

    def set_natural_wrist_arc(self, active: bool) -> bool:
        changed = self.natural_wrist_arc != bool(active)
        self.natural_wrist_arc = bool(active)
        if changed:
            # Drop any latched pivot/offset so a stale pivot can never be
            # reused; the next enabled frame re-latches geometry even when the
            # base EE reference is already latched (mid-engagement toggle).
            # The flag is consumed at latch.  The Controller path still
            # performs exactly one release/rearm via release_teleop_input;
            # no reset is issued here.  Consumption order is explicit: that
            # same-transaction release_teleop_input -> reset() clears this
            # flag again before the next frame, and the relatch still happens
            # through the `pivot is None` arm, so no second reset is added.
            self._natural_wrist_pivot_world = None
            self._natural_pivot_to_tcp_local = None
            self._natural_relatch_required = True
            get_logger().debug(
                "natural_wrist_arc state requested=%s effective=%s relatch=true",
                bool(active),
                bool(active),
            )
        return changed

    def action(self, action):
        if self._d1b_diagnostics_enabled:
            self._d1b_gain_diagnostic = {}
        if not self.natural_wrist_arc:
            if self._d1b_diagnostics_enabled:
                try:
                    standard = tuple(
                        float(action.get(f"target_{axis}", 0.0)) * float(self.end_effector_step_sizes[axis])
                        for axis in ("x", "y", "z")
                    )
                    rotation = tuple(float(action.get(f"target_w{axis}", 0.0)) for axis in ("x", "y", "z"))
                    self._d1b_gain_diagnostic = {
                        "arc_enabled": False,
                        "standard_translation_m": standard,
                        "controller_rotation_delta": rotation,
                        "arc_rotation_translation_m": (0.0, 0.0, 0.0),
                        "target_displacement_magnitude_before_safety": math.sqrt(sum(value * value for value in standard)),
                    }
                except (TypeError, ValueError, KeyError, OverflowError):
                    self._d1b_gain_diagnostic = {}
            return self._action_and_publish(action)

        observation = self._transition_observation(self)
        if not isinstance(observation, Mapping):
            # Preserve the base processor's error behavior when observations
            # are unavailable rather than manufacturing a target from stale FK.
            return self._action_and_publish(action)
        # The natural-arc rewrite below must never mutate the caller's dict
        # in place: fallback passes this original straight to the base step.
        original_action = action
        try:
            q_raw = np.array(
                [
                    float(value)
                    for key, value in observation.items()
                    if isinstance(key, str)
                    and key.endswith(".pos")
                    and key.removesuffix(".pos") in self.motor_names
                ],
                dtype=float,
            )
            t_curr = np.asarray(self.kinematics.forward_kinematics(q_raw), dtype=float)
            enabled = bool(action.get("enabled"))
            # Compute the single reference the base class will use this frame:
            # on a rising enable edge (or with no latched reference) the base
            # step re-latches reference_ee_pose = t_curr inside super().action,
            # so a stale reference must not combine a fresh latch offset with
            # an old rotation here (tens-of-mm jump on re-enable/direct toggle).
            if (
                enabled
                and self.use_latched_reference
                and self._prev_enabled
                and self.reference_ee_pose is not None
            ):
                used_reference = np.asarray(self.reference_ee_pose, dtype=float)
            else:
                used_reference = np.asarray(t_curr, dtype=float)
            if enabled and (
                not self._prev_enabled
                or self.reference_ee_pose is None
                or self._natural_relatch_required
                or self._natural_wrist_pivot_world is None
            ):
                self._latch_natural_geometry(t_curr, used_reference[:3, :3])
                self._natural_relatch_required = False

            if enabled and self._natural_wrist_pivot_world is not None:
                # The base step applies R_ref @ R_delta and adds translation in the
                # robot base frame.  Convert the pivot-centered absolute target
                # back into that same delta contract before delegating.
                wx = float(action.get("target_wx", 0.0))
                wy = float(action.get("target_wy", 0.0))
                wz = float(action.get("target_wz", 0.0))
                ref_rotation = np.asarray(used_reference[:3, :3], dtype=float)
                delta_translation = np.array(
                    [
                        float(action.get("target_x", 0.0)) * self.end_effector_step_sizes["x"],
                        float(action.get("target_y", 0.0)) * self.end_effector_step_sizes["y"],
                        float(action.get("target_z", 0.0)) * self.end_effector_step_sizes["z"],
                    ],
                    dtype=float,
                )
                natural_target, _ = natural_wrist_arc_position(
                    ref_rotation,
                    (wx, wy, wz),
                    self._natural_wrist_pivot_world,
                    self._natural_pivot_to_tcp_local,
                    translation_delta_world_m=delta_translation,
                )
                ref_position = np.asarray(used_reference[:3, 3], dtype=float)
                if self._d1b_diagnostics_enabled:
                    try:
                        self._d1b_gain_diagnostic = {
                            "arc_enabled": True,
                            "standard_translation_m": tuple(float(v) for v in delta_translation),
                            "controller_rotation_delta": (wx, wy, wz),
                            "arc_rotation_translation_m": tuple(
                                float(v) for v in natural_target - ref_position - delta_translation
                            ),
                            "target_displacement_magnitude_before_safety": float(
                                np.linalg.norm(natural_target - ref_position)
                            ),
                        }
                    except Exception:
                        self._d1b_gain_diagnostic = {}
                action = dict(action)
                action["target_x"] = float(natural_target[0] - ref_position[0]) / self.end_effector_step_sizes["x"]
                action["target_y"] = float(natural_target[1] - ref_position[1]) / self.end_effector_step_sizes["y"]
                action["target_z"] = float(natural_target[2] - ref_position[2]) / self.end_effector_step_sizes["z"]
                if get_logger().isEnabledFor(logging.DEBUG):
                    get_logger().debug(
                        "natural_wrist_arc target effective=true "
                        "orientation_arc_m=%s",
                        tuple(float(value) for value in natural_target - ref_position - delta_translation),
                    )
        except _NATURAL_ARC_FALLBACK_ERRORS as exc:
            # Natural-arc-only runtime failures (malformed FK/observation,
            # explicit None numerics, transient FK glitches) degrade this
            # frame to the legacy fixed-TCP path.  Unexpected programming
            # errors (e.g. AttributeError) propagate.  The base call itself
            # stays outside this guard so failures from super().action still
            # raise exactly as before.
            get_logger().warning(
                "natural_wrist_arc frame fell back to the fixed-TCP path: %r",
                exc,
                exc_info=True,
            )
            # A failed latch frame may have stored a corrupt (e.g. NaN)
            # pivot/offset before the finite-vector check rejected it.  Clear
            # it so the next valid frame re-latches cleanly instead of
            # failing every remaining frame of this engagement.
            self._natural_wrist_pivot_world = None
            self._natural_pivot_to_tcp_local = None
            return self._action_and_publish(original_action)

        return self._action_and_publish(action)

    def reset(self):
        super().reset()
        # This also clears a pending-relatch flag set by set_natural_wrist_arc
        # in the same controller transaction (toggle, then one
        # release_teleop_input here): the cleared pivot (None) is what forces
        # the next-frame relatch, so no second reset is needed anywhere.
        self._natural_wrist_pivot_world = None
        self._natural_pivot_to_tcp_local = None
        self._natural_relatch_required = False


# F6 stale-input safety: neutral points of the velocity/incremental wire
# inputs. The frontend resolver synthesizes EVERY gripper motion command
# (analog holders on grip/trigger/sticks, digital open/close on faces) into
# the wire ``trigger`` field (0.5 = hold-neutral, zero velocity) and EVERY
# wrist-roll command (analog holders, digital left/right on faces) into the
# wire ``joystickX`` field (0 = no roll rate). Zeroing exactly these two
# fields on stale ticks therefore freezes all incremental motion under every
# binding scheme while leaving the absolute inputs (pos/rot/enabled/
# precision) untouched.
STALE_INPUT_TRIGGER_NEUTRAL = 0.5
STALE_INPUT_JOYSTICK_NEUTRAL = 0.0


def sanitize_stale_controller_observation(vr_obs):
    """Return a control-only copy of a retained frame with stale hold applied.

    On ticks where the teleop loop re-consumes an already-consumed frame
    (``input_metadata["fresh"] is False``), the retained absolute inputs
    (Cartesian pose, orientation, ``enabled`` clutch, precision) must keep
    holding exactly as today, but the velocity/incremental inputs must not
    integrate again: the copy pins ``joystickX`` to 0 (wrist roll stops
    accumulating, and a stale roll can no longer hold ``control_enabled``
    true via the ``enabled or roll`` path) and ``trigger`` to 0.5 neutral
    (gripper velocity commands zero). The caller's frame is never mutated,
    so the raw diagnostic capture, Teleop Trace, and telemetry snapshots
    taken from the retained frame stay byte-identical.

    Only keys already present on a side packet are overwritten: a packet
    missing ``joystickX``/``trigger`` stays malformed so controller
    validation still releases exactly as before. Non-mapping keys
    (``sequence``, ``action``, ``pos``/``rot``/``enabled``/``precision``,
    buttons) pass through by reference-safe copy unchanged.
    """
    if not isinstance(vr_obs, Mapping):
        return vr_obs
    sanitized = dict(vr_obs)
    for side in ("left", "right"):
        packet = sanitized.get(side)
        if not isinstance(packet, Mapping):
            continue
        packet = dict(packet)
        if "joystickX" in packet:
            packet["joystickX"] = STALE_INPUT_JOYSTICK_NEUTRAL
        if "trigger" in packet:
            packet["trigger"] = STALE_INPUT_TRIGGER_NEUTRAL
        sanitized[side] = packet
    return sanitized


@ProcessorStepRegistry.register("map_vr_action_to_robot_action")
@dataclass
class MapVRActionToRobotAction(RobotActionProcessorStep):
    """
    Maps VR pose actions to robot end-effector deltas.

    Control scheme:
    - Grip/enabled: sculpting / relative pose control.
    - Trigger: gripper open/close velocity.
    - Thumbstick X: wrist/gripper roll while sculpting.
    - A/B buttons: base rotation is handled later in controller.py.

    Position and rotation remain trigger-latched relative to grip engagement,
    preserving the mannequin/sculpting behavior.
    """

    _enabled_prev: bool = field(default=False, init=False, repr=False)
    # Explicit sentinel for the no-teleport invariant.  A stale/disconnected
    # input must re-latch the current controller pose before any delta can be
    # emitted, even if the next packet arrives with enabled=True.
    _pending_latch: bool = field(default=True, init=False, repr=False)
    _pos_reference: tuple[float, float, float] | None = field(default=None, init=False, repr=False)
    # Raw wire-quaternion latch ([x, y, z, w]) for the spatial-world
    # orientation path. Latched at the rising edge, cleared on release and
    # reset; the latch frame emits an exactly-zero delta.
    _quat_reference: tuple[float, float, float, float] | None = field(default=None, init=False, repr=False)

    position_scale: float = 1.0
    rotation_scale: float = 1.0
    gripper_trigger_mode: str = "Press Trigger to Open"
    motion_smoothing: str = "Balanced"
    gripper_speed_scale: float = 1.0
    # Shared latched EE reference rotation, wired once by
    # build_vr_to_arm_processor (constructor injection). The mapper reads the
    # rotation through ee_reference_rotation(); when it is unavailable the
    # mapper holds orientation (zero delta).
    ee_reference: EEReferenceRotation | None = field(default=None, repr=False)
    _motion_smoother: MotionSmoother = field(default_factory=MotionSmoother, init=False, repr=False)

    # Thumbstick-controlled wrist roll.
    # This accumulates while grip/sculpting is enabled, making the thumbstick
    # behave like a slow roll velocity control.
    wrist_roll_rate: float = 0.7  # radians/second at full thumbstick
    # E1 universal wrist roll speed scale (Slow=1.125, Normal=1.5, Fast=1.875:
    # linear symmetric effective rates 0.7875/1.05/1.3125 rad/s over the 0.7
    # base). The default stays 1.0: direct mapper construction without runtime
    # settings keeps its historical 0.7 rad/s neutral rate; the runtime layer
    # resolves the persisted Normal mode to 1.5.
    wrist_roll_speed_scale: float = 1.0
    _wrist_roll_offset: float = field(default=0.0, init=False, repr=False)
    _last_roll_time: float | None = field(default=None, init=False, repr=False)
    # E1 session-global precision level as last observed on the wire. Reset
    # to OFF by reset_input_state (release/new session); the per-packet flag
    # is the browser-side source of truth afterwards.
    _precision_active: bool = field(default=False, init=False, repr=False)
    # F7 winding-aware orientation tracking for the precision-toggle rebase.
    # ``_unwrapped_world_rotvec`` is the continuous world-frame delta (may
    # exceed pi after winding or a ratio-scaled rebase); it is advanced every
    # engaged tick but only feeds the emitted target while
    # ``_orientation_rebase_active`` is set (first ratio!=1 transition until
    # latch/release/reset), so the ordinary no-toggle path stays
    # bit-identical.
    _unwrapped_world_rotvec: np.ndarray | None = field(default=None, init=False, repr=False)
    _orientation_rebase_active: bool = field(default=False, init=False, repr=False)

    def reset_input_state(self) -> None:
        """Forget controller latches without rebuilding the robot pipeline."""
        self._enabled_prev = False
        self._pending_latch = True
        self._pos_reference = None
        self._quat_reference = None
        self._wrist_roll_offset = 0.0
        self._last_roll_time = None
        self._precision_active = False
        self._unwrapped_world_rotvec = None
        self._orientation_rebase_active = False
        self._motion_smoother.reset()

    def __post_init__(self) -> None:
        # Permanent startup audit: exactly one line naming the orientation path.
        get_logger().info("orientation mapping: spatial-world")

    def ee_reference_rotation(self) -> np.ndarray | None:
        """Return the latched EE reference rotation, or None when unavailable.

        The shared holder is published by the EE reference stage after it
        latches; isolated mapper instances without pipeline wiring read None
        here and hold orientation (see the single guard in action()).
        """
        holder = self.ee_reference
        if holder is None:
            return None
        rotation = holder.rotation
        if rotation is None:
            return None
        matrix = np.asarray(rotation, dtype=float)
        if matrix.shape != (3, 3) or not np.all(np.isfinite(matrix)):
            return None
        return matrix

    def _deadzone(self, value: float, threshold: float = 0.15) -> float:
        return 0.0 if abs(value) < threshold else value

    def update_runtime_settings(
        self,
        position_scale: float | None = None,
        rotation_scale: float | None = None,
        gripper_trigger_mode: str | None = None,
        motion_smoothing: str | None = None,
        gripper_speed_scale: float | None = None,
        wrist_roll_speed_scale: float | None = None,
        defer_reset: bool = False,
        **_legacy,
    ) -> bool:
        """Update live teleop settings without rebuilding the processor pipeline.

        If scale changes while sculpting is active, clear the pose latch so the
        next VR action re-latches at the current hand pose instead of causing a jump.

        ``defer_reset`` is used only by :class:`Controller` while it owns a
        complete natural-arc mode transaction.  That transaction
        resets the mapper together with downstream state through one
        ``release_teleop_input`` call.  Direct mapper callers retain the
        historical local reset by leaving this false.

        Abandoned wrist-pivot keys are ignored when present in legacy
        callers; they can never become active.
        """
        # A shelved reduced_wrist_orientation key and any abandoned
        # wrist-pivot keys are ignored, never applied.
        _legacy.pop("reduced_wrist_orientation", None)
        _legacy.pop("wrist_pivot_mode", None)
        _legacy.pop("wrist_pivot_offset", None)
        _legacy.pop("wrist_pivot_hand", None)
        _legacy.pop("wrist_pivot_compensation", None)
        changed = False
        scale_changed = False
        needs_reset = False

        if position_scale is not None:
            new_value = float(position_scale)
            if self.position_scale != new_value:
                self.position_scale = new_value
                changed = True
                scale_changed = True

        if rotation_scale is not None:
            new_value = float(rotation_scale)
            if self.rotation_scale != new_value:
                self.rotation_scale = new_value
                changed = True
                scale_changed = True

        if gripper_trigger_mode is not None:
            if gripper_trigger_mode not in ("Press Trigger to Close", "Press Trigger to Open"):
                gripper_trigger_mode = "Press Trigger to Open"

            if self.gripper_trigger_mode != gripper_trigger_mode:
                self.gripper_trigger_mode = gripper_trigger_mode
                changed = True

        if motion_smoothing is not None:
            new_value = str(motion_smoothing or "Off")
            if self.motion_smoothing != new_value:
                self.motion_smoothing = new_value
                self._motion_smoother.set_preset(new_value)
                changed = True

        if gripper_speed_scale is not None:
            new_value = float(gripper_speed_scale)
            if self.gripper_speed_scale != new_value:
                self.gripper_speed_scale = new_value
                changed = True

        # E1 wrist roll speed (and gripper speed above) apply live: they
        # scale velocities only, so no latch reset is needed.
        if wrist_roll_speed_scale is not None:
            new_value = float(wrist_roll_speed_scale)
            if self.wrist_roll_speed_scale != new_value:
                self.wrist_roll_speed_scale = new_value
                changed = True

        if scale_changed:
            needs_reset = True

        if needs_reset and not defer_reset:
            # Coalesce simultaneous source/scale changes into one relatch and
            # one smoother reset.  Direct mapper callers retain the same
            # safety invariant without observing an intermediate state.
            self.reset_input_state()

        return changed

    def action(self, action: RobotAction) -> RobotAction:
        """
        Convert VR controller pose into relative robot end-effector deltas.

        Grip/enabled controls sculpting. Trigger controls gripper velocity.
        Thumbstick X controls wrist roll while sculpting.
        """
        enabled = bool(action.pop("enabled"))
        joystickX = float(action.pop("joystickX", 0.0) or 0.0)

        # New frontend fields.
        # Missing trigger data is fail-safe hold-neutral, not a full-speed
        # gripper command.  Normal transport validation still requires the
        # field, but this protects direct pipeline callers too.
        raw_trigger = action.pop("trigger", 0.5)
        trigger = float(0.5 if raw_trigger is None else raw_trigger)
        trigger = max(0.0, min(1.0, trigger))
        action.pop("buttonA", None)
        action.pop("buttonB", None)
        action.pop("buttonsRaw", None)
        # E1 session-global precision level for this packet. Missing (old
        # captures/replay) means OFF; the transport already rejects
        # malformed non-bool values before they reach this mapper.
        precision = bool(action.pop("precision", False))

        pos = action.pop("pos")
        rot = action.pop("rot")

        if pos is None or rot is None:
            raise ValueError("pos and rot must be present in action")

        # Raw wire quaternion ([x, y, z, w]) for the spatial-world orientation
        # reference. Captured before `rot` is converted below.
        raw_quat = (float(rot[0]), float(rot[1]), float(rot[2]), float(rot[3]))

        # The backend consumes the grab-relative delta only.
        positional_source = pos

        mapped_pos = (
            -float(positional_source[2]),
            -float(positional_source[0]),
            float(positional_source[1]),
        )

        now = time.time()
        roll_input = self._deadzone(joystickX)

        # Grip still controls sculpting.
        # Thumbstick roll is allowed to control the wrist even when grip is not held.
        control_enabled = enabled or abs(roll_input) > 0.0

        # E1 precision scale for this frame: exactly 1.0 when OFF so D
        # behavior is bit-identical, PRECISION_MULTIPLIER when ON. It
        # composes with the configured workspace/speed scales at the same
        # application points below.
        old_precision_scale = PRECISION_MULTIPLIER if self._precision_active else 1.0
        precision_scale = PRECISION_MULTIPLIER if precision else 1.0

        if control_enabled:
            # Rising edge: grip/sculpting was just pressed.
            if (
                self._pending_latch
                or not self._enabled_prev
                or self._pos_reference is None
                or self._quat_reference is None
            ):
                self._pos_reference = mapped_pos
                self._quat_reference = raw_quat
                self._wrist_roll_offset = 0.0
                self._last_roll_time = now
                self._motion_smoother.reset()
                self._pending_latch = False
                # Fresh anchor: the latch frame emits an exactly-zero delta,
                # so the continuous track restarts at zero with the principal
                # (roundtrip) emission path.
                self._unwrapped_world_rotvec = np.zeros(3, dtype=float)
                self._orientation_rebase_active = False
                # A pending latch re-anchors at the current hand pose, so a
                # precision change on this frame needs no rebase: the fresh
                # references already emit a zero target under the new scale.
                self._precision_active = precision
                old_precision_scale = precision_scale
            elif precision != self._precision_active:
                # Mid-grab/mid-clutch toggle while latched: rebase the
                # position and rotation references so the commanded target is
                # continuous at the toggle instant (within float tolerance),
                # then the new multiplier applies immediately. The wrist roll
                # offset is already accumulated (no instant change), so only
                # future accumulation uses the new scale.
                ratio = old_precision_scale / precision_scale
                self._pos_reference = tuple(
                    mapped - (mapped - ref) * ratio
                    for mapped, ref in zip(mapped_pos, self._pos_reference)
                )
                # Rebase the stored reference quaternion so the pre-scale
                # world delta scales by `ratio` (w_new * ratio == w_old):
                # q_ref_new = inv(Exp(ratio * w_world)) * q_cur. F7: `w_world`
                # here is the winding-aware tracked delta (exact for ANY
                # angle, including >90 degrees where the principal Log folds),
                # not the principal fold, so `u_new = ratio * u_old` keeps
                # the emitted rotation exactly continuous; the track is set
                # to the scaled value for this same tick's emission below.
                w_principal_old = quaternion_to_rotation_vector(
                    quaternion_multiply(
                        raw_quat,
                        quaternion_conjugate(self._quat_reference),
                    )
                )
                w_old_world = unwrap_rotation_vector(
                    w_principal_old, self._unwrapped_world_rotvec
                )
                step_back = _rotvec_to_quat_xyzw(
                    np.asarray(w_old_world, dtype=float) * ratio
                )
                self._quat_reference = tuple(
                    float(v)
                    for v in quaternion_multiply(
                        quaternion_conjugate(step_back), raw_quat
                    )
                )
                self._unwrapped_world_rotvec = (
                    np.asarray(w_old_world, dtype=float) * ratio
                )
                self._orientation_rebase_active = True
                self._precision_active = precision

            # E1.4: Precision composes through the SAME scale path/semantics
            # as Workspace Scale (Normal workspace + Precision ON is exactly
            # 2:1 Delicate + Precision OFF on translation/rotation): the
            # effective scales are the per-frame product. Bit-exact: scaling
            # by 1.0 and 0.5 (powers of two) is exact, so d*(ps*prec) ==
            # (d*ps)*prec for normal doubles (proven numerically; see
            # tests/test_e1_precision_workspace_equivalence.py). Wrist roll
            # and gripper keep precision_scale exactly once below (they are
            # intentionally NOT workspace-scaled).
            effective_position_scale = self.position_scale * precision_scale
            effective_rotation_scale = self.rotation_scale * precision_scale

            target_x = (mapped_pos[0] - self._pos_reference[0]) * effective_position_scale
            target_y = (mapped_pos[1] - self._pos_reference[1]) * effective_position_scale
            target_z = (mapped_pos[2] - self._pos_reference[2]) * effective_position_scale

            # Spatial-world orientation: q_w = q_cur * inv(q_ref); the world
            # delta is remapped (M_pos) and conjugated into the reference-local
            # slot the EE stage applies (R_desired = R @ Rodrigues(target_w)).
            # Scale application, wrist roll, and smoothing below are unchanged.
            w_world = quaternion_to_rotation_vector(
                quaternion_multiply(
                    raw_quat, quaternion_conjugate(self._quat_reference)
                )
            )
            # F7: advance the winding-aware track every engaged tick. This
            # has no output effect while no rebase is active (the principal
            # value is still emitted below); it only records the continuous
            # branch so a later toggle rebase can scale it exactly.
            self._unwrapped_world_rotvec = unwrap_rotation_vector(
                w_world, self._unwrapped_world_rotvec
            )
            if self._orientation_rebase_active:
                w_use = self._unwrapped_world_rotvec
            else:
                w_use = w_world
            w_mapped = np.array(
                (-float(w_use[2]), -float(w_use[0]), float(w_use[1])),
                dtype=float,
            )
            ee_rotation = self.ee_reference_rotation()
            if ee_rotation is None:
                # EE reference unavailable while engaged: only possible when
                # the mapper is driven without pipeline wiring (isolated unit
                # tests). Hold orientation (zero delta); never feed raw
                # world-frame motion into the reference-local slot.
                target_wx = 0.0
                target_wy = 0.0
                target_wz = 0.0
            else:
                if self._orientation_rebase_active and (
                    float(np.linalg.norm(self._unwrapped_world_rotvec))
                    >= math.pi - 1e-9
                ):
                    # F7: linear adjoint w_bulk = R_ee^T @ w_mapped. The
                    # Exp->matrix->as_rotvec roundtrip below re-takes the
                    # principal Log and folds winding, which would destroy
                    # the u_new = ratio*u_old continuity for |u| >= pi; the
                    # adjoint keeps the emission chain linear in the
                    # continuous track. Below pi the roundtrip is kept for
                    # bit-identical values. (The 1e-9 guard keeps exactly-pi
                    # tracks, e.g. a doubled 90-degree hold, on the linear
                    # path where the principal Log tie-break is ambiguous.)
                    w_bulk = np.asarray(ee_rotation.T @ w_mapped, dtype=float)
                else:
                    w_bulk = (
                        Rotation.from_matrix(
                            ee_rotation.T
                            @ Rotation.from_rotvec(w_mapped).as_matrix()
                            @ ee_rotation
                        ).as_rotvec()
                    )
                target_wx = float(w_bulk[0]) * effective_rotation_scale
                target_wy = float(w_bulk[1]) * effective_rotation_scale
                target_wz = float(w_bulk[2]) * effective_rotation_scale

            # Thumbstick X now controls wrist/gripper roll.
            # Use time-based accumulation so the speed is stable even if loop FPS changes.
            if self._last_roll_time is None:
                self._last_roll_time = now

            dt = max(0.0, min(now - self._last_roll_time, 0.1))
            self._last_roll_time = now

            self._wrist_roll_offset += (
                roll_input
                * self.wrist_roll_rate
                * self.wrist_roll_speed_scale
                * precision_scale
                * dt
            )
            target_wz += self._wrist_roll_offset

        else:
            # When not sculpting, clear pose latch and wrist roll accumulation.
            self._pos_reference = None
            self._quat_reference = None
            self._wrist_roll_offset = 0.0
            self._last_roll_time = None
            self._unwrapped_world_rotvec = None
            self._orientation_rebase_active = False
            # Track the wire level while disengaged so no stale rebase can
            # arm; the next latch re-anchors under the then-current scale.
            self._precision_active = precision

            target_x = 0.0
            target_y = 0.0
            target_z = 0.0
            target_wx = 0.0
            target_wy = 0.0
            target_wz = 0.0

        self._enabled_prev = control_enabled

        target_x, target_y, target_z, target_wx, target_wy, target_wz = self._motion_smoother.smooth_targets(
            control_enabled,
            (target_x, target_y, target_z, target_wx, target_wy, target_wz),
            now=now,
            preset=self.motion_smoothing,
        )

        # Trigger controls gripper open/close.
        #
        # Because different gripper sign conventions exist, expose this as a GUI preference:
        # - "Press Trigger to Close": trigger pressed should close the gripper.
        # - "Press Trigger to Open":  trigger pressed should open the gripper.
        #
        # This remains bidirectional analog:
        # released raw 0.0 = full-scale one direction, half-press 0.5 =
        # neutral (zero velocity), pressed 1.0 = full-scale opposite direction.
        if self.gripper_trigger_mode == "Press Trigger to Open":
            gripper_vel = (trigger * 2.0) - 1.0
        else:
            gripper_vel = 1.0 - (trigger * 2.0)

        gripper_vel = gripper_vel * self.gripper_speed_scale * precision_scale

        action["enabled"] = control_enabled
        action["target_x"] = target_x
        action["target_y"] = target_y
        action["target_z"] = target_z
        action["target_wx"] = target_wx
        action["target_wy"] = target_wy
        action["target_wz"] = target_wz
        action["gripper_vel"] = gripper_vel
        return action

    def transform_features(
        self, features: dict[PipelineFeatureType, dict[str, PolicyFeature]]
    ) -> dict[PipelineFeatureType, dict[str, PolicyFeature]]:
        for feat in [
            "enabled",
            "pos",
            "rot",
            "trigger",
            "buttonA",
            "buttonB",
            "buttonsRaw",
            "precision",
        ]:
            features[PipelineFeatureType.ACTION].pop(feat, None)

        for feat in [
            "enabled",
            "target_x",
            "target_y",
            "target_z",
            "target_wx",
            "target_wy",
            "target_wz",
            "gripper_vel",
        ]:
            features[PipelineFeatureType.ACTION][f"{feat}"] = PolicyFeature(
                type=FeatureType.ACTION, shape=(1,)
            )

        return features


@dataclass
class ContainedInverseKinematicsEEToJoints(InverseKinematicsEEToJoints):
    """IK step that marks proven numerical solver failures for containment.

    F8.1: wraps ONLY the ``super().action`` invocation (missing-key checks,
    observation handling, and the placo ``solver.solve`` call inside
    LeRobot's implementation) and converts ``(RuntimeError, ValueError)``
    into ``KinematicsNumericalFailure("ik", ...)``.  Subclassing is safe
    here because the LeRobot base is a plain (non-frozen) dataclass with no
    extra ``__init__``/registry side effects, so ``reset()``,
    ``transform_features()``, and field defaults are inherited unchanged.
    """

    def action(self, action):
        try:
            return super().action(action)
        except (RuntimeError, ValueError) as exc:
            raise KinematicsNumericalFailure("ik", exc) from exc


def build_vr_to_arm_processor(
    motor_names: list[str],
    kinematics_solver: RobotKinematics,
    end_effector_step_sizes: dict[str, float],
    end_effector_bounds: dict[str, list[float]],
    max_ee_step_m: float,
    gripper_speed_factor: float,
    position_scale: float = 1.0,
    rotation_scale: float = 1.0,
    gripper_trigger_mode: str = "Press Trigger to Open",
    motion_smoothing: str = "Balanced",
    gripper_speed_scale: float = 1.0,
    wrist_roll_speed_scale: float = 1.0,
    natural_wrist_arc: bool = False,
    ee_observer: Callable[[str, RobotAction], None] | None = None,
    **_ignored,
) -> RobotProcessorPipeline[tuple[RobotAction, RobotObservation], RobotAction]:
    """Build pipeline to convert VR action to ee pose action to joint action."""
    # LeRobot invokes these hooks around every existing processor step.  Keep
    # the native step list unchanged and observe only EEBoundsAndSafety at its
    # stable position after EEReferenceAndDelta.
    safety_step_index = 2
    d1b_timing_enabled = os.getenv("TELEROBOT_D1B_DIAGNOSTICS", "0") == "1"
    d1b_stage_state = {"started": {}, "timings_ns": {}}
    stage_names = ("mapping_smoothing", "ee_reference_arc", "safety_clamp", "gripper_conversion", "ik")

    def observe_step(phase: str):
        def hook(index: int, transition) -> None:
            if d1b_timing_enabled:
                if phase == "before":
                    if index == 0:
                        d1b_stage_state["timings_ns"].clear()
                    d1b_stage_state["started"][index] = time.perf_counter_ns()
                else:
                    started = d1b_stage_state["started"].pop(index, None)
                    if started is not None and 0 <= index < len(stage_names):
                        d1b_stage_state["timings_ns"][stage_names[index]] = max(
                            0, time.perf_counter_ns() - started
                        )
            if ee_observer is None or index != safety_step_index:
                return
            action = transition.get("action") if isinstance(transition, Mapping) else None
            if isinstance(action, Mapping):
                ee_observer(phase, action)

        return hook

    before_step_hooks = [observe_step("before")] if ee_observer is not None or d1b_timing_enabled else []
    after_step_hooks = [observe_step("after")] if ee_observer is not None or d1b_timing_enabled else []
    # A shelved reduced key and any abandoned wrist-pivot keys in _ignored
    # are dropped, never applied.
    _ignored.pop("reduced_wrist_orientation", None)
    _ignored.pop("wrist_pivot_mode", None)
    _ignored.pop("wrist_pivot_offset", None)
    _ignored.pop("wrist_pivot_hand", None)
    _ignored.pop("wrist_pivot_compensation", None)
    # Shared latched EE reference rotation for the spatial-world orientation
    # path, wired once here via constructor injection (the steps list below
    # keeps its original inline construction style; no back-pointer wiring).
    ee_reference = EEReferenceRotation()
    pipeline = RobotProcessorPipeline[tuple[RobotAction, RobotObservation], RobotAction](
        steps=[
            MapVRActionToRobotAction(
                position_scale=position_scale,
                rotation_scale=rotation_scale,
                gripper_trigger_mode=gripper_trigger_mode,
                motion_smoothing=motion_smoothing,
                gripper_speed_scale=gripper_speed_scale,
                wrist_roll_speed_scale=wrist_roll_speed_scale,
                ee_reference=ee_reference,
            ),
            EEReferenceAndDelta(
                kinematics=kinematics_solver,
                end_effector_step_sizes=end_effector_step_sizes,
                motor_names=motor_names,
                use_latched_reference=True,
                natural_wrist_arc=natural_wrist_arc,
                ee_reference=ee_reference,
            ),
            EEBoundsAndSafety(
                end_effector_bounds=end_effector_bounds,
                max_ee_step_m=max_ee_step_m,
                # A transient XR packet must be clamped in live teleoperation;
                # raising here would terminate the 30 Hz safety loop.
                raise_on_jump=False,
            ),
            GripperVelocityToJoint(
                speed_factor=gripper_speed_factor,
            ),
            ContainedInverseKinematicsEEToJoints(
                kinematics=kinematics_solver,
                motor_names=motor_names,
                initial_guess_current_joints=True,
            ),
        ],
        before_step_hooks=before_step_hooks,
        after_step_hooks=after_step_hooks,
        to_transition=robot_action_observation_to_transition,
        to_output=transition_to_robot_action,
    )
    pipeline._d1b_stage_state = d1b_stage_state
    return pipeline

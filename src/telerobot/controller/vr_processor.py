from dataclasses import dataclass, field
import logging
import time
import math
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
    shared_wrist_pivot,
)
from telerobot.config import canonicalize_wrist_modes, normalize_wrist_pivot_mode
from telerobot.logger import get_logger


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


@dataclass
class EEReferenceAndDelta(_LeRobotEEReferenceAndDelta):
    """LeRobot EE reference stage with the optional Natural Wrist Arc target.

    Natural Arc is deliberately implemented at the Cartesian reference
    boundary: the normal EE safety, clamp, and IK stages remain unchanged.  In
    the default mode this class delegates directly to LeRobot's implementation
    so B6.2/B6.3 fixed-TCP behavior is byte-for-byte equivalent at the action
    contract.  The robot wrist geometry is read from the same production
    Placo robot used by ``SORobotKinematics``; no controller pivot calibration
    values are involved.
    """

    natural_wrist_arc: bool = False
    _natural_wrist_pivot_world: np.ndarray | None = field(default=None, init=False, repr=False)
    _natural_pivot_to_tcp_local: np.ndarray | None = field(default=None, init=False, repr=False)
    _natural_relatch_required: bool = field(default=False, init=False, repr=False)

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
        if not self.natural_wrist_arc:
            return super().action(action)

        observation = self._transition_observation(self)
        if not isinstance(observation, Mapping):
            # Preserve the base processor's error behavior when observations
            # are unavailable rather than manufacturing a target from stale FK.
            return super().action(action)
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
            return super().action(original_action)

        return super().action(action)

    def reset(self):
        super().reset()
        # This also clears a pending-relatch flag set by set_natural_wrist_arc
        # in the same controller transaction (toggle, then one
        # release_teleop_input here): the cleared pivot (None) is what forces
        # the next-frame relatch, so no second reset is needed anywhere.
        self._natural_wrist_pivot_world = None
        self._natural_pivot_to_tcp_local = None
        self._natural_relatch_required = False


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
    _rotvec_reference: tuple[float, float, float] | None = field(default=None, init=False, repr=False)

    position_scale: float = 1.0
    rotation_scale: float = 1.0
    gripper_trigger_mode: str = "Press Trigger to Open"
    motion_smoothing: str = "Balanced"
    gripper_speed_scale: float = 1.0
    # Pivot correction runs browser-side on absolute poses; these fields
    # only track the requested mode per hand so mode/calibration changes
    # still relatch safely.  ``None`` is the fail-safe representation for a
    # missing/invalid hand calibration.  Modes: "Off" / "On".
    wrist_pivot_mode: str = "Off"
    wrist_pivot_offset: tuple[float, float, float] | None = None
    wrist_pivot_hand: str | None = None
    _motion_smoother: MotionSmoother = field(default_factory=MotionSmoother, init=False, repr=False)

    # Thumbstick-controlled wrist roll.
    # This accumulates while grip/sculpting is enabled, making the thumbstick
    # behave like a slow roll velocity control.
    wrist_roll_rate: float = 0.7  # radians/second at full thumbstick
    _wrist_roll_offset: float = field(default=0.0, init=False, repr=False)
    _last_roll_time: float | None = field(default=None, init=False, repr=False)

    def reset_input_state(self) -> None:
        """Forget controller latches without rebuilding the robot pipeline."""
        self._enabled_prev = False
        self._pending_latch = True
        self._pos_reference = None
        self._rotvec_reference = None
        self._wrist_roll_offset = 0.0
        self._last_roll_time = None
        self._motion_smoother.reset()

    def set_wrist_pivot_state(
        self, mode, offset=None, *, hand: str | None = None
    ) -> bool:
        """Set the effective hand-specific pivot mode and safely relatch.

        ``offset=None`` is intentional: it means compensation was requested
        but this hand has no valid calibration, so the exact raw-position
        baseline remains active.  Stale ``True``/``"On"``/``"Full"``/``"Roll
        Only"`` spellings normalize to ``"On"``/``"Off"``; anything unknown
        falls back to ``"Off"``.
        """
        normalized = normalize_wrist_pivot_mode(mode)
        try:
            candidate = None if offset is None else tuple(float(v) for v in offset)
        except (TypeError, ValueError, OverflowError):
            candidate = None
        new_offset = (
            candidate
            if candidate is not None
            and len(candidate) == 3
            and all(math.isfinite(value) for value in candidate)
            else None
        )
        new_hand = None if hand is None else str(hand)
        changed = (
            normalize_wrist_pivot_mode(getattr(self, "wrist_pivot_mode", "Off")) != normalized
            or getattr(self, "wrist_pivot_offset", None) != new_offset
            or getattr(self, "wrist_pivot_hand", None) != new_hand
        )
        if changed:
            self.wrist_pivot_mode = normalized
            self.wrist_pivot_offset = new_offset
            self.wrist_pivot_hand = new_hand
            get_logger().debug(
                "wrist_pivot state hand=%s requested=%s effective=%s offset=%s relatch=true",
                new_hand,
                normalized,
                normalized != "Off" and new_offset is not None,
                new_offset,
            )
            self.reset_input_state()
        return changed

    def _deadzone(self, value: float, threshold: float = 0.15) -> float:
        return 0.0 if abs(value) < threshold else value

    def update_runtime_settings(
        self,
        position_scale: float | None = None,
        rotation_scale: float | None = None,
        gripper_trigger_mode: str | None = None,
        motion_smoothing: str | None = None,
        gripper_speed_scale: float | None = None,
        wrist_pivot_mode: str | None = None,
        wrist_pivot_offset=None,
        wrist_pivot_hand: str | None = None,
        defer_reset: bool = False,
        **_legacy,
    ) -> bool:
        """Update live teleop settings without rebuilding the processor pipeline.

        If scale changes while sculpting is active, clear the pose latch so the
        next VR action re-latches at the current hand pose instead of causing a jump.

        ``defer_reset`` is used only by :class:`Controller` while it owns a
        complete pivot-mode transaction.  That transaction
        resets the mapper together with downstream state through one
        ``release_teleop_input`` call.  Direct mapper callers retain the
        historical local reset by leaving this false.
        """
        # Stale aliases ("Full"/"Roll Only"/bool/"On") normalize to Off/On;
        # a shelved reduced_wrist_orientation key is ignored, never applied.
        if wrist_pivot_mode is None and "wrist_pivot_compensation" in _legacy:
            wrist_pivot_mode = _legacy["wrist_pivot_compensation"]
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

        if wrist_pivot_mode is not None:
            new_value = normalize_wrist_pivot_mode(wrist_pivot_mode)
            if normalize_wrist_pivot_mode(getattr(self, "wrist_pivot_mode", "Off")) != new_value:
                self.wrist_pivot_mode = new_value
                changed = True
                # Changing the positional source while latched would turn the
                # offset into a robot command.  Reuse the established safe
                # relatch primitive.
                needs_reset = True

        if wrist_pivot_hand is not None and getattr(self, "wrist_pivot_hand", None) != str(wrist_pivot_hand):
            self.wrist_pivot_hand = str(wrist_pivot_hand)
            changed = True
            needs_reset = True

        if (
            wrist_pivot_offset is not None
            or wrist_pivot_hand is not None
            or wrist_pivot_mode is not None
        ):
            try:
                candidate_offset = (
                    None
                    if wrist_pivot_offset is None
                    else tuple(float(v) for v in wrist_pivot_offset)
                )
            except (TypeError, ValueError, OverflowError):
                candidate_offset = None
            new_offset = (
                candidate_offset
                if candidate_offset is not None
                and len(candidate_offset) == 3
                and all(math.isfinite(value) for value in candidate_offset)
                else None
            )
            if getattr(self, "wrist_pivot_offset", None) != new_offset:
                self.wrist_pivot_offset = new_offset
                changed = True
                needs_reset = True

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

        pos = action.pop("pos")
        rot = action.pop("rot")

        if pos is None or rot is None:
            raise ValueError("pos and rot must be present in action")

        # Pivot correction now happens browser-side on absolute poses
        # (currentPivot = p + R*r minus referencePivot = p0 + R0*r, before
        # the grab-yaw transform). The backend consumes the relative delta
        # only, so no pivot math runs here: applying it to an already
        # grab-relative delta would double-correct. The pivot state fields
        # above remain for safe relatch/validation on mode/calibration
        # changes. ``apply_pivot_correction`` stays in teleop_math.py for
        # calibration/math only with no live caller here.
        positional_source = pos

        mapped_pos = (
            -float(positional_source[2]),
            -float(positional_source[0]),
            float(positional_source[1]),
        )

        # Exact B6.2 componentwise baseline (no mode-dependent mapping math).
        rot = Rotation.from_quat(rot)
        rotvec = rot.as_rotvec()
        mapped_rotvec = (
            -float(rotvec[1]),
            -float(rotvec[0]),
            -float(rotvec[2]),
        )

        now = time.time()
        roll_input = self._deadzone(joystickX)

        # Grip still controls sculpting.
        # Thumbstick roll is allowed to control the wrist even when grip is not held.
        control_enabled = enabled or abs(roll_input) > 0.0

        if control_enabled:
            # Rising edge: grip/sculpting was just pressed.
            if (
                self._pending_latch
                or not self._enabled_prev
                or self._pos_reference is None
                or self._rotvec_reference is None
            ):
                self._pos_reference = mapped_pos
                self._rotvec_reference = mapped_rotvec
                self._wrist_roll_offset = 0.0
                self._last_roll_time = now
                self._motion_smoother.reset()
                self._pending_latch = False

            target_x = (mapped_pos[0] - self._pos_reference[0]) * self.position_scale
            target_y = (mapped_pos[1] - self._pos_reference[1]) * self.position_scale
            target_z = (mapped_pos[2] - self._pos_reference[2]) * self.position_scale

            target_wx = (mapped_rotvec[0] - self._rotvec_reference[0]) * self.rotation_scale
            target_wy = (mapped_rotvec[1] - self._rotvec_reference[1]) * self.rotation_scale
            target_wz = (mapped_rotvec[2] - self._rotvec_reference[2]) * self.rotation_scale

            # Thumbstick X now controls wrist/gripper roll.
            # Use time-based accumulation so the speed is stable even if loop FPS changes.
            if self._last_roll_time is None:
                self._last_roll_time = now

            dt = max(0.0, min(now - self._last_roll_time, 0.1))
            self._last_roll_time = now

            self._wrist_roll_offset += roll_input * self.wrist_roll_rate * dt
            target_wz += self._wrist_roll_offset

        else:
            # When not sculpting, clear pose latch and wrist roll accumulation.
            self._pos_reference = None
            self._rotvec_reference = None
            self._wrist_roll_offset = 0.0
            self._last_roll_time = None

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

        gripper_vel = gripper_vel * self.gripper_speed_scale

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
    wrist_pivot_mode: str = "Off",
    wrist_pivot_offset=None,
    wrist_pivot_hand: str | None = None,
    natural_wrist_arc: bool = False,
    ee_observer: Callable[[str, RobotAction], None] | None = None,
    **_ignored,
) -> RobotProcessorPipeline[tuple[RobotAction, RobotObservation], RobotAction]:
    """Build pipeline to convert VR action to ee pose action to joint action."""
    # LeRobot invokes these hooks around every existing processor step.  Keep
    # the native step list unchanged and observe only EEBoundsAndSafety at its
    # stable position after EEReferenceAndDelta.
    safety_step_index = 2

    def observe_step(phase: str):
        def hook(index: int, transition) -> None:
            if ee_observer is None or index != safety_step_index:
                return
            action = transition.get("action") if isinstance(transition, Mapping) else None
            if isinstance(action, Mapping):
                ee_observer(phase, action)

        return hook

    before_step_hooks = [observe_step("before")] if ee_observer is not None else []
    after_step_hooks = [observe_step("after")] if ee_observer is not None else []
    # Stale "Full"/"Roll Only"/bool/"On" spellings normalize to Off/On; a
    # shelved reduced key in _ignored is dropped, never applied.
    # Defense-in-depth: if the mapper is ever built while Natural Arc is
    # On, the pivot is forced Off here too (the controller already
    # canonicalizes; this keeps the pipeline safe against direct callers).
    if "wrist_pivot_compensation" in _ignored and wrist_pivot_mode == "Off":
        wrist_pivot_mode = _ignored["wrist_pivot_compensation"]
    wrist_pivot_mode, _canonical_arc = canonicalize_wrist_modes(
        wrist_pivot_mode, "On" if natural_wrist_arc else "Off"
    )
    return RobotProcessorPipeline[tuple[RobotAction, RobotObservation], RobotAction](
        steps=[
            MapVRActionToRobotAction(
                position_scale=position_scale,
                rotation_scale=rotation_scale,
                gripper_trigger_mode=gripper_trigger_mode,
                motion_smoothing=motion_smoothing,
                gripper_speed_scale=gripper_speed_scale,
                wrist_pivot_mode=wrist_pivot_mode,
                wrist_pivot_offset=wrist_pivot_offset,
                wrist_pivot_hand=wrist_pivot_hand,
            ),
            EEReferenceAndDelta(
                kinematics=kinematics_solver,
                end_effector_step_sizes=end_effector_step_sizes,
                motor_names=motor_names,
                use_latched_reference=True,
                natural_wrist_arc=natural_wrist_arc,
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
            InverseKinematicsEEToJoints(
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

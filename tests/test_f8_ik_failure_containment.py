"""F8 IK-failure containment permanent tests (no hardware).

Pins the F8 production fix in ``SingleController`` / ``BiController``
(``src/telerobot/controller/controller.py``): a corrupt robot joint read
(e.g. NaN) reaching the EE-reference stage (``ValueError``) or the placo IK
stage (``RuntimeError``) is contained per-tick -- the controller holds the
last safe command (or the same-tick measured joints on the first tick) and
the backend loop stays alive. F8.1 narrows the seam: only the
``KinematicsNumericalFailure`` marker (raised solely around the two
justified numerical sub-calls in ``vr_processor.py``) is contained; any
other ``RuntimeError``/``ValueError``/``TypeError`` (mapper, smoother,
Natural Arc outside its fallback guard, safety, gripper) propagates exactly
as pre-F8.

Every test drives the REAL production tick
(``process_vr_observation``) with the REAL pipeline composition
(``build_vr_to_arm_processor``: mapper -> EE reference/arc -> safety ->
gripper -> IK) backed by a deterministic ``FakeKinematics`` (same
``FakeKinematics`` + ``pipeline((packet, obs))`` pattern as
``tests/test_d2a_cadence_parity.py``), plus exactly one real-placo NaN case
(test_09c). Joint-action assertions are explicit and numeric -- no test
asserts only "did not raise".

F8 case mapping (task parts 8-10):
  1. test_01 raw pipeline raises while the guarded path contains (same inputs)
  2. test_02 single failure holds the previous valid command (exact equality)
  3. test_03 no output derived from the failed IK result
  4. test_04 valid -> bad -> valid recovery matches a never-failed reference
  5. test_05 consecutive bad ticks: identical hold, bounded counters, recovery
  6. test_06 RuntimeError at the solver boundary
  7. test_07 ValueError at the solver boundary + genuine EE-ref NaN-FK ValueError
  8. test_08 unexpected TypeError still propagates (counters untouched)
  9. test_09a first-tick finite-obs measured-hold; test_09b first-tick NaN-obs
     fail-closed (zero writes); test_09c real-placo first-tick NaN fail-closed
  10. test_10 release / re-engage unchanged (zero-delta re-latch)
  11. test_11 Natural Arc Off containment
  12. test_12 Natural Arc On containment (arc math untouched)
  13. test_13 Precision Off containment
  14. test_14 Precision On containment
  15. test_15 F7 >90-deg precision path healthy when IK succeeds
  16. test_16 F6 stale-input semantics unaffected (sanitized stale + IK failure)
  17. test_17 no new robot reads caused by containment
  18. test_18a Bi unified isolation; test_18b Bi unified fail-closed (zero
     send); test_18c Bi legacy fail-closed branch (healthy side half-write)
   Also: ik_failure_count()/last_ik_failure() shape asserted throughout, and
   test_19 pins failed-tick haptic-pending clearance end to end.

 F8.1 narrowed scope (ExceptionScopeTests, 7 tests): mapper ValueError,
 safety RuntimeError, EE-ref publish/lookup errors outside the guarded
 super call, and mapper TypeError all propagate (no hold, no sends,
 counters untouched); justified IK/EE-ref failures still contain with
 marker stage "ik"/"ee_reference" in last_ik_failure().
"""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

import numpy as np

controller_module = pytest.importorskip(
    "telerobot.controller.controller",
    reason="F8 containment tests need the production controller (lerobot)",
)
vr_processor_module = pytest.importorskip(
    "telerobot.controller.vr_processor",
    reason="F8 containment tests need the production pipeline (lerobot)",
)

SingleController = controller_module.SingleController
BiController = controller_module.BiController
build_vr_to_arm_processor = vr_processor_module.build_vr_to_arm_processor
KinematicsNumericalFailure = vr_processor_module.KinematicsNumericalFailure
sanitize_stale_controller_observation = (
    vr_processor_module.sanitize_stale_controller_observation
)

MOTORS = [
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
    "gripper",
]
KEYS = [f"{name}.pos" for name in MOTORS]

IDENTITY_QUAT = [0.0, 0.0, 0.0, 1.0]
# 120 deg about z (F7 >90-deg class): [0, 0, sin(60deg), cos(60deg)].
QUAT_120_Z = [0.0, 0.0, math.sin(math.radians(60.0)), math.cos(math.radians(60.0))]


def _arm_cfg(**overrides):
    cfg = {
        "type": "so100",
        "regularization": 1e-3,
        "end_effector_step_sizes": {"x": 0.8, "y": 0.8, "z": 0.8},
        "end_effector_bounds": {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        "max_ee_step_m": 0.02,
        "gripper_speed_factor": 20.0,
    }
    cfg.update(overrides)
    return SimpleNamespace(**cfg)


def _teleop_cfg():
    return SimpleNamespace(
        position_scale=1.0,
        rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing="Off",
    )


def _packet(*, pos=(0.01, 0.0, 0.0), quat=None, precision=None,
            joystick_x=0.0, trigger=0.5):
    pkt = {
        "enabled": True,
        "pos": list(pos),
        "rot": list(IDENTITY_QUAT if quat is None else quat),
        "joystickX": float(joystick_x),
        "trigger": float(trigger),
    }
    if precision is not None:
        pkt["precision"] = bool(precision)
    return pkt


def _finite(action) -> bool:
    return (
        isinstance(action, dict)
        and bool(action)
        and all(
            isinstance(k, str)
            and isinstance(v, (int, float))
            and not isinstance(v, bool)
            and math.isfinite(float(v))
            for k, v in action.items()
        )
    )


class FakeKinematics:
    """Deterministic stand-in solver with switchable failure modes.

    mode="ok": fixed FK + affine fake IK (D2a pattern; makes no hardware
    claim). mode="raise_runtime"/"raise_value"/"raise_type": the IK seam
    raises that class. Like a real FK, a non-finite joint read propagates to
    a NaN transform, and like placo, a non-finite IK guess raises RuntimeError
    (the latched-tick class); both paths are exercised without any flag.
    """

    def __init__(self, *, mode="ok"):
        self.robot = self
        self.mode = mode
        self.ik_calls = 0

    def forward_kinematics(self, _q):
        q = np.asarray(_q, dtype=float)
        transform = np.eye(4)
        if q.size and not np.all(np.isfinite(q)):
            transform[:] = float("nan")
            return transform
        transform[:3, 3] = (0.14, 0.0, 0.0)
        return transform

    def inverse_kinematics(self, q_curr, t_des, orientation_weight=0.01):
        del orientation_weight
        self.ik_calls += 1
        if self.mode == "raise_runtime":
            raise RuntimeError("QPError: simulated NaN in the QP solution")
        if self.mode == "raise_value":
            raise ValueError(
                "Quaternion must be a non-zero finite vector; "
                "got [nan nan nan nan] (norm=nan)"
            )
        if self.mode == "raise_type":
            raise TypeError("simulated unexpected solver failure")
        guess = np.asarray(q_curr, dtype=float)
        target_pose = np.asarray(t_des, dtype=float)
        if not np.all(np.isfinite(guess)) or not np.all(np.isfinite(target_pose)):
            raise RuntimeError("QPError: simulated NaN in the QP solution")
        target = guess.copy()
        target[0] = float(target_pose[0, 3])
        return target

    def get_T_world_frame(self, name):
        from scipy.spatial.transform import Rotation as SciPyRotation

        frame = np.eye(4)
        if name == "wrist_link":
            frame[:3, :3] = SciPyRotation.from_euler("y", 90, degrees=True).as_matrix()
        elif name == "gripper_link":
            frame[:3, 3] = (0.0, 0.1, 0.0)
            frame[:3, :3] = SciPyRotation.from_euler("x", 90, degrees=True).as_matrix()
        else:
            raise KeyError(name)
        return frame


class FakeSingleRobot:
    """Single-arm sink with read/write counters (no extra reads allowed)."""

    def __init__(self, *, motor_names=None, immediate_follow=False):
        self.motor_names = list(motor_names or MOTORS)
        self.joint_keys = [f"{name}.pos" for name in self.motor_names]
        self.immediate_follow = bool(immediate_follow)
        self.joint_state = {key: 0.0 for key in self.joint_keys}
        if "gripper.pos" in self.joint_state:
            self.joint_state["gripper.pos"] = 50.0
        self.send_log = []
        self.reads = 0

    def get_observation(self):
        self.reads += 1
        return dict(self.joint_state)

    def send_action(self, action):
        record = {key: float(action[key]) for key in self.joint_keys}
        self.send_log.append(dict(record))
        if self.immediate_follow:
            self.joint_state = dict(record)
        return dict(record)


def _fake_pipeline(controller, arm_cfg, motor_names, kinematics, *, side=None):
    """Real pipeline composition on fake kinematics, with haptics wired."""
    arm_name = side if side is not None else controller.arm_name
    return build_vr_to_arm_processor(
        motor_names=list(motor_names),
        kinematics_solver=kinematics,
        end_effector_step_sizes=arm_cfg.end_effector_step_sizes,
        end_effector_bounds=arm_cfg.end_effector_bounds,
        max_ee_step_m=arm_cfg.max_ee_step_m,
        gripper_speed_factor=arm_cfg.gripper_speed_factor,
        position_scale=1.0,
        rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing="Off",
        natural_wrist_arc=False,
        ee_observer=lambda phase, action: controller._observe_ee_target(
            arm_name, phase, action, arm_cfg.end_effector_bounds
        ),
    )


def _single(kinematics=None, *, robot=None, arm_cfg=None):
    """Production SingleController with the pipeline on fake kinematics."""
    arm_cfg = arm_cfg or _arm_cfg()
    robot = robot or FakeSingleRobot()
    cfg = SimpleNamespace(arms={"right": arm_cfg}, teleop=_teleop_cfg())
    ctl = SingleController(robot, cfg)
    kin = kinematics or FakeKinematics()
    ctl.processor = _fake_pipeline(ctl, arm_cfg, robot.motor_names, kin)
    return ctl, robot, kin


def _side_slice(action, side):
    prefix = f"{side}_"
    return {k: v for k, v in action.items() if k.startswith(prefix)}


# ---------------------------------------------------------------------------
# 1-3: regression pin, exact hold, no failed-IK output
# ---------------------------------------------------------------------------

def test_01_raw_pipeline_raises_while_guarded_path_contains():
    """Case 1: same inputs raise raw but are contained on the guarded path."""
    ctl, robot, kin = _single()
    good = _packet(pos=(0.0, 0.0, 0.0))
    assert ctl.process_vr_observation({"right": good}) is not None
    assert ctl.process_vr_observation({"right": _packet()}) is not None
    last_good = dict(ctl._last_sent_action)
    assert _finite(last_good) and set(last_good) == set(KEYS)

    kin.mode = "raise_runtime"
    poisoned_obs = dict(robot.get_observation())
    reads_before = robot.reads
    with pytest.raises(KinematicsNumericalFailure) as excinfo:
        ctl.processor((_packet(), dict(poisoned_obs)))
    assert excinfo.value.stage == "ik"
    assert isinstance(excinfo.value.original, RuntimeError)
    assert "QPError" in str(excinfo.value.original)

    robot.joint_state = dict(poisoned_obs)
    sends_before = len(robot.send_log)
    result = ctl.process_vr_observation({"right": _packet()})
    assert result is not None
    _obs, hold = result
    assert hold == last_good
    assert robot.send_log[-1] == last_good
    assert len(robot.send_log) == sends_before + 1
    assert ctl.ik_failure_count() == 1
    assert robot.reads == reads_before + 1


def test_02_single_failure_holds_last_sent_exact():
    """Case 2: one failed tick re-sends the previous valid command exactly."""
    ctl, robot, kin = _single()
    ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    ctl.process_vr_observation({"right": _packet()})
    last_good = dict(ctl._last_sent_action)
    sends_before = len(robot.send_log)
    assert sends_before == 2

    kin.mode = "raise_runtime"
    result = ctl.process_vr_observation({"right": _packet()})
    assert result is not None
    _obs, hold = result
    for key in KEYS:
        assert hold[key] == last_good[key]
    assert set(hold) == set(last_good) == set(KEYS)
    assert robot.send_log[-1] == last_good
    assert len(robot.send_log) == sends_before + 1
    assert dict(ctl._last_sent_action) == last_good
    failure = ctl.last_ik_failure()
    assert failure == {
        "side": "right",
        "error": "RuntimeError",
        "message": failure["message"],
        "hold": "hold-last",
    }
    assert "QPError" in failure["message"]
    assert len(failure["message"]) <= 300
    assert ctl._pending_haptic_events == {}
    assert ctl._haptic_cycle_active is False


def test_03_no_output_derived_from_failed_ik():
    """Case 3: the sent action is the hold; nothing NaN/partial/sentinel."""
    ctl, robot, kin = _single()
    ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    ctl.process_vr_observation({"right": _packet(pos=(0.02, 0.0, 0.0))})
    last_good = dict(ctl._last_sent_action)

    kin.mode = "raise_runtime"
    result = ctl.process_vr_observation({"right": _packet(pos=(0.05, 0.0, 0.0))})
    assert result is not None
    returned_obs, hold = result
    assert hold == last_good
    assert robot.send_log[-1] == last_good
    for value in list(hold.values()) + list(robot.send_log[-1].values()):
        assert math.isfinite(float(value))
        assert abs(float(value)) < 777.0  # never the solver-sentinel class
    assert set(robot.send_log[-1]) == set(KEYS)  # full shape, no partial keys
    assert returned_obs == robot.joint_state  # same-tick read passes through


# ---------------------------------------------------------------------------
# 4-5: recovery and consecutive failures
# ---------------------------------------------------------------------------

def test_04_valid_bad_valid_recovery_matches_reference():
    """Case 4: the post-failure tick is a normal fresh action (no jump)."""
    ctl, robot, kin = _single()
    ref, ref_robot, ref_kin = _single()
    ref_robot.joint_state = dict(robot.joint_state)
    packets = [_packet(pos=(0.0, 0.0, 0.0)), _packet(),
               _packet(pos=(0.03, 0.0, 0.0), trigger=0.8)]
    for pkt in packets[:2]:
        assert ctl.process_vr_observation({"right": pkt}) is not None
        assert ref.process_vr_observation({"right": pkt}) is not None
    last_good = dict(ctl._last_sent_action)

    kin.mode = "raise_runtime"
    bad = ctl.process_vr_observation({"right": packets[1]})
    assert bad is not None and bad[1] == last_good

    kin.mode = "ok"
    recovered = ctl.process_vr_observation({"right": packets[2]})
    expected = ref.process_vr_observation({"right": packets[2]})
    assert recovered is not None and expected is not None
    assert recovered[1] == expected[1]  # bit-identical: containment left no trace
    assert _finite(recovered[1])
    assert recovered[1] != last_good  # fresh action, not a repeated hold
    assert ctl.ik_failure_count() == 1  # success path never increments
    assert ctl._ik_failure_consecutive == 0
    assert ctl._ik_failure_active is False


def test_05_consecutive_failures_identical_hold_bounded_then_recovery():
    """Case 5: repeated bad ticks hold identically with bounded bookkeeping."""
    ctl, robot, kin = _single()
    ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    ctl.process_vr_observation({"right": _packet()})
    last_good = dict(ctl._last_sent_action)

    kin.mode = "raise_runtime"
    holds = []
    for _ in range(3):
        result = ctl.process_vr_observation({"right": _packet()})
        assert result is not None
        holds.append(result[1])
    assert holds[0] == holds[1] == holds[2] == last_good
    assert [dict(entry) for entry in robot.send_log[-3:]] == [last_good] * 3
    assert ctl.ik_failure_count() == 3
    assert ctl._ik_failure_consecutive == 3
    assert ctl._ik_failure_active is True
    assert ctl._ik_failure_window_start is not None
    assert 0 <= int(ctl._ik_failure_suppressed) <= 3  # rate-limit log spam bound
    assert ctl.last_ik_failure()["hold"] == "hold-last"
    assert set(ctl.last_ik_failure()) == {"side", "error", "message", "hold"}

    kin.mode = "ok"
    recovered = ctl.process_vr_observation({"right": _packet(pos=(0.03, 0.0, 0.0))})
    assert recovered is not None and _finite(recovered[1])
    assert ctl.ik_failure_count() == 3
    assert ctl._ik_failure_consecutive == 0
    assert ctl._ik_failure_active is False


# ---------------------------------------------------------------------------
# 6-8: exception boundary
# ---------------------------------------------------------------------------

def test_06_runtime_error_at_solver_boundary_contained():
    """Case 6: RuntimeError (placo QPError class) is the contained IK failure."""
    ctl, robot, kin = _single()
    ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    last_good = dict(ctl._last_sent_action)
    kin.mode = "raise_runtime"
    result = ctl.process_vr_observation({"right": _packet()})
    assert result is not None
    assert result[1] == last_good
    assert robot.send_log[-1] == last_good
    assert ctl.ik_failure_count() == 1
    assert ctl.last_ik_failure()["error"] == "RuntimeError"
    assert ctl.last_ik_failure()["side"] == "right"


def test_07_value_error_at_solver_and_ee_ref_boundary_contained():
    """Case 7: ValueError is contained both at the IK seam and genuinely
    from the EE-reference stage (NaN FK, the first-tick class)."""
    ctl, robot, kin = _single()
    ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    last_good = dict(ctl._last_sent_action)

    kin.mode = "raise_value"
    direct = ctl.process_vr_observation({"right": _packet()})
    assert direct is not None
    assert direct[1] == last_good
    assert robot.send_log[-1] == last_good
    assert ctl.last_ik_failure()["error"] == "ValueError"

    # Genuine EE-reference ValueError: a fresh pipeline + NaN joint read
    # relatches through NaN FK with no flag set anywhere (first-tick class).
    # The raw pipeline surfaces it as the narrowed marker (stage
    # "ee_reference") wrapping the LeRobot quaternion ValueError.
    fresh, fresh_robot, _fresh_kin = _single()
    fresh_robot.joint_state["shoulder_pan.pos"] = float("nan")
    with pytest.raises(KinematicsNumericalFailure) as excinfo:
        fresh.processor((_packet(), dict(fresh_robot.get_observation())))
    assert excinfo.value.stage == "ee_reference"
    assert isinstance(excinfo.value.original, ValueError)
    assert "finite" in str(excinfo.value.original)
    closed = fresh.process_vr_observation({"right": _packet()})
    assert closed is None
    assert len(fresh_robot.send_log) == 0
    assert fresh.ik_failure_count() == 1
    assert fresh.last_ik_failure()["error"] == "ValueError"
    assert fresh.last_ik_failure()["hold"] is None


def test_08_unexpected_type_error_propagates():
    """Case 8: exceptions outside (RuntimeError, ValueError) still escape."""
    ctl, robot, kin = _single()
    ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    sends_before = len(robot.send_log)
    kin.mode = "raise_type"
    with pytest.raises(TypeError, match="simulated unexpected"):
        ctl.process_vr_observation({"right": _packet()})
    assert len(robot.send_log) == sends_before  # failed tick wrote nothing
    assert ctl.ik_failure_count() == 0  # outside the containment boundary
    assert ctl.last_ik_failure() is None
    assert ctl._ik_failure_consecutive == 0


# ---------------------------------------------------------------------------
# 9: first tick (no prior target)
# ---------------------------------------------------------------------------

def test_09a_first_tick_finite_obs_measured_hold():
    """Case 9a: no prior send + finite read -> same-tick measured hold."""
    ctl, robot, kin = _single()
    assert ctl._last_sent_action is None
    kin.mode = "raise_runtime"
    result = ctl.process_vr_observation({"right": _packet()})
    assert result is not None
    _obs, hold = result
    assert hold == dict(robot.joint_state)
    assert set(hold) == set(KEYS)
    assert _finite(hold)
    assert robot.send_log[-1] == hold
    assert len(robot.send_log) == 1
    assert ctl.ik_failure_count() == 1
    assert ctl.last_ik_failure()["hold"] == "measured-hold"


def test_09b_first_tick_nan_obs_fail_closed_zero_writes():
    """Case 9b: no prior send + non-finite read -> fail closed, zero writes."""
    ctl, robot, kin = _single()
    assert ctl._last_sent_action is None
    kin.mode = "raise_runtime"
    robot.joint_state["shoulder_pan.pos"] = float("nan")
    result = ctl.process_vr_observation({"right": _packet()})
    assert result is None
    assert len(robot.send_log) == 0
    assert ctl._last_sent_action is None
    assert ctl.ik_failure_count() == 1
    assert ctl.last_ik_failure()["hold"] is None
    assert ctl._pending_haptic_events == {}
    assert ctl._haptic_cycle_active is False
    # A later healthy tick still recovers normally.
    kin.mode = "ok"
    robot.joint_state = {key: 0.0 for key in KEYS}
    robot.joint_state["gripper.pos"] = 50.0
    recovered = ctl.process_vr_observation({"right": _packet()})
    assert recovered is not None and _finite(recovered[1])


def test_09c_real_placo_first_tick_nan_fail_closed():
    """Case 9c: the one real-placo NaN case -- genuine EE-ref ValueError on
    the untouched production pipeline is contained and fail-closed."""
    arm_cfg = _arm_cfg()
    robot = FakeSingleRobot()
    cfg = SimpleNamespace(arms={"right": arm_cfg}, teleop=_teleop_cfg())
    ctl = SingleController(robot, cfg)  # real build_kinematics + pipeline kept
    robot.joint_state["shoulder_pan.pos"] = float("nan")
    result = ctl.process_vr_observation({"right": _packet()})
    assert result is None
    assert len(robot.send_log) == 0
    assert ctl.ik_failure_count() == 1
    failure = ctl.last_ik_failure()
    assert failure["side"] == "right"
    assert failure["error"] == "ValueError"
    assert failure["hold"] is None


# ---------------------------------------------------------------------------
# 10: release / re-engage
# ---------------------------------------------------------------------------

def test_10_release_reengage_zero_delta_hold_does_not_pollute():
    """Case 10: release still re-latches with zero delta; the hold is kept
    aside (release neither clears nor consumes ``_last_sent_action``)."""
    ctl, robot, kin = _single()
    ref, ref_robot, _ref_kin = _single()
    ref_robot.joint_state = dict(robot.joint_state)
    latch_packet = _packet(pos=(0.02, -0.01, 0.03))
    ctl.process_vr_observation({"right": latch_packet})
    kin.mode = "raise_runtime"
    assert ctl.process_vr_observation({"right": latch_packet})[1] == dict(
        ctl._last_sent_action
    )
    held = dict(ctl._last_sent_action)

    ctl.release_teleop_input()
    assert dict(ctl._last_sent_action) == held  # hold survives the release
    assert ctl.last_precision_by_side() == {}

    kin.mode = "ok"
    reengaged = ctl.process_vr_observation({"right": latch_packet})
    fresh = ref.process_vr_observation({"right": latch_packet})
    assert reengaged is not None and fresh is not None
    assert reengaged[1] == fresh[1]  # zero-delta re-latch, refs unpolluted
    assert ctl.ik_failure_count() == 1


# ---------------------------------------------------------------------------
# 11-14: arc / precision containment matrix
# ---------------------------------------------------------------------------

def test_11_arc_off_containment():
    """Case 11: Natural Arc Off (default) containment holds last-sent."""
    ctl, robot, kin = _single()
    ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    ctl.process_vr_observation({"right": _packet()})
    last_good = dict(ctl._last_sent_action)
    kin.mode = "raise_runtime"
    result = ctl.process_vr_observation({"right": _packet()})
    assert result is not None
    assert result[1] == last_good
    assert robot.send_log[-1] == last_good
    assert ctl.ik_failure_count() == 1


def test_12_arc_on_containment_arc_math_untouched():
    """Case 12: Natural Arc On containment; the arc stage stays enabled and
    a healthy arc tick still produces a normal fresh action."""
    ctl, robot, kin = _single()
    assert ctl.update_runtime_settings(natural_wrist_arc=True) is True
    arc_steps = [
        step for step in ctl.processor.steps if hasattr(step, "natural_wrist_arc")
    ]
    assert arc_steps and all(step.natural_wrist_arc for step in arc_steps)
    healthy = ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    assert healthy is not None and _finite(healthy[1])
    ctl.process_vr_observation({"right": _packet()})
    last_good = dict(ctl._last_sent_action)

    kin.mode = "raise_runtime"
    result = ctl.process_vr_observation({"right": _packet(pos=(0.03, 0.0, 0.0))})
    assert result is not None
    assert result[1] == last_good
    assert robot.send_log[-1] == last_good
    assert ctl.ik_failure_count() == 1
    assert all(step.natural_wrist_arc for step in arc_steps)  # untouched

    kin.mode = "ok"
    recovered = ctl.process_vr_observation(
        {"right": _packet(pos=(0.03, 0.0, 0.0), trigger=0.8)}
    )
    assert recovered is not None and _finite(recovered[1])
    assert recovered[1] != last_good


def test_13_precision_off_containment():
    """Case 13: Precision Off containment holds last-sent."""
    ctl, robot, kin = _single()
    ctl.process_vr_observation(
        {"right": _packet(pos=(0.0, 0.0, 0.0), precision=False)}
    )
    ctl.process_vr_observation({"right": _packet(precision=False)})
    last_good = dict(ctl._last_sent_action)
    kin.mode = "raise_runtime"
    result = ctl.process_vr_observation({"right": _packet(precision=False)})
    assert result is not None
    assert result[1] == last_good
    assert robot.send_log[-1] == last_good
    assert ctl.last_precision_by_side() == {"right": False}


def test_14_precision_on_containment():
    """Case 14: Precision On containment holds last-sent (joint-space hold
    is independent of the precision-scaled mapper targets)."""
    ctl, robot, kin = _single()
    ctl.process_vr_observation(
        {"right": _packet(pos=(0.0, 0.0, 0.0), precision=True)}
    )
    ctl.process_vr_observation({"right": _packet(precision=True)})
    last_good = dict(ctl._last_sent_action)
    assert ctl.last_precision_by_side() == {"right": True}
    kin.mode = "raise_runtime"
    result = ctl.process_vr_observation({"right": _packet(precision=True)})
    assert result is not None
    assert result[1] == last_good
    assert robot.send_log[-1] == last_good
    assert ctl.ik_failure_count() == 1
    assert ctl.last_precision_by_side() == {"right": True}  # wire truth kept


# ---------------------------------------------------------------------------
# 15: F7 large-angle precision path stays healthy
# ---------------------------------------------------------------------------

def test_15_large_angle_precision_path_healthy_when_ik_succeeds():
    """Case 15: the F7 >90-deg precision path is unaffected -- fresh finite
    actions matching a never-failed reference, smooth across ticks."""
    ctl, robot, kin = _single()
    ref, ref_robot, _ref_kin = _single()
    ref_robot.joint_state = dict(robot.joint_state)
    first = _packet(pos=(0.0, 0.0, 0.0), quat=QUAT_120_Z, precision=True)
    second = _packet(pos=(0.005, 0.0, 0.0), quat=QUAT_120_Z, precision=True)
    out1 = ctl.process_vr_observation({"right": first})
    ref1 = ref.process_vr_observation({"right": first})
    assert out1 is not None and _finite(out1[1])
    assert out1[1] == ref1[1]
    out2 = ctl.process_vr_observation({"right": second})
    ref2 = ref.process_vr_observation({"right": second})
    assert out2 is not None and _finite(out2[1])
    assert out2[1] == ref2[1]
    assert ctl.ik_failure_count() == 0
    peak_step = max(
        abs(float(out2[1][key]) - float(out1[1][key])) for key in KEYS
    )
    assert peak_step < 5.0  # deg-scale continuity, no snap on the F7 path


# ---------------------------------------------------------------------------
# 16: F6 stale-input semantics
# ---------------------------------------------------------------------------

def _stale_side_packet(raw_packet):
    frame = {
        "action": "none",
        "sequence": 7,
        "left": dict(raw_packet),
        "right": dict(raw_packet),
    }
    return sanitize_stale_controller_observation(frame)["right"]


def test_16_stale_sanitized_tick_plus_ik_failure_holds():
    """Case 16: a sanitized (stale) tick adds zero gripper/wrist-roll
    integration, and stale + IK failure holds last-sent exactly (no
    reintegration of the raw pre-sanitizer trigger/stick values)."""
    raw = _packet(pos=(0.02, -0.01, 0.03), joystick_x=0.8, trigger=1.0)
    stale = _stale_side_packet(raw)
    assert stale["joystickX"] == 0.0
    assert stale["trigger"] == 0.5
    assert stale["pos"] == raw["pos"]  # absolute inputs preserved

    ctl, robot, kin = _single()
    fresh = ctl.process_vr_observation({"right": dict(raw)})
    assert fresh is not None and _finite(fresh[1])
    assert float(fresh[1]["gripper.pos"]) != float(robot.joint_state["gripper.pos"])
    last_good = dict(ctl._last_sent_action)

    frozen_gripper = float(robot.joint_state["gripper.pos"])
    frozen_roll = float(robot.joint_state["wrist_roll.pos"])
    held_tick = ctl.process_vr_observation({"right": dict(stale)})
    assert held_tick is not None and _finite(held_tick[1])
    assert float(held_tick[1]["gripper.pos"]) == frozen_gripper
    assert float(held_tick[1]["wrist_roll.pos"]) == frozen_roll
    assert ctl.ik_failure_count() == 0
    last_good = dict(ctl._last_sent_action)

    kin.mode = "raise_runtime"
    failed = ctl.process_vr_observation({"right": dict(stale)})
    assert failed is not None
    assert failed[1] == last_good
    assert robot.send_log[-1] == last_good
    assert ctl.ik_failure_count() == 1


# ---------------------------------------------------------------------------
# 17: no new robot reads
# ---------------------------------------------------------------------------

def test_17_no_extra_robot_reads_on_containment():
    """Case 17: a contained tick issues exactly one ``get_observation`` --
    the same count as a successful tick (hold reuses the same-tick read)."""
    ctl, robot, kin = _single()
    ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    reads_before = robot.reads
    ctl.process_vr_observation({"right": _packet()})
    assert robot.reads - reads_before == 1

    kin.mode = "raise_runtime"
    reads_before = robot.reads
    result = ctl.process_vr_observation({"right": _packet()})
    assert result is not None
    assert robot.reads - reads_before == 1

    kin.mode = "raise_runtime"
    robot.joint_state["shoulder_pan.pos"] = float("nan")
    ctl._last_sent_action = None  # force the fail-closed branch shape
    reads_before = robot.reads
    assert ctl.process_vr_observation({"right": _packet()}) is None
    assert robot.reads - reads_before == 1  # fail-closed adds no reads either


# ---------------------------------------------------------------------------
# 18: Bi isolation (unified hold / unified fail-closed / legacy branch)
# ---------------------------------------------------------------------------

class FakeBiUnifiedRobot:
    def __init__(self):
        self.motor_names = [f"right_{n}" for n in MOTORS] + [
            f"left_{n}" for n in MOTORS
        ]
        self.joint_state = {f"{name}.pos": 0.0 for name in self.motor_names}
        self.joint_state["right_gripper.pos"] = 50.0
        self.joint_state["left_gripper.pos"] = 50.0
        self.send_log = []
        self.reads = 0

    def get_observation(self):
        self.reads += 1
        return dict(self.joint_state)

    def send_action(self, action):
        record = {key: float(action[key]) for key in self.joint_state}
        self.send_log.append(dict(record))
        return dict(record)


class FakeArm:
    def __init__(self):
        self.bus = SimpleNamespace(motors={name: object() for name in MOTORS})
        self.joint_state = {f"{name}.pos": 0.0 for name in MOTORS}
        self.joint_state["gripper.pos"] = 50.0
        self.send_log = []
        self.reads = 0

    def get_observation(self):
        self.reads += 1
        return dict(self.joint_state)

    def send_action(self, action):
        record = {key: float(action[key]) for key in self.joint_state}
        self.send_log.append(dict(record))
        return dict(record)


class FakeBiLegacyRobot:
    """Legacy buses share bare ``{motor}.pos`` keys (no top-level read)."""

    def __init__(self):
        self.left_arm = FakeArm()
        self.right_arm = FakeArm()


def _bi_unified(left_mode="ok", right_mode="ok"):
    arm_cfg = _arm_cfg()
    robot = FakeBiUnifiedRobot()
    cfg = SimpleNamespace(
        arms={"left": arm_cfg, "right": arm_cfg}, teleop=_teleop_cfg()
    )
    ctl = BiController(robot, cfg)
    kins = {}
    for side in ("left", "right"):
        motors = [m for m in robot.motor_names if m.startswith(side)]
        kin = FakeKinematics()
        ctl.processors[side] = _fake_pipeline(ctl, arm_cfg, motors, kin, side=side)
        kins[side] = kin
    kins["left"].mode = left_mode
    kins["right"].mode = right_mode
    return ctl, robot, kins


def _bi_legacy():
    arm_cfg = _arm_cfg()
    robot = FakeBiLegacyRobot()
    cfg = SimpleNamespace(
        arms={"left": arm_cfg, "right": arm_cfg}, teleop=_teleop_cfg()
    )
    ctl = BiController(robot, cfg)
    kins = {}
    for side in ("left", "right"):
        arm = getattr(robot, f"{side}_arm")
        motors = list(arm.bus.motors.keys())
        kin = FakeKinematics()
        ctl.processors[side] = _fake_pipeline(ctl, arm_cfg, motors, kin, side=side)
        kins[side] = kin
    return ctl, robot, kins


def _bi_packets(**overrides):
    pkt = _packet(**overrides)
    return {"right": dict(pkt), "left": dict(pkt)}


def test_18a_bi_unified_failed_side_holds_healthy_side_fresh():
    """Case 18a (unified partial-hold branch): left fails -> left holds its
    last-sent slice; right keeps its fresh action; no cross-arm key reuse."""
    ctl, robot, kins = _bi_unified()
    ref, ref_robot, _ref_kins = _bi_unified()
    ref_robot.joint_state = dict(robot.joint_state)
    assert ctl.process_vr_observation(_bi_packets(pos=(0.0, 0.0, 0.0))) is not None
    assert ref.process_vr_observation(_bi_packets(pos=(0.0, 0.0, 0.0))) is not None
    last_sent = dict(ctl._last_sent_action)
    last_left = _side_slice(last_sent, "left")
    assert last_left and all(k.endswith(".pos") for k in last_left)

    kins["left"].mode = "raise_runtime"
    reads_before = robot.reads
    result = ctl.process_vr_observation(_bi_packets())
    expected = ref.process_vr_observation(_bi_packets())
    assert result is not None and expected is not None
    _obs, combined = result
    assert _side_slice(combined, "left") == last_left  # failed side: exact hold
    assert _side_slice(combined, "right") == _side_slice(expected[1], "right")
    assert all(k.startswith("left_") for k in _side_slice(combined, "left"))
    assert all(k.startswith("right_") for k in _side_slice(combined, "right"))
    assert not any(k.startswith("left_") for k in _side_slice(combined, "right"))
    assert not any(k.startswith("right_") for k in _side_slice(combined, "left"))
    assert _finite(combined)
    assert len(robot.send_log) == 2  # one combined unified send per tick
    assert _side_slice(robot.send_log[-1], "left") == last_left
    assert ctl.ik_failure_count() == 1
    assert ctl.last_ik_failure()["side"] == "left"
    assert ctl.last_ik_failure()["hold"] == "hold-last"
    assert robot.reads - reads_before == 1  # unified: single read, as on success


def test_18b_bi_unified_no_safe_hold_fail_closed_zero_send():
    """Case 18b (unified fail-closed branch): no finite hold anywhere ->
    the whole combined send is skipped (zero writes), tick returns None."""
    ctl, robot, kins = _bi_unified()
    robot.joint_state["left_shoulder_pan.pos"] = float("nan")
    robot.joint_state["right_shoulder_pan.pos"] = float("nan")
    assert ctl._last_sent_action is None
    sends_before = len(robot.send_log)
    result = ctl.process_vr_observation(_bi_packets())
    assert result is None
    assert len(robot.send_log) == sends_before
    assert ctl._last_sent_action is None
    assert ctl.ik_failure_count() == 1  # right fails first (side order)
    assert ctl.last_ik_failure()["side"] == "right"
    assert ctl.last_ik_failure()["hold"] is None
    assert ctl._pending_haptic_events == {}
    assert ctl._haptic_cycle_active is False


def test_18c_bi_legacy_failed_side_fail_closed_healthy_side_sent():
    """Case 18c (legacy per-arm-send branch): left cannot hold (bare shared
    keys + NaN read) -> tick returns None with left unsent; the already-run
    healthy right side keeps its send (documented half-write, unavoidable)."""
    ctl, robot, kins = _bi_legacy()
    assert ctl.process_vr_observation(_bi_packets(pos=(0.0, 0.0, 0.0))) is not None
    kins["left"].mode = "raise_runtime"
    robot.left_arm.joint_state["shoulder_pan.pos"] = float("nan")
    right_sends = len(robot.right_arm.send_log)
    left_sends = len(robot.left_arm.send_log)
    right_reads = robot.right_arm.reads
    left_reads = robot.left_arm.reads

    result = ctl.process_vr_observation(_bi_packets())
    assert result is None
    assert len(robot.right_arm.send_log) == right_sends + 1
    assert len(robot.left_arm.send_log) == left_sends
    assert robot.right_arm.reads - right_reads == 1
    assert robot.left_arm.reads - left_reads == 1  # same reads as a good tick
    assert ctl.ik_failure_count() == 1
    assert ctl.last_ik_failure()["side"] == "left"
    assert ctl.last_ik_failure()["hold"] is None


# ---------------------------------------------------------------------------
# 19: haptic pending events cleared on the failed tick
# ---------------------------------------------------------------------------

def test_19_failed_tick_discards_pending_haptic_events():
    """Failed-tick pending haptic events are dropped (sink sees nothing);
    the same clamped motion on a healthy tick still publishes feedback."""
    events = []
    ctl, robot, kin = _single()
    ctl.set_haptic_event_sink(events.append)
    ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    assert events == []

    kin.mode = "raise_runtime"
    # A large jump would clamp at the safety stage and queue an ee event
    # before IK raises; containment must discard it with the failed tick.
    result = ctl.process_vr_observation({"right": _packet(pos=(0.5, 0.0, 0.0))})
    assert result is not None
    assert result[1] == dict(ctl._last_sent_action)
    assert events == []
    assert ctl._pending_haptic_events == {}
    assert ctl._haptic_cycle_active is False

    # Positive control: the identical clamped motion with healthy IK emits.
    kin.mode = "ok"
    ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
    events.clear()
    clamped = ctl.process_vr_observation({"right": _packet(pos=(0.5, 0.0, 0.0))})
    assert clamped is not None and _finite(clamped[1])
    assert len(events) == 1
    assert events[0]["hand"] == "right"

    # Unit shape: per-side discard keeps the healthy Bi side's entries.
    ctl._begin_haptic_cycle()
    ctl._pending_haptic_events = {"right": {"ee": {"hand": "right"}}, "left": {}}
    ctl._discard_haptic_cycle("right")
    assert ctl._pending_haptic_events == {"left": {}}
    ctl._discard_haptic_cycle()
    assert ctl._pending_haptic_events == {}
    assert ctl._haptic_cycle_active is False


# ---------------------------------------------------------------------------
# F8.1: narrowed exception-containment scope (ExceptionScopeTests)
# ---------------------------------------------------------------------------

class ExceptionScopeTests(unittest.TestCase):
    """F8.1 scope pins: only the KinematicsNumericalFailure marker is
    contained. Unrelated RuntimeError/ValueError from non-justified stages
    (mapper, safety, EE-ref code outside the guarded super call) propagate
    out of ``process_vr_observation`` with no hold, no sends, and untouched
    counters; both justified origins still contain with their stage."""

    def test_scope_01_mapper_value_error_propagates(self):
        """Unrelated ValueError from the mapper stage escapes (no hold)."""
        ctl, robot, _kin = _single()
        ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
        ctl.process_vr_observation({"right": _packet()})
        last_good = dict(ctl._last_sent_action)
        sends_before = len(robot.send_log)

        mapper = ctl.processor.steps[0]

        def bad_mapper(self, action):
            raise ValueError("simulated unrelated mapper ValueError")

        original = mapper.action
        mapper.action = bad_mapper.__get__(mapper, type(mapper))
        try:
            with pytest.raises(ValueError, match="simulated unrelated mapper"):
                ctl.process_vr_observation({"right": _packet()})
        finally:
            mapper.action = original
        assert len(robot.send_log) == sends_before  # failed tick wrote nothing
        assert dict(ctl._last_sent_action) == last_good  # hold not consumed
        assert ctl.ik_failure_count() == 0  # outside the containment boundary
        assert ctl.last_ik_failure() is None
        assert ctl._ik_failure_consecutive == 0

    def test_scope_02_safety_runtime_error_propagates(self):
        """Unrelated RuntimeError from the safety stage escapes (no hold)."""
        ctl, robot, _kin = _single()
        ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
        ctl.process_vr_observation({"right": _packet()})
        last_good = dict(ctl._last_sent_action)
        sends_before = len(robot.send_log)

        safety = ctl.processor.steps[2]

        def bad_safety(self, action):
            raise RuntimeError("simulated unrelated safety RuntimeError")

        original = safety.action
        safety.action = bad_safety.__get__(safety, type(safety))
        try:
            with pytest.raises(RuntimeError, match="simulated unrelated safety"):
                ctl.process_vr_observation({"right": _packet()})
        finally:
            safety.action = original
        assert len(robot.send_log) == sends_before
        assert dict(ctl._last_sent_action) == last_good
        assert ctl.ik_failure_count() == 0
        assert ctl.last_ik_failure() is None
        assert ctl._ik_failure_consecutive == 0

    def test_scope_03a_ee_ref_publish_value_error_propagates(self):
        """ValueError inside the EE-ref stage but OUTSIDE the guarded super
        call (reference publishing) still propagates."""
        ctl, robot, _kin = _single()
        ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
        ctl.process_vr_observation({"right": _packet()})
        last_good = dict(ctl._last_sent_action)
        sends_before = len(robot.send_log)

        ee_step = ctl.processor.steps[1]

        def bad_publish(self):
            raise ValueError("simulated unrelated EE-ref publish ValueError")

        original = ee_step.publish_ee_reference
        ee_step.publish_ee_reference = bad_publish.__get__(ee_step, type(ee_step))
        try:
            with pytest.raises(ValueError, match="simulated unrelated EE-ref"):
                ctl.process_vr_observation({"right": _packet()})
        finally:
            ee_step.publish_ee_reference = original
        assert len(robot.send_log) == sends_before
        assert dict(ctl._last_sent_action) == last_good
        assert ctl.ik_failure_count() == 0
        assert ctl.last_ik_failure() is None

    def test_scope_03b_ee_ref_transition_runtime_error_propagates(self):
        """RuntimeError inside the EE-ref stage but OUTSIDE the guarded super
        call (transition observation lookup) still propagates."""
        ctl, robot, _kin = _single()
        ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
        # The transition-observation lookup runs only on the Natural Arc
        # path; enable it (healthy latch, as in test_12) so the injected
        # lookup error is genuinely inside EE-ref/arc code.
        assert ctl.update_runtime_settings(natural_wrist_arc=True) is True
        healthy = ctl.process_vr_observation({"right": _packet()})
        assert healthy is not None
        sends_before = len(robot.send_log)

        ee_step = ctl.processor.steps[1]
        assert ee_step.natural_wrist_arc is True

        def bad_transition(_self):
            raise RuntimeError("simulated unrelated EE-ref lookup RuntimeError")

        original = ee_step._transition_observation
        ee_step._transition_observation = bad_transition
        try:
            with pytest.raises(RuntimeError, match="simulated unrelated EE-ref"):
                ctl.process_vr_observation({"right": _packet()})
        finally:
            ee_step._transition_observation = original
        assert len(robot.send_log) == sends_before
        assert ctl.ik_failure_count() == 0
        assert ctl.last_ik_failure() is None

    def test_scope_04_ik_runtime_contained_with_stage_ik(self):
        """Justified (A): placo/IK RuntimeError still contains to the exact
        last-sent hold, with marker stage "ik"."""
        ctl, robot, kin = _single()
        ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
        ctl.process_vr_observation({"right": _packet()})
        last_good = dict(ctl._last_sent_action)
        sends_before = len(robot.send_log)

        kin.mode = "raise_runtime"
        result = ctl.process_vr_observation({"right": _packet()})
        assert result is not None
        assert result[1] == last_good
        assert robot.send_log[-1] == last_good
        assert len(robot.send_log) == sends_before + 1
        assert ctl.ik_failure_count() == 1
        failure = ctl.last_ik_failure()
        assert failure["error"] == "RuntimeError"
        assert failure["hold"] == "hold-last"
        assert failure["message"].startswith("[ik]")
        assert "QPError" in failure["message"]

    def test_scope_05_ee_ref_value_contained_with_stage_ee_reference(self):
        """Justified (B): EE-ref quaternion ValueError still contains
        (first-tick fail-closed), with marker stage "ee_reference"."""
        ctl, robot, _kin = _single()
        assert ctl._last_sent_action is None
        robot.joint_state["shoulder_pan.pos"] = float("nan")
        result = ctl.process_vr_observation({"right": _packet()})
        assert result is None
        assert len(robot.send_log) == 0
        assert ctl._last_sent_action is None
        assert ctl.ik_failure_count() == 1
        failure = ctl.last_ik_failure()
        assert failure["side"] == "right"
        assert failure["error"] == "ValueError"
        assert failure["hold"] is None
        assert failure["message"].startswith("[ee_reference]")
        assert "finite" in failure["message"]

    def test_scope_06_mapper_type_error_propagates(self):
        """TypeError from a non-justified stage still propagates (no hold)."""
        ctl, robot, _kin = _single()
        ctl.process_vr_observation({"right": _packet(pos=(0.0, 0.0, 0.0))})
        last_good = dict(ctl._last_sent_action)
        sends_before = len(robot.send_log)

        mapper = ctl.processor.steps[0]

        def bad_mapper(self, action):
            raise TypeError("simulated unrelated mapper TypeError")

        original = mapper.action
        mapper.action = bad_mapper.__get__(mapper, type(mapper))
        try:
            with pytest.raises(TypeError, match="simulated unrelated mapper"):
                ctl.process_vr_observation({"right": _packet()})
        finally:
            mapper.action = original
        assert len(robot.send_log) == sends_before
        assert dict(ctl._last_sent_action) == last_good
        assert ctl.ik_failure_count() == 0
        assert ctl.last_ik_failure() is None

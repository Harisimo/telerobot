"""B5.1: continuity loss must invalidate stale teleop reference state.

Proven mechanism (lerobot 0.6.1, do not re-litigate): ``Controller.release_teleop_input``
reset ONLY the ``MapVRActionToRobotAction`` latch.  Loss/invalid frames never reach the
pipeline (``_controller_observation`` early-returns), so the pipeline never sees the
``enabled=False`` falling edge.  The downstream steps therefore keep stale state:

- ``EEReferenceAndDelta`` keeps ``reference_ee_pose`` / ``_prev_enabled=True`` and skips
  re-latching on the first post-rearm ENABLED frame, so the EE goal jumps back to an
  earlier (clutch-start-era) pose and IK emits large joint deltas (wrist dominated);
- ``EEBoundsAndSafety`` keeps a stale ``_last_pos``, so the jump check fires against the
  stale last-commanded pose and rate-limits a walk-back over several 30 Hz steps.

The fix uses only the official supported hooks: ``release_teleop_input`` additionally
calls ``step.reset()`` on every remaining pipeline step (``EEReferenceAndDelta.reset``,
``EEBoundsAndSafety.reset``, ``InverseKinematicsEEToJoints.reset``), so the first
post-rearm frame re-latches from the CURRENT robot/EE state.

TDD order for this file: it was written FIRST and run against the unfixed code, where
T1 (core race repro) FAILS with large first-command deltas; after the fix the whole
file is GREEN.

Guard style: the real-pipeline classes skip cleanly when the full runtime stack
(lerobot/numpy/torch/placo) is unavailable (e.g. the Windows CI python); they run in
the full WSL venv.  The static class below is stdlib-only and always runs, mirroring
tests/test_b5_no_hard_reset.py.
"""

import math
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

try:  # noqa: E402  (stdlib-only helper; mirrors tests/test_b4_live_clamps.py)
    from tests.support import skip_unless_modules
    import tests.support as _support_module

    _support_file = Path(getattr(_support_module, "__file__", "") or "")
    if _support_file.resolve() != (PROJECT_ROOT / "tests" / "support.py").resolve():
        # Another installed distribution ships a top-level ``tests`` package
        # (e.g. draccus in the full venv) which shadows this repo's
        # namespace-package ``tests/`` dir.  Load the repo helper by location.
        raise ImportError("shadowed tests.support")
except Exception:
    import importlib.util as _importlib_util

    _support_spec = _importlib_util.spec_from_file_location(
        "telerobot_repo_test_support", str(PROJECT_ROOT / "tests" / "support.py")
    )
    _support_module = _importlib_util.module_from_spec(_support_spec)
    _support_spec.loader.exec_module(_support_module)
    skip_unless_modules = _support_module.skip_unless_modules

try:
    from telerobot.controller.controller import (  # noqa: E402
        BiController,
        Controller,
        SingleController,
    )
    from telerobot.controller.kinematics import build_kinematics  # noqa: E402
    from telerobot.controller.vr_processor import (  # noqa: E402
        MapVRActionToRobotAction,
        build_vr_to_arm_processor,
    )
except Exception:  # Full teleop stack unavailable (e.g. Windows CI python).
    BiController = None
    Controller = None
    SingleController = None
    build_kinematics = None
    build_vr_to_arm_processor = None
    MapVRActionToRobotAction = None


needs_full_runtime = skip_unless_modules(
    "lerobot", "numpy", "torch", "placo",
    purpose="B5.1 rearm reference continuity",
)

# SO101 arm joints in URDF order; observation/action keys are "<name>.pos".
MOTOR_NAMES = [
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
    "gripper",
]
JOINT_KEYS = [f"{name}.pos" for name in MOTOR_NAMES]
STEP_SIZES = {"x": 0.8, "y": 0.8, "z": 0.8}
EE_BOUNDS = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
MAX_EE_STEP_M = 0.02
GRIPPER_SPEED_FACTOR = 20.0

# Zero-delta epsilon: the first post-rearm command must hold the current pose.
ZERO_DELTA_DEG = 1.0
# Commanded-EE vs measured-FK agreement on a clean re-latch.
EE_MATCH_M = 0.010


def _packet(enabled, pos):
    """One controller-side packet in the FramePacket contract shape."""
    return {
        "enabled": bool(enabled),
        "pos": [float(value) for value in pos],
        "rot": [0.0, 0.0, 0.0, 1.0],
        "joystickX": 0.0,
        "trigger": 0.5,
    }


def _step(pipeline, type_name):
    for step in getattr(pipeline, "steps", []):
        if type(step).__name__ == type_name:
            return step
    raise AssertionError(f"pipeline has no step {type_name!r}")


def _max_joint_delta(first, second):
    return max(abs(float(first[key]) - float(second[key])) for key in JOINT_KEYS)


def _build_harness(testcase):
    """Build the REAL pipeline exactly as SingleController._build_processor does.

    ``motion_smoothing="Off"`` is the only deliberate deviation from production
    ("Balanced"): it makes the mapper a deterministic passthrough so the reference
    continuity under test is isolated from time-based filter ramps.
    """
    import numpy as np

    try:
        kinematics = build_kinematics("so100", list(MOTOR_NAMES))
    except Exception as exc:
        testcase.skipTest(f"full teleop stack unavailable: {exc}")

    class ObservationCollector(Controller):
        def _build_processors(self):
            pass

        def capture_initial_observations(self):
            pass

        def get_arm_observations(self):
            pass

        def process_vr_observation(self, *_args, **_kwargs):
            pass

        def reset(self):
            pass

    collector = ObservationCollector.__new__(ObservationCollector)
    collector._ee_clamp_observations = {}
    collector._ee_clamp_event_count = 0

    pipeline = build_vr_to_arm_processor(
        motor_names=list(MOTOR_NAMES),
        kinematics_solver=kinematics,
        end_effector_step_sizes=dict(STEP_SIZES),
        end_effector_bounds={"min": list(EE_BOUNDS["min"]), "max": list(EE_BOUNDS["max"])},
        max_ee_step_m=MAX_EE_STEP_M,
        gripper_speed_factor=GRIPPER_SPEED_FACTOR,
        position_scale=1.0,
        rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing="Off",
        gripper_speed_scale=1.0,
        ee_observer=lambda phase, action: collector._observe_ee_target(
            "right", phase, action, EE_BOUNDS
        ),
    )
    return SimpleNamespace(
        np=np,
        kinematics=kinematics,
        pipeline=pipeline,
        collector=collector,
        # Perfect-tracking robot double: measured obs snaps to each command.
        robot_obs={key: 0.0 for key in JOINT_KEYS},
        sent=[],
    )


def _drive(harness, packet):
    """Drive one frame the same way process_vr_observation does and snap the robot."""
    out = harness.pipeline((dict(packet), dict(harness.robot_obs)))
    sent = {key: float(out[key]) for key in JOINT_KEYS}
    harness.robot_obs = dict(sent)
    harness.sent.append(sent)
    return sent


def _fk_position(harness, joint_action):
    q = harness.np.array([float(joint_action[key]) for key in JOINT_KEYS], dtype=float)
    return harness.kinematics.forward_kinematics(q)[:3, 3]


def _release(harness):
    """Invoke the REAL Controller.release_teleop_input on the harness pipeline.

    The stub exposes the pipeline via _iter_vr_processors exactly like
    SingleController.processor, so pre/post-fix behavior of the production method
    is exercised (not a copy of it).
    """
    controller = object.__new__(SingleController)
    controller.processor = harness.pipeline
    controller._ee_clamp_observations = harness.collector._ee_clamp_observations
    controller._ee_clamp_event_count = harness.collector._ee_clamp_event_count
    SingleController.release_teleop_input(controller)
    # The diagnostics clear above rebinds nothing; mirror the cleared state.
    harness.collector._ee_clamp_observations = controller._ee_clamp_observations
    harness.collector._ee_clamp_event_count = controller._ee_clamp_event_count


def _ee_distance(before, after):
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(before, after)))


class ReleaseTeleopInputSourceTests(unittest.TestCase):
    """Stdlib-only guard: the downstream reset must survive future edits."""

    @staticmethod
    def _method_source(name):
        text = (
            PROJECT_ROOT / "src" / "telerobot" / "controller" / "controller.py"
        ).read_text(encoding="utf-8")
        start = text.index(f"def {name}(")
        rest = text[start:]
        next_def = rest.find("\n    def ", 1)
        next_class = rest.find("\nclass ", 1)
        cuts = [index for index in (next_def, next_class) if index != -1]
        end = min(cuts) if cuts else len(rest)
        return rest[:end]

    def test_release_resets_downstream_steps_not_just_mapper(self):
        source = self._method_source("release_teleop_input")
        self.assertIn("MapVRActionToRobotAction", source)
        self.assertIn("reset_input_state", source)
        self.assertIn("step.reset()", source)
        self.assertIn("B5.1", source)

    def test_scale_change_behavior_stays_mapper_only(self):
        source = self._method_source("update_runtime_settings")
        self.assertIn("MapVRActionToRobotAction", source)
        self.assertNotIn(
            "step.reset()",
            source,
            "update_runtime_settings scale changes must keep the mapper-only reset",
        )


@needs_full_runtime
class T1RacedRearmReproTests(unittest.TestCase):
    """T1 CORE RACE REPRO: first post-loss frame is ENABLED (no neutral first)."""

    def test_enabled_first_frame_recommands_current_pose(self):
        h = _build_harness(self)
        # Teleop from latch pose P0, goal drifting to P1 via hand movement.
        latch_cmd = _drive(h, _packet(True, [0.0, 0.0, 0.0]))
        pre_loss = latch_cmd
        for i in range(1, 6):
            pre_loss = _drive(h, _packet(True, [0.01 * i, 0.0, 0.0]))
        drift = _max_joint_delta(pre_loss, latch_cmd)
        self.assertGreater(
            drift, 2.0,
            f"drift premise failed: hand movement must move the arm (got {drift:.3f} deg)",
        )

        # Continuity loss through the production release path.
        _release(h)
        ref_step = _step(h.pipeline, "EEReferenceAndDelta")
        safety_step = _step(h.pipeline, "EEBoundsAndSafety")
        ref_after_loss = ref_step.reference_ee_pose
        last_pos_after_loss = safety_step._last_pos

        # Raced case: controller moved substantially during the outage and the
        # first dispatched frame is ENABLED (no neutral handshake first).
        post_loss = _drive(h, _packet(True, [0.5, 0.0, 0.0]))

        # THE physical assertion first: zero ARM-joint delta vs pre-loss command.
        resume_delta = _max_joint_delta(post_loss, pre_loss)
        self.assertLess(
            resume_delta, ZERO_DELTA_DEG,
            f"B5.1 race: first post-rearm command jumps {resume_delta:.3f} deg "
            f"(goal revived stale clutch-start reference); A_pre={pre_loss}, A_post={post_loss}",
        )
        # Specifically NOT the old clutch-start goal: the drift moved the arm,
        # and the resume must stay with the drifted pose, not snap back.
        backslide = _max_joint_delta(post_loss, latch_cmd)
        self.assertGreater(
            backslide, ZERO_DELTA_DEG,
            "resume must hold the drifted pre-loss pose, not the clutch-start goal",
        )
        # Commanded EE (post-safety observer) must match the CURRENT measured FK.
        target_after = h.collector.last_ee_clamp_observations()["right"]["target_after"]
        ee_error = _ee_distance(target_after, tuple(_fk_position(h, pre_loss)))
        self.assertLess(
            ee_error, EE_MATCH_M,
            f"resume EE goal {target_after} is {ee_error * 1000:.1f} mm from current FK",
        )
        # Mechanism pins: downstream reference state was invalidated by the loss.
        self.assertIsNone(
            ref_after_loss,
            "EEReferenceAndDelta.reference_ee_pose must be None right after loss",
        )
        self.assertIsNone(
            last_pos_after_loss,
            "EEBoundsAndSafety._last_pos must be None right after loss",
        )


@needs_full_runtime
class T2NeutralFirstVariantTests(unittest.TestCase):
    """T2: neutral handshake first, then enabled — first command holds pose."""

    def test_neutral_then_enabled_holds_current_pose(self):
        h = _build_harness(self)
        latch_cmd = _drive(h, _packet(True, [0.0, 0.0, 0.0]))
        pre_loss = latch_cmd
        for i in range(1, 6):
            pre_loss = _drive(h, _packet(True, [0.01 * i, 0.0, 0.0]))
        self.assertGreater(_max_joint_delta(pre_loss, latch_cmd), 2.0)

        _release(h)
        ref_after_loss = _step(h.pipeline, "EEReferenceAndDelta").reference_ee_pose
        last_pos_after_loss = _step(h.pipeline, "EEBoundsAndSafety")._last_pos

        events_before = h.collector.ee_clamp_event_count()
        # Neutral handshake: disabled hold establishes the current-pose goal.
        held = _drive(h, _packet(False, [0.5, 0.0, 0.0]))
        self.assertLess(
            _max_joint_delta(held, pre_loss), ZERO_DELTA_DEG,
            f"disabled hold must keep the current pose (got {_max_joint_delta(held, pre_loss):.3f} deg)",
        )
        resumed = _drive(h, _packet(True, [0.5, 0.0, 0.0]))
        self.assertLess(
            _max_joint_delta(resumed, pre_loss), ZERO_DELTA_DEG,
            f"first enabled command after neutral must hold pose (got {_max_joint_delta(resumed, pre_loss):.3f} deg)",
        )
        self.assertEqual(h.collector.ee_clamp_event_count(), events_before)
        self.assertFalse(
            h.collector.last_ee_clamp_observations()["right"]["ee_clamped"]
        )
        self.assertIsNone(ref_after_loss)
        self.assertIsNone(last_pos_after_loss)


@needs_full_runtime
class T3RepeatedLossRearmTests(unittest.TestCase):
    """T3: 3x loss/rearm with fresh hand movement — every resume holds, no accumulation."""

    def test_three_rearm_cycles_never_revive_an_older_pose(self):
        h = _build_harness(self)
        initial_cmd = _drive(h, _packet(True, [0.0, 0.0, 0.0]))
        initial_fk = tuple(_fk_position(h, initial_cmd))
        hand = [0.0, 0.0, 0.0]
        for cycle in range(3):
            pre_loss = None
            for i in range(1, 4):
                probe = [hand[0] + 0.01 * i, hand[1], hand[2]]
                pre_loss = _drive(h, _packet(True, probe))
            _release(h)
            hand = [hand[0] + 0.45, hand[1], hand[2]]  # hand jumped during outage
            resumed = _drive(h, _packet(True, list(hand)))
            with self.subTest(cycle=cycle):
                self.assertLess(
                    _max_joint_delta(resumed, pre_loss), ZERO_DELTA_DEG,
                    f"cycle {cycle}: resume jumps {_max_joint_delta(resumed, pre_loss):.3f} deg",
                )
                target_after = h.collector.last_ee_clamp_observations()["right"]["target_after"]
                self.assertLess(
                    _ee_distance(target_after, tuple(_fk_position(h, pre_loss))),
                    EE_MATCH_M,
                    f"cycle {cycle}: resume EE goal left the current FK pose",
                )
                self.assertGreater(
                    _max_joint_delta(resumed, initial_cmd), ZERO_DELTA_DEG,
                    f"cycle {cycle}: resume must not revive the initial latch pose",
                )
        final_target = h.collector.last_ee_clamp_observations()["right"]["target_after"]
        self.assertGreater(
            _ee_distance(final_target, initial_fk), 0.02,
            "after 3 drift cycles the commanded EE must have moved on from the latch pose",
        )


@needs_full_runtime
class T4ClampSilenceOnResumeTests(unittest.TestCase):
    """T4: EE clamp observer stays silent across resume/re-latch frames."""

    def _drift_then_release(self):
        h = _build_harness(self)
        _drive(h, _packet(True, [0.0, 0.0, 0.0]))
        for i in range(1, 6):
            _drive(h, _packet(True, [0.01 * i, 0.0, 0.0]))
        self.assertEqual(h.collector.ee_clamp_event_count(), 0)
        _release(h)
        return h

    def test_neutral_first_resume_emits_no_clamp(self):
        h = self._drift_then_release()
        _drive(h, _packet(False, [0.5, 0.0, 0.0]))
        _drive(h, _packet(True, [0.5, 0.0, 0.0]))
        self.assertEqual(h.collector.ee_clamp_event_count(), 0)
        self.assertFalse(
            h.collector.last_ee_clamp_observations()["right"]["ee_clamped"]
        )

    def test_raced_resume_emits_no_clamp(self):
        h = self._drift_then_release()
        _drive(h, _packet(True, [0.5, 0.0, 0.0]))
        self.assertEqual(h.collector.ee_clamp_event_count(), 0)
        self.assertFalse(
            h.collector.last_ee_clamp_observations()["right"]["ee_clamped"]
        )


@needs_full_runtime
class T5ControllerWiringTests(unittest.TestCase):
    """T5: release_teleop_input resets downstream steps (real SingleController + Bi fan-out)."""

    @staticmethod
    def _arm_cfg():
        return SimpleNamespace(
            type="so100",
            regularization=1e-3,
            end_effector_step_sizes=dict(STEP_SIZES),
            end_effector_bounds={"min": list(EE_BOUNDS["min"]), "max": list(EE_BOUNDS["max"])},
            max_ee_step_m=MAX_EE_STEP_M,
            gripper_speed_factor=GRIPPER_SPEED_FACTOR,
        )

    @staticmethod
    def _teleop_cfg():
        return SimpleNamespace(
            position_scale=1.0,
            rotation_scale=1.0,
            gripper_trigger_mode="Press Trigger to Open",
            motion_smoothing="Off",
        )

    def _latch_pipeline(self, pipeline):
        obs = {key: 0.0 for key in JOINT_KEYS}
        pipeline((_packet(True, [0.0, 0.0, 0.0]), obs))
        pipeline((_packet(True, [0.02, 0.0, 0.0]), obs))

    def _assert_downstream_reset(self, testcase, pipeline):
        testcase.assertIsNone(_step(pipeline, "MapVRActionToRobotAction")._pos_reference)
        testcase.assertIsNone(_step(pipeline, "EEReferenceAndDelta").reference_ee_pose)
        testcase.assertIsNone(_step(pipeline, "EEBoundsAndSafety")._last_pos)

    def test_single_controller_release_resets_downstream_steps(self):
        robot = SimpleNamespace(motor_names=list(MOTOR_NAMES))
        cfg = SimpleNamespace(arms={"right": self._arm_cfg()}, teleop=self._teleop_cfg())
        controller = SingleController(robot, cfg)
        self._latch_pipeline(controller.processor)
        # Premise: the drift actually latched downstream state.
        self.assertIsNotNone(_step(controller.processor, "EEReferenceAndDelta").reference_ee_pose)
        self.assertIsNotNone(_step(controller.processor, "EEBoundsAndSafety")._last_pos)
        controller.release_teleop_input()
        self._assert_downstream_reset(self, controller.processor)

    def test_bi_fan_out_resets_both_pipelines(self):
        h_left = _build_harness(self)
        h_right = _build_harness(self)
        self._latch_pipeline(h_left.pipeline)
        self._latch_pipeline(h_right.pipeline)
        controller = object.__new__(BiController)
        controller.processors = {"left": h_left.pipeline, "right": h_right.pipeline}
        controller._ee_clamp_observations = {}
        controller._ee_clamp_event_count = 0
        BiController.release_teleop_input(controller)
        self._assert_downstream_reset(self, h_left.pipeline)
        self._assert_downstream_reset(self, h_right.pipeline)


@needs_full_runtime
class T6SecondMovementNormalTests(unittest.TestCase):
    """T6: after resume, a new controller delta produces proportional normal motion."""

    def test_post_resume_delta_follows_new_hand_only(self):
        h = _build_harness(self)
        _drive(h, _packet(True, [0.0, 0.0, 0.0]))
        for i in range(1, 6):
            _drive(h, _packet(True, [0.01 * i, 0.0, 0.0]))
        _release(h)
        resumed = _drive(h, _packet(True, [0.5, 0.0, 0.0]))
        before = h.collector.last_ee_clamp_observations()["right"]["target_after"]
        moved = _drive(h, _packet(True, [0.52, 0.0, 0.0]))
        after = h.collector.last_ee_clamp_observations()["right"]["target_after"]
        # VR +x maps to mapper -y (mapped=(-z,-x,y)), x1.0 scale, x0.8 step size.
        expected = (0.0, -0.016, 0.0)
        observed = tuple(a - b for a, b in zip(after, before))
        for got, want in zip(observed, expected):
            self.assertLess(
                abs(got - want), 0.002,
                f"post-resume motion must follow the NEW delta only "
                f"(observed EE displacement {observed}, expected {expected})",
            )
        travel = _max_joint_delta(moved, resumed)
        self.assertGreater(travel, 0.05, "a new hand delta must move the arm")
        self.assertLess(travel, 5.0, f"a 16 mm nudge must stay small (got {travel:.3f} deg)")


@needs_full_runtime
class T7RobotMovedWhileControlAbsentTests(unittest.TestCase):
    """CASE E: the robot moved while control was absent.

    The old-baseline ``target_jump`` (first requested minus last sent before
    resume) is legitimately LARGE here — the live pose drifted during the
    outage.  The new cli.py RECOVER fields must show ``first_sent_vs_meas``
    near-zero (resume holds the CURRENT measured joints) with no stale
    catch-up back toward the pre-loss pose.
    """

    def test_first_post_recovery_holds_current_measured_pose(self):
        h = _build_harness(self)
        _drive(h, _packet(True, [0.0, 0.0, 0.0]))
        pre_loss = None
        for i in range(1, 6):
            pre_loss = _drive(h, _packet(True, [0.01 * i, 0.0, 0.0]))
        last_sent_before_resume = dict(h.sent[-1])
        # Robot drifted while control was absent (the perfect-tracking
        # double would hide this, so offset the measured state directly).
        drift_deg = 8.0
        h.robot_obs = {
            key: float(pre_loss[key]) + drift_deg for key in JOINT_KEYS
        }
        measured_at_resume = dict(h.robot_obs)

        _release(h)
        first = _drive(h, _packet(True, [0.5, 0.0, 0.0]))

        # Same float-coercion pattern as the cli.py first-post-recovery block.
        target_jump = {}
        for key in first:
            if key in last_sent_before_resume:
                try:
                    target_jump[key] = float(first[key]) - float(
                        last_sent_before_resume[key]
                    )
                except (TypeError, ValueError):
                    continue
        first_sent_vs_meas = {}
        for key in first:
            if key in measured_at_resume:
                try:
                    first_sent_vs_meas[key] = float(first[key]) - float(
                        measured_at_resume[key]
                    )
                except (TypeError, ValueError):
                    continue
        self.assertTrue(target_jump, "resume must produce a full joint command")
        self.assertTrue(first_sent_vs_meas, "measured comparison must cover joints")
        max_jump = max(abs(value) for value in target_jump.values())
        max_vs_meas = max(abs(value) for value in first_sent_vs_meas.values())
        self.assertGreater(
            max_jump, 2.0,
            f"old-baseline target_jump must reflect the {drift_deg} deg drift "
            f"(got {max_jump:.3f} deg): {target_jump}",
        )
        self.assertLess(
            max_vs_meas, ZERO_DELTA_DEG,
            f"CASE E: first sent must hold CURRENT measured joints "
            f"(got {max_vs_meas:.3f} deg): {first_sent_vs_meas}",
        )
        # No stale catch-up: the resume stays with the drifted live pose,
        # it does not snap back toward the pre-loss command.
        self.assertLess(
            _max_joint_delta(first, measured_at_resume), ZERO_DELTA_DEG,
            "resume must hold the drifted live pose (no stale catch-up)",
        )
        self.assertGreater(
            _max_joint_delta(first, pre_loss), 2.0,
            "resume must not revive the pre-loss pose after the robot moved",
        )


if __name__ == "__main__":
    unittest.main()

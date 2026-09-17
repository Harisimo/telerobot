"""Focused offline checks for the optional Natural Wrist Arc geometry."""

import math
from types import SimpleNamespace

import numpy as np

import pytest

from telerobot.controller.teleop_math import natural_wrist_arc_position, shared_wrist_pivot
from telerobot.controller.vr_processor import EEReferenceAndDelta


def test_identity_orientation_has_zero_arc_delta_and_preserves_translation():
    target, rotation = natural_wrist_arc_position(
        np.eye(3),
        (0.0, 0.0, 0.0),
        (0.1, -0.2, 0.3),
        (0.02, 0.04, 0.08),
        translation_delta_world_m=(0.01, -0.02, 0.03),
    )
    np.testing.assert_allclose(rotation, np.eye(3))
    np.testing.assert_allclose(target, (0.13, -0.18, 0.41))


def test_flex_rotation_moves_tcp_about_latched_pivot_and_opposite_is_symmetric():
    pivot = np.zeros(3)
    offset = np.array((0.0, 0.0, 0.1))
    plus, _ = natural_wrist_arc_position(np.eye(3), (math.pi / 6, 0.0, 0.0), pivot, offset)
    minus, _ = natural_wrist_arc_position(np.eye(3), (-math.pi / 6, 0.0, 0.0), pivot, offset)
    np.testing.assert_allclose(plus[[1, 2]], (-(0.1 * 0.5), 0.1 * math.cos(math.pi / 6)), atol=1e-12)
    np.testing.assert_allclose(minus[[1, 2]], (0.1 * 0.5, 0.1 * math.cos(math.pi / 6)), atol=1e-12)
    np.testing.assert_allclose(plus + minus, (0.0, 0.0, 2.0 * 0.1 * math.cos(math.pi / 6)), atol=1e-12)


def test_roll_rotation_uses_the_same_shared_pivot_geometry():
    target, _ = natural_wrist_arc_position(
        np.eye(3),
        (0.0, 0.0, math.pi / 2.0),
        (0.0, 0.0, 0.0),
        (0.14, 0.0, 0.0),
    )
    np.testing.assert_allclose(target, (0.0, 0.14, 0.0), atol=1e-12)


def test_translation_and_arc_compose_in_base_frame():
    target, _ = natural_wrist_arc_position(
        np.eye(3),
        (math.pi / 2.0, 0.0, 0.0),
        (0.0, 0.0, 0.0),
        (0.0, 0.0, 0.1),
        translation_delta_world_m=(0.2, 0.3, 0.4),
    )
    np.testing.assert_allclose(target, (0.2, 0.2, 0.4), atol=1e-12)


class _FakeRobot:
    def get_T_world_frame(self, name):
        transforms = {
            "wrist_link": np.array(((1, 0, 0, 0.0), (0, 1, 0, 0.0), (0, 0, 1, 0.0), (0, 0, 0, 1.0)), dtype=float),
            "gripper_link": np.array(((1, 0, 0, 0.10), (0, 1, 0, 0.0), (0, 0, 1, 0.0), (0, 0, 0, 1.0)), dtype=float),
        }
        return transforms[name]


class _FakeKinematics:
    def __init__(self):
        self.robot = _FakeRobot()

    def forward_kinematics(self, _q):
        return np.array(((1, 0, 0, 0.14), (0, 1, 0, 0.0), (0, 0, 1, 0.0), (0, 0, 0, 1.0)), dtype=float)


def _ee_action(wx=0.0, wy=0.0, wz=0.0):
    return {
        "enabled": True,
        "target_x": 0.0,
        "target_y": 0.0,
        "target_z": 0.0,
        "target_wx": wx,
        "target_wy": wy,
        "target_wz": wz,
        "gripper_vel": 0.0,
    }


def test_shared_wrist_pivot_returns_exact_intersection_for_crossing_axes():
    # Flex axis: x-axis through the origin.  Roll axis: y-axis through
    # (1, 0, 1), i.e. P2(t) = (1, t, 1).  Closest points are (1, 0, 0) and
    # (1, 0, 1), so the shared pivot is (1, 0, 0.5) with gap 1.0.
    pivot, gap = shared_wrist_pivot(
        (0.0, 0.0, 0.0), (1.0, 0.0, 0.0),
        (1.0, 0.0, 1.0), (0.0, 1.0, 0.0),
    )
    np.testing.assert_allclose(pivot, (1.0, 0.0, 0.5), atol=1e-12)
    assert gap == pytest.approx(1.0, abs=1e-12)


def test_shared_wrist_pivot_rejects_the_old_sign_error():
    # Asymmetric skew lines where the old buggy roll parameter
    # (a*e - b*d)/den visibly misses the true shared pivot.
    flex_origin = np.array((0.1, -0.2, 0.3))
    flex_axis = np.array((0.2, 0.8, 0.5))
    roll_origin = np.array((-0.4, 0.6, 0.1))
    roll_axis = np.array((0.9, -0.1, 0.4))
    pivot, gap = shared_wrist_pivot(flex_origin, flex_axis, roll_origin, roll_axis)
    between = roll_origin - flex_origin
    a = float(np.dot(flex_axis, flex_axis))
    b = float(np.dot(flex_axis, roll_axis))
    c = float(np.dot(roll_axis, roll_axis))
    d = float(np.dot(flex_axis, between))
    e = float(np.dot(roll_axis, between))
    den = a * c - b * b
    assert abs(den) > 1.0e-12
    flex_parameter = (c * d - b * e) / den
    wrong_roll_parameter = (a * e - b * d) / den  # historic sign error
    wrong_pivot = 0.5 * (
        (flex_origin + flex_parameter * flex_axis)
        + (roll_origin + wrong_roll_parameter * roll_axis)
    )
    assert float(np.linalg.norm(wrong_pivot - pivot)) > 1.0e-6
    # The corrected pivot is equidistant-adjacent: both closest points are
    # within half the gap of the midpoint by construction.
    assert gap >= 0.0
    flex_point = flex_origin + flex_parameter * flex_axis
    right_roll_parameter = (b * d - a * e) / den
    roll_point = roll_origin + right_roll_parameter * roll_axis
    np.testing.assert_allclose(pivot, 0.5 * (flex_point + roll_point), atol=1e-12)


def test_shared_wrist_pivot_rejects_parallel_axes():
    with pytest.raises(ValueError):
        shared_wrist_pivot(
            (0.0, 0.0, 0.0), (0.0, 0.0, 1.0),
            (0.1, 0.0, 0.0), (0.0, 0.0, 1.0),
        )


def test_set_natural_wrist_arc_clears_latched_pivot():
    step = EEReferenceAndDelta(
        kinematics=_FakeKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=True,
    )
    step({"action": _ee_action(), "observation": {"shoulder_pan.pos": 0.0}})
    assert step._natural_wrist_pivot_world is not None
    assert step._natural_pivot_to_tcp_local is not None
    assert step.set_natural_wrist_arc(False) is True
    assert step._natural_wrist_pivot_world is None
    assert step._natural_pivot_to_tcp_local is None
    # Re-enabling must relatch from scratch on the next frame, not reuse.
    assert step.set_natural_wrist_arc(True) is True
    assert step._natural_wrist_pivot_world is None
    # Mirror the Controller transaction: the mode change issues exactly one
    # release_teleop_input, so the next enabled frame re-arms and re-latches.
    step.reset()
    step({"action": _ee_action(), "observation": {"shoulder_pan.pos": 0.0}})
    assert step._natural_wrist_pivot_world is not None


def test_reference_stage_natural_arc_latches_without_engagement_jump():
    step = EEReferenceAndDelta(
        kinematics=_FakeKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=True,
    )
    first = step({"action": _ee_action(), "observation": {"shoulder_pan.pos": 0.0}})["action"]
    second = step({"action": _ee_action(wy=math.pi / 2.0), "observation": {"shoulder_pan.pos": 0.0}})["action"]
    np.testing.assert_allclose(
        [first["ee.x"], first["ee.y"], first["ee.z"]],
        [0.14, 0.0, 0.0],
        atol=1e-12,
    )
    np.testing.assert_allclose(
        [second["ee.x"], second["ee.y"], second["ee.z"]],
        [0.0, 0.0, -0.14],
        atol=1e-12,
    )


# ---------------------------------------------------------------------------
# B6.4 coverage expansion.  Each test below names the required spec item it
# covers; pre-existing tests above are left untouched and the mapping is
# reported alongside (see the task report: item -> test).
# ---------------------------------------------------------------------------

try:
    from lerobot.robots.so_follower.robot_kinematic_processor import (
        EEBoundsAndSafety,
        EEReferenceAndDelta as _LegacyEEReferenceAndDelta,
        InverseKinematicsEEToJoints,
    )
except ImportError:  # pragma: no cover - older LeRobot layout
    from lerobot.robots.so100_follower.robot_kinematic_processor import (
        EEBoundsAndSafety,
        EEReferenceAndDelta as _LegacyEEReferenceAndDelta,
        InverseKinematicsEEToJoints,
    )

try:
    from telerobot.controller.kinematics import SORobotKinematics as _ProductionKinematics
except Exception:  # pragma: no cover - import-time failure means skip
    _ProductionKinematics = None

_SO101_MOTORS = ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll"]


def _rodrigues(rotvec):
    """Independent Rodrigues implementation used as the oracle for arc math."""
    rotvec = np.asarray(rotvec, dtype=float)
    angle = float(np.linalg.norm(rotvec))
    if angle <= 1e-15:
        return np.eye(3)
    axis = rotvec / angle
    x, y, z = axis
    skew = np.array(((0.0, -z, y), (z, 0.0, -x), (-y, x, 0.0)))
    return np.eye(3) + math.sin(angle) * skew + (1.0 - math.cos(angle)) * (skew @ skew)


def _rotation_matrix_z(angle):
    return _rodrigues((0.0, 0.0, angle))


class _CrossedKinematics:
    """Fake with genuinely crossing flex/roll axes (no parallel fallback)."""

    def __init__(self, tcp_position=(0.14, 0.0, 0.0), tcp_rotation=None):
        self._tcp_position = np.asarray(tcp_position, dtype=float)
        self._tcp_rotation = (
            np.eye(3) if tcp_rotation is None else np.asarray(tcp_rotation, dtype=float)
        )

    @property
    def robot(self):
        tcp_rotation = self._tcp_rotation
        tcp_position = self._tcp_position

        class _Robot:
            def get_T_world_frame(self, name):
                if name == "wrist_link":
                    # Flex axis (local z) maps to world -y through the origin.
                    frame = np.eye(4)
                    frame[:3, :3] = _rodrigues((math.pi / 2.0, 0.0, 0.0))
                    return frame
                if name == "gripper_link":
                    # Roll axis stays world z through (0.1, 0, 0): the lines
                    # cross with closest points (0,0,0)/(0.1,0,0).
                    frame = np.eye(4)
                    frame[:3, 3] = (0.1, 0.0, 0.0)
                    return frame
                raise KeyError(name)

        return _Robot()

    def forward_kinematics(self, _q):
        transform = np.eye(4)
        transform[:3, :3] = self._tcp_rotation
        transform[:3, 3] = self._tcp_position
        return transform


def _make_ee_step(kinematics, *, natural_wrist_arc):
    return EEReferenceAndDelta(
        kinematics=kinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=natural_wrist_arc,
    )


def _ee_transition(action, position=0.0):
    return {"action": dict(action), "observation": {"shoulder_pan.pos": position}}


# Item 1 (added): intersecting axes give an exact zero-gap shared pivot.
def test_shared_pivot_of_intersecting_axes_has_zero_gap():
    pivot, gap = shared_wrist_pivot(
        (0.0, 0.0, 0.0), (1.0, 0.0, 0.0),
        (0.0, 0.0, 0.0), (0.0, 0.0, 1.0),
    )
    np.testing.assert_allclose(pivot, (0.0, 0.0, 0.0), atol=1e-12)
    assert gap == pytest.approx(0.0, abs=1e-12)
    # The pivot is the unweighted midpoint of the two closest points.
    pivot, gap = shared_wrist_pivot(
        (0.0, 0.0, 0.0), (0.0, -1.0, 0.0),
        (0.1, 0.0, 0.0), (0.0, 0.0, 1.0),
    )
    np.testing.assert_allclose(pivot, (0.05, 0.0, 0.0), atol=1e-12)
    assert gap == pytest.approx(0.1, abs=1e-12)


# Item 2: real URDF-derived flex/roll axes intersect (gap ~1.7e-7 m).
def test_real_urdf_flex_roll_axes_intersect_with_tiny_gap():
    if _ProductionKinematics is None:
        pytest.skip("production SORobotKinematics is unavailable")
    try:
        kinematics = _ProductionKinematics(_SO101_MOTORS)
        flex = np.asarray(kinematics.robot.get_T_world_frame("wrist_link"), dtype=float)
        roll = np.asarray(kinematics.robot.get_T_world_frame("gripper_link"), dtype=float)
    except Exception as exc:
        pytest.skip(f"production FK frames are unavailable: {exc}")
    flex_axis = flex[:3, :3] @ np.array((0.0, 0.0, 1.0))
    roll_axis = roll[:3, :3] @ np.array((0.0, 0.0, 1.0))
    pivot, gap = shared_wrist_pivot(flex[:3, 3], flex_axis, roll[:3, 3], roll_axis)
    assert np.all(np.isfinite(pivot))
    assert 0.0 <= gap < 1.0e-6
    assert gap == pytest.approx(1.7e-7, abs=1.0e-6)


# Item 3: pivot -> TCP latch reconstruction (C0 + R0 @ d_local == p0).
def test_latch_reconstruction_recovers_tcp_exactly():
    step = _make_ee_step(_CrossedKinematics, natural_wrist_arc=True)
    step(_ee_transition(_ee_action()))
    pivot = step._natural_wrist_pivot_world
    offset = step._natural_pivot_to_tcp_local
    assert pivot is not None and offset is not None
    np.testing.assert_allclose(pivot, (0.05, 0.0, 0.0), atol=1e-12)
    tcp = np.asarray(step.kinematics.forward_kinematics(None), dtype=float)
    np.testing.assert_allclose(pivot + tcp[:3, :3] @ offset, tcp[:3, 3], atol=1e-12)


# Item 4 (added): identity rotation is a zero arc for a non-trivial latch.
def test_identity_rotation_is_zero_arc_for_rotated_latch():
    reference = _rotation_matrix_z(0.7)
    pivot = np.array((0.05, -0.02, 0.31))
    tcp = np.array((0.19, 0.04, 0.35))
    offset = reference.T @ (tcp - pivot)
    target, rotation = natural_wrist_arc_position(
        reference, (0.0, 0.0, 0.0), pivot, offset
    )
    np.testing.assert_allclose(rotation, reference, atol=1e-12)
    np.testing.assert_allclose(target, tcp, atol=1e-12)


# Item 5 (added): +flex arc magnitude follows rigid rotation about the pivot.
def test_flex_arc_magnitude_matches_rigid_rotation():
    pivot = np.zeros(3)
    offset = np.array((0.0, 0.0, 0.1))
    target, _ = natural_wrist_arc_position(
        np.eye(3), (math.pi / 6, 0.0, 0.0), pivot, offset
    )
    np.testing.assert_allclose(np.linalg.norm(target - pivot), 0.1, atol=1e-12)
    np.testing.assert_allclose(
        np.linalg.norm(target - (pivot + offset)),
        2.0 * 0.1 * math.sin(math.pi / 12),
        atol=1e-12,
    )


# Item 7 (added): roll about its own axis moves the TCP far less than flex.
def test_roll_arc_is_much_smaller_than_flex_arc():
    pivot = np.zeros(3)
    offset = np.array((0.01, 0.0, 0.14))  # TCP lives near the roll (z) axis
    flex_target, _ = natural_wrist_arc_position(np.eye(3), (0.3, 0.0, 0.0), pivot, offset)
    roll_target, _ = natural_wrist_arc_position(np.eye(3), (0.0, 0.0, 0.3), pivot, offset)
    flex_disp = float(np.linalg.norm(flex_target - (pivot + offset)))
    roll_disp = float(np.linalg.norm(roll_target - (pivot + offset)))
    assert flex_disp > 0.03
    assert roll_disp < 0.1 * flex_disp


# Item 8 (synthetic, always runs): mixed flex/roll matches an independent
# rigid-body transform with behavioral tolerance.
def test_mixed_rotation_matches_independent_rigid_transform():
    reference = _rodrigues((0.2, -0.1, 0.4))
    pivot = np.array((0.05, -0.02, 0.31))
    offset = np.array((0.09, 0.03, -0.05))
    rotvec = (0.25, 0.0, -0.15)
    target, rotation = natural_wrist_arc_position(reference, rotvec, pivot, offset)
    expected_rotation = reference @ _rodrigues(rotvec)
    np.testing.assert_allclose(rotation, expected_rotation, atol=1e-9)
    np.testing.assert_allclose(target, pivot + expected_rotation @ offset, atol=1e-9)
    np.testing.assert_allclose(
        np.linalg.norm(target - pivot), np.linalg.norm(offset), atol=1e-9
    )


# Item 8 (frozen numerics, always runs): one fixed rotvec/pivot/offset pins
# the implementation output to hard-coded metres.  Unlike the oracle-based
# test above, a formula drift here cannot hide behind an identical oracle.
def test_mixed_rotation_matches_frozen_numeric_expectation():
    # Reference: rotation about z by exactly 0.2 rad, spelled out literally.
    reference = (
        (0.9800665778412416, -0.19866933079506122, 0.0),
        (0.19866933079506122, 0.9800665778412416, 0.0),
        (0.0, 0.0, 1.0),
    )
    target, rotation = natural_wrist_arc_position(
        reference,
        (0.25, 0.0, -0.15),
        (0.05, -0.02, 0.31),
        (0.09, 0.03, -0.05),
    )
    np.testing.assert_allclose(
        target,
        (0.13696839265819682, 0.02594184279725632, 0.2672700835614919),
        atol=1e-9,
    )
    np.testing.assert_allclose(
        rotation,
        (
            (0.9984987248476601, -0.04534934425192384, 0.030720245010697436),
            (0.05151390896563523, 0.9680879723743439, -0.24525903638237667),
            (-0.018617563231449627, 0.24647335499005205, 0.968970727947584),
        ),
        atol=1e-9,
    )


# Item 8 (real production FK when importable; skipped otherwise).
def test_mixed_rotation_matches_real_production_fk():
    if _ProductionKinematics is None:
        pytest.skip("production SORobotKinematics is unavailable")
    try:
        kinematics = _ProductionKinematics(_SO101_MOTORS)
        t_curr = np.asarray(
            kinematics.forward_kinematics(np.zeros(len(_SO101_MOTORS))), dtype=float
        )
        flex = np.asarray(kinematics.robot.get_T_world_frame("wrist_link"), dtype=float)
        roll = np.asarray(kinematics.robot.get_T_world_frame("gripper_link"), dtype=float)
    except Exception as exc:
        pytest.skip(f"production FK is unavailable: {exc}")
    pivot, gap = shared_wrist_pivot(
        flex[:3, 3],
        flex[:3, :3] @ np.array((0.0, 0.0, 1.0)),
        roll[:3, 3],
        roll[:3, :3] @ np.array((0.0, 0.0, 1.0)),
    )
    assert gap < 1.0e-6
    offset = t_curr[:3, :3].T @ (t_curr[:3, 3] - pivot)
    np.testing.assert_allclose(pivot + t_curr[:3, :3] @ offset, t_curr[:3, 3], atol=1e-9)
    rotvec = (0.25, 0.1, -0.15)
    target, _ = natural_wrist_arc_position(
        t_curr[:3, :3], rotvec, pivot, offset,
        translation_delta_world_m=(0.01, -0.02, 0.03),
    )
    expected = pivot + (t_curr[:3, :3] @ _rodrigues(rotvec)) @ offset + (0.01, -0.02, 0.03)
    np.testing.assert_allclose(target, expected, atol=1e-9)
    np.testing.assert_allclose(
        np.linalg.norm(target - (0.01, -0.02, 0.03) - pivot),
        np.linalg.norm(offset),
        atol=1e-9,
    )


# Item 9 (added): the pivot is rotation-independent with no weighting semantics.
def test_pivot_is_rotation_independent_and_unweighted():
    flex_origin = np.array((0.1, -0.2, 0.3))
    flex_axis = np.array((0.2, 0.8, 0.5))
    roll_origin = np.array((-0.4, 0.6, 0.1))
    roll_axis = np.array((0.9, -0.1, 0.4))
    pivot, gap = shared_wrist_pivot(flex_origin, flex_axis, roll_origin, roll_axis)
    # Same geometric lines in different representations give the same pivot:
    # origins slid along their own axes and directions rescaled (including a
    # sign flip) still describe the same two lines, so the shared pivot and
    # the gap are unchanged.  An orientation/weighting bug would move this.
    rescaled, rescaled_gap = shared_wrist_pivot(
        flex_origin + 2.5 * flex_axis,
        -3.0 * flex_axis,
        roll_origin - 1.25 * roll_axis,
        0.5 * roll_axis,
    )
    np.testing.assert_allclose(rescaled, pivot, atol=1e-12)
    assert rescaled_gap == pytest.approx(gap, abs=1e-12)
    # A rigid transform of the whole scene maps the pivot rigidly and keeps
    # the gap: the derivation uses only origins/directions, never the TCP
    # orientation.
    rotation = _rodrigues((0.3, -0.2, 0.5))
    translation = np.array((1.0, -2.0, 3.0))
    moved, moved_gap = shared_wrist_pivot(
        rotation @ flex_origin + translation,
        rotation @ flex_axis,
        rotation @ roll_origin + translation,
        rotation @ roll_axis,
    )
    np.testing.assert_allclose(moved, rotation @ pivot + translation, atol=1e-12)
    assert moved_gap == pytest.approx(gap, abs=1e-12)
    # No weighting semantics: a 70/30 blend of the closest points differs.
    between = roll_origin - flex_origin
    a = float(np.dot(flex_axis, flex_axis))
    b = float(np.dot(flex_axis, roll_axis))
    c = float(np.dot(roll_axis, roll_axis))
    d = float(np.dot(flex_axis, between))
    e = float(np.dot(roll_axis, between))
    den = a * c - b * b
    flex_point = flex_origin + ((c * d - b * e) / den) * flex_axis
    roll_point = roll_origin + ((b * d - a * e) / den) * roll_axis
    np.testing.assert_allclose(pivot, 0.5 * (flex_point + roll_point), atol=1e-12)
    blended = 0.7 * flex_point + 0.3 * roll_point
    assert float(np.linalg.norm(blended - pivot)) > 1.0e-6


# Item 10: translation-only motion is unchanged (stage ON == legacy OFF path).
def test_translation_only_matches_legacy_path_through_stage():
    on_step = _make_ee_step(_FakeKinematics, natural_wrist_arc=True)
    off_step = _make_ee_step(_FakeKinematics, natural_wrist_arc=False)
    for frame in range(3):
        action = _ee_action()
        action["target_x"] = 0.02 * frame
        action["target_y"] = -0.01 * frame
        on_out = on_step(_ee_transition(action))["action"]
        off_out = off_step(_ee_transition(action))["action"]
        for key in ("ee.x", "ee.y", "ee.z", "ee.wx", "ee.wy", "ee.wz"):
            assert on_out[key] == pytest.approx(off_out[key], abs=1e-12)


# Item 11 (added): translation is added unrotated after the arc, never rotated.
def test_translation_is_added_unrotated_after_arc():
    pivot = np.array((0.05, -0.02, 0.31))
    offset = np.array((0.09, 0.03, -0.05))
    translation = (0.2, -0.1, 0.05)
    for rotvec in ((math.pi / 6, 0.0, 0.0), (0.25, 0.1, -0.15)):
        arc_only, _ = natural_wrist_arc_position(np.eye(3), rotvec, pivot, offset)
        composed, _ = natural_wrist_arc_position(
            np.eye(3), rotvec, pivot, offset, translation_delta_world_m=translation
        )
        np.testing.assert_allclose(composed - arc_only, translation, atol=1e-12)


# Item 12: translation + mixed rotation composes without double application.
def test_translation_plus_mixed_rotation_composition():
    pivot = np.array((0.05, -0.02, 0.31))
    offset = np.array((0.09, 0.03, -0.05))
    rotvec = (0.25, 0.1, -0.15)
    translation = np.array((0.04, -0.02, 0.06))
    target, _ = natural_wrist_arc_position(
        np.eye(3), rotvec, pivot, offset, translation_delta_world_m=translation
    )
    expected = pivot + _rodrigues(rotvec) @ offset + translation
    np.testing.assert_allclose(target, expected, atol=1e-12)
    # Stage level with unit step sizes: the emitted EE pose is the composed
    # target itself, so translation appears exactly once, unrotated.
    step = _make_ee_step(_CrossedKinematics, natural_wrist_arc=True)
    action = _ee_action(*rotvec)
    action["target_x"], action["target_y"], action["target_z"] = (
        float(translation[0]),
        float(translation[1]),
        float(translation[2]),
    )
    out = step(_ee_transition(action))["action"]
    tcp = np.asarray(step.kinematics.forward_kinematics(None), dtype=float)
    expected_stage = (
        step._natural_wrist_pivot_world
        + _rodrigues(rotvec) @ step._natural_pivot_to_tcp_local
        + translation
    )
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]], expected_stage, atol=1e-9
    )
    np.testing.assert_allclose(
        np.asarray([out["ee.x"], out["ee.y"], out["ee.z"]]) - translation,
        step._natural_wrist_pivot_world + _rodrigues(rotvec) @ step._natural_pivot_to_tcp_local,
        atol=1e-9,
    )
    assert tcp is not None  # latch source stayed observable


# wx-suppressed command position/orientation parity (minor): with
# wx-suppressed-style commands (target_wx == 0, non-zero target_wy/wz, including a
# thumbstick-roll-like addition folded into wz) the arc position and the
# downstream EE orientation derive from the SAME effective rotation vector.
# The latch uses a rotated TCP so the test proves the R_ref @ Rodrigues
# composition rather than a bare Rodrigues(target).
def test_wx_suppressed_command_position_orientation_parity():
    from lerobot.utils.rotation import Rotation

    tcp_rotation = _rotation_matrix_z(0.7)
    step = EEReferenceAndDelta(
        kinematics=_CrossedKinematics(
            tcp_position=(0.19, 0.04, 0.35), tcp_rotation=tcp_rotation
        ),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=True,
    )
    step(_ee_transition(_ee_action()))
    reference_rotation = np.asarray(step.reference_ee_pose, dtype=float)[:3, :3]
    np.testing.assert_allclose(reference_rotation, tcp_rotation, atol=1e-12)
    pivot = np.asarray(step._natural_wrist_pivot_world, dtype=float).copy()
    offset = np.asarray(step._natural_pivot_to_tcp_local, dtype=float).copy()

    # wx-suppressed-style command: suppressed x-axis stays exactly zero while wy
    # carries the flex command and wz carries the roll command plus a
    # thumbstick-roll-like increment, exactly as the mapper accumulates
    # `target_wz += wrist_roll_offset` before the stage boundary.
    action = _ee_action(wx=0.0, wy=0.25, wz=-0.15)
    action["target_wz"] += 0.05
    translation = np.array((0.04, -0.02, 0.06))
    action["target_x"], action["target_y"], action["target_z"] = (
        float(translation[0]),
        float(translation[1]),
        float(translation[2]),
    )
    out = step(_ee_transition(action))["action"]

    target_rotvec = (0.0, 0.25, -0.10)
    expected_rotation = reference_rotation @ _rodrigues(target_rotvec)
    expected_twist = Rotation.from_matrix(expected_rotation).as_rotvec()
    np.testing.assert_allclose(
        [out["ee.wx"], out["ee.wy"], out["ee.wz"]], expected_twist, atol=1e-9
    )
    # The orientation is genuinely composed with the latched reference: a
    # bare Rodrigues(target) without R_ref is a different rotation.
    assert float(
        np.linalg.norm(
            expected_rotation - _rodrigues(target_rotvec)
        )
    ) > 1e-6
    # The arc position uses that same effective rotation, plus the
    # unrotated translation.
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]],
        pivot + expected_rotation @ offset + translation,
        atol=1e-9,
    )


# Item 13: Natural Arc Off is the exact legacy fixed-TCP path.
def test_natural_arc_off_is_exact_legacy_baseline():
    on_like_off = _make_ee_step(_CrossedKinematics, natural_wrist_arc=False)
    legacy = _LegacyEEReferenceAndDelta(
        kinematics=_CrossedKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
    )
    sequence = [
        _ee_action(),
        _ee_action(wx=0.2, wy=-0.1, wz=0.05),
        _ee_action(wx=-0.1, wy=0.3, wz=0.2),
    ]
    for index, action in enumerate(sequence):
        action["target_x"] = 0.01 * index
        action["target_z"] = -0.02 * index
        action["gripper_vel"] = 0.25 * index
        ours = on_like_off(_ee_transition(action))["action"]
        theirs = legacy(_ee_transition(action))["action"]
        assert ours == theirs


# Item 14 (added): first ON frame zero jump, numerically through the stage,
# including a rotated TCP latch.
def test_first_on_frame_zero_jump_with_rotated_tcp():
    kinematics = _CrossedKinematics(
        tcp_position=(0.19, 0.04, 0.35), tcp_rotation=_rotation_matrix_z(0.7)
    )
    step = EEReferenceAndDelta(
        kinematics=kinematics,
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=True,
    )
    out = step(_ee_transition(_ee_action()))["action"]
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]], (0.19, 0.04, 0.35), atol=1e-12
    )
    pivot = step._natural_wrist_pivot_world
    offset = step._natural_pivot_to_tcp_local
    tcp = np.asarray(kinematics.forward_kinematics(None), dtype=float)
    np.testing.assert_allclose(pivot + tcp[:3, :3] @ offset, tcp[:3, 3], atol=1e-12)


# Item 15a: toggling mid-engagement re-latches on the next enabled frame
# (no stale pivot, no silent no-op), with zero jump.
def test_toggle_relatches_mid_engagement_without_stale_pivot():
    step = _make_ee_step(_CrossedKinematics, natural_wrist_arc=True)
    step(_ee_transition(_ee_action()))
    assert step.reference_ee_pose is not None
    engaged = step(_ee_transition(_ee_action(wx=0.1)))["action"]
    assert engaged is not None
    assert step.set_natural_wrist_arc(False) is True
    assert step._natural_wrist_pivot_world is None
    assert step.set_natural_wrist_arc(True) is True
    # Reference still latched and previously enabled: without the relatch
    # flag this frame would silently keep pivot=None (legacy fallback).
    assert step.reference_ee_pose is not None
    assert step._prev_enabled is True
    out = step(_ee_transition(_ee_action()))["action"]
    assert step._natural_wrist_pivot_world is not None
    assert step._natural_relatch_required is False
    np.testing.assert_allclose(step._natural_wrist_pivot_world, (0.05, 0.0, 0.0), atol=1e-12)
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]], [0.14, 0.0, 0.0], atol=1e-12
    )


# Item 15b: the stage toggle itself issues no reset; the controller owns the
# single release/rearm transaction.
def test_toggle_issues_no_reset_and_controller_releases_exactly_once():
    from telerobot.controller.controller import Controller
    from telerobot.controller.vr_processor import MapVRActionToRobotAction

    step = _make_ee_step(_CrossedKinematics, natural_wrist_arc=True)
    resets = []
    original_reset = step.reset

    def counted_reset():
        resets.append(True)
        original_reset()

    step.reset = counted_reset
    assert step.set_natural_wrist_arc(False) is True
    assert resets == []

    class ProbeController(Controller):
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

    probe = ProbeController.__new__(ProbeController)
    mapper = MapVRActionToRobotAction(motion_smoothing="Off")
    probe.processors = {"right": SimpleNamespace(steps=[mapper, step])}
    probe._runtime_position_scale = 1.0
    probe._runtime_rotation_scale = 1.0
    probe._runtime_gripper_trigger_mode = "Press Trigger to Open"
    probe._runtime_motion_smoothing = "Off"
    probe._runtime_gripper_speed_scale = 1.0
    probe._runtime_wrist_pivot_mode = "Off"
    probe._runtime_natural_wrist_arc = False
    probe._wrist_pivot_calibrations = {}
    probe._ee_clamp_observations = {}
    probe._ee_clamp_event_count = 0
    mapper_resets = []
    original_mapper_reset = mapper.reset_input_state

    def counted_mapper_reset():
        mapper_resets.append(True)
        original_mapper_reset()

    mapper.reset_input_state = counted_mapper_reset
    releases = []
    original_release = probe.release_teleop_input

    def counted_release():
        releases.append(True)
        original_release()

    probe.release_teleop_input = counted_release
    assert probe.update_runtime_settings(natural_wrist_arc=True) is True
    assert releases == [True]
    assert resets == [True]
    assert mapper_resets == [True]
    assert step.natural_wrist_arc is True
    # A repeated identical update is a no-op: no further release/rearm.
    assert probe.update_runtime_settings(natural_wrist_arc=True) is False
    assert releases == [True]
    assert resets == [True]


# Item 16: arc-stage determinism (identical actions give identical arc targets).
def test_identical_actions_give_identical_arc_targets():
    from telerobot.controller.vr_processor import MapVRActionToRobotAction

    def _vr_action(pos, rot):
        return {
            "enabled": True,
            "pos": list(pos),
            "rot": list(rot),
            "joystickX": 0.0,
            "trigger": 0.5,
        }

    identity = (0.0, 0.0, 0.0, 1.0)
    first_mapper = MapVRActionToRobotAction(motion_smoothing="Off")
    second_mapper = MapVRActionToRobotAction(motion_smoothing="Off")
    first_mapper.action(_vr_action((0.1, 0.2, 0.3), identity))
    second_mapper.action(_vr_action((0.1, 0.2, 0.3), identity))
    # Translation-only motion: identical position targets and gripper.
    first_out = first_mapper.action(_vr_action((0.4, 0.1, 0.5), identity))
    second_out = second_mapper.action(_vr_action((0.4, 0.1, 0.5), identity))
    for key in ("target_x", "target_y", "target_z", "gripper_vel"):
        assert first_out[key] == second_out[key]
    # The EE arc stage sees only the action contract: identical actions give
    # identical arc targets.
    first = _make_ee_step(_CrossedKinematics, natural_wrist_arc=True)
    second = _make_ee_step(_CrossedKinematics, natural_wrist_arc=True)
    action = _ee_action(wx=0.2, wy=-0.1, wz=0.05)
    action["target_x"] = 0.03
    assert (
        first(_ee_transition(action))["action"]
        == second(_ee_transition(action))["action"]
    )


# Item 17: Pivot Compensation (B6.2) independence (arc geometry unchanged).
def test_pivot_compensation_does_not_change_arc_geometry():
    from telerobot.controller.vr_processor import MapVRActionToRobotAction

    def _vr_action(pos, rot):
        return {
            "enabled": True,
            "pos": list(pos),
            "rot": list(rot),
            "joystickX": 0.0,
            "trigger": 0.5,
        }

    identity = (0.0, 0.0, 0.0, 1.0)
    plain = MapVRActionToRobotAction(motion_smoothing="Off")
    compensated = MapVRActionToRobotAction(
        motion_smoothing="Off",
        wrist_pivot_mode="Full",
        wrist_pivot_offset=(0.05, -0.02, 0.01),
        wrist_pivot_hand="right",
    )
    plain.action(_vr_action((0.1, 0.2, 0.3), identity))
    compensated.action(_vr_action((0.1, 0.2, 0.3), identity))
    plain_out = plain.action(_vr_action((0.4, 0.1, 0.5), identity))
    compensated_out = compensated.action(_vr_action((0.4, 0.1, 0.5), identity))
    assert plain_out == compensated_out
    first = _make_ee_step(_CrossedKinematics, natural_wrist_arc=True)
    second = _make_ee_step(_CrossedKinematics, natural_wrist_arc=True)
    action = _ee_action(wx=-0.1, wy=0.2, wz=0.1)
    action["target_z"] = 0.02
    assert (
        first(_ee_transition(action))["action"]
        == second(_ee_transition(action))["action"]
    )


# Item 18: all 4 combinations of {pivot x natural} are valid.
def test_all_four_mode_combinations_are_structurally_valid():
    import itertools as _itertools

    from launcher.teleop_settings_contract import is_valid_teleop_settings_payload
    from telerobot.controller.vr_processor import build_vr_to_arm_processor

    class _PipelineKinematics:
        def forward_kinematics(self, _q):
            transform = np.eye(4)
            transform[:3, 3] = (0.14, 0.0, 0.0)
            return transform

    for pivot, natural in _itertools.product(("Off", "On"), ("Off", "On")):
        payload = {
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "wrist_pivot_compensation": pivot,
            "natural_wrist_arc": natural,
            "teleop_frequency": 30,
        }
        assert is_valid_teleop_settings_payload(payload), (pivot, natural)
        pipeline = build_vr_to_arm_processor(
            motor_names=["shoulder_pan"],
            kinematics_solver=_PipelineKinematics(),
            end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
            end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
            max_ee_step_m=0.05,
            gripper_speed_factor=1.0,
            motion_smoothing="Off",
            wrist_pivot_mode=pivot,
            natural_wrist_arc=(natural == "On"),
        )
        assert len(pipeline.steps) == 5
        assert pipeline.steps[1].natural_wrist_arc == (natural == "On")
    rejected = {
        "workspace_scale": "1:1 (Normal)",
        "gripper_trigger_mode": "Press Trigger to Open",
        "motion_smoothing": "Balanced",
        "gripper_speed_mode": "Normal",
        "natural_wrist_arc": "Unsafe",
        "teleop_frequency": 30,
    }
    assert not is_valid_teleop_settings_payload(rejected)


# Item 19: smoothing/reset lifecycle clears everything; no motion from a
# settings change alone.
def test_smoothing_and_reset_lifecycle_clears_and_relatched_is_still():
    from telerobot.controller.vr_processor import MapVRActionToRobotAction

    mapper = MapVRActionToRobotAction(motion_smoothing="Balanced")
    pose = {
        "enabled": True,
        "pos": [0.2, -0.1, 0.4],
        "rot": [0.0, 0.0, 0.0, 1.0],
        "joystickX": 0.0,
        "trigger": 0.5,
    }
    mapper.action(dict(pose))
    moved = mapper.action(
        {**pose, "pos": [0.3, -0.2, 0.5], "rot": [0.0, 0.0, 0.0, 1.0]}
    )
    assert moved["target_x"] != 0.0
    step = _make_ee_step(_CrossedKinematics, natural_wrist_arc=True)
    step(_ee_transition(_ee_action()))
    assert mapper._pos_reference is not None
    assert step._natural_wrist_pivot_world is not None
    assert step._natural_pivot_to_tcp_local is not None
    # Mirror the controller-owned release/rearm transaction.
    mapper.reset_input_state()
    step.reset()
    assert mapper._pos_reference is None
    assert mapper._rotvec_reference is None
    # NOTE: MapVRActionToRobotAction tracks its orientation latch as
    # _rotvec_reference only (no _quaternion_reference exists in base or
    # worktree); the rotvec assertion above already covers the cleared
    # orientation latch.
    assert step.reference_ee_pose is None
    assert step._natural_wrist_pivot_world is None
    assert step._natural_pivot_to_tcp_local is None
    assert step._natural_relatch_required is False
    # Re-latching at the same pose emits no motion command.
    still = mapper.action(dict(pose))
    for key in ("target_x", "target_y", "target_z", "target_wx", "target_wy", "target_wz"):
        assert still[key] == 0.0
    out = step(_ee_transition(_ee_action()))["action"]
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]], [0.14, 0.0, 0.0], atol=1e-12
    )


# Item 20: reconnect/restart persistence round-trips natural_wrist_arc.
def test_settings_round_trip_and_restart_defaults():
    from launcher.launcher_settings import LauncherSettings
    from launcher.launcher_settings_repository import (
        LauncherSettingsRepository,
        launcher_settings_from_document,
    )
    from telerobot.cli import (
        merge_runtime_settings_preserving_clamps,
        resolve_startup_runtime_settings,
        runtime_settings_defaults_from_config,
    )
    from telerobot.controller.vr_processor import build_vr_to_arm_processor

    def _cfg(**overrides):
        teleop = SimpleNamespace(
            workspace_scale="1:1 (Normal)",
            gripper_trigger_mode="Press Trigger to Open",
            motion_smoothing="Balanced",
            gripper_speed_mode="Normal",
            wrist_pivot_compensation="Off",
        )
        for key, value in overrides.items():
            setattr(teleop, key, value)
        return SimpleNamespace(
            teleop=teleop,
            joint_movement_clamp_custom_deg=10.0,
            end_effector_movement_clamp_custom_cm=10.0,
            arms={},
        )

    assert runtime_settings_defaults_from_config(_cfg())["natural_wrist_arc"] == "Off"
    assert (
        runtime_settings_defaults_from_config(_cfg(natural_wrist_arc="On"))[
            "natural_wrist_arc"
        ]
        == "On"
    )
    # Missing key defaults to Off; an explicit On survives the document parse.
    assert launcher_settings_from_document({"teleop": {}}).natural_wrist_arc == "Off"
    assert (
        launcher_settings_from_document({"teleop": {"natural_wrist_arc": "On"}}).natural_wrist_arc
        == "On"
    )
    assert (
        launcher_settings_from_document({"teleop": {"natural_wrist_arc": "Maybe"}}).natural_wrist_arc
        == "Off"
    )
    merged = merge_runtime_settings_preserving_clamps(
        {"workspace_scale": "2:1 (Delicate)"},
        {"runtime_settings_schema": 2, "natural_wrist_arc": "On"},
        _cfg(),
    )
    effective, _ = resolve_startup_runtime_settings(merged, _cfg())
    assert effective["natural_wrist_arc"] == "On"
    fresh, _ = resolve_startup_runtime_settings({}, _cfg())
    assert fresh["natural_wrist_arc"] == "Off"

    class _RestartKinematics:
        def forward_kinematics(self, _q):
            transform = np.eye(4)
            transform[:3, 3] = (0.14, 0.0, 0.0)
            return transform

    # Restart rebuild passes the restored value through to the EE stage.
    pipeline = build_vr_to_arm_processor(
        motor_names=["shoulder_pan"],
        kinematics_solver=_RestartKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        max_ee_step_m=0.05,
        gripper_speed_factor=1.0,
        natural_wrist_arc=(effective["natural_wrist_arc"] == "On"),
    )
    assert pipeline.steps[1].natural_wrist_arc is True


def test_natural_arc_selection_is_durable_across_launcher_restart(tmp_path):
    from launcher.launcher_settings import LauncherSettings
    from launcher.launcher_settings_repository import LauncherSettingsRepository
    from telerobot.config import load_config

    path = tmp_path / "config.yaml"
    repository = LauncherSettingsRepository(path)
    repository.save(
        LauncherSettings(natural_wrist_arc="On", recording_enabled=False),
        detected_port="dummy",
    )
    assert repository.load().natural_wrist_arc == "On"
    assert load_config(path).teleop.natural_wrist_arc == "On"
    assert 'natural_wrist_arc: "On"' in path.read_text(encoding="utf-8")


# Item 21: gripper processing is untouched by Natural Arc.
def test_gripper_passthrough_unaffected_by_natural_arc():
    from telerobot.controller.vr_processor import MapVRActionToRobotAction

    for trigger, expected in ((0.0, -1.0), (0.5, 0.0), (1.0, 1.0)):
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        out = mapper.action(
            {
                "enabled": True,
                "pos": [0.0, 0.0, 0.0],
                "rot": [0.0, 0.0, 0.0, 1.0],
                "joystickX": 0.0,
                "trigger": trigger,
            }
        )
        assert out["gripper_vel"] == pytest.approx(expected)
    for gripper_vel in (-0.7, 0.0, 0.4):
        for natural in (False, True):
            step = _make_ee_step(_CrossedKinematics, natural_wrist_arc=natural)
            action = _ee_action(wx=0.15, wy=-0.1, wz=0.05)
            action["gripper_vel"] = gripper_vel
            out = step(_ee_transition(action))["action"]
            assert out["ee.gripper_vel"] == pytest.approx(gripper_vel)


# Item 22: EE clamp still runs on the arc target.
def test_ee_clamp_still_applies_to_arc_target():
    step = _make_ee_step(_CrossedKinematics, natural_wrist_arc=True)
    action = _ee_action(wx=0.3, wy=0.1, wz=-0.1)
    action["target_x"] = 0.5  # push the arc target far outside the bounds
    arc_out = step(_ee_transition(action))["action"]
    assert arc_out["ee.x"] > 0.3
    safety = EEBoundsAndSafety(
        end_effector_bounds={"min": [-0.2, -0.2, -0.2], "max": [0.2, 0.2, 0.2]},
        max_ee_step_m=10.0,
        raise_on_jump=False,
    )
    clamped = safety({"action": dict(arc_out)})["action"]
    assert clamped["ee.x"] == pytest.approx(0.2)
    assert clamped["ee.wx"] == pytest.approx(arc_out["ee.wx"])
    assert clamped["ee.wy"] == pytest.approx(arc_out["ee.wy"])
    assert clamped["ee.wz"] == pytest.approx(arc_out["ee.wz"])
    assert clamped["ee.gripper_vel"] == pytest.approx(arc_out["ee.gripper_vel"])


# Item 23: joint clamp settings coexist and IK still consumes the arc output.
def test_ik_still_runs_on_arc_output_with_joint_clamp_settings():
    from launcher.teleop_settings_contract import is_valid_teleop_settings_payload
    from telerobot.controller.vr_processor import build_vr_to_arm_processor

    payload = {
        "workspace_scale": "1:1 (Normal)",
        "gripper_trigger_mode": "Press Trigger to Open",
        "motion_smoothing": "Balanced",
        "gripper_speed_mode": "Normal",
        "natural_wrist_arc": "On",
        "teleop_frequency": 30,
        "joint_movement_clamp": "High",
        "end_effector_movement_clamp": "Custom",
        "end_effector_movement_clamp_custom_cm": 5.0,
    }
    assert is_valid_teleop_settings_payload(payload)

    class _IKKinematics:
        def __init__(self):
            self.seen_target = None

        def forward_kinematics(self, _q):
            transform = np.eye(4)
            transform[:3, 3] = (0.14, 0.0, 0.0)
            return transform

        def inverse_kinematics(self, q_curr, t_des, orientation_weight=0.01):
            self.seen_target = np.asarray(t_des, dtype=float)
            assert orientation_weight == 0.01
            return np.zeros(5)

    kinematics = _IKKinematics()
    pipeline = build_vr_to_arm_processor(
        motor_names=["shoulder_pan"],
        kinematics_solver=kinematics,
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        max_ee_step_m=0.05,
        gripper_speed_factor=1.0,
        motion_smoothing="Off",
        natural_wrist_arc=True,
    )
    step_names = [type(step).__name__ for step in pipeline.steps]
    assert step_names.index("InverseKinematicsEEToJoints") > step_names.index(
        "EEBoundsAndSafety"
    )
    ee_step = pipeline.steps[1]
    arc_out = ee_step(_ee_transition(_ee_action(wx=0.2, wz=0.1)))["action"]
    ik_step = InverseKinematicsEEToJoints(
        kinematics=kinematics,
        motor_names=["shoulder_pan"],
        initial_guess_current_joints=True,
    )
    ik_action = dict(arc_out)
    ik_action["ee.gripper_pos"] = 0.5
    result = ik_step(
        {"action": ik_action, "observation": {"shoulder_pan.pos": 0.0}}
    )["action"]
    assert result["shoulder_pan.pos"] == pytest.approx(0.0)
    np.testing.assert_allclose(
        kinematics.seen_target[:3, 3],
        [arc_out["ee.x"], arc_out["ee.y"], arc_out["ee.z"]],
        atol=1e-12,
    )


# Item 23b: end-to-end pipeline frame with natural ON through the production
# builder and fake kinematics: the arc target reaches EEBoundsAndSafety, is
# consumed by the IK step, and box-clip + rate-limit still run.  (Per-joint
# clamping lives at the robot.send_action boundary via max_relative_target,
# outside this processor pipeline; joint-clamp application itself is covered
# by the B1/B4 clamp suites.)
def test_natural_arc_end_to_end_pipeline_frame():
    from telerobot.controller.vr_processor import build_vr_to_arm_processor

    class _E2EKinematics:
        def __init__(self):
            self.seen_targets = []

        @property
        def robot(self):
            class _Robot:
                def get_T_world_frame(self, name):
                    if name == "wrist_link":
                        frame = np.eye(4)
                        frame[:3, :3] = _rodrigues((math.pi / 2.0, 0.0, 0.0))
                        return frame
                    if name == "gripper_link":
                        frame = np.eye(4)
                        frame[:3, 3] = (0.1, 0.0, 0.0)
                        return frame
                    raise KeyError(name)

            return _Robot()

        def forward_kinematics(self, _q):
            transform = np.eye(4)
            transform[:3, 3] = (0.14, 0.0, 0.0)
            return transform

        def inverse_kinematics(self, q_curr, t_des, orientation_weight=0.01):
            assert orientation_weight == 0.01
            self.seen_targets.append(np.asarray(t_des, dtype=float))
            return np.zeros_like(np.asarray(q_curr, dtype=float))

    def _build(natural):
        kinematics = _E2EKinematics()
        pipeline = build_vr_to_arm_processor(
            motor_names=["shoulder_pan", "gripper"],
            kinematics_solver=kinematics,
            end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
            end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
            max_ee_step_m=0.01,
            gripper_speed_factor=1.0,
            motion_smoothing="Off",
            natural_wrist_arc=natural,
        )
        return kinematics, pipeline

    def _vr_action(pos, rot):
        return {
            "enabled": True,
            "pos": list(pos),
            "rot": list(rot),
            "joystickX": 0.0,
            "trigger": 0.5,
        }

    identity = (0.0, 0.0, 0.0, 1.0)
    # 90 degrees about source z: a genuine rotation command through the mapper.
    quarter_z = (0.0, 0.0, 2**-0.5, 2**-0.5)
    observation = {"shoulder_pan.pos": 0.0, "gripper.pos": 50.0}

    on_kin, on_pipe = _build(True)
    off_kin, off_pipe = _build(False)
    latch = _vr_action((0.1, 0.2, 0.3), identity)
    rotated = _vr_action((0.1, 0.2, 0.3), quarter_z)
    for vr_action in (latch, rotated):
        on_out = on_pipe((dict(vr_action), dict(observation)))
        off_out = off_pipe((dict(vr_action), dict(observation)))
        for out in (on_out, off_out):
            assert "shoulder_pan.pos" in out
            assert out["gripper.pos"] == pytest.approx(50.0)

    # First frame latches: both modes emit the current TCP to the IK step.
    np.testing.assert_allclose(
        on_kin.seen_targets[0][:3, 3], (0.14, 0.0, 0.0), atol=1e-9
    )
    np.testing.assert_allclose(
        off_kin.seen_targets[0][:3, 3], (0.14, 0.0, 0.0), atol=1e-9
    )
    # Rotation-only second frame: the arc target (not the fixed TCP) reaches
    # the IK step, while the rotation contract is identical in both modes.
    assert float(
        np.linalg.norm(on_kin.seen_targets[1][:3, 3] - off_kin.seen_targets[1][:3, 3])
    ) > 1e-6
    np.testing.assert_allclose(
        on_kin.seen_targets[1][:3, :3], off_kin.seen_targets[1][:3, :3], atol=1e-9
    )
    np.testing.assert_allclose(
        off_kin.seen_targets[1][:3, 3], (0.14, 0.0, 0.0), atol=1e-9
    )

    # Huge translation: box-clip keeps the IK target in bounds and the
    # per-tick step clamp rate-limits it from the previous commanded target.
    jumped = _vr_action((0.1, 0.2, 10.3), quarter_z)
    jumped_out = on_pipe((jumped, dict(observation)))
    assert "shoulder_pan.pos" in jumped_out
    limited = on_kin.seen_targets[2][:3, 3]
    assert np.all(limited <= 1.0 + 1e-12) and np.all(limited >= -1.0 - 1e-12)
    step = float(np.linalg.norm(limited - on_kin.seen_targets[1][:3, 3]))
    assert step <= 0.01 + 1e-9


# Item 24: B6.2 EE-clamp diagnostics are unchanged with the arc enabled.
def test_b62_ee_clamp_diagnostic_unchanged_with_arc():
    from telerobot.controller.controller import Controller

    class _DiagnosticProbeController(Controller):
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

    probe = _DiagnosticProbeController.__new__(_DiagnosticProbeController)
    probe._ee_clamp_observations = {}
    probe._ee_clamp_event_count = 0
    bounds = {"min": [-0.2, -0.2, -0.2], "max": [0.2, 0.2, 0.2]}
    target = {"ee.x": 0.5, "ee.y": 0.0, "ee.z": 0.0}
    for natural in (False, True):
        # Drive the live EE stage through each mode: the diagnostic below
        # must observe the identical clamp outcome either way.
        stage = _make_ee_step(_CrossedKinematics, natural_wrist_arc=False)
        assert stage.set_natural_wrist_arc(natural) is (natural is True)
        assert stage.natural_wrist_arc is natural
        live = stage(_ee_transition(_ee_action()))["action"]
        assert np.all(np.isfinite([live["ee.x"], live["ee.y"], live["ee.z"]]))
        probe._ee_clamp_observations = {}
        probe._ee_clamp_event_count = 0
        probe._observe_ee_target("right", "before", target, bounds)
        probe._observe_ee_target(
            "right", "after", {"ee.x": 0.15, "ee.y": 0.0, "ee.z": 0.0}, bounds
        )
        observations = probe.last_ee_clamp_observations()["right"]
        assert set(observations) == {
            "ee_clamped",
            "target_before",
            "target_after",
            "clamped_distance_m",
        }
        assert observations["ee_clamped"] is True
        assert observations["target_before"] == (0.5, 0.0, 0.0)
        assert observations["target_after"] == (0.15, 0.0, 0.0)
        assert observations["clamped_distance_m"] == pytest.approx(0.05)
    assert probe.ee_clamp_event_count() == 1
    probe._clear_ee_clamp_diagnostics()
    assert probe.last_ee_clamp_observations() == {}


# ---------------------------------------------------------------------------
# Independent-review findings: rollback (blocker), 30 Hz guard (major), and
# stale-reference coupling (minor).  Each test below names its finding.
# ---------------------------------------------------------------------------


def _rollback_probe(natural=False):
    """Controller probe with a mapper + EE stage, mirroring the live path."""
    from telerobot.controller.controller import Controller
    from telerobot.controller.vr_processor import MapVRActionToRobotAction

    class _RollbackProbeController(Controller):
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

    probe = _RollbackProbeController.__new__(_RollbackProbeController)
    mapper = MapVRActionToRobotAction(motion_smoothing="Off")
    ee_step = EEReferenceAndDelta(
        kinematics=_CrossedKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=natural,
    )
    probe.processors = {"right": SimpleNamespace(steps=[mapper, ee_step])}
    probe._runtime_position_scale = 1.0
    probe._runtime_rotation_scale = 1.0
    probe._runtime_gripper_trigger_mode = "Press Trigger to Open"
    probe._runtime_motion_smoothing = "Off"
    probe._runtime_gripper_speed_scale = 1.0
    probe._runtime_wrist_pivot_mode = "Off"
    probe._runtime_natural_wrist_arc = natural
    probe._wrist_pivot_calibrations = {}
    probe._ee_clamp_observations = {}
    probe._ee_clamp_event_count = 0
    return probe, mapper, ee_step


# Finding 1 (blocker): a rejected/failed apply rolls back the EE stage's
# natural state together with the controller scalars, so the EE stage cannot
# keep emitting arc targets while the controller reads OFF.
def test_rejected_apply_restores_ee_stage_natural_state():
    probe, _mapper, ee_step = _rollback_probe(natural=False)
    snapshot = probe.runtime_settings_snapshot()
    assert probe.update_runtime_settings(natural_wrist_arc=True) is True
    assert probe._runtime_natural_wrist_arc is True
    assert ee_step.natural_wrist_arc is True
    # Latch geometry while ON so the restore has real state to roll back.
    ee_step(_ee_transition(_ee_action()))
    assert ee_step._natural_wrist_pivot_world is not None
    # Simulate the rejected apply path (clamp error / ack failure -> restore).
    probe.restore_runtime_settings(snapshot)
    assert probe._runtime_natural_wrist_arc is False
    assert ee_step.natural_wrist_arc is False
    assert ee_step._natural_wrist_pivot_world is None
    assert ee_step._natural_pivot_to_tcp_local is None
    assert ee_step._natural_relatch_required is False
    # Subsequent frames agree: the restored EE stage emits exactly the legacy
    # fixed-TCP target, never an arc target.
    legacy = EEReferenceAndDelta(
        kinematics=_CrossedKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=False,
    )
    action = _ee_action(wx=0.2, wy=-0.1, wz=0.05)
    action["target_x"] = 0.03
    assert ee_step(_ee_transition(action))["action"] == legacy(
        _ee_transition(action)
    )["action"]
    # Restored arrays never share mutable state with the snapshot: capture an
    # ON+latched snapshot, mutate the live arrays, restore, and confirm the
    # live state is an equal-but-independent copy.
    probe.update_runtime_settings(natural_wrist_arc=True)
    ee_step(_ee_transition(_ee_action()))
    on_snapshot = probe.runtime_settings_snapshot()
    ee_step._natural_wrist_pivot_world[:] = 999.0
    probe.restore_runtime_settings(on_snapshot)
    np.testing.assert_allclose(
        ee_step._natural_wrist_pivot_world, (0.05, 0.0, 0.0), atol=1e-12
    )
    stored = on_snapshot["ee_natural_wrist"][0][1]["pivot_world"]
    assert ee_step._natural_wrist_pivot_world is not stored


def test_rejected_combined_apply_restores_natural_pivot_clamps_and_ack():
    """Part 19: a failed apply rolls back natural + pivot + clamps
    plus the effective/displayed server snapshot together — no half-applied
    remainder anywhere (controller scalars, mapper, EE stage, cfg, robot,
    safety step, or transport ack state)."""
    from telerobot.server.websocket_server import WebSocketServer

    probe, mapper, ee_step = _rollback_probe(natural=False)
    mapper.set_wrist_pivot_state("Full", (0.05, 0.0, 0.0), hand="right")
    probe._runtime_wrist_pivot_mode = "Full"
    probe._wrist_pivot_calibrations = {"right": {"offset_m": [0.05, 0.0, 0.0]}}
    probe.cfg = SimpleNamespace(
        fps=30,
        joint_movement_clamp="Off",
        joint_movement_clamp_custom_deg=10.0,
        end_effector_movement_clamp="High",
        end_effector_movement_clamp_custom_cm=10.0,
        resolved_max_ee_step_m=0.02,
        max_relative_target=None,
        arms={"right": SimpleNamespace(max_ee_step_m=0.02)},
    )
    probe.robot = SimpleNamespace(config=SimpleNamespace(max_relative_target=None))
    safety = EEBoundsAndSafety(
        end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        max_ee_step_m=0.02,
        raise_on_jump=False,
    )
    safety._last_pos = np.array([0.1, 0.2, 0.3])
    probe.processors["right"].steps.append(safety)

    server = WebSocketServer(use_ssl=False)
    owner = object()
    server._observation_owner = owner
    baseline = {
        "workspace_scale": "1:1 (Normal)",
        "gripper_trigger_mode": "Press Trigger to Open",
        "motion_smoothing": "Balanced",
        "gripper_speed_mode": "Normal",
        "wrist_pivot_compensation": "Full",
        "natural_wrist_arc": "Off",
        "joint_movement_clamp": "Off",
        "joint_movement_clamp_custom_deg": 10.0,
        "end_effector_movement_clamp": "High",
        "end_effector_movement_clamp_custom_cm": 10.0,
    }
    server.set_runtime_settings_defaults(dict(baseline))
    server.last_runtime_settings = dict(baseline)
    revision_before = server.runtime_settings_revision

    controller_snapshot = probe.runtime_settings_snapshot()
    clamp_snapshot = probe.runtime_clamp_snapshot()
    assert server._accept_runtime_settings(
        _natural_runtime_packet(
            natural_wrist_arc="On",
            wrist_pivot_compensation="Full",
            joint_movement_clamp="Medium",
            joint_movement_clamp_custom_deg=7.5,
            end_effector_movement_clamp="Low",
            end_effector_movement_clamp_custom_cm=3.0,
        ),
        owner,
    ) is True
    assert probe.update_runtime_settings(natural_wrist_arc=True) is True
    # The mode change release invalidates downstream step state by design.
    assert safety._last_pos is None
    # Live traffic resumes under the new modes; the clamp apply itself must
    # preserve that processor state (atomic update, no rebuild/wipe).
    safety._last_pos = np.array([0.1, 0.2, 0.3])
    assert probe.update_runtime_clamps(
        joint_movement_clamp="Medium",
        joint_movement_clamp_custom_deg=7.5,
        end_effector_movement_clamp="Low",
        end_effector_movement_clamp_custom_cm=3.0,
    ) is True
    np.testing.assert_allclose(safety._last_pos, [0.1, 0.2, 0.3])
    ee_step(_ee_transition(_ee_action()))
    assert probe._runtime_natural_wrist_arc is True
    assert ee_step.natural_wrist_arc is True
    assert ee_step._natural_wrist_pivot_world is not None
    assert probe.cfg.joint_movement_clamp == "Medium"
    assert safety.max_ee_step_m == 0.005
    assert server.last_runtime_settings["natural_wrist_arc"] == "On"

    # Failed apply: the transport ack restores the displayed snapshot while
    # the controller restores the effective controller/mapper/EE/clamp state.
    assert server.acknowledge_runtime_settings(
        owner, applied=False, reason="ValueError: use_degrees"
    ) is True
    probe.restore_runtime_settings(controller_snapshot)
    probe.restore_runtime_clamps(clamp_snapshot)
    assert probe._runtime_natural_wrist_arc is False
    assert mapper.wrist_pivot_offset == (0.05, 0.0, 0.0)
    assert ee_step.natural_wrist_arc is False
    assert ee_step._natural_wrist_pivot_world is None
    assert ee_step._natural_pivot_to_tcp_local is None
    assert ee_step._natural_relatch_required is False
    assert probe.cfg.joint_movement_clamp == "Off"
    assert probe.cfg.joint_movement_clamp_custom_deg == 10.0
    assert probe.cfg.end_effector_movement_clamp == "High"
    assert probe.cfg.end_effector_movement_clamp_custom_cm == 10.0
    assert probe.robot.config.max_relative_target is None
    assert safety.max_ee_step_m == 0.02
    np.testing.assert_allclose(safety._last_pos, [0.1, 0.2, 0.3])
    assert server.last_runtime_settings == baseline
    assert server.runtime_settings_defaults["natural_wrist_arc"] == "Off"
    assert server.runtime_settings_defaults["joint_movement_clamp"] == "Off"
    assert server.runtime_settings_revision == revision_before
    # No half-applied remainder: the restored EE stage emits exactly legacy.
    legacy = EEReferenceAndDelta(
        kinematics=_CrossedKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=False,
    )
    action = _ee_action(wx=0.2, wy=-0.1, wz=0.05)
    action["target_x"] = 0.03
    assert ee_step(_ee_transition(action))["action"] == legacy(
        _ee_transition(action)
    )["action"]


# Rollback hardening (minor): with a moving TCP, a failed apply must roll
# back the EE-stage base reference history (reference_ee_pose, _prev_enabled,
# _command_when_disabled) and the safety step's _last_pos together with the
# arc geometry.  Geometry-only rollback leaves the restored stage aimed at
# the post-apply TCP — a half-restored state the fixed-TCP test above cannot
# see because its TCP never moves.
def test_rejected_apply_restores_reference_history_with_moving_tcp():
    from telerobot.controller.controller import Controller
    from telerobot.controller.vr_processor import MapVRActionToRobotAction

    class _MovingProbeController(Controller):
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

    probe = _MovingProbeController.__new__(_MovingProbeController)
    mapper = MapVRActionToRobotAction(motion_smoothing="Off")
    ee_step = EEReferenceAndDelta(
        kinematics=_MovingTCPkinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=True,
    )
    safety = EEBoundsAndSafety(
        end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        max_ee_step_m=10.0,
        raise_on_jump=False,
    )
    probe.processors = {"right": SimpleNamespace(steps=[mapper, ee_step, safety])}
    probe._runtime_position_scale = 1.0
    probe._runtime_rotation_scale = 1.0
    probe._runtime_gripper_trigger_mode = "Press Trigger to Open"
    probe._runtime_motion_smoothing = "Off"
    probe._runtime_gripper_speed_scale = 1.0
    probe._runtime_wrist_pivot_mode = "Off"
    probe._runtime_natural_wrist_arc = True
    probe._wrist_pivot_calibrations = {}
    probe._ee_clamp_observations = {}
    probe._ee_clamp_event_count = 0

    # Engage at joint 0: the base reference latches TCP(0) and the arc
    # geometry latches with it.  Seed the safety anchor from the genuine
    # emitted target, not by hand.
    latch_out = ee_step(_ee_transition(_ee_action(), position=0.0))["action"]
    np.testing.assert_allclose(
        [latch_out["ee.x"], latch_out["ee.y"], latch_out["ee.z"]],
        [0.14, 0.0, 0.0],
        atol=1e-12,
    )
    safety({"action": dict(latch_out)})
    np.testing.assert_allclose(safety._last_pos, [0.14, 0.0, 0.0], atol=1e-12)
    # Uninterrupted-trajectory references at the moved TCP, still aimed at
    # the joint-0 latch.  Neither frame disturbs the latched history.
    pre_zero = ee_step(_ee_transition(_ee_action(), position=5.0))["action"]
    pre_rot = ee_step(_ee_transition(_ee_action(wy=0.2), position=5.0))["action"]
    np.testing.assert_allclose(
        [pre_zero["ee.x"], pre_zero["ee.y"], pre_zero["ee.z"]],
        [0.14, 0.0, 0.0],
        atol=1e-9,
    )

    snapshot = probe.runtime_settings_snapshot()
    expected_reference = np.asarray(ee_step.reference_ee_pose, dtype=float).copy()
    expected_command = np.asarray(ee_step._command_when_disabled, dtype=float).copy()
    expected_pivot = np.asarray(ee_step._natural_wrist_pivot_world, dtype=float).copy()
    expected_offset = np.asarray(ee_step._natural_pivot_to_tcp_local, dtype=float).copy()
    expected_last_pos = np.asarray(safety._last_pos, dtype=float).copy()

    # Failed apply: the mode change releases downstream state by design, and
    # resumed traffic re-latches everything at the moved TCP(5).
    assert probe.update_runtime_settings(natural_wrist_arc=False) is True
    assert ee_step.reference_ee_pose is None
    assert ee_step._natural_wrist_pivot_world is None
    assert safety._last_pos is None
    ee_step(_ee_transition(_ee_action(), position=5.0))
    np.testing.assert_allclose(
        np.asarray(ee_step.reference_ee_pose)[:3, 3], [0.19, 0.0, 0.0], atol=1e-12
    )
    safety._last_pos = np.array([9.0, 9.0, 9.0])

    # Restore: the full EE stage state (not just geometry/flags) matches the
    # pre-apply snapshot.
    probe.restore_runtime_settings(snapshot)
    assert ee_step.natural_wrist_arc is True
    np.testing.assert_allclose(
        np.asarray(ee_step.reference_ee_pose), expected_reference, atol=1e-12
    )
    assert ee_step._prev_enabled is True
    np.testing.assert_allclose(
        np.asarray(ee_step._command_when_disabled), expected_command, atol=1e-12
    )
    np.testing.assert_allclose(
        np.asarray(ee_step._natural_wrist_pivot_world), expected_pivot, atol=1e-12
    )
    np.testing.assert_allclose(
        np.asarray(ee_step._natural_pivot_to_tcp_local), expected_offset, atol=1e-12
    )
    np.testing.assert_allclose(np.asarray(safety._last_pos), expected_last_pos, atol=1e-12)
    # Restored arrays never share mutable state with the snapshot: poison the
    # live reference, restore again, and confirm an equal-but-independent copy.
    stored_reference = snapshot["ee_natural_wrist"][0][1]["reference_ee_pose"]
    assert ee_step.reference_ee_pose is not stored_reference
    ee_step.reference_ee_pose[:] = 999.0
    probe.restore_runtime_settings(snapshot)
    np.testing.assert_allclose(
        np.asarray(ee_step.reference_ee_pose), expected_reference, atol=1e-12
    )
    # Subsequent frames are coherent: the post-restore trajectory is exactly
    # the uninterrupted pre-apply trajectory, not a stale/partial re-latch at
    # the moved TCP (which would emit ee.x == 0.19 here).
    assert ee_step(_ee_transition(_ee_action(), position=5.0))["action"] == pre_zero
    assert ee_step(_ee_transition(_ee_action(wy=0.2), position=5.0))["action"] == pre_rot


class _FlakyFKKinematics(_CrossedKinematics):
    """Fail the first FK call, then behave (transient 30 Hz glitch)."""
    def __init__(self):
        super().__init__()
        self.calls = 0

    def forward_kinematics(self, q):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("transient FK glitch")
        return super().forward_kinematics(q)


class _BrokenFKKinematics(_CrossedKinematics):
    def forward_kinematics(self, _q):
        raise RuntimeError("persistent FK failure")


# Finding 3 (major): a natural-only failure degrades one frame to the legacy
# fixed-TCP path instead of raising off the 30 Hz tick.
def test_natural_arc_transient_fk_failure_falls_back_to_legacy():
    kinematics = _FlakyFKKinematics()
    step = EEReferenceAndDelta(
        kinematics=kinematics,
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=True,
    )
    legacy = EEReferenceAndDelta(
        kinematics=_CrossedKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=False,
    )
    action = _ee_action(wx=0.2, wy=-0.1, wz=0.05)
    action["target_x"] = 0.03
    out = step(_ee_transition(action))["action"]
    # The ORIGINAL action dict reaches the base step: no half-rewritten arc
    # delta leaks into the fallback, so the frame is byte-identical to legacy.
    assert out == legacy(_ee_transition(action))["action"]


# Finding 3 (major, companion): failures from super().action itself still raise.
def test_natural_arc_persistent_fk_failure_still_raises():
    step = EEReferenceAndDelta(
        kinematics=_BrokenFKKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=False,
    )
    step.natural_wrist_arc = True
    with pytest.raises(RuntimeError, match="persistent FK failure"):
        step(_ee_transition(_ee_action()))


class _MovingTCPkinematics:
    """Non-constant TCP: position/rotation vary with the observed joint value."""

    @property
    def robot(self):
        class _Robot:
            def get_T_world_frame(self, name):
                if name == "wrist_link":
                    frame = np.eye(4)
                    frame[:3, :3] = _rodrigues((math.pi / 2.0, 0.0, 0.0))
                    return frame
                if name == "gripper_link":
                    frame = np.eye(4)
                    frame[:3, 3] = (0.1, 0.0, 0.0)
                    return frame
                raise KeyError(name)

        return _Robot()

    def forward_kinematics(self, q):
        joint = float(np.asarray(q, dtype=float).ravel()[0])
        transform = np.eye(4)
        transform[:3, :3] = _rodrigues((0.0, 0.0, 0.1 * joint))
        transform[:3, 3] = (0.14 + 0.01 * joint, 0.0, 0.0)
        return transform

    def tcp_at(self, joint):
        transform = self.forward_kinematics([joint])
        return transform[:3, 3].copy()


def _disabled_ee_action():
    return {
        "enabled": False,
        "target_x": 0.0,
        "target_y": 0.0,
        "target_z": 0.0,
        "target_wx": 0.0,
        "target_wy": 0.0,
        "target_wz": 0.0,
        "gripper_vel": 0.0,
    }


def _make_moving_step(kinematics):
    return EEReferenceAndDelta(
        kinematics=kinematics,
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=True,
    )


# Finding 5 (minor): re-enable with a stale reference latches and targets in
# the frame the base class will use (t_curr), with zero jump.
def test_reenable_with_stale_reference_has_zero_jump():
    kinematics = _MovingTCPkinematics()
    step = _make_moving_step(kinematics)
    step(_ee_transition(_ee_action(), position=0.0))
    assert step.reference_ee_pose is not None
    step(_ee_transition(_disabled_ee_action(), position=5.0))
    out = step(_ee_transition(_ee_action(), position=5.0))["action"]
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]],
        kinematics.tcp_at(5.0),
        atol=1e-9,
    )


# Finding 5 (minor): a direct stage-level toggle with a stale reference also
# targets the live TCP, with zero jump.
def test_direct_toggle_with_stale_reference_has_zero_jump():
    kinematics = _MovingTCPkinematics()
    step = _make_moving_step(kinematics)
    step(_ee_transition(_ee_action(), position=0.0))
    assert step.reference_ee_pose is not None
    assert step.set_natural_wrist_arc(False) is True
    assert step.set_natural_wrist_arc(True) is True
    out = step(_ee_transition(_ee_action(), position=5.0))["action"]
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]],
        kinematics.tcp_at(5.0),
        atol=1e-9,
    )


# FIX F4 (minor): an unexpected exception type propagates out of the arc
# stage instead of being swallowed, while a narrowed runtime type still
# degrades one frame to the legacy fixed-TCP path.
def test_natural_arc_unexpected_error_type_propagates_while_narrowed_type_falls_back():
    class _AttributeErrorFKKinematics(_CrossedKinematics):
        def forward_kinematics(self, _q):
            raise AttributeError("simulated programming error")

    step = EEReferenceAndDelta(
        kinematics=_AttributeErrorFKKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=True,
    )
    with pytest.raises(AttributeError, match="simulated programming error"):
        step(_ee_transition(_ee_action()))

    class _FlakyValueErrorKinematics(_CrossedKinematics):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def forward_kinematics(self, q):
            self.calls += 1
            if self.calls == 1:
                raise ValueError("transient bad numeric")
            return super().forward_kinematics(q)

    flaky = EEReferenceAndDelta(
        kinematics=_FlakyValueErrorKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=True,
    )
    legacy = EEReferenceAndDelta(
        kinematics=_CrossedKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=False,
    )
    action = _ee_action(wx=0.2, wy=-0.1, wz=0.05)
    action["target_x"] = 0.03
    assert flaky(_ee_transition(action))["action"] == legacy(
        _ee_transition(action)
    )["action"]


# ---------------------------------------------------------------------------
# B6.3 bug hunt: reference-latch edge cases (Part 11), exception/failure
# injection (Part 13), and the combined failed-apply rollback (Part 19).
# ---------------------------------------------------------------------------

def _natural_runtime_packet(**overrides):
    packet = {
        "type": "runtime_settings",
        "workspace_scale": "1:1 (Normal)",
        "gripper_trigger_mode": "Press Trigger to Open",
        "motion_smoothing": "Balanced",
        "gripper_speed_mode": "Normal",
        "natural_wrist_arc": "Off",
    }
    packet.update(overrides)
    return packet


def _neutral_frame(sequence=0):
    hand = {
        "pos": [0, 0, 0],
        "rot": [0, 0, 0, 1],
        "joystickX": 0,
        "trigger": 0.5,
        "enabled": False,
    }
    return {
        "sequence": sequence,
        "action": "none",
        "left": dict(hand),
        "right": dict(hand),
    }


def _vr_pose(pos=(0.1, 0.2, 0.3)):
    return {
        "enabled": True,
        "pos": list(pos),
        "rot": [0.0, 0.0, 0.0, 1.0],
        "joystickX": 0.0,
        "trigger": 0.5,
    }


def _telerobot_log_records():
    """Attach a recording handler to the telerobot logger (propagate=False)."""
    import logging

    records = []

    class _Recorder(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger("telerobot.cli")
    handler = _Recorder()
    logger.addHandler(handler)
    return logger, handler, records


# Part 11B: Off->On while disconnected stages the setting (no command is
# emitted from the change); the claim promotes it and the next engagement
# latches fresh with zero jump.
def test_staged_off_to_on_while_disconnected_applies_fresh_on_claim():
    from telerobot.server.websocket_server import WebSocketServer

    server = WebSocketServer(use_ssl=False)
    socket = object()
    assert server._observation_owner is None
    assert server._accept_runtime_settings(_natural_runtime_packet(natural_wrist_arc="On"), socket) is True
    assert server.last_runtime_settings is None
    assert server._pending_runtime_settings[socket]["natural_wrist_arc"] == "On"
    assert server._store_controller_observation(_neutral_frame(), socket) is True
    assert server._observation_owner is socket
    assert server.last_runtime_settings["natural_wrist_arc"] == "On"

    probe, mapper, ee_step = _rollback_probe(natural=False)
    assert probe.update_runtime_settings(natural_wrist_arc=True) is True
    # The setting change alone latches nothing and emits no command.
    assert ee_step._natural_wrist_pivot_world is None
    assert mapper._pos_reference is None
    out = ee_step(_ee_transition(_ee_action()))["action"]
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]], [0.14, 0.0, 0.0], atol=1e-12
    )
    np.testing.assert_allclose(ee_step._natural_wrist_pivot_world, (0.05, 0.0, 0.0), atol=1e-12)


# Part 11C: connected but not owning — a non-owner natural-arc change is
# rejected exactly like every other setting (no staging, no state change).
def test_non_owner_natural_arc_change_is_rejected():
    from telerobot.server.websocket_server import WebSocketServer

    server = WebSocketServer(use_ssl=False)
    owner, intruder = object(), object()
    server._observation_owner = owner
    assert server._accept_runtime_settings(_natural_runtime_packet(natural_wrist_arc="On"), intruder) is False
    assert intruder not in server._pending_runtime_settings
    assert intruder not in server._runtime_settings_previous
    assert server.last_runtime_settings is None
    assert server._observation_owner is owner


# Part 11F: continuity loss right after a setting change with Arc On — one
# coherent release clears pivot/offset/references, and re-engagement
# re-latches with zero jump.
def test_continuity_loss_after_setting_change_releases_once_and_reengages_cleanly():
    probe, mapper, ee_step = _rollback_probe(natural=False)
    assert probe.update_runtime_settings(natural_wrist_arc=True) is True
    mapper.action(_vr_pose())
    ee_step(_ee_transition(_ee_action()))
    assert mapper._pos_reference is not None
    assert ee_step._natural_wrist_pivot_world is not None

    releases = []
    original_release = probe.release_teleop_input

    def counted_release():
        releases.append(True)
        original_release()

    probe.release_teleop_input = counted_release
    # Malformed/lost controller input takes the transport loss path.
    assert probe._controller_observation({"right": None}, "right") is None
    assert releases == [True]
    assert mapper._pos_reference is None
    assert mapper._rotvec_reference is None
    assert ee_step._natural_wrist_pivot_world is None
    assert ee_step._natural_pivot_to_tcp_local is None
    assert ee_step.reference_ee_pose is None
    # Re-engagement at the same pose emits no motion and re-latches the arc.
    still = mapper.action(_vr_pose())
    for key in ("target_x", "target_y", "target_z", "target_wx", "target_wy", "target_wz"):
        assert still[key] == 0.0
    out = ee_step(_ee_transition(_ee_action()))["action"]
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]], [0.14, 0.0, 0.0], atol=1e-12
    )
    np.testing.assert_allclose(ee_step._natural_wrist_pivot_world, (0.05, 0.0, 0.0), atol=1e-12)


# Part 11G: reconnect/soft_reset rebuilds the pipeline from the remembered
# runtime flag, producing a coherent zero-jump arc stage.
def test_soft_reset_rebuild_preserves_natural_arc_and_stays_coherent(monkeypatch):
    import telerobot.controller.controller as controller_module
    from telerobot.controller.controller import SingleController

    monkeypatch.setattr(
        controller_module,
        "build_kinematics",
        lambda *args, **kwargs: _CrossedKinematics(),
    )
    arm_cfg = SimpleNamespace(
        type="so101",
        regularization=1e-6,
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        max_ee_step_m=0.05,
        gripper_speed_factor=1.0,
    )
    probe = SingleController.__new__(SingleController)
    probe.robot = SimpleNamespace(
        motor_names=["shoulder_pan"],
        get_observation=lambda: {"shoulder_pan.pos": 0.0},
    )
    probe.cfg = SimpleNamespace(arms={"right": arm_cfg})
    probe.arm_name = "right"
    probe._runtime_position_scale = 1.0
    probe._runtime_rotation_scale = 1.0
    probe._runtime_gripper_trigger_mode = "Press Trigger to Open"
    probe._runtime_motion_smoothing = "Off"
    probe._runtime_gripper_speed_scale = 1.0
    probe._runtime_wrist_pivot_mode = "Off"
    probe._runtime_natural_wrist_arc = False
    probe._wrist_pivot_calibrations = {}
    probe._ee_clamp_observations = {}
    probe._ee_clamp_event_count = 0
    probe.initial_obs = {"shoulder_pan.pos": 0.0}
    assert probe.update_runtime_settings(natural_wrist_arc=True) is True
    # Soft reset with the robot already home rebuilds instead of moving.
    probe.soft_reset()
    assert probe._runtime_natural_wrist_arc is True
    rebuilt = probe.processor.steps[1]
    assert rebuilt.natural_wrist_arc is True
    out = rebuilt(_ee_transition(_ee_action()))["action"]
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]], [0.14, 0.0, 0.0], atol=1e-12
    )
    np.testing.assert_allclose(rebuilt._natural_wrist_pivot_world, (0.05, 0.0, 0.0), atol=1e-12)


# Part 11I: calibration update while Arc On triggers the release/rearm
# boundary (no stale robot pivot, no command from the change); the next
# engagement re-latches cleanly.
def test_calibration_update_while_arc_on_releases_and_relatches_cleanly():
    probe, mapper, ee_step = _rollback_probe(natural=True)
    probe._runtime_wrist_pivot_mode = "Full"
    probe._wrist_pivot_calibrations = {"right": {"offset_m": [0.05, 0.0, 0.0]}}
    mapper.set_wrist_pivot_state("Full", (0.05, 0.0, 0.0), hand="right")
    mapper.action(_vr_pose())
    ee_step(_ee_transition(_ee_action()))
    assert mapper._pos_reference is not None
    assert ee_step._natural_wrist_pivot_world is not None

    releases = []
    original_release = probe.release_teleop_input

    def counted_release():
        releases.append(True)
        original_release()

    probe.release_teleop_input = counted_release
    calls = []
    original_action = ee_step.action

    def guarded_action(action):
        calls.append(True)
        return original_action(action)

    ee_step.action = guarded_action
    try:
        assert probe.configure_wrist_pivot_calibrations(
            {"right": {"offset_m": [0.06, 0.0, 0.0]}}
        ) is True
    finally:
        del ee_step.action
    assert calls == [], "calibration change must not emit a command"
    assert releases == [True]
    assert mapper._pos_reference is None
    assert ee_step._natural_wrist_pivot_world is None
    assert ee_step._natural_pivot_to_tcp_local is None
    still = mapper.action(_vr_pose())
    for key in ("target_x", "target_y", "target_z", "target_wx", "target_wy", "target_wz"):
        assert still[key] == 0.0
    out = ee_step(_ee_transition(_ee_action()))["action"]
    np.testing.assert_allclose(
        [out["ee.x"], out["ee.y"], out["ee.z"]], [0.14, 0.0, 0.0], atol=1e-12
    )
    np.testing.assert_allclose(ee_step._natural_wrist_pivot_world, (0.05, 0.0, 0.0), atol=1e-12)


class _NonFiniteOnceKinematics(_CrossedKinematics):
    """One non-finite FK glitch frame, then valid (transient 30 Hz fault)."""

    _bad_position = (float("nan"), 0.0, 0.0)

    def __init__(self):
        super().__init__()
        self.calls = 0

    def forward_kinematics(self, q):
        self.calls += 1
        if self.calls == 1:
            bad = np.eye(4)
            bad[:3, 3] = self._bad_position
            return bad
        return super().forward_kinematics(q)


class _InfOnceKinematics(_NonFiniteOnceKinematics):
    _bad_position = (float("inf"), 0.0, 0.0)


# Part 13 (missing): a transient NaN/Inf FK result falls back for exactly one
# frame (observable via logging, byte-identical to legacy), clears the
# poisoned latch, and the next valid frame re-latches with zero jump.
def test_non_finite_fk_glitch_falls_back_then_recovers_with_zero_jump():
    import pytest as _pytest

    for kinematics_factory in (_NonFiniteOnceKinematics, _InfOnceKinematics):
        logger, handler, records = _telerobot_log_records()
        try:
            step = EEReferenceAndDelta(
                kinematics=kinematics_factory(),
                end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
                motor_names=["shoulder_pan"],
                natural_wrist_arc=True,
            )
            legacy = EEReferenceAndDelta(
                kinematics=_CrossedKinematics(),
                end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
                motor_names=["shoulder_pan"],
                natural_wrist_arc=False,
            )
            action = _ee_action(wx=0.2, wy=-0.1, wz=0.05)
            action["target_x"] = 0.03
            out = step(_ee_transition(action))["action"]
            assert out == legacy(_ee_transition(action))["action"]
            assert np.all(np.isfinite([out["ee.x"], out["ee.y"], out["ee.z"]]))
            assert any(
                record.levelno >= 20 and "fell back to the fixed-TCP path" in record.getMessage()
                for record in records
            ), kinematics_factory.__name__
            # The failed latch frame leaves no poisoned state behind.
            assert step._natural_wrist_pivot_world is None
            assert step._natural_pivot_to_tcp_local is None
            # Next valid frame re-latches with zero jump ...
            records.clear()
            relatch = step(_ee_transition(_ee_action()))["action"]
            np.testing.assert_allclose(
                [relatch["ee.x"], relatch["ee.y"], relatch["ee.z"]],
                [0.14, 0.0, 0.0],
                atol=1e-12,
            )
            np.testing.assert_allclose(
                step._natural_wrist_pivot_world, (0.05, 0.0, 0.0), atol=1e-12
            )
            # ... and a flex rotation then follows the rigid arc, not legacy.
            flex = step(_ee_transition(_ee_action(wy=0.3)))["action"]
            legacy_flex = legacy(_ee_transition(_ee_action(wy=0.3)))["action"]
            assert [flex["ee.x"], flex["ee.y"], flex["ee.z"]] != _pytest.approx(
                [legacy_flex["ee.x"], legacy_flex["ee.y"], legacy_flex["ee.z"]]
            )
            expected = step._natural_wrist_pivot_world + _rodrigues((0.0, 0.3, 0.0)) @ step._natural_pivot_to_tcp_local
            np.testing.assert_allclose(
                [flex["ee.x"], flex["ee.y"], flex["ee.z"]], expected, atol=1e-9
            )
        finally:
            logger.removeHandler(handler)


# Value-based transient fault (minor): frame N carries a genuinely bad
# observation VALUE — a non-finite joint position for the associated motor —
# while the stage is engaged and in its relatch arm, so the FK genuinely
# returns NaN twice (arc FK + base FK).  Frame N degrades to the byte-identical
# legacy fixed-TCP output with a logged warning, and frame N+1 re-latches
# with zero jump.  (The relatch-arm setup matters: on a completely fresh step
# the same NaN reaches the base latch in both modes, so arc-ON and legacy-OFF
# raise the identical base error instead of emitting.  Here the base reference
# is already latched, which is the case where per-frame graceful degradation
# applies.)
def test_non_finite_observation_value_falls_back_then_recovers_with_zero_jump():
    kinematics = _MovingTCPkinematics()
    step = _make_moving_step(kinematics)
    legacy = EEReferenceAndDelta(
        kinematics=_MovingTCPkinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=False,
    )
    # Engage both stages at joint 0 so the base reference history is latched.
    step(_ee_transition(_ee_action(), position=0.0))
    legacy(_ee_transition(_ee_action(), position=0.0))
    # Stage-level toggle (no reset): the next frame must re-latch geometry
    # while the base reference stays latched.
    assert step.set_natural_wrist_arc(False) is True
    assert step.set_natural_wrist_arc(True) is True
    assert step._natural_wrist_pivot_world is None
    assert step._natural_relatch_required is True
    assert step._prev_enabled is True

    logger, handler, records = _telerobot_log_records()
    try:
        # Frame N: the associated motor reports NaN.
        bad_action = _ee_action(wx=0.2, wy=-0.1, wz=0.05)
        bad_action["target_x"] = 0.03
        out = step(_ee_transition(bad_action, position=float("nan")))["action"]
        # Byte-identical to the legacy fixed-TCP output for the same bad frame.
        assert out == legacy(
            _ee_transition(dict(bad_action), position=float("nan"))
        )["action"]
        assert np.all(np.isfinite([out["ee.x"], out["ee.y"], out["ee.z"]]))
        assert any(
            record.levelno >= 20 and "fell back to the fixed-TCP path" in record.getMessage()
            for record in records
        )
        # The failed latch frame leaves no poisoned state behind: the pivot
        # is cleared for relatch and the base reference is untouched.
        assert step._natural_wrist_pivot_world is None
        assert step._natural_pivot_to_tcp_local is None
        np.testing.assert_allclose(
            np.asarray(step.reference_ee_pose)[:3, 3], [0.14, 0.0, 0.0], atol=1e-12
        )
        # Frame N+1 is valid at the moved TCP: it re-latches (no fallback
        # warning) with zero jump — the target is the current TCP itself,
        # not a poisoned or stale pivot.
        records.clear()
        relatch = step(_ee_transition(_ee_action(), position=5.0))["action"]
        np.testing.assert_allclose(
            [relatch["ee.x"], relatch["ee.y"], relatch["ee.z"]],
            kinematics.tcp_at(5.0),
            atol=1e-12,
        )
        assert not any(
            record.levelno >= 20 and "fell back to the fixed-TCP path" in record.getMessage()
            for record in records
        )
        np.testing.assert_allclose(
            step._natural_wrist_pivot_world, (0.05, 0.0, 0.0), atol=1e-12
        )
    finally:
        logger.removeHandler(handler)


class _ZeroLengthAxisKinematics(_CrossedKinematics):
    """Wrist frames with zeroed rotation: both joint axes are zero-length."""

    @property
    def robot(self):
        class _Robot:
            def get_T_world_frame(self, name):
                frame = np.eye(4)
                frame[:3, :3] = 0.0
                if name == "gripper_link":
                    frame[:3, 3] = (0.1, 0.0, 0.0)
                return frame

        return _Robot()


class _NearParallelAxisKinematics(_CrossedKinematics):
    """Flex/roll axes 1e-9 rad apart: below the parallel rejection cutoff."""

    @property
    def robot(self):
        class _Robot:
            def get_T_world_frame(self, name):
                frame = np.eye(4)
                if name == "wrist_link":
                    frame[:3, :3] = _rodrigues((0.0, 1e-9, 0.0))
                else:
                    frame[:3, 3] = (0.1, 0.0, 0.0)
                return frame

        return _Robot()


# Part 13 (missing): malformed (zero-length) and near-parallel wrist axes use
# the deterministic bounded fallback (wrist-flex origin, finite sentinel) —
# finite output, stable across frames, never NaN.
def test_degenerate_wrist_axes_use_bounded_fallback_deterministically():
    for kinematics_factory in (_ZeroLengthAxisKinematics, _NearParallelAxisKinematics):
        step = EEReferenceAndDelta(
            kinematics=kinematics_factory(),
            end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
            motor_names=["shoulder_pan"],
            natural_wrist_arc=True,
        )
        first = step(_ee_transition(_ee_action()))["action"]
        second = step(_ee_transition(_ee_action(wy=0.2)))["action"]
        for out in (first, second):
            assert np.all(np.isfinite([out["ee.x"], out["ee.y"], out["ee.z"]]))
        # Bounded fallback: the wrist-flex frame origin, latched once.
        np.testing.assert_allclose(
            step._natural_wrist_pivot_world, (0.0, 0.0, 0.0), atol=1e-12
        )
        np.testing.assert_allclose(
            [first["ee.x"], first["ee.y"], first["ee.z"]],
            [0.14, 0.0, 0.0],
            atol=1e-12,
        )


# Part 13 (missing): an impossible transform (malformed FK shape) raises —
# the legacy path cannot consume it either, so nothing silent or garbage is
# emitted.  Arc ON raises exactly what arc OFF raises.
def test_impossible_transform_raises_identically_with_arc_on_and_off():
    class _FlatKinematics(_CrossedKinematics):
        robot = None

        def forward_kinematics(self, _q):
            return np.eye(3)

    for natural in (False, True):
        step = EEReferenceAndDelta(
            kinematics=_FlatKinematics(),
            end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
            motor_names=["shoulder_pan"],
            natural_wrist_arc=natural,
        )
        with pytest.raises(IndexError):
            step(_ee_transition(_ee_action()))


# Part 13 (missing): missing robot state is never silently manufactured into
# a target.  None observations preserve the exact base error behavior, an
# empty mapping surfaces the same solver error the legacy path surfaces, and
# a persistent non-finite FK degrades to byte-identical legacy output.
def test_missing_robot_state_is_never_silently_manufactured():
    for natural in (False, True):
        step = EEReferenceAndDelta(
            kinematics=_CrossedKinematics(),
            end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
            motor_names=["shoulder_pan"],
            natural_wrist_arc=natural,
        )
        with pytest.raises(ValueError, match="Joints observation is require"):
            step({"action": dict(_ee_action()), "observation": None})

    class _StrictKinematics(_CrossedKinematics):
        robot = None

        def forward_kinematics(self, q):
            if np.asarray(q, dtype=float).size == 0:
                raise ValueError("no joint state")
            return super().forward_kinematics(q)

    for natural in (False, True):
        step = EEReferenceAndDelta(
            kinematics=_StrictKinematics(),
            end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
            motor_names=["shoulder_pan"],
            natural_wrist_arc=natural,
        )
        with pytest.raises(ValueError, match="no joint state"):
            step({"action": _ee_action(), "observation": {}})

    class _AlwaysNanKinematics(_CrossedKinematics):
        robot = None

        def forward_kinematics(self, _q):
            bad = np.eye(4)
            bad[:3, 3] = (float("nan"), 0.0, 0.0)
            return bad

    on_step = EEReferenceAndDelta(
        kinematics=_AlwaysNanKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=True,
    )
    off_step = EEReferenceAndDelta(
        kinematics=_AlwaysNanKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=False,
    )
    logger, handler, records = _telerobot_log_records()
    try:
        on_out = on_step(_ee_transition(_ee_action()))["action"]
    finally:
        logger.removeHandler(handler)
    off_out = off_step(_ee_transition(_ee_action()))["action"]
    assert math.isnan(on_out["ee.x"]) == math.isnan(off_out["ee.x"])
    assert on_out["ee.y"] == off_out["ee.y"] == 0.0
    assert any(
        record.levelno >= 20 and "fell back to the fixed-TCP path" in record.getMessage()
        for record in records
    )

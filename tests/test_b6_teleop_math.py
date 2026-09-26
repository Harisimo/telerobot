"""Deterministic B6.0 tests for offline teleoperation mathematics.

The wrist-pivot calibration solver was removed from production
(``solve_wrist_pivot``/``apply_pivot_correction``/``PivotCalibrationError``
no longer exist in ``telerobot.controller.teleop_math``); only the
quaternion/relative-rotation helpers remain here.  Natural Arc geometry
(``shared_wrist_pivot``/``natural_wrist_arc_position``) is covered by
``tests/test_b64_natural_wrist_arc.py``.
"""

import numpy as np
import pytest

from telerobot.controller.teleop_math import (
    normalize_quaternion,
    quaternion_conjugate,
    quaternion_multiply,
    quaternion_to_rotation_matrix,
    quaternion_to_rotation_vector,
    relative_backend_rotation_vector,
    relative_quaternion,
    relative_rotation_vector,
)


def _axis_angle(axis, angle):
    axis = np.asarray(axis, dtype=float)
    axis = axis / np.linalg.norm(axis)
    return np.r_[axis * np.sin(angle / 2.0), np.cos(angle / 2.0)]


def test_relative_identity_same_pose_and_inverse_motion():
    identity = np.array([0.0, 0.0, 0.0, 1.0])
    pose = _axis_angle((1, 2, 3), 0.73)
    np.testing.assert_allclose(relative_quaternion(identity, identity), identity, atol=1e-12)
    np.testing.assert_allclose(relative_rotation_vector(pose, pose), 0.0, atol=1e-12)
    np.testing.assert_allclose(relative_rotation_vector(identity, pose), quaternion_to_rotation_vector(pose), atol=1e-12)
    np.testing.assert_allclose(relative_rotation_vector(pose, identity), -quaternion_to_rotation_vector(pose), atol=1e-12)


def test_relative_xyz_and_noncommuting_compound_rotations():
    identity = np.array([0.0, 0.0, 0.0, 1.0])
    x = _axis_angle((1, 0, 0), 0.4)
    y = _axis_angle((0, 1, 0), -0.3)
    z = _axis_angle((0, 0, 1), 0.2)
    for q, axis, angle in ((x, (1, 0, 0), 0.4), (y, (0, 1, 0), -0.3), (z, (0, 0, 1), 0.2)):
        np.testing.assert_allclose(relative_rotation_vector(identity, q), np.asarray(axis) * angle, atol=1e-12)
    compound = quaternion_multiply(quaternion_multiply(z, y), x)
    expected_relative = quaternion_multiply(quaternion_conjugate(x), compound)
    np.testing.assert_allclose(
        quaternion_to_rotation_matrix(relative_quaternion(x, compound)),
        quaternion_to_rotation_matrix(expected_relative),
        atol=1e-12,
    )
    assert not np.allclose(relative_rotation_vector(x, compound), quaternion_to_rotation_vector(compound) - quaternion_to_rotation_vector(x))


def test_backend_relative_flow_composes_source_quaternions_before_existing_axis_remap():
    identity = np.array([0.0, 0.0, 0.0, 1.0])
    reference = quaternion_multiply(
        _axis_angle((0, 0, 1), 0.65), _axis_angle((1, 0, 0), -0.35)
    )
    current = quaternion_multiply(
        _axis_angle((0, 1, 0), 0.55), _axis_angle((0, 0, 1), -0.25)
    )
    expected_source = relative_rotation_vector(reference, current)
    expected_backend = np.array(
        (-expected_source[1], -expected_source[0], -expected_source[2])
    )
    np.testing.assert_allclose(
        relative_backend_rotation_vector(reference, current), expected_backend, atol=1e-12
    )
    absolute_mapped_difference = np.array(
        (-quaternion_to_rotation_vector(current)[1], -quaternion_to_rotation_vector(current)[0], -quaternion_to_rotation_vector(current)[2])
    ) - np.array(
        (-quaternion_to_rotation_vector(reference)[1], -quaternion_to_rotation_vector(reference)[0], -quaternion_to_rotation_vector(reference)[2])
    )
    assert not np.allclose(relative_backend_rotation_vector(reference, current), absolute_mapped_difference)
    np.testing.assert_allclose(relative_backend_rotation_vector(identity, identity), 0.0, atol=1e-12)
    np.testing.assert_allclose(relative_backend_rotation_vector(reference, -reference), 0.0, atol=1e-12)


def test_quaternion_sign_normalization_and_rotation_matrix_behavior():
    pose = _axis_angle((2, -1, 3), 1.1)
    scaled = pose * 7.0
    np.testing.assert_allclose(normalize_quaternion(scaled), pose, atol=1e-12)
    np.testing.assert_allclose(relative_quaternion(scaled, -pose), np.array([0.0, 0.0, 0.0, 1.0]), atol=1e-12)
    np.testing.assert_allclose(quaternion_to_rotation_matrix(pose), quaternion_to_rotation_matrix(-pose), atol=1e-12)
    assert np.linalg.det(quaternion_to_rotation_matrix(pose)) == pytest.approx(1.0)

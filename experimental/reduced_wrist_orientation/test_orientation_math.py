"""Shelved B6.3 quaternion-relative math characterization tests (research only).

Experimental only. Do not import this package from production code.

These tests lock the frame convention characterized during B6.3 development:
source quaternions are active ``[x, y, z, w]`` rotations, relative rotation is
``inverse(reference) * current``, and backend ``wy,wz`` are retained while
``wx`` is suppressed. Production-plumbing coverage (mapper/controller modes,
launcher durability, restart persistence) was removed with the shelving:
the production mapper ignores ``reduced_wrist_orientation`` keys.

Generic primitives (``map_source_rotation_vector_to_backend``,
``quaternion_multiply``, ``relative_backend_rotation_vector``,
``relative_quaternion``) still live in production and are imported one-way.
``unwrap_rotation_vector`` and
``relative_backend_rotation_vector_continuous`` were moved to
``experimental.reduced_wrist_orientation.orientation_math`` with the shelving.
"""

import numpy as np

from experimental.reduced_wrist_orientation.orientation_math import (
    relative_backend_rotation_vector_continuous,
    unwrap_rotation_vector,
)
from telerobot.controller.teleop_math import (
    map_source_rotation_vector_to_backend,
    quaternion_multiply,
    relative_backend_rotation_vector,
    relative_quaternion,
)


IDENTITY = np.array([0.0, 0.0, 0.0, 1.0])


def _axis_quaternion(axis, angle):
    vector = np.zeros(3)
    vector[axis] = np.sin(angle / 2.0)
    return np.r_[vector, np.cos(angle / 2.0)]


def test_identity_relative_rotation_is_zero():
    np.testing.assert_allclose(relative_backend_rotation_vector(IDENTITY, IDENTITY), 0.0)


def test_relative_rotation_uses_inverse_reference_then_current():
    reference = _axis_quaternion(0, 0.37)
    current = quaternion_multiply(reference, _axis_quaternion(2, -0.23))
    expected = map_source_rotation_vector_to_backend(np.array([0.0, 0.0, -0.23]))
    np.testing.assert_allclose(
        relative_backend_rotation_vector(reference, current), expected, atol=1e-12
    )


def test_positive_and_negative_source_axes_preserve_sign_after_remap():
    for axis, angle in ((0, 0.4), (1, -0.4), (2, 0.4)):
        relative = relative_backend_rotation_vector(IDENTITY, _axis_quaternion(axis, angle))
        expected = map_source_rotation_vector_to_backend(
            np.eye(3)[axis] * angle
        )
        np.testing.assert_allclose(relative, expected, atol=1e-12)


def test_quaternion_sign_equivalence_has_identical_relative_result():
    current = _axis_quaternion(1, 0.8)
    np.testing.assert_allclose(
        relative_quaternion(IDENTITY, current),
        relative_quaternion(-IDENTITY, -current),
    )


def test_relative_composition_is_not_componentwise_rotvec_subtraction():
    reference = _axis_quaternion(0, 0.8)
    current = quaternion_multiply(_axis_quaternion(1, -0.6), reference)
    proper = relative_backend_rotation_vector(reference, current)
    componentwise = map_source_rotation_vector_to_backend(
        np.asarray(current[:3]) * 2.0 - np.asarray(reference[:3]) * 2.0
    )
    assert not np.allclose(proper, componentwise, atol=1e-3)


def test_near_pi_quaternion_sign_crossing_remains_same_rotation():
    before = _axis_quaternion(2, np.pi - 1e-6)
    after = -_axis_quaternion(2, -(np.pi + 1e-6))
    np.testing.assert_allclose(
        relative_quaternion(IDENTITY, before),
        relative_quaternion(IDENTITY, after),
        atol=2e-6,
    )


def test_temporal_rotvec_unwrap_keeps_crossing_pi_on_one_branch():
    previous = np.array([0.0, 0.0, np.pi - 0.02])
    principal = np.array([0.0, 0.0, -np.pi + 0.02])
    unwrapped = unwrap_rotation_vector(principal, previous)
    np.testing.assert_allclose(unwrapped, [0.0, 0.0, np.pi + 0.02], atol=1e-12)


def test_continuous_relative_backend_helper_unwraps_quaternion_crossing():
    reference = IDENTITY
    _, before = relative_backend_rotation_vector_continuous(
        reference, _axis_quaternion(2, np.pi - 0.02), None
    )
    source, after = relative_backend_rotation_vector_continuous(
        reference,
        _axis_quaternion(2, np.pi + 0.02),
        [0.0, 0.0, np.pi - 0.02],
    )
    np.testing.assert_allclose(source, [0.0, 0.0, np.pi + 0.02], atol=1e-9)
    np.testing.assert_allclose(before, [0.0, 0.0, -np.pi + 0.02], atol=1e-9)
    np.testing.assert_allclose(after, [0.0, 0.0, -np.pi - 0.02], atol=1e-9)

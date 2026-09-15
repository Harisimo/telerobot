"""Deterministic B6.0 tests for offline teleoperation mathematics."""

import numpy as np
import pytest

from telerobot.controller.teleop_math import (
    PivotCalibrationError,
    apply_pivot_correction,
    normalize_quaternion,
    quaternion_conjugate,
    quaternion_multiply,
    quaternion_to_rotation_matrix,
    quaternion_to_rotation_vector,
    relative_backend_rotation_vector,
    relative_quaternion,
    relative_rotation_vector,
    solve_wrist_pivot,
)


def _axis_angle(axis, angle):
    axis = np.asarray(axis, dtype=float)
    axis = axis / np.linalg.norm(axis)
    return np.r_[axis * np.sin(angle / 2.0), np.cos(angle / 2.0)]


def _synthetic_capture(offset, pivot, *, noise=None):
    rotations = np.array(
        [
            _axis_angle((1, 0, 0), 0.10),
            _axis_angle((0, 1, 0), -0.22),
            _axis_angle((0, 0, 1), 0.31),
            _axis_angle((1, 1, 0), -0.27),
            _axis_angle((0, 1, 1), 0.41),
            _axis_angle((1, 0, 1), -0.36),
            _axis_angle((1, 1, 1), 0.53),
        ]
    )
    positions = np.array([pivot - quaternion_to_rotation_matrix(q) @ offset for q in rotations])
    if noise is not None:
        positions = positions + np.asarray(noise, dtype=float)
    return positions, rotations


def test_known_offset_and_world_pivot_are_recovered_exactly():
    offset = np.array([0.035, -0.021, 0.064])
    pivot = np.array([0.42, -0.17, 0.31])
    positions, rotations = _synthetic_capture(offset, pivot)
    result = solve_wrist_pivot(positions, rotations)
    np.testing.assert_allclose(result.offset_m, offset, atol=1e-12)
    np.testing.assert_allclose(result.world_pivot_m, pivot, atol=1e-12)
    assert result.metrics.sample_count == len(rotations)
    assert result.metrics.matrix_rank == 6
    assert result.metrics.condition_indicator < np.inf
    assert result.metrics.residual_rms_m < 1e-12
    assert result.metrics.residual_max_m < 1e-12


def test_small_position_noise_has_small_si_residual_and_offset_error():
    offset = np.array([0.035, -0.021, 0.064])
    pivot = np.array([0.42, -0.17, 0.31])
    noise = np.array([[1, -2, 1], [-2, 1, 0], [0, 1, -1], [1, 0, -2], [-1, 2, 0], [2, -1, 1], [0, 0, 1]], dtype=float) * 0.0002
    positions, rotations = _synthetic_capture(offset, pivot, noise=noise)
    result = solve_wrist_pivot(positions, rotations)
    assert np.linalg.norm(result.offset_m - offset) < 0.0015
    assert np.linalg.norm(result.world_pivot_m - pivot) < 0.0015
    assert 0.0001 < result.metrics.residual_rms_m < 0.001
    assert result.metrics.residual_max_m < 0.001


def test_zero_offset_is_recovered_and_correction_is_exact_identity():
    offset = np.zeros(3)
    positions, rotations = _synthetic_capture(offset, np.array([0.2, 0.1, -0.3]))
    result = solve_wrist_pivot(positions, rotations)
    np.testing.assert_allclose(result.offset_m, 0.0, atol=1e-12)
    for position, rotation in zip(positions, rotations):
        np.testing.assert_array_equal(apply_pivot_correction(position, rotation, np.zeros(3)), position)


def test_insufficient_samples_are_rejected_before_solving():
    positions, rotations = _synthetic_capture(np.array([0.02, 0.03, 0.04]), np.zeros(3))
    with pytest.raises(PivotCalibrationError, match="insufficient") as error:
        solve_wrist_pivot(positions[:2], rotations[:2])
    assert error.value.metrics.sample_count == 2


def test_little_rotation_diversity_is_rank_deficient():
    rotations = np.tile(np.array([0.0, 0.0, 0.0, 1.0]), (5, 1))
    positions = np.tile(np.array([0.2, -0.1, 0.3]), (5, 1))
    with pytest.raises(PivotCalibrationError, match="rank-deficient") as error:
        solve_wrist_pivot(positions, rotations)
    assert error.value.metrics.matrix_rank < 6
    assert np.isinf(error.value.metrics.condition_indicator)


def test_conditioning_policy_is_explicit_and_not_a_hidden_product_threshold():
    rotations = np.array(
        [
            _axis_angle((1, 0, 0), 0.001),
            _axis_angle((0, 1, 0), 0.002),
            _axis_angle((0, 0, 1), 0.003),
            _axis_angle((1, 1, 1), 0.004),
        ]
    )
    offset = np.array([0.02, -0.01, 0.03])
    pivot = np.array([0.2, 0.3, 0.1])
    positions = np.array([pivot - quaternion_to_rotation_matrix(q) @ offset for q in rotations])
    result = solve_wrist_pivot(positions, rotations)
    assert result.metrics.matrix_rank == 6
    with pytest.raises(PivotCalibrationError, match="badly conditioned"):
        solve_wrist_pivot(positions, rotations, max_condition=result.metrics.condition_indicator / 2.0)


def test_recovered_correction_holds_synthetic_pivot_fixed_and_wrong_sign_fails():
    offset = np.array([0.035, -0.021, 0.064])
    pivot = np.array([0.42, -0.17, 0.31])
    positions, rotations = _synthetic_capture(offset, pivot)
    result = solve_wrist_pivot(positions, rotations)
    corrected = np.array([apply_pivot_correction(p, q, result.offset_m) for p, q in zip(positions, rotations)])
    wrong = np.array([apply_pivot_correction(p, q, -result.offset_m) for p, q in zip(positions, rotations)])
    assert np.max(np.linalg.norm(corrected - pivot, axis=1)) < 1e-12
    assert np.max(np.linalg.norm(wrong - pivot, axis=1)) > 0.05


def test_b62_replay_shows_compensation_reduces_apparent_translation():
    """Pure-math scope only: replay absolute fixed-pivot poses through the
    offline ``apply_pivot_correction`` helper.

    This models the browser-side absolute-pose boundary in NumPy; it does
    NOT imply the live backend mapper applies the correction (Step 3 moved
    live correction browser-side, and the mapper consumes the relative
    delta only)."""
    offset = np.array([0.06, -0.025, 0.04])
    pivot = np.array([0.31, -0.12, 0.28])
    rotations = np.array(
        [_axis_angle((1, 0, 0), angle) for angle in np.linspace(-0.7, 0.7, 17)]
    )
    raw = np.array([pivot - quaternion_to_rotation_matrix(q) @ offset for q in rotations])
    baseline_span = np.ptp(raw, axis=0)
    corrected = np.array(
        [apply_pivot_correction(p, q, offset) for p, q in zip(raw, rotations)]
    )
    corrected_span = np.ptp(corrected, axis=0)
    assert float(np.linalg.norm(baseline_span)) > 0.05
    assert float(np.linalg.norm(corrected_span)) < 1e-12
    assert float(np.linalg.norm(corrected_span)) < float(np.linalg.norm(baseline_span)) * 1e-9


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

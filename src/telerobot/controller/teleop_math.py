"""Pure mathematics for the B6 wrist-pivot calibration.

``apply_pivot_correction`` is a calibration/math helper only: the live pivot
correction runs browser-side on absolute poses (``controller-axes.js``).  The
backend mapper uses the separate quaternion-relative orientation helper below
for offline orientation characterization.
The WebXR/Three.js and LeRobot quaternion convention used by TeLeRobot is
``[x, y, z, w]``.  Quaternions below use that convention and represent active
rotations of a vector from controller-local coordinates into the tracked
world/reference frame.

The pivot convention is explicit::

    c = p + R @ r

where ``p`` is the tracked controller origin in world coordinates, ``R`` is
the controller orientation, ``r`` is a fixed controller-local vector from the
tracking origin to the desired wrist/palm pivot, and ``c`` is the stationary
world pivot.  Positions and residuals are in metres; angles are in radians.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np


_VECTOR_TOLERANCE = np.finfo(float).tiny


@dataclass(frozen=True)
class PivotCalibrationMetrics:
    """Quality measurements for a pivot fit.

    ``condition_indicator`` is the 2-norm condition number of the calibration
    design matrix.  It is reported, rather than assigned a product-specific
    acceptance cutoff.  Callers may pass ``max_condition`` to
    :func:`solve_wrist_pivot` when a later UX policy has evidence for a limit.
    """

    sample_count: int
    matrix_rank: int
    condition_indicator: float
    residual_rms_m: float
    residual_max_m: float

    @property
    def condition_number(self) -> float:
        """Alias with the standard numerical-linear-algebra terminology."""

        return self.condition_indicator

    @property
    def residual_rms(self) -> float:
        """Residual RMS in metres (convenience alias)."""

        return self.residual_rms_m

    @property
    def residual_max(self) -> float:
        """Maximum residual norm in metres (convenience alias)."""

        return self.residual_max_m


@dataclass(frozen=True)
class PivotCalibrationResult:
    """Least-squares estimate of a controller-local pivot offset."""

    offset_m: np.ndarray
    world_pivot_m: np.ndarray
    metrics: PivotCalibrationMetrics

    @property
    def pivot_offset_m(self) -> np.ndarray:
        """Descriptive alias for ``offset_m``."""

        return self.offset_m


class PivotCalibrationError(ValueError):
    """Raised when a pivot calibration cannot be accepted."""

    def __init__(self, reason: str, metrics: PivotCalibrationMetrics | None = None):
        super().__init__(reason)
        self.reason = reason
        self.metrics = metrics


def _as_vector(value: Sequence[float], *, name: str) -> np.ndarray:
    vector = np.asarray(value, dtype=float)
    if vector.shape != (3,) or not np.all(np.isfinite(vector)):
        raise ValueError(f"{name} must be a finite 3-vector")
    return vector


def normalize_quaternion(quaternion: Sequence[float]) -> np.ndarray:
    """Return a finite unit ``[x, y, z, w]`` quaternion.

    The sign is not changed here: ``q`` and ``-q`` are the same rotation and
    preserving the supplied sign is useful for the generic quaternion helper.
    Relative-rotation output is canonicalized so equivalent input signs have
    deterministic output.
    """

    q = np.asarray(quaternion, dtype=float)
    if q.shape != (4,) or not np.all(np.isfinite(q)):
        raise ValueError("quaternion must be a finite 4-vector in [x, y, z, w] order")
    norm = float(np.linalg.norm(q))
    if norm <= _VECTOR_TOLERANCE:
        raise ValueError("quaternion norm must be non-zero")
    return q / norm


def quaternion_conjugate(quaternion: Sequence[float]) -> np.ndarray:
    """Return the inverse of a normalized ``[x, y, z, w]`` quaternion."""

    q = normalize_quaternion(quaternion)
    return np.array((-q[0], -q[1], -q[2], q[3]), dtype=float)


def quaternion_multiply(first: Sequence[float], second: Sequence[float]) -> np.ndarray:
    """Compose active rotations in ``[x, y, z, w]`` order.

    ``quaternion_multiply(a, b)`` is the rotation that applies ``b`` first
    and then ``a``; equivalently, ``R(a*b) = R(a) @ R(b)``.
    """

    a = normalize_quaternion(first)
    b = normalize_quaternion(second)
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    product = np.array(
        (
            aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz,
        ),
        dtype=float,
    )
    return normalize_quaternion(product)


def _canonical_quaternion(quaternion: Sequence[float]) -> np.ndarray:
    """Choose one deterministic representative from the ``q``/``-q`` pair."""

    q = normalize_quaternion(quaternion)
    # Positive scalar part gives the principal relative rotation.  The
    # lexicographic tie-break handles exact 180-degree rotations without
    # depending on the input sign.
    if q[3] < 0.0 or (q[3] == 0.0 and tuple(q[:3]) < tuple(-q[:3])):
        q = -q
    return q


def quaternion_to_rotation_matrix(quaternion: Sequence[float]) -> np.ndarray:
    """Convert an ``[x, y, z, w]`` quaternion to a 3x3 active rotation matrix."""

    x, y, z, w = normalize_quaternion(quaternion)
    return np.array(
        (
            (1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)),
            (2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)),
            (2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)),
        ),
        dtype=float,
    )


def rotate_vector(quaternion: Sequence[float], vector: Sequence[float]) -> np.ndarray:
    """Rotate a local 3-vector into world coordinates using ``[x,y,z,w]``."""

    return quaternion_to_rotation_matrix(quaternion) @ _as_vector(vector, name="vector")


def apply_pivot_correction(
    position_m: Sequence[float],
    rotation_xyzw: Sequence[float],
    pivot_offset_m: Sequence[float],
) -> np.ndarray:
    """Apply ``p = p + R @ r`` and return the corrected world position."""

    position = _as_vector(position_m, name="position_m")
    offset = _as_vector(pivot_offset_m, name="pivot_offset_m")
    return position + rotate_vector(rotation_xyzw, offset)


def relative_quaternion(
    reference_xyzw: Sequence[float], current_xyzw: Sequence[float]
) -> np.ndarray:
    """Return ``reference^-1 * current`` in TeLeRobot's ``[x,y,z,w]`` order.

    With active world-frame orientations this satisfies
    ``R(current) = R(reference) @ R(relative)``.  The output is normalized and
    canonicalized, making a source quaternion's sign irrelevant.
    """

    reference = normalize_quaternion(reference_xyzw)
    current = normalize_quaternion(current_xyzw)
    return _canonical_quaternion(quaternion_multiply(quaternion_conjugate(reference), current))


def quaternion_to_rotation_vector(quaternion: Sequence[float]) -> np.ndarray:
    """Convert a quaternion to its principal rotation vector in radians."""

    x, y, z, w = _canonical_quaternion(quaternion)
    vector_norm = float(np.linalg.norm((x, y, z)))
    if vector_norm <= 1e-15:
        return np.array((2.0 * x, 2.0 * y, 2.0 * z), dtype=float)
    angle = 2.0 * np.arctan2(vector_norm, w)
    return np.array((x, y, z), dtype=float) * (angle / vector_norm)


def relative_rotation_vector(
    reference_xyzw: Sequence[float], current_xyzw: Sequence[float]
) -> np.ndarray:
    """Return the principal rotvec of :func:`relative_quaternion`, in radians."""

    return quaternion_to_rotation_vector(relative_quaternion(reference_xyzw, current_xyzw))


def map_source_rotation_vector_to_backend(rotation_vector_rad: Sequence[float]) -> np.ndarray:
    """Apply TeLeRobot's existing source-to-backend axis remap.

    ``vr_processor.MapVRActionToRobotAction`` currently converts a source
    rotation vector ``(rx, ry, rz)`` to backend coordinates as
    ``(-ry, -rx, -rz)``.  This function is intentionally only an offline
    helper: it documents the frame boundary without changing that mapper.
    """

    rx, ry, rz = _as_vector(rotation_vector_rad, name="rotation_vector_rad")
    return np.array((-ry, -rx, -rz), dtype=float)


def relative_backend_rotation_vector(
    reference_xyzw: Sequence[float], current_xyzw: Sequence[float]
) -> np.ndarray:
    """Compute the future backend relative rotvec without component subtraction.

    The order is significant and matches the current TeLeRobot convention:

    1. compose source-frame ``q_rel = inverse(q_reference) * q_current``;
    2. convert that source relative quaternion to a rotvec;
    3. apply the existing backend remap ``(-ry, -rx, -rz)``.

    In particular, subtracting already-remapped absolute rotvecs is not an
    equivalent implementation for noncommuting rotations.
    """

    return map_source_rotation_vector_to_backend(
        relative_rotation_vector(reference_xyzw, current_xyzw)
    )


def shared_wrist_pivot(
    flex_origin_m: Sequence[float],
    flex_axis: Sequence[float],
    roll_origin_m: Sequence[float],
    roll_axis: Sequence[float],
) -> tuple[np.ndarray, float]:
    """Return the single shared wrist pivot from two joint axis lines.

    This is the one shared URDF/FK-derived wrist pivot: the midpoint of the
    closest points of the ``wrist_flex`` axis line ``P1(s) = A + s*u`` and the
    ``wrist_roll`` axis line ``P2(t) = B + t*v``.  There are no weights, no
    blending, and no rotation-dependent interpolation — a single common pivot
    with ``gap_m`` the distance between the closest points (``~0`` when the
    axes intersect, as on the production SO-101).

    With ``between = B - A``, ``a = u.u``, ``b = u.v``, ``c = v.v``,
    ``d = u.(B-A)``, ``e = v.(B-A)``, ``den = a*c - b*b``::

        s = (c*d - b*e) / den
        t = (b*d - a*e) / den

    raises :class:`ValueError` when the axes are degenerate (zero-length
    direction or parallel lines with ``den`` near zero).
    """

    flex_origin = _as_vector(flex_origin_m, name="flex_origin_m")
    roll_origin = _as_vector(roll_origin_m, name="roll_origin_m")
    flex_dir = _as_vector(flex_axis, name="flex_axis")
    roll_dir = _as_vector(roll_axis, name="roll_axis")
    between = roll_origin - flex_origin
    a = float(np.dot(flex_dir, flex_dir))
    b = float(np.dot(flex_dir, roll_dir))
    c = float(np.dot(roll_dir, roll_dir))
    d = float(np.dot(flex_dir, between))
    e = float(np.dot(roll_dir, between))
    denominator = a * c - b * b
    # Normalize the parallel-axis threshold by the squared axis scale so
    # non-unit direction inputs get a scale-appropriate cutoff (production
    # axes are unit, where this reduces to the historical absolute check).
    # A zero scale means a zero-length direction, which is degenerate too.
    scale = a * c
    if (
        not np.isfinite(denominator)
        or not np.isfinite(scale)
        or abs(denominator) <= 1.0e-12 * scale
    ):
        raise ValueError("wrist axes are degenerate or parallel")
    flex_parameter = (c * d - b * e) / denominator
    roll_parameter = (b * d - a * e) / denominator
    flex_point = flex_origin + flex_parameter * flex_dir
    roll_point = roll_origin + roll_parameter * roll_dir
    pivot = 0.5 * (flex_point + roll_point)
    gap = float(np.linalg.norm(flex_point - roll_point))
    return pivot, gap


def natural_wrist_arc_position(
    reference_rotation: Sequence[Sequence[float]],
    target_rotation_vector_rad: Sequence[float],
    shared_pivot_world_m: Sequence[float],
    shared_pivot_to_tcp_local_m: Sequence[float],
    translation_delta_world_m: Sequence[float] = (0.0, 0.0, 0.0),
) -> tuple[np.ndarray, np.ndarray]:
    """Return a pivot-centered TCP target for the natural wrist mode.

    The production SO-101 flex and roll axes intersect at a common effective
    wrist pivot.  Using that shared pivot (rather than either downstream frame
    origin) keeps mixed flex/roll commands on the same rigid-body transform.

    ``reference_rotation`` and the pivot vectors are expressed in the robot
    base frame.  The local offsets are expressed in the engaged TCP frame.
    ``target_rotation_vector_rad`` is the same absolute-relative rotvec that
    LeRobot's EE reference stage applies as ``R_ref @ R_delta``.
    """
    reference = np.asarray(reference_rotation, dtype=float)
    if reference.shape != (3, 3):
        raise ValueError("reference_rotation must be a 3x3 matrix")
    rotvec = _as_vector(target_rotation_vector_rad, name="target_rotation_vector_rad")
    shared_pivot = _as_vector(shared_pivot_world_m, name="shared_pivot_world_m")
    shared_offset = _as_vector(shared_pivot_to_tcp_local_m, name="shared_pivot_to_tcp_local_m")
    translation = _as_vector(translation_delta_world_m, name="translation_delta_world_m")

    angle = float(np.linalg.norm(rotvec))
    if angle <= 1e-15:
        relative_rotation = np.eye(3, dtype=float)
    else:
        axis = rotvec / angle
        x, y, z = axis
        skew = np.array(((0.0, -z, y), (z, 0.0, -x), (-y, x, 0.0)))
        relative_rotation = (
            np.eye(3) + np.sin(angle) * skew + (1.0 - np.cos(angle)) * (skew @ skew)
        )
    target_rotation = reference @ relative_rotation
    target = shared_pivot + target_rotation @ shared_offset
    return target + translation, target_rotation


def solve_wrist_pivot(
    positions_m: Sequence[Sequence[float]],
    rotations_xyzw: Sequence[Sequence[float]],
    *,
    min_samples: int = 3,
    max_condition: float | None = None,
) -> PivotCalibrationResult:
    """Solve ``c = p_i + R_i @ r`` by linear least squares.

    The design system is ``[I, -R_i] [c, r] = p_i``.  A full six-column rank
    is required because both the stationary world pivot ``c`` and local offset
    ``r`` are estimated.  No product-specific residual or condition threshold
    is baked in.  ``max_condition`` is an explicit caller policy for rejecting
    a numerically poorly conditioned, but technically full-rank, capture.
    """

    positions = np.asarray(positions_m, dtype=float)
    rotations = np.asarray(rotations_xyzw, dtype=float)
    if positions.ndim != 2 or positions.shape[1:] != (3,):
        raise ValueError("positions_m must have shape (N, 3)")
    if rotations.ndim != 2 or rotations.shape[1:] != (4,):
        raise ValueError("rotations_xyzw must have shape (N, 4)")
    sample_count = int(positions.shape[0])
    if rotations.shape[0] != sample_count:
        raise ValueError("positions_m and rotations_xyzw must contain the same number of samples")
    if min_samples < 1:
        raise ValueError("min_samples must be positive")
    if sample_count < min_samples:
        raise PivotCalibrationError(
            f"insufficient samples: got {sample_count}, require at least {min_samples}",
            PivotCalibrationMetrics(sample_count, 0, float("inf"), float("nan"), float("nan")),
        )
    if not np.all(np.isfinite(positions)):
        raise ValueError("positions_m must contain only finite values")

    normalized_rotations = np.array([normalize_quaternion(q) for q in rotations], dtype=float)
    design = np.empty((3 * sample_count, 6), dtype=float)
    rhs = positions.reshape(-1)
    identity = np.eye(3, dtype=float)
    for index, quaternion in enumerate(normalized_rotations):
        block = quaternion_to_rotation_matrix(quaternion)
        design[3 * index : 3 * index + 3, :3] = identity
        design[3 * index : 3 * index + 3, 3:] = -block

    singular_values = np.linalg.svd(design, compute_uv=False)
    matrix_rank = int(np.linalg.matrix_rank(design))
    condition_indicator = (
        float(singular_values[0] / singular_values[-1])
        if singular_values.size and singular_values[-1] > 0.0
        else float("inf")
    )
    solution, _, _, _ = np.linalg.lstsq(design, rhs, rcond=None)
    world_pivot = solution[:3]
    offset = solution[3:]
    residual_vectors = np.array(
        [apply_pivot_correction(p, q, offset) - world_pivot for p, q in zip(positions, normalized_rotations)],
        dtype=float,
    )
    residual_norms = np.linalg.norm(residual_vectors, axis=1)
    metrics = PivotCalibrationMetrics(
        sample_count=sample_count,
        matrix_rank=matrix_rank,
        condition_indicator=condition_indicator,
        residual_rms_m=float(np.sqrt(np.mean(residual_norms**2))),
        residual_max_m=float(np.max(residual_norms)),
    )
    if matrix_rank < 6:
        raise PivotCalibrationError("rank-deficient calibration motion", metrics)
    if max_condition is not None:
        if not np.isfinite(max_condition) or max_condition <= 0.0:
            raise ValueError("max_condition must be a finite positive number or None")
        if condition_indicator > max_condition:
            raise PivotCalibrationError("calibration is badly conditioned", metrics)
    return PivotCalibrationResult(offset, world_pivot, metrics)


# Descriptive aliases keep the later calibration layer independent of the
# internal name chosen for the solver.
fit_pivot_calibration = solve_wrist_pivot
correct_pivot_position = apply_pivot_correction

"""Pure mathematics for teleoperation mapping.

The backend mapper uses the quaternion-relative orientation helper below
for offline orientation characterization.
The WebXR/Three.js and LeRobot quaternion convention used by TeLeRobot is
``[x, y, z, w]``.  Quaternions below use that convention and represent active
rotations of a vector from controller-local coordinates into the tracked
world/reference frame.
"""

from __future__ import annotations

import math
from typing import Sequence

import numpy as np


_VECTOR_TOLERANCE = np.finfo(float).tiny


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


def unwrap_rotation_vector(
    principal: Sequence[float], previous: Sequence[float] | None = None
) -> np.ndarray:
    """Return the rotvec equivalent to ``principal`` nearest ``previous``.

    ``principal`` is a principal rotation vector (|w| <= pi, as returned by
    :func:`quaternion_to_rotation_vector`); the return value represents the
    same rotation but on the continuous (winding-aware) branch closest to
    ``previous`` (the tracked value from the preceding tick), so its
    magnitude may exceed pi after full turns or precision-scale rebases.

    Branch selection: candidates ``w + 2*pi*k*axis`` (``axis`` the unit
    direction of ``principal``) for ``k`` around
    ``round(((previous - w) . axis) / 2*pi)`` are compared by Euclidean
    distance to ``previous`` and the nearest wins; ties keep the central
    (``k_star``) candidate, which deterministically prefers the continuation
    branch near exactly 180 degrees and is immune to principal-axis sign
    flips (the flipped axis just selects the compensating ``k``).  When
    ``|principal|`` is ~0 the axis is undefined, so the previous tracked
    direction is used instead (nearest ``2*pi*k`` multiple along it); when
    both are ~0 the principal value itself is returned.  ``previous=None``
    (no tracked value yet) returns the principal value unchanged.
    """

    w = np.asarray(principal, dtype=float)
    if w.shape != (3,) or not np.all(np.isfinite(w)):
        raise ValueError("principal must be a finite 3-vector")
    if previous is None:
        return w.copy()
    prev = np.asarray(previous, dtype=float)
    if prev.shape != (3,) or not np.all(np.isfinite(prev)):
        raise ValueError("previous must be a finite 3-vector or None")
    two_pi = 2.0 * math.pi
    norm_w = float(np.linalg.norm(w))
    if norm_w <= 1e-12:
        norm_prev = float(np.linalg.norm(prev))
        if norm_prev <= 1e-12:
            return w.copy()
        axis = prev / norm_prev
        k = int(round(norm_prev / two_pi))
        return (two_pi * float(k)) * axis
    axis = w / norm_w
    shift = float(np.dot(prev - w, axis))
    k_star = int(round(shift / two_pi))
    best: np.ndarray | None = None
    best_distance: float | None = None
    for k in (k_star, k_star - 1, k_star + 1):
        candidate = w + (two_pi * float(k)) * axis
        distance = float(np.linalg.norm(candidate - prev))
        if best is None or (best_distance is not None and distance < best_distance):
            best = candidate
            best_distance = distance
    assert best is not None
    return best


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




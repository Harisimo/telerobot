"""Shelved reduced-mode orientation math (B6.3 research preservation).

Experimental only. Do not import this package from production code.

``unwrap_rotation_vector`` and ``relative_backend_rotation_vector_continuous``
were moved here from ``telerobot.controller.teleop_math`` when Reduced Wrist
Orientation was shelved: their only remaining callers are the research
characterization in this package. Generic quaternion/rotvec primitives
(``relative_rotation_vector``, ``map_source_rotation_vector_to_backend``)
stay in production and are imported one-way (experimental -> production).
"""

from __future__ import annotations

from typing import Sequence

import numpy as np

from telerobot.controller.teleop_math import (
    map_source_rotation_vector_to_backend,
    relative_rotation_vector,
)


def _as_vector(value: Sequence[float], *, name: str) -> np.ndarray:
    """Local copy of the production 3-vector validator (kept self-contained)."""
    vector = np.asarray(value, dtype=float)
    if vector.shape != (3,) or not np.all(np.isfinite(vector)):
        raise ValueError(f"{name} must be a finite 3-vector")
    return vector


def unwrap_rotation_vector(
    rotation_vector_rad: Sequence[float],
    previous_rotation_vector_rad: Sequence[float] | None,
) -> np.ndarray:
    """Choose the equivalent ``2π`` branch nearest the previous rotvec.

    Quaternion-to-rotvec conversion is intentionally principal (``|θ| <= π``),
    so a smooth motion through π otherwise appears as a jump from +π to -π.
    Rotvec branches are equivalent along the current rotation axis; selecting
    the nearest such branch preserves temporal continuity without Euler angles.
    """

    current = _as_vector(rotation_vector_rad, name="rotation_vector_rad")
    if previous_rotation_vector_rad is None:
        return current.copy()
    previous = _as_vector(
        previous_rotation_vector_rad, name="previous_rotation_vector_rad"
    )
    magnitude = float(np.linalg.norm(current))
    if magnitude <= 1e-15:
        return current.copy()
    axis = current / magnitude
    branch = int(np.rint(float(np.dot(previous - current, axis) / (2.0 * np.pi))))
    candidates = np.array(
        [current + (branch + delta) * 2.0 * np.pi * axis for delta in (-1, 0, 1)],
        dtype=float,
    )
    return candidates[int(np.argmin(np.linalg.norm(candidates - previous, axis=1)))].copy()


def relative_backend_rotation_vector_continuous(
    reference_xyzw: Sequence[float],
    current_xyzw: Sequence[float],
    previous_source_rotation_vector_rad: Sequence[float] | None,
) -> tuple[np.ndarray, np.ndarray]:
    """Return a temporally unwrapped source rotvec and its backend remap."""

    source = unwrap_rotation_vector(
        relative_rotation_vector(reference_xyzw, current_xyzw),
        previous_source_rotation_vector_rad,
    )
    return source, map_source_rotation_vector_to_backend(source)

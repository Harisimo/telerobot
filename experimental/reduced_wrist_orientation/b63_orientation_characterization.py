"""Offline SO-101 orientation realizability characterization for B6.3.

This is a reproducible research artifact, not a runtime controller.  It loads
the exact packaged SO-101 URDF, computes finite-difference FK/Jacobians, and
uses the production ``SORobotKinematics.inverse_kinematics`` stack at five
representative arm poses.  Each
backend orientation axis is tested with the same small relative target while
the TCP position is held fixed.  The report records position/proximal-joint
motion and IK residuals so a future hardware characterization can replace the
policy without changing the live mapper.

The selected B6.3 policy is deliberately explicit in the report: retain
backend ``wy``/``wz`` and suppress backend ``wx``.  No Euler angles or live
robot I/O are used here.
"""

from __future__ import annotations

import argparse
import json
import math
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from telerobot.controller.kinematics import SORobotKinematics

JOINTS = ("shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll")
TCP_FRAME = "gripper_frame_link"
BACKEND_AXES = ("wx", "wy", "wz")
RETAINED_BACKEND_AXES = ("wy", "wz")
SUPPRESSED_BACKEND_AXES = ("wx",)
REPRESENTATIVE_CONFIGS = {
    "neutral": (0.0, 0.0, 0.0, 0.0, 0.0),
    "forward": (0.0, -0.45, 0.80, -0.35, 0.0),
    "left": (0.65, -0.35, 0.70, 0.40, 0.0),
    "right": (-0.65, -0.35, 0.70, 0.40, 0.0),
    "folded": (0.0, 0.80, -0.90, 0.70, 0.0),
}
ORIENTATION_PROBE_RAD = math.radians(8.0)
FINITE_DIFFERENCE_RAD = 1.0e-5
POLICY_BOUNDS = {
    "retained_gain_min": 0.80,
    "suppressed_gain_max": 0.20,
    "retained_position_residual_mm_max": 15.0,
    "retained_orientation_residual_deg_max": 15.0,
    "retained_proximal_motion_deg_max": 90.0,
    "combined_reduced_position_residual_mm_max": 15.0,
    "combined_reduced_orientation_residual_deg_max": 15.0,
}


def load_joint_limits(urdf_path: Path) -> dict[str, tuple[float, float]]:
    """Read arm joint limits from the exact URDF under test."""

    root = ET.parse(urdf_path).getroot()
    limits: dict[str, tuple[float, float]] = {}
    for joint in root.findall("joint"):
        name = joint.get("name")
        limit = joint.find("limit")
        if name in JOINTS and limit is not None:
            limits[name] = (float(limit.attrib["lower"]), float(limit.attrib["upper"]))
    missing = set(JOINTS) - set(limits)
    if missing:
        raise ValueError(f"URDF is missing limits for: {sorted(missing)}")
    return limits


def _set_pose(kinematics: SORobotKinematics, q: tuple[float, ...] | np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    values = np.asarray(q, dtype=float)
    if values.shape != (5,):
        raise ValueError("q must contain the five arm joints")
    transform = np.asarray(kinematics.forward_kinematics(np.degrees(values)), dtype=float)
    return transform[:3, 3].copy(), transform[:3, :3].copy()


def _matrix_to_rotvec(rotation: np.ndarray) -> np.ndarray:
    """Convert an active 3x3 rotation to a principal rotation vector."""

    cosine = float(np.clip((np.trace(rotation) - 1.0) / 2.0, -1.0, 1.0))
    angle = math.acos(cosine)
    if angle < 1.0e-9:
        return np.array(
            ((rotation[2, 1] - rotation[1, 2]) / 2.0,
             (rotation[0, 2] - rotation[2, 0]) / 2.0,
             (rotation[1, 0] - rotation[0, 1]) / 2.0),
            dtype=float,
        )
    sine = math.sin(angle)
    if abs(sine) > 1.0e-6:
        axis = np.array(
            (rotation[2, 1] - rotation[1, 2],
             rotation[0, 2] - rotation[2, 0],
             rotation[1, 0] - rotation[0, 1]),
            dtype=float,
        ) / (2.0 * sine)
        return axis * angle
    # The probe rotations are small, but this stable diagonal fallback keeps
    # the artifact deterministic for any future near-π offline replay.
    diagonal = np.maximum(np.diag(rotation) + 1.0, 0.0)
    axis = np.sqrt(diagonal / max(float(np.sum(diagonal)), 1.0e-15))
    return axis * angle


def _rotvec_to_matrix(rotation_vector: np.ndarray) -> np.ndarray:
    angle = float(np.linalg.norm(rotation_vector))
    if angle < 1.0e-12:
        return np.eye(3)
    x, y, z = np.asarray(rotation_vector, dtype=float) / angle
    skew = np.array(((0.0, -z, y), (z, 0.0, -x), (-y, x, 0.0)))
    return np.eye(3) + math.sin(angle) * skew + (1.0 - math.cos(angle)) * (skew @ skew)


def fk_and_jacobian(
    kinematics: SORobotKinematics,
    q: tuple[float, ...] | np.ndarray,
    *,
    finite_difference_rad: float = FINITE_DIFFERENCE_RAD,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return TCP position/orientation and a 6x5 numerical FK Jacobian."""

    q = np.asarray(q, dtype=float)
    position, rotation = _set_pose(kinematics, q)
    jacobian = np.empty((6, 5), dtype=float)
    for index in range(5):
        plus = q.copy()
        minus = q.copy()
        plus[index] += finite_difference_rad
        minus[index] -= finite_difference_rad
        plus_position, plus_rotation = _set_pose(kinematics, plus)
        minus_position, minus_rotation = _set_pose(kinematics, minus)
        jacobian[:3, index] = (plus_position - minus_position) / (2.0 * finite_difference_rad)
        plus_relative = rotation.T @ plus_rotation
        minus_relative = rotation.T @ minus_rotation
        jacobian[3:, index] = (
            _matrix_to_rotvec(plus_relative) - _matrix_to_rotvec(minus_relative)
        ) / (2.0 * finite_difference_rad)
    _set_pose(kinematics, q)
    return position, rotation, jacobian


def solve_ik(
    kinematics: SORobotKinematics,
    q_start: tuple[float, ...] | np.ndarray,
    target_position: np.ndarray,
    target_rotation: np.ndarray,
    joint_limits: dict[str, tuple[float, float]],
) -> dict:
    """Replay one bounded damped-least-squares FK/Jacobian/IK solve."""

    q = np.asarray(q_start, dtype=float).copy()
    lower = np.asarray([joint_limits[name][0] for name in JOINTS], dtype=float)
    upper = np.asarray([joint_limits[name][1] for name in JOINTS], dtype=float)
    target_pose = np.eye(4, dtype=float)
    target_pose[:3, :3] = target_rotation
    target_pose[:3, 3] = target_position
    solved_degrees = np.asarray(
        kinematics.inverse_kinematics(
            np.degrees(q),
            target_pose,
            position_weight=1.0,
            orientation_weight=0.01,
        ),
        dtype=float,
    )
    q = np.clip(np.radians(solved_degrees), lower, upper)
    position, rotation, _ = fk_and_jacobian(kinematics, q)
    position_residual_mm = float(np.linalg.norm(target_position - position) * 1000.0)
    orientation_residual_deg = math.degrees(
        float(np.linalg.norm(_matrix_to_rotvec(rotation.T @ target_rotation)))
    )
    return {
        "iterations": 1,
        "position_residual_mm": position_residual_mm,
        "orientation_residual_deg": orientation_residual_deg,
        "proximal_motion_deg": float(np.linalg.norm(np.degrees(q[:3] - np.asarray(q_start)[:3]))),
        "joint_motion_deg": float(np.linalg.norm(np.degrees(q - np.asarray(q_start)))),
        "q_solution_rad": [float(value) for value in q],
    }


def characterize_configuration(
    kinematics: SORobotKinematics,
    name: str,
    q: tuple[float, ...],
    joint_limits: dict[str, tuple[float, float]],
) -> dict:
    position, rotation, jacobian = fk_and_jacobian(kinematics, q)
    _, singular_values, vh = np.linalg.svd(jacobian[:3, :], full_matrices=True)
    rank = int(np.sum(singular_values > 1.0e-8))
    position_nullspace = vh[rank:, :].T
    orientation_in_nullspace = jacobian[3:, :] @ position_nullspace
    projection = orientation_in_nullspace @ np.linalg.pinv(orientation_in_nullspace)
    axes = {}
    for index, axis_name in enumerate(BACKEND_AXES):
        axis = np.zeros(3)
        axis[index] = 1.0
        target_rotation = rotation @ _rotvec_to_matrix(axis * ORIENTATION_PROBE_RAD)
        ik = solve_ik(kinematics, q, position, target_rotation, joint_limits)
        projected = projection @ axis
        axes[axis_name] = {
            "policy": "retained" if axis_name in RETAINED_BACKEND_AXES else "suppressed",
            "nullspace_orientation_gain": float(np.linalg.norm(projected)),
            "nullspace_orientation_residual": float(np.linalg.norm(axis - projected)),
            "ik": ik,
        }
    combined_vector = np.array((ORIENTATION_PROBE_RAD,) * 3, dtype=float)
    full_target_rotation = rotation @ _rotvec_to_matrix(combined_vector)
    reduced_vector = np.array((0.0, ORIENTATION_PROBE_RAD, ORIENTATION_PROBE_RAD), dtype=float)
    reduced_target_rotation = rotation @ _rotvec_to_matrix(reduced_vector)
    combined = {
        "full": solve_ik(kinematics, q, position, full_target_rotation, joint_limits),
        "reduced": solve_ik(kinematics, q, position, reduced_target_rotation, joint_limits),
    }
    return {
        "configuration": name,
        "q_rad": [float(value) for value in q],
        "tcp_position_m": [float(value) for value in position],
        "position_jacobian_rank": rank,
        "position_nullspace_dimension": int(position_nullspace.shape[1]),
        "orientation_nullspace_rank": int(np.linalg.matrix_rank(orientation_in_nullspace)),
        "axes": axes,
        "combined_target": combined,
    }


def characterize(urdf_path: Path) -> dict:
    joint_limits = load_joint_limits(urdf_path)
    # Use the production wrapper and its current LeRobot IK weighting.  The
    # wrapper resolves this same packaged URDF and installs the regularization
    # task used by the live processor.
    from telerobot.controller.kinematics import SORobotKinematics

    kinematics = SORobotKinematics(list(JOINTS))
    configurations = [
        characterize_configuration(kinematics, name, q, joint_limits)
        for name, q in REPRESENTATIVE_CONFIGS.items()
    ]
    retained_ik_records = [
        axis_report["ik"]
        for config in configurations
        for axis_name, axis_report in config["axes"].items()
        if axis_name in RETAINED_BACKEND_AXES
    ]
    combined_reduced_records = [config["combined_target"]["reduced"] for config in configurations]
    retained_gains = [
        config["axes"][axis]["nullspace_orientation_gain"]
        for config in configurations
        for axis in RETAINED_BACKEND_AXES
    ]
    suppressed_gains = [
        config["axes"][axis]["nullspace_orientation_gain"]
        for config in configurations
        for axis in SUPPRESSED_BACKEND_AXES
    ]
    maxima = {
        "retained_position_residual_mm_max": max(record["position_residual_mm"] for record in retained_ik_records),
        "retained_orientation_residual_deg_max": max(record["orientation_residual_deg"] for record in retained_ik_records),
        "retained_proximal_motion_deg_max": max(record["proximal_motion_deg"] for record in retained_ik_records),
        "combined_reduced_position_residual_mm_max": max(
            record["position_residual_mm"] for record in combined_reduced_records
        ),
        "combined_reduced_orientation_residual_deg_max": max(
            record["orientation_residual_deg"] for record in combined_reduced_records
        ),
        "retained_gain_min": min(retained_gains),
        "suppressed_gain_max": max(suppressed_gains),
    }
    policy_acceptance = {
        "retained_axes": list(RETAINED_BACKEND_AXES),
        "suppressed_axes": list(SUPPRESSED_BACKEND_AXES),
        "bounds": dict(POLICY_BOUNDS),
        "maxima": maxima,
        "accepted": (
            maxima["retained_gain_min"] >= POLICY_BOUNDS["retained_gain_min"]
            and maxima["suppressed_gain_max"] <= POLICY_BOUNDS["suppressed_gain_max"]
            and maxima["retained_position_residual_mm_max"] <= POLICY_BOUNDS["retained_position_residual_mm_max"]
            and maxima["retained_orientation_residual_deg_max"] <= POLICY_BOUNDS["retained_orientation_residual_deg_max"]
            and maxima["retained_proximal_motion_deg_max"] <= POLICY_BOUNDS["retained_proximal_motion_deg_max"]
            and maxima["combined_reduced_position_residual_mm_max"]
            <= POLICY_BOUNDS["combined_reduced_position_residual_mm_max"]
            and maxima["combined_reduced_orientation_residual_deg_max"]
            <= POLICY_BOUNDS["combined_reduced_orientation_residual_deg_max"]
        ),
    }
    return {
        "artifact": "B6.3 reduced wrist orientation offline characterization",
        "urdf": str(urdf_path),
        "tcp_frame": TCP_FRAME,
        "joint_order": list(JOINTS),
        "probe_angle_deg": math.degrees(ORIENTATION_PROBE_RAD),
        "retained_backend_axes": list(RETAINED_BACKEND_AXES),
        "suppressed_backend_axes": list(SUPPRESSED_BACKEND_AXES),
        "ik_stack": {
            "solver": "SORobotKinematics.inverse_kinematics",
            "position_weight": 1.0,
            "orientation_weight": 0.01,
            "regularization": 1.0e-3,
        },
        "policy_acceptance": policy_acceptance,
        "configurations": configurations,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--urdf",
        type=Path,
        default=Path(__file__).parents[2] / "src" / "telerobot" / "simulation" / "SO101" / "so101_new_calib.urdf",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = characterize(args.urdf)
    payload = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload)


if __name__ == "__main__":
    main()

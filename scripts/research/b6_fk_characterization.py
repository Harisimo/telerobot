"""Offline SO-101 wrist FK characterization for B6.0 research.

This helper intentionally does not import TeLeRobot runtime code. It loads the
same packaged URDF with placo.RobotWrapper and sweeps the two distal joints at
deterministic valid configurations.
"""

from __future__ import annotations

import argparse
import json
import math
import xml.etree.ElementTree as ET
from pathlib import Path
from statistics import median
from typing import Iterable

import numpy as np
import placo

JOINTS = ("shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll")
WRIST_FLEX = 3
WRIST_ROLL = 4
TCP_FRAME = "gripper_frame_link"
REPRESENTATIVE_CONFIGS = {
    "neutral": (0.0, 0.0, 0.0, 0.0, 0.0),
    "forward_reach": (0.0, -0.45, 0.80, -0.35, 0.0),
    "left_reach": (0.65, -0.35, 0.70, 0.40, 0.0),
    "right_reach": (-0.65, -0.35, 0.70, 0.40, 0.0),
    "folded": (0.0, 0.80, -0.90, 0.70, 0.0),
}
WRIST_FLEX_SWEEP_DEG = (-30, -15, 0, 15, 30)
WRIST_ROLL_SWEEP_DEG = (-90, -60, -30, 0, 30, 60, 90)
URDF_JOINT_LIMITS = {
    "shoulder_pan": (-1.91986, 1.91986),
    "shoulder_lift": (-1.74533, 1.74533),
    "elbow_flex": (-1.69, 1.69),
    "wrist_flex": (-1.65806, 1.65806),
    "wrist_roll": (-2.74385, 2.84121),
}


def load_joint_limits(urdf_path: Path) -> dict[str, tuple[float, float]]:
    """Read revolute limits from the exact URDF used for characterization."""
    root = ET.parse(urdf_path).getroot()
    limits = {}
    for joint in root.findall("joint"):
        name = joint.get("name")
        limit = joint.find("limit")
        if name in JOINTS and limit is not None:
            limits[name] = (float(limit.attrib["lower"]), float(limit.attrib["upper"]))
    missing = set(JOINTS) - set(limits)
    if missing:
        raise ValueError(f"URDF is missing limits for: {sorted(missing)}")
    return limits


def _rotation_angle(a: np.ndarray, b: np.ndarray) -> float:
    relative = a.T @ b
    cosine = float(np.clip((np.trace(relative) - 1.0) / 2.0, -1.0, 1.0))
    return math.acos(cosine)


def _tool_axis_change(a: np.ndarray, b: np.ndarray) -> float:
    dot = float(np.clip(np.dot(a[:, 2], b[:, 2]), -1.0, 1.0))
    return math.acos(dot)


def _pose(robot: placo.RobotWrapper, q: Iterable[float]) -> tuple[np.ndarray, np.ndarray]:
    values = np.asarray(tuple(q), dtype=float)
    full_q = np.asarray(robot.state.q, dtype=float).copy()
    # Placo's URDF wrapper includes a 7-DoF free-flyer prefix and the URDF's
    # sixth revolute joint (gripper). Keep the base and gripper fixed while
    # sweeping the five arm joints under study.
    full_q[-6:-1] = values
    full_q[-1] = 0.0
    robot.state.q = full_q
    robot.update_kinematics()
    transform = np.asarray(robot.get_T_world_frame(TCP_FRAME), dtype=float)
    return transform[:3, 3].copy(), transform[:3, :3].copy()


def _stats(values: Iterable[float], representative: float) -> dict[str, float]:
    values = [float(value) for value in values]
    return {
        "min": min(values),
        "median": median(values),
        "representative": float(representative),
        "max": max(values),
    }


def characterize(
    robot: placo.RobotWrapper,
    base: tuple[float, ...],
    joint_index: int,
    sweep_delta_deg: tuple[float, ...],
    joint_limits: dict[str, tuple[float, float]],
) -> dict:
    joint_name = JOINTS[joint_index]
    lower, upper = joint_limits[joint_name]
    for name, value in zip(JOINTS, base):
        lo, hi = joint_limits[name]
        if not lo <= value <= hi:
            raise ValueError(f"baseline {name}={value} is outside URDF limits [{lo}, {hi}]")
    position0, rotation0 = _pose(robot, base)
    records = []
    for delta_deg in sweep_delta_deg:
        delta_rad = math.radians(delta_deg)
        q = list(base)
        q[joint_index] += delta_rad
        if not lower <= q[joint_index] <= upper:
            raise ValueError(
                f"{joint_name} baseline {base[joint_index]} + delta {delta_deg}° "
                f"gives {q[joint_index]}, outside URDF limits [{lower}, {upper}]"
            )
        position, rotation = _pose(robot, q)
        records.append(
            {
                "joint_delta_deg": delta_deg,
                "joint_delta_rad": delta_rad,
                "joint_rad": q[joint_index],
                "tcp_displacement_mm": float(np.linalg.norm(position - position0) * 1000.0),
                "orientation_change_deg": math.degrees(_rotation_angle(rotation0, rotation)),
                "tool_axis_change_deg": math.degrees(_tool_axis_change(rotation0, rotation)),
            }
        )
    non_zero = [record for record in records if not math.isclose(record["joint_delta_rad"], 0.0)]
    representative = next(record for record in non_zero if record["joint_delta_deg"] == 30)
    return {
        "base_configuration_rad": dict(zip(JOINTS, base)),
        "sweep_joint": joint_name,
        "joint_limits_rad": [lower, upper],
        "sweep_delta_degrees": list(sweep_delta_deg),
        "records": records,
        "summary_excludes_zero_delta": True,
        "representative_sample_delta_deg": 30,
        "summary": {
            "tcp_displacement_mm": _stats(
                (r["tcp_displacement_mm"] for r in non_zero), representative["tcp_displacement_mm"]
            ),
            "orientation_change_deg": _stats(
                (r["orientation_change_deg"] for r in non_zero), representative["orientation_change_deg"]
            ),
            "tool_axis_change_deg": _stats(
                (r["tool_axis_change_deg"] for r in non_zero), representative["tool_axis_change_deg"]
            ),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--urdf", type=Path, default=Path(__file__).parents[2] / "src" / "telerobot" / "simulation" / "SO101" / "so101_new_calib.urdf")
    args = parser.parse_args()
    joint_limits = load_joint_limits(args.urdf)
    robot = placo.RobotWrapper(str(args.urdf))
    report = {
        "urdf": str(args.urdf),
        "tcp_frame": TCP_FRAME,
        "joint_order": JOINTS,
        "joint_limits_rad": joint_limits,
        "sweep_is_relative_to_baseline": True,
        "wrist_flex": [
            characterize(robot, base, WRIST_FLEX, WRIST_FLEX_SWEEP_DEG, joint_limits)
            for base in REPRESENTATIVE_CONFIGS.values()
        ],
        "wrist_roll": [
            characterize(robot, base, WRIST_ROLL, WRIST_ROLL_SWEEP_DEG, joint_limits)
            for base in REPRESENTATIVE_CONFIGS.values()
        ],
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()

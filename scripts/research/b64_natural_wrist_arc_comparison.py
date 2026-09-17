"""Offline fixed-TCP vs Natural Wrist Arc comparison (Sections 10-13).

Research-only artifact: Dummy/offline FK/IK, no hardware, no live pipeline
changes.  Loads the exact packaged SO-101 URDF through the production
``SORobotKinematics`` (placo) stack and replays the production IK call
(``position_weight=1.0, orientation_weight=0.01``) for two Cartesian targets
built from the same orientation command:

- A (Natural Arc OFF / fixed TCP): ``t_des = [R0 @ dR | p0]``.
- B (Natural Arc ON / pivot-centered arc): ``t_des_B = C0 + (R0 @ dR) @ d``
  via the production helper ``teleop_math.natural_wrist_arc_position``,
  where ``C0`` is the single shared wrist pivot from the production FK link
  frames (``get_T_world_frame("wrist_link")`` / ``("gripper_link")``,
  axes ``R @ (0,0,1)``, ``teleop_math.shared_wrist_pivot``) and
  ``d = R0^T (p0 - C0)``.

Pose/IK conventions reuse ``scripts/research/b63_orientation_characterization.py``:
representative configurations (radians, 5 arm joints), the same URDF, and the
same ``SORobotKinematics.inverse_kinematics`` weighting.  Orientation probes
are backend-frame rotvecs -- the same contract the EE reference stage applies
as ``R_ref @ R_delta`` (``target_wx/wy/wz``).  Backend ``wy`` is the
flex-like probe and backend ``wz`` the roll probe: both are B6.3-retained
axes, and ``wz`` is also the thumbstick-roll channel in
``MapVRActionToRobotAction``.  This matches the source->backend remap
``(-ry, -rx, -rz)`` documented by
``teleop_math.map_source_rotation_vector_to_backend`` without re-probing the
suppressed ``wx`` axis here (see b63 for that characterization).

Second pass (converged IK): pass 1 used a single ``inverse_kinematics`` call
per target, which for large Cartesian changes returns a poorly converged
iterate (one QP step from ``q_start``).  Pass 2 adds (a) an ideal-solution
check -- ``q_start`` with only the probed wrist joint(s) rotated, FK-compared
against the rigid single-pivot arc prediction -- and (b) converged solves
obtained by iterating the exact production call from ``q_start`` until
``max|dq| < 1e-6`` rad (cap 200 iterations) plus a one-call stability check.

Caveat: converged-IK results below are an offline fixed-point analysis, while
live behavior is one QP step per tick from a moving seed.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from telerobot.controller.teleop_math import (
    natural_wrist_arc_position,
    shared_wrist_pivot,
)

if TYPE_CHECKING:
    from telerobot.controller.kinematics import SORobotKinematics

# Joint vectors quoted verbatim from b63_orientation_characterization.py
# (radians; shoulder_pan, shoulder_lift, elbow_flex, wrist_flex, wrist_roll).
REPRESENTATIVE_CONFIGS = {
    "neutral": (0.0, 0.0, 0.0, 0.0, 0.0),
    "forward": (0.0, -0.45, 0.80, -0.35, 0.0),
    "left": (0.65, -0.35, 0.70, 0.40, 0.0),
    "right": (-0.65, -0.35, 0.70, 0.40, 0.0),
    "folded": (0.0, 0.80, -0.90, 0.70, 0.0),
}
JOINTS = ("shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll")
PROXIMAL = ("shoulder_pan", "shoulder_lift", "elbow_flex")
WRIST = ("wrist_flex", "wrist_roll")
FLEX_ANGLES_DEG = (-30.0, -20.0, -10.0, -5.0, 5.0, 10.0, 20.0, 30.0)
ROLL_ANGLES_DEG = (-45.0, -20.0, -10.0, 10.0, 20.0, 45.0)
MIXED_MANDATORY_DEG = ((10.0, 20.0), (20.0, 45.0), (-20.0, 45.0))
MIXED_RANDOM_SEED = 64
MIXED_RANDOM_COUNT = 5
# Second-pass converged-IK subset (same poses/probe conventions as pass 1).
PASS2_POSES = ("neutral", "forward", "folded")
PASS2_PROBES: tuple[tuple[str, float, float], ...] = (
    ("flex", -30.0, 0.0), ("flex", -20.0, 0.0),
    ("flex", -10.0, 0.0), ("flex", -5.0, 0.0),
    ("flex", 5.0, 0.0), ("flex", 10.0, 0.0),
    ("flex", 20.0, 0.0), ("flex", 30.0, 0.0),
    ("roll", 0.0, -45.0), ("roll", 0.0, -20.0),
    ("roll", 0.0, 20.0), ("roll", 0.0, 45.0),
    ("mixed", 10.0, 20.0), ("mixed", 20.0, 45.0), ("mixed", -20.0, 45.0),
)
PASS2_IDEAL_POSES = ("neutral", "folded")
PASS2_IDEAL_PROBES: tuple[tuple[str, float, float], ...] = (
    ("flex", -30.0, 0.0), ("flex", -10.0, 0.0),
    ("flex", 10.0, 0.0), ("flex", 30.0, 0.0),
    ("roll", 0.0, -45.0), ("roll", 0.0, -20.0),
    ("roll", 0.0, 20.0), ("roll", 0.0, 45.0),
    ("mixed", 10.0, 20.0), ("mixed", 20.0, 45.0), ("mixed", -20.0, 45.0),
)
CONV_TOL_RAD = 1.0e-6
CONV_MAX_ITERS = 200
# Production IK call verified against the installed LeRobot source
# (site-packages/lerobot/robots/so_follower/robot_kinematic_processor.py,
# lines 341-343): ``self.kinematics.inverse_kinematics(self.q_curr, t_des,
# orientation_weight=self.orientation_weight)`` with the dataclass field
# ``orientation_weight: float = 0.01`` (line 300); ``position_weight`` is not
# passed, so ``RobotKinematics.inverse_kinematics`` (site-packages/lerobot/
# model/kinematics.py, lines 98-103, defaults ``position_weight=1.0``,
# ``orientation_weight=0.01``) applies.  There are no max-iteration/tolerance
# arguments: each call performs a single ``self.solver.solve(True)`` QP step
# (kinematics.py line 132).  The explicit ``position_weight=1.0,
# orientation_weight=0.01`` used here therefore matches production exactly;
# no correction was needed.


def _rotvec_to_matrix(rotvec: np.ndarray) -> np.ndarray:
    angle = float(np.linalg.norm(rotvec))
    if angle < 1.0e-12:
        return np.eye(3)
    x, y, z = np.asarray(rotvec, dtype=float) / angle
    skew = np.array(((0.0, -z, y), (z, 0.0, -x), (-y, x, 0.0)))
    return np.eye(3) + math.sin(angle) * skew + (1.0 - math.cos(angle)) * (skew @ skew)


def _matrix_to_rotvec(rotation: np.ndarray) -> np.ndarray:
    cosine = float(np.clip((np.trace(rotation) - 1.0) / 2.0, -1.0, 1.0))
    angle = math.acos(cosine)
    if angle < 1.0e-9:
        return np.array(
            (
                (rotation[2, 1] - rotation[1, 2]) / 2.0,
                (rotation[0, 2] - rotation[2, 0]) / 2.0,
                (rotation[1, 0] - rotation[0, 1]) / 2.0,
            ),
            dtype=float,
        )
    sine = math.sin(angle)
    if abs(sine) > 1.0e-6:
        axis = np.array(
            (
                rotation[2, 1] - rotation[1, 2],
                rotation[0, 2] - rotation[2, 0],
                rotation[1, 0] - rotation[0, 1],
            ),
            dtype=float,
        ) / (2.0 * sine)
        return axis * angle
    diagonal = np.maximum(np.diag(rotation) + 1.0, 0.0)
    axis = np.sqrt(diagonal / max(float(np.sum(diagonal)), 1.0e-15))
    return axis * angle


def _fk_tcp(kinematics: SORobotKinematics, q_rad: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """FK TCP position/rotation at q (radians, 5 arm joints)."""
    transform = np.asarray(kinematics.forward_kinematics(np.degrees(q_rad)), dtype=float)
    return transform[:3, 3].copy(), transform[:3, :3].copy()


def _shared_pivot_at(kinematics: SORobotKinematics, q_rad: np.ndarray) -> tuple[np.ndarray, float]:
    """Shared wrist pivot (metres) + axis gap at q via production FK frames."""
    _fk_tcp(kinematics, q_rad)  # set placo joint state before reading link frames
    robot = getattr(kinematics, "robot")
    flex = np.asarray(robot.get_T_world_frame("wrist_link"), dtype=float)
    roll = np.asarray(robot.get_T_world_frame("gripper_link"), dtype=float)
    flex_axis = flex[:3, :3] @ np.array((0.0, 0.0, 1.0))
    roll_axis = roll[:3, :3] @ np.array((0.0, 0.0, 1.0))
    return shared_wrist_pivot(flex[:3, 3], flex_axis, roll[:3, 3], roll_axis)


def _solve_production_ik(
    kinematics: SORobotKinematics,
    q_start_rad: np.ndarray,
    target_position: np.ndarray,
    target_rotation: np.ndarray,
) -> tuple[np.ndarray, bool, str]:
    """Exact production IK call: seed = current joints, weights 1.0 / 0.01."""
    t_des = np.eye(4, dtype=float)
    t_des[:3, :3] = target_rotation
    t_des[:3, 3] = target_position
    try:
        solved_deg = np.asarray(
            kinematics.inverse_kinematics(
                np.degrees(q_start_rad),
                t_des,
                position_weight=1.0,
                orientation_weight=0.01,
            ),
            dtype=float,
        )
    except Exception as exc:  # honest non-convergence signal
        return np.full(5, np.nan), False, f"exception: {type(exc).__name__}: {exc}"
    if solved_deg.shape != (5,) or not np.all(np.isfinite(solved_deg)):
        return np.full(5, np.nan), False, "non-finite solver output"
    return np.radians(solved_deg), True, "ok"


def _evaluate(
    kinematics: SORobotKinematics,
    q_start_rad: np.ndarray,
    target_position: np.ndarray,
    target_rotation: np.ndarray,
    start_pivot: np.ndarray,
    predicted_position: np.ndarray | None,
    limits: dict[str, tuple[float, float]],
) -> dict:
    q_sol, success, note = _solve_production_ik(
        kinematics, q_start_rad, target_position, target_rotation
    )
    deltas_deg = (
        [float("nan")] * 6
        if not success
        else [float(v) for v in np.degrees(q_sol - q_start_rad)] + [0.0]
    )
    if not success:
        return {
            "success": False, "note": note, "deltas_deg": deltas_deg,
            "tcp_disp_mm": float("nan"), "pivot_disp_mm": float("nan"),
            "ori_resid_deg": float("nan"), "pos_resid_mm": float("nan"),
            "mismatch_mm": None, "at_limit": False,
            "q_sol_rad": [float("nan")] * 5,
        }
    p_sol, r_sol = _fk_tcp(kinematics, q_sol)
    p0, _ = _fk_tcp(kinematics, q_start_rad)
    pivot_sol, _ = _shared_pivot_at(kinematics, q_sol)
    pos_resid_mm = float(np.linalg.norm(target_position - p_sol) * 1000.0)
    ori_resid_deg = float(
        math.degrees(np.linalg.norm(_matrix_to_rotvec(r_sol.T @ target_rotation)))
    )
    at_limit = any(
        min(abs(q_sol[i] - lim[0]), abs(q_sol[i] - lim[1])) < math.radians(0.5)
        for i, lim in enumerate([limits[j] for j in JOINTS])
    )
    mismatch = (
        None
        if predicted_position is None
        else float(np.linalg.norm(predicted_position - p_sol) * 1000.0)
    )
    return {
        "success": True, "note": note,
        "deltas_deg": deltas_deg,
        "tcp_disp_mm": float(np.linalg.norm(p_sol - p0) * 1000.0),
        "pivot_disp_mm": float(np.linalg.norm(pivot_sol - start_pivot) * 1000.0),
        "ori_resid_deg": ori_resid_deg,
        "pos_resid_mm": pos_resid_mm,
        "mismatch_mm": mismatch,
        "at_limit": at_limit,
        "q_sol_rad": [float(v) for v in q_sol],
    }


def _latch(
    kinematics: SORobotKinematics, q_start_rad: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, float]:
    p0, r0 = _fk_tcp(kinematics, q_start_rad)
    pivot, gap = _shared_pivot_at(kinematics, q_start_rad)
    d_local = r0.T @ (p0 - pivot)
    return p0, r0, pivot, d_local, gap


def _run_case(
    kinematics: SORobotKinematics,
    pose_name: str,
    q_start_rad: np.ndarray,
    backend_rotvec: tuple[float, float, float],
    limits: dict[str, tuple[float, float]],
) -> dict:
    p0, r0, pivot0, d_local, gap = _latch(kinematics, q_start_rad)
    rotvec = np.asarray(backend_rotvec, dtype=float)
    delta = _rotvec_to_matrix(rotvec)
    r_target = r0 @ delta
    # A: fixed TCP.  B: production pivot-centered arc target (same helper as
    # the live EE reference stage, translation delta zero here).
    t_b, _ = natural_wrist_arc_position(r0, tuple(float(v) for v in rotvec), pivot0, d_local)
    res_a = _evaluate(kinematics, q_start_rad, p0, r_target, pivot0, None, limits)
    res_b = _evaluate(kinematics, q_start_rad, t_b, r_target, pivot0, t_b, limits)
    return {
        "pose": pose_name,
        "q_start_rad": [float(v) for v in q_start_rad],
        "backend_rotvec_rad": [float(v) for v in rotvec],
        "pivot0_m": [float(v) for v in pivot0],
        "axis_gap_m": float(gap),
        "d_local_m": [float(v) for v in d_local],
        "predicted_arc_disp_mm": float(np.linalg.norm(t_b - p0) * 1000.0),
        "A": res_a,
        "B": res_b,
    }


def _proximal_norm(deltas_deg: list[float]) -> float:
    return float(np.linalg.norm(deltas_deg[:3]))


def _wrist_norm(deltas_deg: list[float]) -> float:
    return float(np.linalg.norm(deltas_deg[3:5]))


def _fmt_case(case: dict) -> str:
    rv = case["backend_rotvec_rad"]
    a, b = case["A"], case["B"]
    cmd = f"({math.degrees(rv[0]):+.1f},{math.degrees(rv[1]):+.1f},{math.degrees(rv[2]):+.1f})"
    lines = [
        f"  [{case['pose']:>7s} cmd{cmd}deg pred_arc={case['predicted_arc_disp_mm']:6.2f}mm gap={case['axis_gap_m']:.2e}m]"
    ]
    for tag, r in (("A_fix", a), ("B_arc", b)):
        if not r["success"]:
            lines.append(f"    {tag}: IK FAILED ({r['note']})")
            continue
        d = r["deltas_deg"]
        lines.append(
            f"    {tag}: dPan={d[0]:+7.2f} dLift={d[1]:+7.2f} dElb={d[2]:+7.2f} "
            f"dWfl={d[3]:+7.2f} dWro={d[4]:+7.2f} dGrp={d[5]:+5.2f} | "
            f"prox={_proximal_norm(d):6.2f} wrist={_wrist_norm(d):6.2f} | "
            f"tcp={r['tcp_disp_mm']:7.2f}mm piv={r['pivot_disp_mm']:7.2f}mm "
            f"ori={r['ori_resid_deg']:6.2f}deg pres={r['pos_resid_mm']:7.2f}mm"
            + (f" mismatch={r['mismatch_mm']:6.2f}mm" if r["mismatch_mm"] is not None else "")
            + (" AT_LIMIT" if r["at_limit"] else "")
        )
    return "\n".join(lines)


def _summarize(cases: list[dict]) -> dict:
    ok_a = [c for c in cases if c["A"]["success"]]
    ok_b = [c for c in cases if c["B"]["success"]]
    piv_a = [c["A"]["pivot_disp_mm"] for c in ok_a]
    piv_b = [c["B"]["pivot_disp_mm"] for c in ok_b]
    prox_a = [_proximal_norm(c["A"]["deltas_deg"]) for c in ok_a]
    prox_b = [_proximal_norm(c["B"]["deltas_deg"]) for c in ok_b]
    wrist_a = [_wrist_norm(c["A"]["deltas_deg"]) for c in ok_a]
    wrist_b = [_wrist_norm(c["B"]["deltas_deg"]) for c in ok_b]
    ori_a = [c["A"]["ori_resid_deg"] for c in ok_a]
    ori_b = [c["B"]["ori_resid_deg"] for c in ok_b]
    mm = [c["B"]["mismatch_mm"] for c in ok_b if c["B"]["mismatch_mm"] is not None]

    def stats(values: list[float]) -> dict:
        return (
            {"n": 0}
            if not values
            else {
                "n": len(values), "mean": float(np.mean(values)),
                "max": float(np.max(values)), "min": float(np.min(values)),
            }
        )

    return {
        "n_cases": len(cases),
        "n_ok_A": len(ok_a), "n_ok_B": len(ok_b),
        "pivot_disp_mm": {"A": stats(piv_a), "B": stats(piv_b)},
        "proximal_motion_deg": {"A": stats(prox_a), "B": stats(prox_b)},
        "wrist_motion_deg": {"A": stats(wrist_a), "B": stats(wrist_b)},
        "ori_resid_deg": {"A": stats(ori_a), "B": stats(ori_b)},
        "B_mismatch_mm": stats(mm),
        "B_mismatch_max_mm": float(max(mm)) if mm else float("nan"),
    }


def _weighted_objective(
    position_err_m: float, orientation_err_rad: float,
    position_weight: float = 1.0, orientation_weight: float = 0.01,
) -> float:
    """Task-level weighted IK objective (placo internal 1e-3 regularization excluded)."""

    return position_weight * position_err_m**2 + orientation_weight * orientation_err_rad**2


def _solve_converged(
    kinematics: SORobotKinematics,
    q_start_rad: np.ndarray,
    target_position: np.ndarray,
    target_rotation: np.ndarray,
    *,
    tol_rad: float = CONV_TOL_RAD,
    max_iters: int = CONV_MAX_ITERS,
) -> tuple[np.ndarray, bool, str, int, float]:
    """Iterate the exact production IK call from q_start until still.

    Each iteration is one unmodified ``inverse_kinematics`` call (single QP
    step, production weights) seeded with the previous iterate.  Stops when
    ``max|dq| < tol_rad``.  Returns (q_sol, success, note, iterations,
    stability_step_rad), where the stability step is one further production
    call issued from the converged point.
    """

    q_seed = np.asarray(q_start_rad, dtype=float).copy()
    iters = 0
    for iters in range(1, max_iters + 1):
        q_new, success, note = _solve_production_ik(
            kinematics, q_seed, target_position, target_rotation
        )
        if not success:
            return q_new, False, note, iters, float("nan")
        if float(np.max(np.abs(q_new - q_seed))) < tol_rad:
            q_seed = q_new
            break
        q_seed = q_new
    else:
        return q_seed, False, f"no convergence in {max_iters} iterations", iters, float("nan")
    q_extra, success, note = _solve_production_ik(
        kinematics, q_seed, target_position, target_rotation
    )
    if not success:
        return q_seed, False, note, iters, float("nan")
    return q_seed, True, "ok", iters, float(np.max(np.abs(q_extra - q_seed)))


def _metrics_for_solution(
    kinematics: SORobotKinematics,
    q_start_rad: np.ndarray,
    q_sol_rad: np.ndarray,
    target_position: np.ndarray,
    target_rotation: np.ndarray,
    start_pivot: np.ndarray,
    predicted_position: np.ndarray | None,
    limits: dict[str, tuple[float, float]],
) -> dict:
    p_sol, r_sol = _fk_tcp(kinematics, q_sol_rad)
    p0, _ = _fk_tcp(kinematics, q_start_rad)
    pivot_sol, _ = _shared_pivot_at(kinematics, q_sol_rad)
    pos_err_m = float(np.linalg.norm(target_position - p_sol))
    ori_err_rad = float(np.linalg.norm(_matrix_to_rotvec(r_sol.T @ target_rotation)))
    at_limit = any(
        min(abs(q_sol_rad[i] - lim[0]), abs(q_sol_rad[i] - lim[1])) < math.radians(0.5)
        for i, lim in enumerate([limits[j] for j in JOINTS])
    )
    return {
        "success": True, "note": "ok",
        "deltas_deg": [float(v) for v in np.degrees(q_sol_rad - q_start_rad)] + [0.0],
        "tcp_disp_mm": float(np.linalg.norm(p_sol - p0) * 1000.0),
        "pivot_disp_mm": float(np.linalg.norm(pivot_sol - start_pivot) * 1000.0),
        "ori_resid_deg": float(math.degrees(ori_err_rad)),
        "pos_resid_mm": pos_err_m * 1000.0,
        "mismatch_mm": (
            None if predicted_position is None
            else float(np.linalg.norm(predicted_position - p_sol) * 1000.0)
        ),
        "objective": _weighted_objective(pos_err_m, ori_err_rad),
        "at_limit": at_limit,
        "q_sol_rad": [float(v) for v in q_sol_rad],
    }


def _run_ideal_case(
    kinematics: SORobotKinematics,
    pose_name: str,
    q_start_rad: np.ndarray,
    kind: str,
    flex_deg: float,
    roll_deg: float,
) -> dict:
    """FK of the wrist-does-the-work construction vs the rigid arc prediction."""

    q_ideal = np.asarray(q_start_rad, dtype=float).copy()
    if kind in ("flex", "mixed"):
        q_ideal[3] += math.radians(flex_deg)
    if kind in ("roll", "mixed"):
        # Sign from FK evidence, not assumption: every converged B roll solve
        # reproduces its probe exactly with dWro == -probe and all else 0.00,
        # and pass-1 single-shot A agrees (dWro ~= -probe).  A backend +wz
        # rotation is therefore produced by a negative wrist_roll joint
        # motion at these poses.
        q_ideal[4] -= math.radians(roll_deg)
    p0, r0, pivot0, d_local, gap = _latch(kinematics, q_start_rad)
    rotvec = np.array((0.0, math.radians(flex_deg), math.radians(roll_deg)))
    r_target = r0 @ _rotvec_to_matrix(rotvec)
    t_pred, _ = natural_wrist_arc_position(
        r0, (0.0, math.radians(flex_deg), math.radians(roll_deg)), pivot0, d_local
    )
    p_ideal, r_ideal = _fk_tcp(kinematics, q_ideal)
    pivot_ideal, _ = _shared_pivot_at(kinematics, q_ideal)
    return {
        "pose": pose_name, "kind": kind,
        "flex_deg": flex_deg, "roll_deg": roll_deg,
        "q_ideal_rad": [float(v) for v in q_ideal],
        "tcp_vs_pred_mm": float(np.linalg.norm(p_ideal - t_pred) * 1000.0),
        "ori_vs_target_deg": float(
            math.degrees(np.linalg.norm(_matrix_to_rotvec(r_ideal.T @ r_target)))
        ),
        "pivot_disp_mm": float(np.linalg.norm(pivot_ideal - pivot0) * 1000.0),
        "predicted_arc_disp_mm": float(np.linalg.norm(t_pred - p0) * 1000.0),
        "achieved_tcp_disp_mm": float(np.linalg.norm(p_ideal - p0) * 1000.0),
    }


def _run_converged_case(
    kinematics: SORobotKinematics,
    pose_name: str,
    q_start_rad: np.ndarray,
    kind: str,
    flex_deg: float,
    roll_deg: float,
    limits: dict[str, tuple[float, float]],
) -> dict:
    p0, r0, pivot0, d_local, gap = _latch(kinematics, q_start_rad)
    rotvec = (0.0, math.radians(flex_deg), math.radians(roll_deg))
    r_target = r0 @ _rotvec_to_matrix(np.asarray(rotvec))
    t_b, _ = natural_wrist_arc_position(r0, rotvec, pivot0, d_local)
    out: dict = {
        "pose": pose_name, "kind": kind,
        "flex_deg": flex_deg, "roll_deg": roll_deg,
        "backend_rotvec_rad": [0.0, math.radians(flex_deg), math.radians(roll_deg)],
        "predicted_arc_disp_mm": float(np.linalg.norm(t_b - p0) * 1000.0),
        "axis_gap_m": float(gap),
    }
    for tag, target_pos, predicted in (("A", p0, None), ("B", t_b, t_b)):
        q_sol, success, note, iters, stable = _solve_converged(
            kinematics, q_start_rad, target_pos, r_target
        )
        if not success:
            out[tag] = {"success": False, "note": note, "iterations": iters,
                        "deltas_deg": [float("nan")] * 6}
            continue
        metrics = _metrics_for_solution(
            kinematics, q_start_rad, q_sol, target_pos, r_target,
            pivot0, predicted, limits,
        )
        metrics["iterations"] = iters
        metrics["stability_step_rad"] = stable
        out[tag] = metrics
    return out


def _fmt_ideal(case: dict) -> str:
    return (
        f"  [{case['pose']:>7s} {case['kind']:>5s} flex={case['flex_deg']:+6.2f} "
        f"roll={case['roll_deg']:+6.2f} pred_arc={case['predicted_arc_disp_mm']:6.2f}mm] "
        f"tcp_vs_pred={case['tcp_vs_pred_mm']:7.3f}mm "
        f"ori_vs_target={case['ori_vs_target_deg']:7.3f}deg "
        f"piv_disp={case['pivot_disp_mm']:7.3f}mm "
        f"(achieved_tcp={case['achieved_tcp_disp_mm']:6.2f}mm)"
    )


def _fmt_conv(case: dict) -> str:
    cmd = f"({case['kind']} f={case['flex_deg']:+.1f}/r={case['roll_deg']:+.1f})"
    lines = [
        f"  [{case['pose']:>7s} {cmd} pred_arc={case['predicted_arc_disp_mm']:6.2f}mm]"
    ]
    for tag in ("A", "B"):
        r = case[tag]
        if not r["success"]:
            lines.append(f"    {tag}: FAILED ({r['note']}) iters={r['iterations']}")
            continue
        d = r["deltas_deg"]
        lines.append(
            f"    {tag}: dPan={d[0]:+7.2f} dLift={d[1]:+7.2f} dElb={d[2]:+7.2f} "
            f"dWfl={d[3]:+7.2f} dWro={d[4]:+7.2f} dGrp={d[5]:+5.2f} | "
            f"prox={_proximal_norm(d):6.2f} wrist={_wrist_norm(d):6.2f} | "
            f"tcp={r['tcp_disp_mm']:7.2f}mm piv={r['pivot_disp_mm']:7.2f}mm "
            f"ori={r['ori_resid_deg']:6.3f}deg pres={r['pos_resid_mm']:7.3f}mm"
            + (f" mismatch={r['mismatch_mm']:6.3f}mm" if r["mismatch_mm"] is not None else "")
            + f" J={r['objective']:.3e} it={r['iterations']}"
            f" stab={r['stability_step_rad']:.1e}rad"
            + (" AT_LIMIT" if r["at_limit"] else "")
        )
    return "\n".join(lines)


def _summarize_conv(cases: list[dict]) -> dict:
    summary: dict = {"n_cases": len(cases)}
    for tag in ("A", "B"):
        ok = [c[tag] for c in cases if c[tag].get("success")]
        summary[tag] = {
            "n_ok": len(ok),
            "pivot_disp_mm": {
                "mean": float(np.mean([r["pivot_disp_mm"] for r in ok])),
                "max": float(np.max([r["pivot_disp_mm"] for r in ok])),
            },
            "proximal_deg": {
                "mean": float(np.mean([_proximal_norm(r["deltas_deg"]) for r in ok])),
                "max": float(np.max([_proximal_norm(r["deltas_deg"]) for r in ok])),
            },
            "wrist_deg": {
                "mean": float(np.mean([_wrist_norm(r["deltas_deg"]) for r in ok])),
                "max": float(np.max([_wrist_norm(r["deltas_deg"]) for r in ok])),
            },
            "ori_resid_deg": {
                "mean": float(np.mean([r["ori_resid_deg"] for r in ok])),
                "max": float(np.max([r["ori_resid_deg"] for r in ok])),
            },
            "pos_resid_mm": {
                "mean": float(np.mean([r["pos_resid_mm"] for r in ok])),
                "max": float(np.max([r["pos_resid_mm"] for r in ok])),
            },
            "iterations": {
                "mean": float(np.mean([r["iterations"] for r in ok])),
                "max": int(np.max([r["iterations"] for r in ok])),
            },
            "stability_step_rad_max": float(np.max([r["stability_step_rad"] for r in ok])),
        }
    ok_b = [c["B"] for c in cases if c["B"].get("success")]
    summary["B_mismatch_mm"] = {
        "mean": float(np.mean([r["mismatch_mm"] for r in ok_b])),
        "max": float(np.max([r["mismatch_mm"] for r in ok_b])),
    }
    return summary


def _clamp_probe() -> dict:
    """Exercise the production EE safety stage on arc-scale targets.

    The offline A/B comparison below intentionally calls IK directly on the
    unclamped Cartesian targets so the geometry difference is isolated.  This
    probe separately shows the Section 14 code path still governs the arc
    output in the live pipeline: ``EEReferenceAndDelta`` (arc) ->
    ``EEBoundsAndSafety`` (clip + rate-limit, ``raise_on_jump=False``) ->
    ``GripperVelocityToJoint`` -> ``InverseKinematicsEEToJoints``.
    """
    try:
        try:
            from lerobot.robots.so_follower.robot_kinematic_processor import (
                EEBoundsAndSafety,
            )
        except ImportError:
            from lerobot.robots.so100_follower.robot_kinematic_processor import (
                EEBoundsAndSafety,
            )
    except Exception as exc:
        return {"skipped": f"EEBoundsAndSafety import failed: {exc}"}
    safety = EEBoundsAndSafety(
        end_effector_bounds={"min": [-0.2, -0.2, -0.2], "max": [0.2, 0.2, 0.2]},
        max_ee_step_m=0.02,
        raise_on_jump=False,
    )
    small_in = {"ee.x": 0.30, "ee.y": 0.0, "ee.z": 0.10,
                "ee.wx": 0.0, "ee.wy": 0.2, "ee.wz": 0.0, "ee.gripper_vel": 0.0}
    clipped = dict(safety({"action": dict(small_in)})["action"])
    # Rate-limit leg uses production-scale bounds so the box clip does not
    # mask the per-tick step clamp: a 0.20 m jump must come out as 0.02 m.
    rate = EEBoundsAndSafety(
        end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        max_ee_step_m=0.02,
        raise_on_jump=False,
    )
    first = dict(rate({"action": dict(small_in)})["action"])
    jumped_in = dict(small_in)
    jumped_in["ee.x"] = 0.50
    limited = dict(rate({"action": jumped_in})["action"])
    step = float(np.linalg.norm(
        np.array([limited["ee.x"], limited["ee.y"], limited["ee.z"]])
        - np.array([first["ee.x"], first["ee.y"], first["ee.z"]])
    ))
    return {
        "bounds_m": {"min": [-0.2, -0.2, -0.2], "max": [0.2, 0.2, 0.2]},
        "max_ee_step_m": 0.02, "raise_on_jump": False,
        "box_clip_in": [small_in["ee.x"], small_in["ee.y"], small_in["ee.z"]],
        "box_clip_out": [clipped["ee.x"], clipped["ee.y"], clipped["ee.z"]],
        "rate_limit_step_m": step,
        "rate_limit_out": [limited["ee.x"], limited["ee.y"], limited["ee.z"]],
        "orientation_passthrough": [limited["ee.wx"], limited["ee.wy"], limited["ee.wz"]],
    }


def run(include_pass1: bool = True) -> dict:
    import xml.etree.ElementTree as ET

    from telerobot.controller.kinematics import SORobotKinematics

    urdf = Path(__file__).parents[2] / "src" / "telerobot" / "simulation" / "SO101" / "so101_new_calib.urdf"
    limits: dict[str, tuple[float, float]] = {}
    for joint in ET.parse(urdf).getroot().findall("joint"):
        name = joint.get("name")
        limit = joint.find("limit")
        if name in JOINTS and limit is not None:
            limits[name] = (float(limit.attrib["lower"]), float(limit.attrib["upper"]))
    kinematics = SORobotKinematics(list(JOINTS))
    q_starts = {name: np.asarray(q, dtype=float) for name, q in REPRESENTATIVE_CONFIGS.items()}

    report: dict = {
        "artifact": "offline fixed-TCP vs Natural Wrist Arc comparison",
        "urdf": str(urdf),
        "ik": {"solver": "SORobotKinematics.inverse_kinematics",
               "position_weight": 1.0, "orientation_weight": 0.01},
        "joint_order": list(JOINTS) + ["gripper"],
        "poses_rad": {k: list(v) for k, v in REPRESENTATIVE_CONFIGS.items()},
        "probe_convention": "backend rotvec (target_wx/wy/wz); flex=wy, roll=wz; "
                            "source->backend remap (-ry,-rx,-rz); reduced mode keeps wy/wz",
    }
    if include_pass1:
        flex_cases, roll_cases, mixed_cases = [], [], []
        for pose, q in q_starts.items():
            for deg in FLEX_ANGLES_DEG:
                flex_cases.append(_run_case(kinematics, pose, q, (0.0, math.radians(deg), 0.0), limits))
        for pose, q in q_starts.items():
            for deg in ROLL_ANGLES_DEG:
                roll_cases.append(_run_case(kinematics, pose, q, (0.0, 0.0, math.radians(deg)), limits))
        rng = np.random.default_rng(MIXED_RANDOM_SEED)
        extra = [
            (float(f), float(r))
            for f, r in zip(
                rng.uniform(-25.0, 25.0, MIXED_RANDOM_COUNT),
                rng.uniform(-45.0, 45.0, MIXED_RANDOM_COUNT),
            )
        ]
        mixed_cmds = [(f, r) for f, r in MIXED_MANDATORY_DEG] + extra
        for pose, q in q_starts.items():
            for flex_deg, roll_deg in mixed_cmds:
                mixed_cases.append(_run_case(
                    kinematics, pose, q,
                    (0.0, math.radians(flex_deg), math.radians(roll_deg)), limits,
                ))
        report["sweeps"] = {
            "flex_wy": {"cases": flex_cases, "summary": _summarize(flex_cases)},
            "roll_wz": {"cases": roll_cases, "summary": _summarize(roll_cases)},
            "mixed_wy_wz": {
                "mandatory_deg": [list(c) for c in MIXED_MANDATORY_DEG],
                "extra_deg": [[round(f, 2), round(r, 2)] for f, r in extra],
                "seed": MIXED_RANDOM_SEED,
                "cases": mixed_cases, "summary": _summarize(mixed_cases),
            },
        }
        report["ee_clamp_probe"] = _clamp_probe()
    report["limits_rad"] = {k: list(v) for k, v in limits.items()}

    ideal_cases = [
        _run_ideal_case(kinematics, pose, q_starts[pose], kind, f_deg, r_deg)
        for pose in PASS2_IDEAL_POSES
        for kind, f_deg, r_deg in PASS2_IDEAL_PROBES
    ]
    conv_cases = [
        _run_converged_case(kinematics, pose, q_starts[pose], kind, f_deg, r_deg, limits)
        for pose in PASS2_POSES
        for kind, f_deg, r_deg in PASS2_PROBES
    ]
    report["pass2"] = {
        "convergence_rule": (
            f"iterate production inverse_kinematics from q_start until "
            f"max|dq| < {CONV_TOL_RAD} rad (cap {CONV_MAX_ITERS}); "
            "one further call reports stability_step_rad"
        ),
        "ideal_wrist_only": {"cases": ideal_cases},
        "converged": {"cases": conv_cases, "summary": _summarize_conv(conv_cases)},
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--skip-pass1", action="store_true",
                        help="run only pass 2 (pass-1 code is untouched and deterministic)")
    args = parser.parse_args()
    report = run(include_pass1=not args.skip_pass1)
    if "sweeps" in report:
        for title, key in (("SWEEP 1 -- flex-like (backend wy)", "flex_wy"),
                           ("SWEEP 2 -- roll (backend wz)", "roll_wz"),
                           ("SWEEP 3 -- mixed flex+roll (backend wy+wz)", "mixed_wy_wz")):
            print(f"=== {title} ===")
            for case in report["sweeps"][key]["cases"]:
                print(_fmt_case(case))
            print(f"--- summary {key}: "
                  + json.dumps(report["sweeps"][key]["summary"], indent=1))
        print("=== EE-CLAMP PROBE (Section 14) ===")
        print(json.dumps(report["ee_clamp_probe"], indent=1))
        print("=== LIMITS (rad) === " + json.dumps(report["limits_rad"]))
    print("=== PASS 2A -- ideal wrist-only solution vs rigid arc ===")
    for case in report["pass2"]["ideal_wrist_only"]["cases"]:
        print(_fmt_ideal(case))
    print("=== PASS 2B -- converged production IK (A fixed-TCP vs B arc) ===")
    for case in report["pass2"]["converged"]["cases"]:
        print(_fmt_conv(case))
    print("--- summary converged: "
          + json.dumps(report["pass2"]["converged"]["summary"], indent=1))
    if args.output:
        args.output.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

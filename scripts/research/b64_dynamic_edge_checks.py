"""Dynamic coherence + edge-case bug hunt (Parts 8,10,14,15,16,17 + replay observations).

Research-only. NO hardware, no production-code changes. Uses the production
``build_vr_to_arm_processor`` stack closed-loop at 30 Hz (same conventions as
``scripts/research/b64_live_replay_30hz.py``) plus direct ``SORobotKinematics``
geometry checks.

Covers:
  Part 15: pivot/axis geometry across 5 workspace poses.
  Part 16a: rigid single-pivot prediction vs real FK on mixed probes.
  Part 16b: sequential mixed ramps through the live harness (On vs Off).
  Part 17: folded-pose slow ramp branching (On).
  Part 10: translation+rotation dynamic (On).
  Part 8:  smoothing coherence (arc R_target built from the exact EE inputs).
  Part 14: per-hand/per-instance latch isolation.
  Obs A:  static-hold Cartesian wander (On vs Off).
  Obs B:  single-frame orientation shock (On vs Off) + code-path citation.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

RESEARCH_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(RESEARCH_DIR))
import b64_live_replay_30hz as R  # noqa: E402 (reuse production-faithful harness)

from telerobot.controller.teleop_math import (  # noqa: E402
    natural_wrist_arc_position,
    shared_wrist_pivot,
)

MOTORS_6 = R.MOTORS_6
ARM5 = R.ARM5
DT = R.DT
STEP_SIZES = R.STEP_SIZES
EE_BOUNDS = R.EE_BOUNDS
MAX_EE_STEP_M = R.MAX_EE_STEP_M
GRIPPER_SPEED_FACTOR = R.GRIPPER_SPEED_FACTOR
PIVOT_OFFSET = R.PIVOT_OFFSET
PIVOT_HAND = R.PIVOT_HAND

REP_POSES_RAD = {
    "neutral": (0.0, 0.0, 0.0, 0.0, 0.0),
    "forward": (0.0, -0.45, 0.80, -0.35, 0.0),
    "left": (0.65, -0.35, 0.70, 0.40, 0.0),
    "right": (-0.65, -0.35, 0.70, 0.40, 0.0),
    "folded": (0.0, 0.80, -0.90, 0.70, 0.0),
}
JOINTS5 = ("shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll")


def _fk_tcp(kin, q_deg):
    t = np.asarray(kin.forward_kinematics(list(q_deg)), dtype=float)
    return t[:3, 3].copy(), t[:3, :3].copy()


def _pivot_at(kin, q_deg):
    R.shared_pivot_at(kin, q_deg)  # ensure same helper path; returns (pivot, gap)
    return R.shared_pivot_at(kin, q_deg)


def run_closed_loop_qstart(packets, natural_arc, limits, clock, q_start_deg,
                           record_ee_input=False):
    """Closed-loop run like R.run_closed_loop but with explicit q start.

    Returns (result_dict, ee_input_log). ee_input_log holds the exact
    target_x/y/z/wx/wy/wz dict entering the EE stage per frame (when asked).
    """
    holder = {}
    ee_inputs = []

    pipeline, kinematics, counter = R.make_production_pipeline(
        natural_arc, observer=lambda phase, action: holder.__setitem__(
            phase, {k: float(v) for k, v in action.items()
                    if isinstance(k, str) and k.startswith("ee.")}))
    ee_step = pipeline.steps[1]
    if record_ee_input:
        orig_ee_action = ee_step.action

        def rec_ee(action):
            try:
                ee_inputs.append({k: float(action[k]) for k in
                                  ("target_x", "target_y", "target_z",
                                   "target_wx", "target_wy", "target_wz")
                                  if k in action})
            except Exception:
                ee_inputs.append({})
            return orig_ee_action(action)

        ee_step.action = rec_ee  # type: ignore[method-assign]
    q = list(q_start_deg)
    frames = []
    for i, (flex_d, roll_d, trans) in enumerate(packets):
        clock.tick()
        pkt = R.backend_to_packet(flex_d, roll_d, trans)
        obs = {m + ".pos": q[j] for j, m in enumerate(MOTORS_6)}
        holder.clear()
        fk0 = counter["n"]
        out = pipeline((pkt, dict(obs)))
        fk_calls = counter["n"] - fk0
        q_prev = list(q)
        for j, m in enumerate(MOTORS_6):
            raw = float(out.get(m + ".pos", q[j]))
            lo, hi = limits[m]
            q[j] = min(max(raw, lo), hi)
        before = np.array([holder["before"][k] for k in ("ee.x", "ee.y", "ee.z")])
        after = np.array([holder["after"][k] for k in ("ee.x", "ee.y", "ee.z")])
        ori_after = np.array([holder["after"][k] for k in ("ee.wx", "ee.wy", "ee.wz")])
        ori_before = np.array([holder["before"][k] for k in ("ee.wx", "ee.wy", "ee.wz")])
        clip_m = float(np.linalg.norm(after - before))
        counter["suspended"] = True
        try:
            tcp, tcp_rot = R.fk_tcp(kinematics, q)
            pivot, gap = R.shared_pivot_at(kinematics, q)
        finally:
            counter["suspended"] = False
        t_des_rot = R.rotvec_to_matrix(ori_after)
        frames.append({
            "i": i, "flex_cmd": flex_d, "roll_cmd": roll_d,
            "trans_cmd": list(trans),
            "target_before": [float(v) for v in before],
            "target_after": [float(v) for v in after],
            "ori_before": [float(v) for v in ori_before],
            "ori_after": [float(v) for v in ori_after],
            "clip_m": clip_m,
            "q_prev": [float(v) for v in q_prev],
            "q": [float(v) for v in q],
            "dq": [float(q[j] - q_prev[j]) for j in range(5)],
            "tcp": [float(v) for v in tcp],
            "pivot": [float(v) for v in pivot],
            "axis_gap": float(gap),
            "pos_resid_mm": float(np.linalg.norm(after - tcp) * 1000.0),
            "ori_resid_deg": float(R.matrix_to_rotvec_deg(tcp_rot.T @ t_des_rot)),
            "fk_calls": int(fk_calls),
        })
    result = {
        "frames": frames,
        "ref_start": np.asarray(ee_step.reference_ee_pose, dtype=float).tolist(),
        "pivot_latched": (None if ee_step._natural_wrist_pivot_world is None
                          else np.asarray(ee_step._natural_wrist_pivot_world,
                                          dtype=float).tolist()),
        "d_local_latched": (None if ee_step._natural_pivot_to_tcp_local is None
                            else np.asarray(ee_step._natural_pivot_to_tcp_local,
                                            dtype=float).tolist()),
        "relatch_flag": bool(ee_step._natural_relatch_required),
    }
    return result, ee_inputs


def part15_geometry():
    from telerobot.controller.kinematics import SORobotKinematics
    kin = SORobotKinematics(list(JOINTS5))
    rows = []
    wrist_locals = []
    for name, q in REP_POSES_RAD.items():
        q_deg = np.degrees(np.asarray(q, dtype=float))
        p0, r0 = _fk_tcp(kin, q_deg)
        _fk_tcp(kin, q_deg)
        robot = getattr(kin, "robot")
        flex = np.asarray(robot.get_T_world_frame("wrist_link"), dtype=float)
        roll = np.asarray(robot.get_T_world_frame("gripper_link"), dtype=float)
        flex_axis = flex[:3, :3] @ np.array((0.0, 0.0, 1.0))
        roll_axis = roll[:3, :3] @ np.array((0.0, 0.0, 1.0))
        pivot, gap = shared_wrist_pivot(flex[:3, 3], flex_axis, roll[:3, 3], roll_axis)
        d_local = r0.T @ (p0 - pivot)
        recon = pivot + r0 @ d_local
        recon_err_m = float(np.linalg.norm(recon - p0))
        # pivot expressed in the wrist_link frame (should be pose-independent:
        # both are rigidly attached through the wrist chain; only arm pose moves them)
        rw = flex[:3, :3]
        ow = flex[:3, 3]
        piv_wrist = rw.T @ (pivot - ow)
        wrist_locals.append(piv_wrist)
        # side check: signed distance of pivot along each joint axis from origin
        s_flex = float(np.dot(pivot - flex[:3, 3], flex_axis))
        s_roll = float(np.dot(pivot - roll[:3, 3], roll_axis))
        rows.append({
            "pose": name,
            "pivot_m": [float(v) for v in pivot],
            "gap_m": float(gap),
            "d_local_m": [float(v) for v in d_local],
            "recon_err_m": recon_err_m,
            "pivot_in_wrist_link_m": [float(v) for v in piv_wrist],
            "s_flex_m": s_flex,
            "s_roll_m": s_roll,
        })
    wl = np.asarray(wrist_locals)
    spread = float(np.linalg.norm(wl.max(axis=0) - wl.min(axis=0)))
    return {"rows": rows, "pivot_wrist_frame_spread_m": spread,
            "max_gap_m": float(max(r["gap_m"] for r in rows)),
            "max_recon_err_m": float(max(r["recon_err_m"] for r in rows))}


def part16a_ideal():
    from telerobot.controller.kinematics import SORobotKinematics
    kin = SORobotKinematics(list(JOINTS5))
    mags = [(10.0, 20.0), (20.0, 45.0), (30.0, 60.0)]
    combos = []
    for fmag, rmag in mags:
        for sf, sr in ((1, 1), (1, -1), (-1, 1), (-1, -1)):
            combos.append((sf * fmag, sr * rmag))
    rows = []
    for pose in ("neutral", "forward", "folded"):
        q_start = np.asarray(REP_POSES_RAD[pose], dtype=float)
        q_deg0 = np.degrees(q_start)
        p0, r0 = _fk_tcp(kin, q_deg0)
        _fk_tcp(kin, q_deg0)
        robot = getattr(kin, "robot")
        flex = np.asarray(robot.get_T_world_frame("wrist_link"), dtype=float)
        roll = np.asarray(robot.get_T_world_frame("gripper_link"), dtype=float)
        pivot0, gap = shared_wrist_pivot(flex[:3, 3], flex[:3, :3] @ np.array((0, 0, 1.0)),
                                         roll[:3, 3], roll[:3, :3] @ np.array((0, 0, 1.0)))
        d_local = r0.T @ (p0 - pivot0)
        for f_deg, r_deg in combos:
            rotvec = (0.0, math.radians(f_deg), math.radians(r_deg))
            t_pred, r_target = natural_wrist_arc_position(r0, rotvec, pivot0, d_local)
            q_ideal = q_start.copy()
            q_ideal[3] += math.radians(f_deg)
            q_ideal[4] -= math.radians(r_deg)  # FK-evidenced sign (see comparison script)
            p_ideal, r_ideal = _fk_tcp(kin, np.degrees(q_ideal))
            # Rotation-order-isolated pivot check: re-anchor the rigid
            # prediction on the ACTUAL FK orientation at q_ideal, so any
            # simultaneous-rotvec vs sequential-joint composition difference
            # cannot masquerade as a pivot-geometry error.
            t_reanchored = pivot0 + r_ideal @ d_local
            ori_err_deg = float(R.matrix_to_rotvec_deg(r_ideal.T @ r_target))
            rows.append({
                "pose": pose, "flex_deg": f_deg, "roll_deg": r_deg,
                "mismatch_mm": float(np.linalg.norm(p_ideal - t_pred) * 1000.0),
                "pivot_only_mismatch_mm": float(
                    np.linalg.norm(p_ideal - t_reanchored) * 1000.0),
                "ori_vs_target_deg": ori_err_deg,
                "pred_arc_disp_mm": float(np.linalg.norm(t_pred - p0) * 1000.0),
            })
    return {"rows": rows,
            "max_mismatch_mm": float(max(r["mismatch_mm"] for r in rows)),
            "max_pivot_only_mismatch_mm": float(
                max(r["pivot_only_mismatch_mm"] for r in rows))}


def _pack_ramp(f0, f1, r0, r1, step=1.5, trans=None):
    n = max(1, int(math.ceil(max(abs(f1 - f0), abs(r1 - r0)) / step)))
    flex = [f0 + (f1 - f0) * k / n for k in range(n + 1)]
    roll = [r0 + (r1 - r0) * k / n for k in range(n + 1)]
    if trans is None:
        tr = [(0.0, 0.0, 0.0)] * len(flex)
    else:
        tr = trans
    return list(zip(flex, roll, tr))


def part16b_sequential(limits, clock):
    q_forward = [0.0, math.degrees(-0.45), math.degrees(0.80),
                 math.degrees(-0.35), 0.0, 0.0]
    probes = [(20.0, 45.0), (-20.0, 45.0), (30.0, 60.0)]
    out = {}
    for f, r in probes:
        pkts = _pack_ramp(0.0, f, 0.0, r, step=1.5)
        ent = {}
        for mode in ("off", "on"):
            run, _ = run_closed_loop_qstart(pkts, natural_arc=(mode == "on"),
                                            limits=limits, clock=clock,
                                            q_start_deg=q_forward)
            fr = run["frames"]
            dq = np.array([x["dq"] for x in fr])
            prox = float(np.linalg.norm(np.abs(dq[:, :3]).mean(axis=0)))
            wrist = float(np.linalg.norm(np.abs(dq[:, 3:5]).mean(axis=0)))
            piv = np.array([x["pivot"] for x in fr])
            piv_disp = float(np.linalg.norm(piv[-1] - piv[0]) * 1000.0)
            tcp = np.array([x["tcp"] for x in fr])
            ent[mode] = {
                "prox_mean_norm_deg": prox, "wrist_mean_norm_deg": wrist,
                "pivot_disp_mm": piv_disp,
                "tcp_disp_mm": float(np.linalg.norm(tcp[-1] - tcp[0]) * 1000.0),
                "max_pos_resid_mm": float(max(x["pos_resid_mm"] for x in fr)),
                "max_ori_resid_deg": float(max(x["ori_resid_deg"] for x in fr)),
                "max_tcp_step_mm": float((np.linalg.norm(np.diff(tcp, axis=0),
                                                         axis=1) * 1000.0).max()),
                "pivot_latched": run["pivot_latched"],
            }
        out[f"flex{f:+.0f}_roll{r:+.0f}"] = ent
    return out


def part17_folded(limits, clock):
    q_folded = [float(v) for v in np.degrees(np.asarray(REP_POSES_RAD["folded"]))] + [0.0]
    # slow ramp 0 -> -30 -> 0 at 0.75 deg/frame (within 0.5-1 spec)
    down = _pack_ramp(0.0, -30.0, 0.0, 0.0, step=0.75)
    up = _pack_ramp(-30.0, 0.0, 0.0, 0.0, step=0.75)[1:]
    pkts = down + up
    run, _ = run_closed_loop_qstart(pkts, natural_arc=True, limits=limits,
                                    clock=clock, q_start_deg=q_folded)
    fr = run["frames"]
    dq = np.array([x["dq"] for x in fr])
    names = ["pan", "lift", "elb", "wfl", "wro"]
    per_joint_max = {names[j]: float(np.abs(dq[:, j]).max()) for j in range(5)}
    per_joint_cum = {names[j]: float(dq[:, j].sum()) for j in range(5)}
    # discontinuity: frame step norm outlier vs rolling median
    step_norm = np.linalg.norm(dq, axis=1)
    med = float(np.median(step_norm))
    outliers = [(int(i), float(v)) for i, v in enumerate(step_norm)
                if v > max(3.0 * med, 2.0)]
    # branch entry: first frame where |cumulative elbow| > 5 deg
    cum_elb = np.cumsum(dq[:, 2])
    entry = next((int(i) for i, v in enumerate(cum_elb) if abs(v) > 5.0), None)
    ret_err = float(np.linalg.norm(np.array(fr[-1]["q"][:5]) - np.array(fr[0]["q"][:5])))
    # start-pose dependence: nearby folded variant (+3 deg elbow offset)
    q_folded2 = list(q_folded)
    q_folded2[2] += 3.0
    run2, _ = run_closed_loop_qstart(pkts, natural_arc=True, limits=limits,
                                     clock=clock, q_start_deg=q_folded2)
    dq2 = np.array([x["dq"] for x in run2["frames"]])
    step2 = np.linalg.norm(dq2, axis=1)
    return {
        "n_frames": len(fr),
        "per_joint_max_step_deg": per_joint_max,
        "per_joint_cumulative_deg": per_joint_cum,
        "step_norm_median_deg": med,
        "step_norm_max_deg": float(step_norm.max()),
        "outlier_frames": outliers,
        "branch_entry_index": entry,
        "return_error_deg": ret_err,
        "variant_max_step_deg": float(step2.max()),
        "variant_cum_elbow_deg": float(dq2[:, 2].sum()),
        "elbow_trace_deg": [float(v) for v in dq[:, 2]],
        "wrist_flex_trace_deg": [float(v) for v in dq[:, 3]],
    }


def part10_translation_rotation(limits, clock):
    q0 = [0.0, math.degrees(-0.45), math.degrees(0.80), math.degrees(-0.35), 0.0, 0.0]
    n = 60
    # (i) pure translation: 0 -> 0.16 mapper units x (= 80 mm robot)
    tr = [(0.16 * k / (n - 1), 0.0, 0.0) for k in range(n)]
    pkts_t = [(0.0, 0.0, t) for t in tr]
    # (ii) pure rotation: flex 0 -> 20 deg
    pkts_r = _pack_ramp(0.0, 20.0, 0.0, 0.0, step=1.5)
    while len(pkts_r) < n:
        pkts_r = pkts_r + [pkts_r[-1]]
    pkts_r = pkts_r[:n]
    # (iii) both
    fseq = np.interp(range(n), [0, n - 1], [0, 20]).tolist()
    pkts_b = [(float(fseq[k]), 0.0, tr[k]) for k in range(n)]
    res = {}
    for tag, pkts in (("pure_translation", pkts_t), ("pure_rotation", pkts_r),
                      ("both", pkts_b)):
        run, _ = run_closed_loop_qstart(pkts, natural_arc=True, limits=limits,
                                        clock=clock, q_start_deg=q0)
        fr = run["frames"]
        piv = np.array([x["pivot"] for x in fr])
        dpiv = (piv[-1] - piv[0]) * 1000.0
        # commanded robot translation = mapper units * step size (0.5 m/unit) on x
        t0, t1 = np.array(pkts[0][2]) * 0.5 * 1000.0, np.array(pkts[-1][2]) * 0.5 * 1000.0
        # mapper remap: source tx -> backend? translation waypoints are mapper
        # target units on the backend x channel (see replay docstring); the
        # commanded robot delta is units*step on that channel. Report raw.
        cmd = (t1 - t0)
        ori_res = float(max(x["ori_resid_deg"] for x in fr))
        pos_res = float(max(x["pos_resid_mm"] for x in fr))
        # cross-coupling: rotation-only pivot motion; translation-only ori motion
        dq = np.array([x["dq"] for x in fr])
        res[tag] = {
            "pivot_disp_mm": [float(v) for v in dpiv],
            "pivot_disp_norm_mm": float(np.linalg.norm(dpiv)),
            "commanded_units_delta": [float(v) for v in (np.array(pkts[-1][2]) - np.array(pkts[0][2]))],
            "commanded_robot_mm_x": float(cmd[0]),
            "max_ori_resid_deg": ori_res,
            "max_pos_resid_mm": pos_res,
            "mean_wrist_dq_deg": float(np.abs(dq[:, 3:5]).mean()),
            "mean_prox_dq_deg": float(np.abs(dq[:, :3]).mean()),
            "tcp_disp_mm": float(np.linalg.norm(np.array(fr[-1]["tcp"]) - np.array(fr[0]["tcp"])) * 1000.0),
        }
    return res


def part8_smoothing(limits, clock):
    q0 = [0.0, math.degrees(-0.45), math.degrees(0.80), math.degrees(-0.35), 0.0, 0.0]
    pkts = _pack_ramp(0.0, 30.0, 0.0, 0.0, step=2.0)  # fast-ish
    run, ee_inputs = run_closed_loop_qstart(pkts, natural_arc=True, limits=limits,
                                            clock=clock, q_start_deg=q0,
                                            record_ee_input=True)
    fr = run["frames"]
    ref0 = np.asarray(run["ref_start"], dtype=float)
    r_ref = ref0[:3, :3]
    p_ref = ref0[:3, 3]
    piv = np.asarray(run["pivot_latched"], dtype=float)
    dloc = np.asarray(run["d_local_latched"], dtype=float)
    mism = []
    for k, (frm, ein) in enumerate(zip(fr, ee_inputs)):
        wx, wy, wz = ein["target_wx"], ein["target_wy"], ein["target_wz"]
        tx, ty, tz = ein["target_x"], ein["target_y"], ein["target_z"]
        # arc recomputation from the EXACT same inputs
        d_trans = np.array([tx * STEP_SIZES["x"], ty * STEP_SIZES["y"],
                            tz * STEP_SIZES["z"]])
        t_arc, r_arc = natural_wrist_arc_position(r_ref, (wx, wy, wz), piv, dloc,
                                                  translation_delta_world_m=d_trans)
        # downstream orientation = holder before ee.w* (post-EE-reference, pre-safety)
        r_down = R.rotvec_to_matrix(np.array(frm["ori_before"]))
        ori_diff = float(R.matrix_to_rotvec_deg(r_arc.T @ r_down))
        # downstream position before safety should equal t_arc (arc output),
        # up to the base-class reference bookkeeping (same-frame exactness)
        pos_diff_mm = float(np.linalg.norm(
            np.array(frm["target_before"]) - t_arc) * 1000.0)
        if ori_diff > 1e-6 or pos_diff_mm > 1e-6:
            mism.append({"frame": k, "ori_diff_deg": ori_diff,
                         "pos_diff_mm": pos_diff_mm})
    return {"n_frames": len(fr), "mismatched_frames": mism,
            "n_mismatched": len(mism)}


def part14_isolation(limits, clock):
    # Two independent pipelines, different motions, interleaved frame-by-frame.
    holder_a, holder_b = {}, {}
    pipe_a, kin_a, _ = R.make_production_pipeline(
        True, observer=lambda ph, ac: holder_a.__setitem__(
            ph, {k: float(v) for k, v in ac.items()
                 if isinstance(k, str) and k.startswith("ee.")}))
    pipe_b, kin_b, _ = R.make_production_pipeline(
        True, observer=lambda ph, ac: holder_b.__setitem__(
            ph, {k: float(v) for k, v in ac.items()
                 if isinstance(k, str) and k.startswith("ee.")}))
    ee_a, ee_b = pipe_a.steps[1], pipe_b.steps[1]
    q0 = [0.0, math.degrees(-0.45), math.degrees(0.80), math.degrees(-0.35), 0.0, 0.0]
    qa, qb = list(q0), list(q0)
    pkts_a = _pack_ramp(0.0, 20.0, 0.0, 0.0, step=1.5)   # flex only
    pkts_b = _pack_ramp(0.0, 0.0, 0.0, 30.0, step=1.5)   # roll only
    n = max(len(pkts_a), len(pkts_b))
    rec = []
    for k in range(n):
        fa, ra, ta = pkts_a[min(k, len(pkts_a) - 1)]
        fb, rb, tb = pkts_b[min(k, len(pkts_b) - 1)]
        clock.tick()
        oa = {m + ".pos": qa[j] for j, m in enumerate(MOTORS_6)}
        ob = {m + ".pos": qb[j] for j, m in enumerate(MOTORS_6)}
        outa = pipe_a((R.backend_to_packet(fa, ra, ta), dict(oa)))
        outb = pipe_b((R.backend_to_packet(fb, rb, tb), dict(ob)))
        for j, m in enumerate(MOTORS_6):
            lo, hi = limits[m]
            qa[j] = min(max(float(outa.get(m + ".pos", qa[j])), lo), hi)
            qb[j] = min(max(float(outb.get(m + ".pos", qb[j])), lo), hi)
        rec.append({
            "k": k,
            "pivot_a": None if ee_a._natural_wrist_pivot_world is None else list(
                np.asarray(ee_a._natural_wrist_pivot_world, dtype=float)),
            "pivot_b": None if ee_b._natural_wrist_pivot_world is None else list(
                np.asarray(ee_b._natural_wrist_pivot_world, dtype=float)),
            "dloc_a": None if ee_a._natural_pivot_to_tcp_local is None else list(
                np.asarray(ee_a._natural_pivot_to_tcp_local, dtype=float)),
            "dloc_b": None if ee_b._natural_pivot_to_tcp_local is None else list(
                np.asarray(ee_b._natural_pivot_to_tcp_local, dtype=float)),
            "relatch_a": bool(ee_a._natural_relatch_required),
            "relatch_b": bool(ee_b._natural_relatch_required),
            "ref_a": list(np.asarray(ee_a.reference_ee_pose, dtype=float).reshape(-1)[:4]),
            "ref_b": list(np.asarray(ee_b.reference_ee_pose, dtype=float).reshape(-1)[:4]),
            "qa_wfl": qa[3], "qb_wro": qb[4],
        })
    pa = np.array([r["pivot_a"] for r in rec], dtype=float)
    pb = np.array([r["pivot_b"] for r in rec], dtype=float)
    # control: fresh solo runs should reproduce each lane exactly
    return {"trace": rec,
            "pivot_a_const_mm": float(np.linalg.norm(pa - pa[0], axis=1).max() * 1000.0),
            "pivot_b_const_mm": float(np.linalg.norm(pb - pb[0], axis=1).max() * 1000.0),
            "lanes_diverge": bool(np.linalg.norm(pa[0] - pb[0]) < 1e-9),
            "final_qa_wfl_deg": float(qa[3]), "final_qb_wro_deg": float(qb[4])}


def static_wander(limits, clock):
    q0 = [0.0, math.degrees(-0.45), math.degrees(0.80), math.degrees(-0.35), 0.0, 0.0]
    # ramp to flex 20 then freeze command for 120 frames (4 s)
    ramp = _pack_ramp(0.0, 20.0, 0.0, 0.0, step=1.5)
    hold_cmd = [(20.0, 0.0, (0.0, 0.0, 0.0))] * 120
    pkts = ramp + hold_cmd
    out = {}
    for mode in ("off", "on"):
        run, _ = run_closed_loop_qstart(pkts, natural_arc=(mode == "on"),
                                        limits=limits, clock=clock, q_start_deg=q0)
        fr = run["frames"][len(ramp):]
        tcp = np.array([x["tcp"] for x in fr]) * 1000.0
        disp = np.linalg.norm(tcp - tcp[0], axis=1)
        # dominant oscillation: count sign changes of detrended x-motion
        x = tcp[:, 0] - tcp[0, 0]
        s = np.sign(np.diff(x))
        s = s[s != 0]
        flips = int(np.sum(s[1:] != s[:-1])) if len(s) > 1 else 0
        out[mode] = {
            "hold_frames": len(fr), "hold_s": len(fr) / 30.0,
            "wander_max_mm": float(disp.max()),
            "wander_std_mm": float(disp.std()),
            "wander_final_mm": float(disp[-1]),
            "decay_ratio": float(disp[-1] / disp.max()) if disp.max() > 0 else 0.0,
            "x_half_cycles": flips,
            "x_peak_to_peak_mm": float(x.max() - x.min()),
            "max_step_mm": float((np.linalg.norm(np.diff(tcp, axis=0),
                                                 axis=1)).max()),
        }
    return out


def shock_probe(limits, clock):
    q0 = [0.0, math.degrees(-0.45), math.degrees(0.80), math.degrees(-0.35), 0.0, 0.0]
    pkts = [(0.0, 0.0, (0.0, 0.0, 0.0))] * 5 + [(30.0, 0.0, (0.0, 0.0, 0.0))] * 10
    out = {}
    for mode in ("off", "on"):
        run, _ = run_closed_loop_qstart(pkts, natural_arc=(mode == "on"),
                                        limits=limits, clock=clock, q_start_deg=q0)
        fr = run["frames"]
        shock = fr[5]
        out[mode] = {
            "shock_dq_deg": shock["dq"][:5],
            "shock_wrist_norm_deg": float(np.linalg.norm(shock["dq"][3:5])),
            "shock_prox_norm_deg": float(np.linalg.norm(shock["dq"][:3])),
            "shock_tcp_step_mm": float(np.linalg.norm(
                np.array(shock["tcp"]) - np.array(fr[4]["tcp"])) * 1000.0),
            "shock_target_step_mm": float(np.linalg.norm(
                np.array(shock["target_before"]) - np.array(fr[4]["target_before"])) * 1000.0),
            "max_pos_resid_mm": float(max(x["pos_resid_mm"] for x in fr)),
            "max_ori_resid_deg": float(max(x["ori_resid_deg"] for x in fr)),
        }
    # code-path citation: orientation passthrough in EEBoundsAndSafety
    import inspect
    try:
        from lerobot.robots.so_follower.robot_kinematic_processor import (
            EEBoundsAndSafety as E1)
        mod = inspect.getsourcefile(E1)
        src, start = inspect.getsourcelines(E1.action)
    except ImportError:
        from lerobot.robots.so100_follower.robot_kinematic_processor import (
            EEBoundsAndSafety as E1)
        mod = inspect.getsourcefile(E1)
        src, start = inspect.getsourcelines(E1.action)
    rate_lines = [start + i for i, ln in enumerate(src) if "max_ee_step_m" in ln]
    ori_lines = [start + i for i, ln in enumerate(src)
                 if "ee.wx" in ln or "ee.wy" in ln or "twist" in ln]
    out["code_path"] = {"file": mod, "action_start_line": start,
                        "rate_limit_lines": rate_lines,
                        "orientation_lines": ori_lines}
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output", default="/tmp/b64_dynamic_edge_checks.json")
    args = ap.parse_args()
    limits = R.load_urdf_limits_deg()
    report: dict = {"config": {"max_ee_step_m": MAX_EE_STEP_M, "dt": DT}}
    print("== part15 ==", flush=True)
    report["part15"] = part15_geometry()
    print(json.dumps({k: v for k, v in report["part15"].items()
                       if not k.startswith("rows")}, indent=1), flush=True)
    print("== part16a ==", flush=True)
    report["part16a"] = part16a_ideal()
    print("max_mismatch_mm:", report["part16a"]["max_mismatch_mm"],
          "max_pivot_only_mm:", report["part16a"]["max_pivot_only_mismatch_mm"],
          flush=True)
    clock = R.VirtualClock()
    with clock:
        print("== part16b ==", flush=True)
        report["part16b"] = part16b_sequential(limits, clock)
        for k, v in report["part16b"].items():
            print(k, json.dumps(v, indent=0), flush=True)
        print("== part17 ==", flush=True)
        report["part17"] = part17_folded(limits, clock)
        print(json.dumps({k: v for k, v in report["part17"].items()
                           if "trace" not in k}, indent=1)[:2000], flush=True)
        print("== part10 ==", flush=True)
        report["part10"] = part10_translation_rotation(limits, clock)
        print(json.dumps(report["part10"], indent=1), flush=True)
        print("== part8 ==", flush=True)
        report["part8"] = part8_smoothing(limits, clock)
        print(json.dumps(report["part8"], indent=1), flush=True)
        print("== part14 ==", flush=True)
        report["part14"] = part14_isolation(limits, clock)
        print(json.dumps({k: v for k, v in report["part14"].items()
                           if k != "trace"}, indent=1), flush=True)
        print("== wander ==", flush=True)
        report["wander"] = static_wander(limits, clock)
        print(json.dumps(report["wander"], indent=1), flush=True)
        print("== shock ==", flush=True)
        report["shock"] = shock_probe(limits, clock)
        print(json.dumps(report["shock"], indent=1), flush=True)
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    print("wrote", args.output, flush=True)


if __name__ == "__main__":
    main()

"""Adversarial LIVE 30 Hz closed-loop replay for the B6.3 Natural Wrist Arc (bug hunt).

Research-only artifact: NO hardware, no production-code changes.  Runs the REAL
production processing stack sequentially at 30 Hz (closed loop: each frame
starts from the previous frame's joint state) and compares Natural Arc Off vs
On with IDENTICAL input sequences.

Production stack (assembled exactly as ``build_vr_to_arm_processor`` does)::

    MapVRActionToRobotAction -> EEReferenceAndDelta (natural arc lives here)
      -> EEBoundsAndSafety -> GripperVelocityToJoint
      -> InverseKinematicsEEToJoints

``build_vr_to_arm_processor`` itself is used directly (it runs offline: it only
needs a kinematics solver + config values, no robot connection), with the
production defaults from ``src/telerobot/config.py``: step sizes 0.5 m/unit,
bounds +/-1.0 m, max_ee_step_m 0.020 m ("High" @ 30 Hz), gripper_speed_factor
20.0, position/rotation scale 1.0, trigger mode "Press Trigger to Open",
motion smoothing "Balanced" (production default).  wrist_pivot_mode is
"Full" with offset (0.05, -0.02, 0.01)/hand "right" -- the same convention as
``tests/test_b64_natural_wrist_arc.py::test_pivot_compensation_does_not_change_arc_geometry``
(which proves the backend mapper treats Full-with-offset exactly as baseline, so
any Off/Full difference is the arc stage alone).

Input conventions (verified against ``MapVRActionToRobotAction.action`` and by
a standalone mapper probe before trusting results):
- mapper input keys: enabled/pos/rot([x,y,z,w])/joystickX/trigger.
- OFF-mode source->backend rotvec remap is (-ry,-rx,-rz).  To command backend
  (wx,wy,wz) we therefore emit source rotvec (-wy,-wx,-wz): flex-like backend
  wy comes from a source x-rotation, roll backend wz from a source z-rotation.
  Backend wy = flex probe, backend wz = roll probe (same as b64 comparison).
- source->backend position remap is (-pz,-px,py); translation waypoints below
  are mapper target units and become metres x step size (0.5).

Deviations from live production (documented):
1. Idealized 30 Hz cadence: ``time.time`` (used by the mapper/smoother
   timestamps) is virtualized to advance exactly 1/30 s per frame, identically
   for Off and On runs, so the OneEuro smoother sees the same timing.  Wall
   time is still measured with ``perf_counter`` for Part 21.
2. No robot object: the emitted ``{motor}.pos`` (degrees, verified) becomes
   the next observation, hard-clipped to the URDF joint limits (production
   would additionally apply max_relative_target clamping in send_action; the
   per-tick High reference of 20 deg/frame is checked as a diagnostic).
3. Single arm ("right" hand semantics); start pose = b63 "forward" config.
4. No frame pacing sleeps; virtual timestamps carry the 30 Hz cadence.

Scenarios (smoothly interpolated waypoints, backend flex=wy / roll=wz):
  A flex 0->+30->0 @1.5 deg/frame | B flex 0->-30->0 @1.5 | C roll 0->+45->0
  and 0->-45->0 @1.5 | D mixed flex20+roll30 -> neutral | E translation ~8 cm
  over ~2 s while flexing +20->-20 | F reversal 0->+30->0->-30->0 @1.0
  | G ramps 0->+15 @0.5/1.0/2.0 deg/frame.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np

# --------------------------------------------------------------------------
# Constants (production defaults)
# --------------------------------------------------------------------------

MOTORS_6 = (
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
    "gripper",
)
ARM5 = MOTORS_6[:5]
DT = 1.0 / 30.0
Q_START_DEG = [
    0.0,
    math.degrees(-0.45),
    math.degrees(0.80),
    math.degrees(-0.35),
    0.0,
    0.0,
]
STEP_SIZES = {"x": 0.5, "y": 0.5, "z": 0.5}
EE_BOUNDS = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
MAX_EE_STEP_M = 0.020  # "High" @ 30 Hz, production default
GRIPPER_SPEED_FACTOR = 20.0
PIVOT_OFFSET = (0.05, -0.02, 0.01)  # b64-test convention
PIVOT_HAND = "right"
BASE_SOURCE_POS = (0.15, -0.10, 0.35)

POS_JUMP_WARN_M = 0.010  # before-clamp consecutive-target discontinuity bound
ORI_JUMP_WARN_DEG = 5.0
SIGN_FLIP_MIN_DEG = 0.005  # ignore sub-threshold chatter in flip detection
CLAMP_EPS_M = 1e-9  # same epsilon Controller._observe_ee_target uses
REL_TICK_LIMIT_DEG = 20.0  # joint High clamp reference @30 Hz (non-gripper)


# --------------------------------------------------------------------------
# Small math helpers (independent Rodrigues / quat implementations)
# --------------------------------------------------------------------------

def rotvec_to_quat_xyzw(rotvec) -> list:
    rv = np.asarray(rotvec, dtype=float)
    angle = float(np.linalg.norm(rv))
    if angle < 1e-12:
        return [0.0, 0.0, 0.0, 1.0]
    axis = rv / angle
    s = math.sin(angle / 2.0)
    return [float(axis[0] * s), float(axis[1] * s), float(axis[2] * s),
            float(math.cos(angle / 2.0))]


def rotvec_to_matrix(rotvec) -> np.ndarray:
    rv = np.asarray(rotvec, dtype=float)
    angle = float(np.linalg.norm(rv))
    if angle < 1e-12:
        return np.eye(3)
    x, y, z = rv / angle
    skew = np.array(((0.0, -z, y), (z, 0.0, -x), (-y, x, 0.0)))
    return (np.eye(3) + math.sin(angle) * skew
            + (1.0 - math.cos(angle)) * (skew @ skew))


def matrix_to_rotvec_deg(matrix) -> float:
    m = np.asarray(matrix, dtype=float)
    cos_a = float(np.clip((np.trace(m) - 1.0) / 2.0, -1.0, 1.0))
    angle = math.acos(cos_a)
    if angle < 1e-9:
        v = np.array(((m[2, 1] - m[1, 2]) / 2.0,
                      (m[0, 2] - m[2, 0]) / 2.0,
                      (m[1, 0] - m[0, 1]) / 2.0))
        return math.degrees(float(np.linalg.norm(v)))
    s = math.sin(angle)
    axis = np.array((m[2, 1] - m[1, 2], m[0, 2] - m[2, 0],
                     m[1, 0] - m[0, 1])) / (2.0 * s)
    return math.degrees(float(np.linalg.norm(axis * angle)))


def load_urdf_limits_deg() -> dict:
    from telerobot import PACKAGE_DIR

    urdf = Path(str(PACKAGE_DIR)) / "simulation" / "SO101" / "so101_new_calib.urdf"
    root = ET.parse(str(urdf)).getroot()
    limits = {}
    for joint in root.findall("joint"):
        name = joint.get("name")
        limit = joint.find("limit")
        if name in MOTORS_6 and limit is not None:
            limits[name] = (math.degrees(float(limit.attrib["lower"])),
                            math.degrees(float(limit.attrib["upper"])))
    missing = set(MOTORS_6) - set(limits)
    if missing:
        raise ValueError(f"URDF missing limits for {sorted(missing)}")
    return limits


# --------------------------------------------------------------------------
# Pipeline factory (production-faithful)
# --------------------------------------------------------------------------

def make_production_pipeline(natural_wrist_arc: bool, observer=None):
    from telerobot.controller.kinematics import SORobotKinematics
    from telerobot.controller.vr_processor import build_vr_to_arm_processor

    kinematics = SORobotKinematics(list(MOTORS_6))
    # FK call counter (pipeline-level only; placo-internal QP FK is invisible).
    orig_fk = kinematics.forward_kinematics
    counter = {"n": 0, "suspended": False}

    def counting_fk(q):
        if not counter["suspended"]:
            counter["n"] += 1
        return orig_fk(q)

    kinematics.forward_kinematics = counting_fk
    pipeline = build_vr_to_arm_processor(
        motor_names=list(MOTORS_6),
        kinematics_solver=kinematics,
        end_effector_step_sizes=dict(STEP_SIZES),
        end_effector_bounds={"min": list(EE_BOUNDS["min"]),
                             "max": list(EE_BOUNDS["max"])},
        max_ee_step_m=MAX_EE_STEP_M,
        gripper_speed_factor=GRIPPER_SPEED_FACTOR,
        position_scale=1.0,
        rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing="Balanced",
        gripper_speed_scale=1.0,
        wrist_pivot_mode="Full",
        wrist_pivot_offset=PIVOT_OFFSET,
        wrist_pivot_hand=PIVOT_HAND,
        natural_wrist_arc=natural_wrist_arc,
        ee_observer=observer,
    )
    return pipeline, kinematics, counter


def fk_tcp(kinematics, q_deg) -> tuple:
    t = np.asarray(kinematics.forward_kinematics(list(q_deg)), dtype=float)
    return t[:3, 3].copy(), t[:3, :3].copy()


def shared_pivot_at(kinematics, q_deg) -> tuple:
    from telerobot.controller.teleop_math import shared_wrist_pivot

    fk_tcp(kinematics, q_deg)  # set placo joint state before reading frames
    robot = getattr(kinematics, "robot")
    flex = np.asarray(robot.get_T_world_frame("wrist_link"), dtype=float)
    roll = np.asarray(robot.get_T_world_frame("gripper_link"), dtype=float)
    flex_axis = flex[:3, :3] @ np.array((0.0, 0.0, 1.0))
    roll_axis = roll[:3, :3] @ np.array((0.0, 0.0, 1.0))
    return shared_wrist_pivot(flex[:3, 3], flex_axis, roll[:3, 3], roll_axis)


# --------------------------------------------------------------------------
# Input generation: backend intent -> VR packet (inverted production remaps)
# --------------------------------------------------------------------------

def backend_to_packet(flex_deg: float, roll_deg: float,
                      trans_units=(0.0, 0.0, 0.0)) -> dict:
    """Backend (wy=flex, wz=wy-roll, translation units) -> mapper VR packet."""
    wy = math.radians(flex_deg)
    wz = math.radians(roll_deg)
    # Invert mapper OFF remap (-ry,-rx,-rz): source = (-wy,-wx,-wz), wx=0 here.
    src_rv = (-wy, 0.0, -wz)
    tx, ty, tz = trans_units
    # Invert mapped_pos (-pz,-px,py): source_delta = (-ty,tz,-tx).
    pos = (BASE_SOURCE_POS[0] - ty, BASE_SOURCE_POS[1] + tz,
           BASE_SOURCE_POS[2] - tx)
    return {"enabled": True, "pos": list(pos), "rot": rotvec_to_quat_xyzw(src_rv),
            "joystickX": 0.0, "trigger": 0.5}


def interp_waypoints(waypoints: list, step: float) -> list:
    """Linearly interpolate scalar waypoints so no step exceeds `step`."""
    out = []
    for a, b in zip(waypoints[:-1], waypoints[1:]):
        dist = abs(b - a)
        n = max(1, int(math.ceil(dist / step))) if dist > 0 else 1
        for k in range(n):
            out.append(a + (b - a) * k / n)
    out.append(waypoints[-1])
    return out


def build_scenarios() -> dict:
    """Return {name: {'frames': [(flex,roll,tx,ty,tz)...], 'peaks': [idx...]}}."""
    scenarios = {}

    def ori_track(pts, step):
        return interp_waypoints(pts, step)

    def pack(flex_list, roll_list=None, trans_list=None):
        n = len(flex_list)
        roll_list = roll_list or [0.0] * n
        trans_list = trans_list or [(0.0, 0.0, 0.0)] * n
        return list(zip(flex_list, roll_list, trans_list))

    def peaks_of(vals):
        # indices of commanded direction reversals (local extrema, interior)
        peaks = []
        for i in range(1, len(vals) - 1):
            d0 = vals[i] - vals[i - 1]
            d1 = vals[i + 1] - vals[i]
            if abs(d0) > 1e-12 and abs(d1) > 1e-12 and np.sign(d0) != np.sign(d1):
                peaks.append(i)
        return peaks

    flex_a = ori_track([0, 5, 10, 15, 20, 25, 30, 25, 20, 15, 10, 5, 0], 1.5)
    scenarios["A_flex_pos"] = {"frames": pack(flex_a), "peaks": peaks_of(flex_a)}
    flex_b = ori_track([0, -5, -10, -15, -20, -25, -30, -25, -20, -15, -10, -5, 0], 1.5)
    scenarios["B_flex_neg"] = {"frames": pack(flex_b), "peaks": peaks_of(flex_b)}
    roll_p = ori_track([0, 45, 0], 1.5)
    scenarios["C_roll_pos"] = {"frames": pack([0.0] * len(roll_p), roll_p),
                               "peaks": peaks_of(roll_p)}
    roll_n = ori_track([0, -45, 0], 1.5)
    scenarios["C_roll_neg"] = {"frames": pack([0.0] * len(roll_n), roll_n),
                               "peaks": peaks_of(roll_n)}
    # D: mixed flex 0->20 + roll 0->30, hold 10, return to neutral.
    up_f = interp_waypoints([0, 20], 1.5)[:-1]
    up_r = np.interp(np.linspace(0, 1, len(up_f)), [0, 1], [0, 30])
    dn_f = interp_waypoints([20, 0], 1.5)
    dn_r = np.interp(np.linspace(0, 1, len(dn_f)), [0, 1], [30, 0])
    flex_d = up_f + [20.0] * 10 + dn_f[1:]
    roll_d = list(up_r) + [30.0] * 10 + list(dn_r)[1:]
    scenarios["D_mixed"] = {"frames": pack(flex_d, list(roll_d)),
                            "peaks": sorted(set(peaks_of(flex_d) + peaks_of(list(roll_d))))}
    # E: translation 0->0.16 mapper units in x (~8 cm robot) over 60 frames
    # while flexing 0->20->-20->0.
    n_e = 60
    trans_e = [(0.16 * i / (n_e - 1), 0.0, 0.0) for i in range(n_e)]
    f1 = np.interp(range(n_e), [0, 15, 45, n_e - 1], [0, 20, -20, 0])
    scenarios["E_translate_flex"] = {"frames": pack(list(f1), [0.0] * n_e, trans_e),
                                     "peaks": peaks_of(list(f1))}
    # F: slow reversal 0->30->0->-30->0 @1.0 deg/frame.
    flex_f = ori_track([0, 30, 0, -30, 0], 1.0)
    scenarios["F_reversal"] = {"frames": pack(flex_f), "peaks": peaks_of(flex_f)}
    # G: small realistic increments 0->15 @0.5 / 1.0 / 2.0 deg/frame.
    for tag, st in (("G_ramp_05", 0.5), ("G_ramp_10", 1.0), ("G_ramp_20", 2.0)):
        ramp = ori_track([0, 15], st)
        scenarios[tag] = {"frames": pack(ramp), "peaks": peaks_of(ramp)}
    # H (adversarial clamp shock): non-smooth single-frame jumps that must hit
    # the 20 mm EE step clamp -- hold, jump flex 0->30 in ONE frame, hold,
    # then simultaneously jump flex 30->0 and translation +0.10 mapper units
    # (+5 cm robot) in ONE frame, hold.  Exercises clip sensibility,
    # repeated-clip accumulation, and unwind cleanliness.
    flex_h = [0.0] * 5 + [30.0] * 10 + [0.0] * 10
    trans_h = ([(0.0, 0.0, 0.0)] * 15 + [(0.10, 0.0, 0.0)] * 10)
    scenarios["H_shock"] = {"frames": pack(flex_h, [0.0] * len(flex_h), trans_h),
                            "peaks": [5, 15]}
    return scenarios


# --------------------------------------------------------------------------
# Closed-loop runner
# --------------------------------------------------------------------------

class VirtualClock:
    def __init__(self):
        self.t = 1_700_000_000.0
        self._real = time.time

    def __enter__(self):
        time.time = self.now  # noqa: skew from production wall clock (see docstring)
        return self

    def __exit__(self, *exc):
        time.time = self._real
        return False

    def now(self):
        return self.t

    def tick(self):
        self.t += DT


def run_closed_loop(packets: list, natural_arc: bool, limits: dict,
                    clock: VirtualClock, pace_clock: bool = True) -> dict:
    holder = {}
    pipeline, kinematics, counter = make_production_pipeline(
        natural_arc, observer=lambda phase, action: holder.__setitem__(
            phase, {k: float(v) for k, v in action.items()
                    if isinstance(k, str) and k.startswith("ee.")}))
    ee_step = pipeline.steps[1]
    q = list(Q_START_DEG)
    frames = []
    for i, (flex_d, roll_d, trans) in enumerate(packets):
        if pace_clock:
            clock.tick()
        pkt = backend_to_packet(flex_d, roll_d, trans)
        obs = {m + ".pos": q[j] for j, m in enumerate(MOTORS_6)}
        holder.clear()
        fk0 = counter["n"]
        t_wall0 = time.perf_counter()
        out = pipeline((pkt, dict(obs)))
        wall_ms = (time.perf_counter() - t_wall0) * 1000.0
        fk_calls = counter["n"] - fk0
        q_prev = list(q)
        clipped_joints = []
        for j, m in enumerate(MOTORS_6):
            raw = float(out.get(m + ".pos", q[j]))
            lo, hi = limits[m]
            clipped = min(max(raw, lo), hi)
            if clipped != raw:
                clipped_joints.append(m)
            q[j] = clipped
        before = np.array([holder["before"][k] for k in ("ee.x", "ee.y", "ee.z")])
        after = np.array([holder["after"][k] for k in ("ee.x", "ee.y", "ee.z")])
        ori_after = np.array([holder["after"][k] for k in ("ee.wx", "ee.wy", "ee.wz")])
        clip_m = float(np.linalg.norm(after - before))
        counter["suspended"] = True
        try:
            tcp, tcp_rot = fk_tcp(kinematics, q)
            pivot, gap = shared_pivot_at(kinematics, q)
        finally:
            counter["suspended"] = False
        # IK residual: rebuild t_des exactly as InverseKinematicsEEToJoints does.
        t_des_rot = rotvec_to_matrix(ori_after)
        pos_resid_mm = float(np.linalg.norm(after - tcp) * 1000.0)
        ori_resid_deg = matrix_to_rotvec_deg(tcp_rot.T @ t_des_rot)
        nan_inf = (not np.all(np.isfinite(q))) or (not np.all(np.isfinite(tcp)))
        frames.append({
            "i": i, "flex_cmd": flex_d, "roll_cmd": roll_d,
            "trans_cmd": list(trans),
            "target_before": [float(v) for v in before],
            "target_after": [float(v) for v in after],
            "ori_after": [float(v) for v in ori_after],
            "clamp_active": bool(clip_m > CLAMP_EPS_M),
            "clip_m": clip_m,
            "q_prev": [float(v) for v in q_prev],
            "q": [float(v) for v in q],
            "dq": [float(q[j] - q_prev[j]) for j in range(5)],
            "tcp": [float(v) for v in tcp],
            "pivot": [float(v) for v in pivot],
            "axis_gap": float(gap),
            "pos_resid_mm": pos_resid_mm,
            "ori_resid_deg": float(ori_resid_deg),
            "urdf_clipped": list(clipped_joints),
            "fk_calls": int(fk_calls),
            "wall_ms": float(wall_ms),
            "nan_inf": bool(nan_inf),
        })
    ref0 = np.asarray(ee_step.reference_ee_pose, dtype=float).copy()
    result = {
        "frames": frames,
        "ref_start": ref0.tolist(),
        "pivot_latched": (None if ee_step._natural_wrist_pivot_world is None
                          else np.asarray(ee_step._natural_wrist_pivot_world,
                                          dtype=float).tolist()),
        "d_local_latched": (None if ee_step._natural_pivot_to_tcp_local is None
                            else np.asarray(ee_step._natural_pivot_to_tcp_local,
                                            dtype=float).tolist()),
    }
    return result


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------

def analyze_run(frames: list, peaks: list) -> dict:
    dq = np.array([f["dq"] for f in frames])
    adq = np.abs(dq)
    tcp = np.array([f["tcp"] for f in frames])
    tcp_step = np.linalg.norm(np.diff(tcp, axis=0), axis=1) * 1000.0
    tb = np.array([f["target_before"] for f in frames])
    tb_step = np.linalg.norm(np.diff(tb, axis=0), axis=1) * 1000.0
    ori_jumps, pos_jumps = [], []
    for i in range(1, len(frames)):
        if tb_step[i - 1] > POS_JUMP_WARN_M * 1000.0:
            pos_jumps.append((i, float(tb_step[i - 1])))
        r0 = rotvec_to_matrix(np.array(frames[i - 1]["ori_after"]))
        r1 = rotvec_to_matrix(np.array(frames[i]["ori_after"]))
        if matrix_to_rotvec_deg(r0.T @ r1) > ORI_JUMP_WARN_DEG:
            ori_jumps.append((i, matrix_to_rotvec_deg(r0.T @ r1)))
    # Sign flips per joint; expected only near commanded peaks (+/-2 frames).
    flips_expected, flips_unexpected = [], []
    for j in range(5):
        prev_sign = 0
        for i, f in enumerate(frames):
            d = f["dq"][j]
            s = 0 if abs(d) < SIGN_FLIP_MIN_DEG else int(np.sign(d))
            if s != 0 and prev_sign != 0 and s != prev_sign:
                near_peak = any(abs(i - p) <= 2 for p in peaks)
                (flips_expected if near_peak else flips_unexpected).append((ARM5[j], i))
            if s != 0:
                prev_sign = s
    # Clamp chatter: toggles of clamp_active within any 10-frame window.
    active = [f["clamp_active"] for f in frames]
    toggles = sum(1 for i in range(1, len(active)) if active[i] != active[i - 1])
    chatter_windows = []
    for s in range(max(0, len(active) - 10)):
        w = active[s:s + 10]
        if sum(1 for i in range(1, 10) if w[i] != w[i - 1]) > 3:
            chatter_windows.append(s)
    # Stalls: target moves but joints frozen.
    stalls = []
    run = 0
    for i in range(1, len(frames)):
        frozen = max(abs(d) for d in frames[i]["dq"]) < 0.002
        moved = tb_step[i - 1] > 2.0
        if frozen and moved:
            run += 1
        else:
            if run >= 5:
                stalls.append((i - run, i - 1))
            run = 0
    if run >= 5:
        stalls.append((len(frames) - run, len(frames) - 1))
    prox = np.linalg.norm(adq[:, :3], axis=1)
    wrist = np.linalg.norm(adq[:, 3:5], axis=1)
    denom = prox + wrist
    dom = np.divide(wrist, denom, out=np.zeros_like(wrist), where=denom > 1e-9)
    return {
        "n": len(frames),
        "mean_abs_dq_deg": [float(v) for v in adq.mean(axis=0)],
        "max_abs_dq_deg": [float(v) for v in adq.max(axis=0)],
        "max_tcp_step_mm": float(tcp_step.max()) if len(tcp_step) else 0.0,
        "mean_tcp_step_mm": float(tcp_step.mean()) if len(tcp_step) else 0.0,
        "max_target_step_mm": float(tb_step.max()) if len(tb_step) else 0.0,
        "pos_jumps": pos_jumps,
        "ori_jumps": [(i, round(v, 3)) for i, v in ori_jumps],
        "flips_expected": flips_expected,
        "flips_unexpected": flips_unexpected,
        "clamp_frames": int(sum(active)),
        "clamp_toggles": int(toggles),
        "chatter_windows": chatter_windows,
        "max_clip_mm": float(max([f["clip_m"] for f in frames]) * 1000.0),
        "stalls": stalls,
        "nan_frames": [f["i"] for f in frames if f["nan_inf"]],
        "urdf_clip_frames": [(f["i"], f["urdf_clipped"]) for f in frames
                             if f["urdf_clipped"]],
        "max_pos_resid_mm": float(max(f["pos_resid_mm"] for f in frames)),
        "mean_pos_resid_mm": float(np.mean([f["pos_resid_mm"] for f in frames])),
        "max_ori_resid_deg": float(max(f["ori_resid_deg"] for f in frames)),
        "mean_wrist_dominance": float(dom.mean()),
        "fk_per_frame_mean": float(np.mean([f["fk_calls"] for f in frames])),
        "fk_per_frame_max": int(max(f["fk_calls"] for f in frames)),
        "wall_ms_mean": float(np.mean([f["wall_ms"] for f in frames])),
        "wall_ms_max": float(max(f["wall_ms"] for f in frames)),
    }


# --------------------------------------------------------------------------
# Part 12 / 20 / 21 dedicated probes
# --------------------------------------------------------------------------

def part12_first_frames(limits: dict, clock: VirtualClock) -> dict:
    """Dump frame 0/1 internals for a tiny flex onset (Natural Arc ON)."""
    holder = {}
    pipeline, kinematics, _ = make_production_pipeline(
        True, observer=lambda phase, action: holder.__setitem__(
            phase, {k: float(v) for k, v in action.items()
                    if isinstance(k, str) and k.startswith("ee.")}))
    ee_step = pipeline.steps[1]
    q = list(Q_START_DEG)
    counter = kinematics.forward_kinematics  # counting wrapper; unused here
    out12 = {"frames": []}
    for i, flex_d in enumerate((0.0, 0.5, 1.0)):
        clock.tick()
        pkt = backend_to_packet(flex_d, 0.0)
        obs = {m + ".pos": q[j] for j, m in enumerate(MOTORS_6)}
        holder.clear()
        out = pipeline((pkt, dict(obs)))
        for j, m in enumerate(MOTORS_6):
            lo, hi = limits[m]
            q[j] = min(max(float(out.get(m + ".pos", q[j])), lo), hi)
        tcp, _ = fk_tcp(kinematics, q)
        after = np.array([holder["after"][k] for k in ("ee.x", "ee.y", "ee.z")])
        before = np.array([holder["before"][k] for k in ("ee.x", "ee.y", "ee.z")])
        out12["frames"].append({
            "i": i, "flex_cmd": flex_d,
            "reference_ee_pose": np.asarray(
                ee_step.reference_ee_pose, dtype=float).tolist(),
            "pivot": (None if ee_step._natural_wrist_pivot_world is None
                      else np.asarray(ee_step._natural_wrist_pivot_world,
                                      dtype=float).tolist()),
            "d_local": (None if ee_step._natural_pivot_to_tcp_local is None
                        else np.asarray(ee_step._natural_pivot_to_tcp_local,
                                        dtype=float).tolist()),
            "target_before": [float(v) for v in before],
            "target_after": [float(v) for v in after],
            "q": [float(v) for v in q],
            "tcp": [float(v) for v in tcp],
            "frame0_jump_mm": (None if i else float(np.linalg.norm(after - tcp) * 1000.0)),
        })
    return out12


def part20_off_vs_base(limits: dict) -> dict:
    """Semantic equality: EEReferenceAndDelta(natural=False) vs base class."""
    from telerobot.controller.vr_processor import EEReferenceAndDelta
    try:
        from lerobot.robots.so_follower.robot_kinematic_processor import (
            EEReferenceAndDelta as BaseEE)
    except ImportError:
        from lerobot.robots.so100_follower.robot_kinematic_processor import (
            EEReferenceAndDelta as BaseEE)
    from telerobot.controller.kinematics import SORobotKinematics

    def fresh(cls, **kw):
        return cls(kinematics=SORobotKinematics(list(MOTORS_6)),
                   end_effector_step_sizes=dict(STEP_SIZES),
                   motor_names=list(MOTORS_6),
                   use_latched_reference=True, **kw)

    off = fresh(EEReferenceAndDelta, natural_wrist_arc=False)
    base = fresh(BaseEE)
    packets = build_scenarios()["A_flex_pos"]["frames"][:14]
    obs = {m + ".pos": Q_START_DEG[j] for j, m in enumerate(MOTORS_6)}
    # Drive mapper once to get realistic EE-stage actions (shared for both).
    from telerobot.controller.vr_processor import MapVRActionToRobotAction
    mapper = MapVRActionToRobotAction(
        motion_smoothing="Balanced",
        wrist_pivot_mode="Full", wrist_pivot_offset=PIVOT_OFFSET,
        wrist_pivot_hand=PIVOT_HAND)
    transitions = []
    for flex_d, roll_d, trans in packets:
        transitions.append((mapper.action(dict(backend_to_packet(flex_d, roll_d, trans))),
                            dict(obs)))
    rows = []
    all_equal = True
    max_abs_diff = 0.0
    for i, (act, ob) in enumerate(transitions):
        ro = off({"action": copy.deepcopy(act), "observation": dict(ob)})["action"]
        rb = base({"action": copy.deepcopy(act), "observation": dict(ob)})["action"]
        keys = sorted(set(ro) | set(rb))
        diffs = []
        for k in keys:
            va, vb = ro.get(k), rb.get(k)
            if isinstance(va, float) and isinstance(vb, float):
                if math.isnan(va) and math.isnan(vb):
                    continue
                diffs.append(abs(va - vb))
            elif va != vb:
                diffs.append(float("inf"))
        md = max(diffs) if diffs else 0.0
        max_abs_diff = max(max_abs_diff, md)
        bitwise = all(
            (ro.get(k) == rb.get(k))
            or (isinstance(ro.get(k), float) and isinstance(rb.get(k), float)
                and math.isnan(ro.get(k)) and math.isnan(rb.get(k)))
            for k in keys)
        all_equal = all_equal and bitwise
        rows.append({"i": i, "bitwise_equal": bool(bitwise), "max_abs_diff": float(md)})
    # Also verify disabled-frame + reset paths agree.
    for step in (off, base):
        step.reset()
    dis = {"enabled": False, "target_x": 0.0, "target_y": 0.0, "target_z": 0.0,
           "target_wx": 0.0, "target_wy": 0.0, "target_wz": 0.0, "gripper_vel": 0.0}
    ro = off({"action": dict(dis), "observation": dict(obs)})["action"]
    rb = base({"action": dict(dis), "observation": dict(obs)})["action"]
    dis_equal = ro == rb
    return {"per_frame": rows, "all_bitwise_equal": bool(all_equal),
            "max_abs_diff": float(max_abs_diff),
            "disabled_frame_equal": bool(dis_equal)}


def part21_timing(limits: dict) -> dict:
    """EE-stage ON vs OFF + full-pipeline wall times (real perf_counter)."""
    from telerobot.controller.vr_processor import EEReferenceAndDelta
    try:
        from lerobot.robots.so_follower.robot_kinematic_processor import (
            EEReferenceAndDelta as BaseEE)
    except ImportError:
        from lerobot.robots.so100_follower.robot_kinematic_processor import (
            EEReferenceAndDelta as BaseEE)
    from telerobot.controller.kinematics import SORobotKinematics

    act = {"enabled": True, "target_x": 0.0, "target_y": 0.0, "target_z": 0.0,
           "target_wx": 0.0, "target_wy": 0.05, "target_wz": 0.02,
           "gripper_vel": 0.0}
    obs = {m + ".pos": Q_START_DEG[j] for j, m in enumerate(MOTORS_6)}

    def bench(step, n=300):
        for _ in range(3):  # warmup + latch
            step({"action": dict(act), "observation": dict(obs)})
        ts = []
        for _ in range(n):
            t0 = time.perf_counter()
            step({"action": dict(act), "observation": dict(obs)})
            ts.append((time.perf_counter() - t0) * 1e6)
        return ts

    def latch_bench(cls, kw, n=50):
        ts = []
        for _ in range(n):
            step = cls(kinematics=SORobotKinematics(list(MOTORS_6)),
                       end_effector_step_sizes=dict(STEP_SIZES),
                       motor_names=list(MOTORS_6),
                       use_latched_reference=True, **kw)
            t0 = time.perf_counter()
            step({"action": dict(act), "observation": dict(obs)})
            ts.append((time.perf_counter() - t0) * 1e6)
        return ts

    def stats(ts):
        a = np.asarray(ts)
        return {"n": len(ts), "mean_us": float(a.mean()),
                "p50_us": float(np.median(a)), "max_us": float(a.max())}

    on = EEReferenceAndDelta(
        kinematics=SORobotKinematics(list(MOTORS_6)),
        end_effector_step_sizes=dict(STEP_SIZES),
        motor_names=list(MOTORS_6), use_latched_reference=True,
        natural_wrist_arc=True)
    off = EEReferenceAndDelta(
        kinematics=SORobotKinematics(list(MOTORS_6)),
        end_effector_step_sizes=dict(STEP_SIZES),
        motor_names=list(MOTORS_6), use_latched_reference=True,
        natural_wrist_arc=False)
    return {
        "ee_steady_on_us": stats(bench(on)),
        "ee_steady_off_us": stats(bench(off)),
        "ee_latch_on_us": stats(latch_bench(EEReferenceAndDelta,
                                            {"natural_wrist_arc": True})),
        "ee_latch_off_us": stats(latch_bench(BaseEE, {})),
        "budget_30hz_us": 1e6 / 30.0,
    }


# --------------------------------------------------------------------------
# Input verification (mapper probe, smoothing Off => exact backend commands)
# --------------------------------------------------------------------------

def verify_inputs() -> dict:
    from telerobot.controller.vr_processor import MapVRActionToRobotAction
    m = MapVRActionToRobotAction(motion_smoothing="Off")
    m.action(dict(backend_to_packet(0.0, 0.0)))
    flex_wy, roll_wz = [], []
    for d in (0.0, 5.0, 10.0, 15.0):
        o = m.action(dict(backend_to_packet(d, 0.0)))
        flex_wy.append(o["target_wy"])
    m2 = MapVRActionToRobotAction(motion_smoothing="Off")
    m2.action(dict(backend_to_packet(0.0, 0.0)))
    for d in (0.0, 10.0, 20.0, 45.0):
        o = m2.action(dict(backend_to_packet(0.0, d)))
        roll_wz.append(o["target_wz"])
    mono_flex = all(b > a for a, b in zip(flex_wy, flex_wy[1:]))
    mono_roll = all(b > a for a, b in zip(roll_wz, roll_wz[1:]))
    return {"flex_backend_wy_rad": flex_wy, "roll_backend_wz_rad": roll_wz,
            "flex_monotonic": bool(mono_flex), "roll_monotonic": bool(mono_roll)}


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="/home/pavlo/b64_live_replay_30hz_results.json")
    args = parser.parse_args()

    limits = load_urdf_limits_deg()
    scenarios = build_scenarios()
    verification = verify_inputs()
    print("== input verification (mapper, smoothing Off) ==")
    print("flex backend wy (rad):", [round(v, 6) for v in verification["flex_backend_wy_rad"]],
          "monotonic:", verification["flex_monotonic"])
    print("roll backend wz (rad):", [round(v, 6) for v in verification["roll_backend_wz_rad"]],
          "monotonic:", verification["roll_monotonic"])
    assert verification["flex_monotonic"] and verification["roll_monotonic"], \
        "input generation does not produce monotonic backend commands"

    report = {"verification": verification,
              "config": {"step_sizes": STEP_SIZES, "bounds": EE_BOUNDS,
                         "max_ee_step_m": MAX_EE_STEP_M,
                         "motion_smoothing": "Balanced",
                         "wrist_pivot": {"on": True, "offset": PIVOT_OFFSET,
                                         "hand": PIVOT_HAND},
                         "reduced_orientation": False, "q_start_deg": Q_START_DEG,
                         "dt": DT},
              "limits_deg": limits, "scenarios": {}}
    clock = VirtualClock()
    with clock:
        for name, spec in scenarios.items():
            entry = {"n_frames": len(spec["frames"]), "peaks": spec["peaks"]}
            for mode in ("off", "on"):
                run = run_closed_loop(spec["frames"], natural_arc=(mode == "on"),
                                      limits=limits, clock=clock)
                entry[mode] = {"analysis": analyze_run(run["frames"], spec["peaks"]),
                               "frames": run["frames"],
                               "ref_start": run["ref_start"],
                               "pivot_latched": run["pivot_latched"],
                               "d_local_latched": run["d_local_latched"]}
            report["scenarios"][name] = entry
            ao, an = entry["off"]["analysis"], entry["on"]["analysis"]
            print(f"== {name} n={entry['n_frames']} "
                  f"off: maxdq={[round(v,3) for v in ao['max_abs_dq_deg']]} "
                  f"tcpstep={ao['max_tcp_step_mm']:.2f}mm clamp={ao['clamp_frames']} "
                  f"resid={ao['max_pos_resid_mm']:.2f}mm/{ao['max_ori_resid_deg']:.2f}deg | "
                  f"on: maxdq={[round(v,3) for v in an['max_abs_dq_deg']]} "
                  f"tcpstep={an['max_tcp_step_mm']:.2f}mm clamp={an['clamp_frames']} "
                  f"resid={an['max_pos_resid_mm']:.2f}mm/{an['max_ori_resid_deg']:.2f}deg "
                  f"unexp_flip={len(an['flips_unexpected'])} "
                  f"jumps={len(an['pos_jumps'])}/{len(an['ori_jumps'])}")
        report["part12"] = part12_first_frames(limits, clock)
        report["part20"] = part20_off_vs_base(limits)
    report["part21"] = part21_timing(limits)
    p21 = report["part21"]
    print("== part21 (us) ==")
    for k in ("ee_steady_on_us", "ee_steady_off_us", "ee_latch_on_us", "ee_latch_off_us"):
        s = p21[k]
        print(f"{k}: mean={s['mean_us']:.1f} p50={s['p50_us']:.1f} max={s['max_us']:.1f}")
    print("part20 all_bitwise_equal:", report["part20"]["all_bitwise_equal"],
          "max_abs_diff:", report["part20"]["max_abs_diff"],
          "disabled_equal:", report["part20"]["disabled_frame_equal"])
    print("part12 frame0 jump (mm):",
          report["part12"]["frames"][0]["frame0_jump_mm"])

    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    print("wrote", args.output)


if __name__ == "__main__":
    main()

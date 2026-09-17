"""B6.5 pivot-mode characterization: Off x Roll Only x Full at 30 Hz (offline).

Research-only artifact: NO hardware, no production-code or test edits. New
files live under ``scripts/research/`` only.

What it does
------------
1. Python mirror of the live browser wrist-pivot math in
   ``src/telerobot/web_ui/js/components/controller-axes.js``
   (``computeGrabDelta``): Off = raw ``p - p0``; Full = ``(p + R.r) -
   (p0 + R0.r)``; Roll Only = swing-twist about the controller-local Z axis
   (canonicalize ``qRel = q0^-1 . q`` to w >= 0, twist =
   normalize([0,0,z,w]), identity guard when norm < 1e-6, ``R_twist =
   R(q0 . twist)``, ``delta = (p + R_twist.r) - (p0 + R0.r)``); then the
   existing grab-yaw inverse transform. The backend is relatch/gating only.
2. Cross-checks the mirror against the REAL JS implementation through a
   small Node probe (``b65_pivot_probe.js``) that loads the real module the
   same way ``tests/test_b62_browser_pivot_path.js`` does (node:vm + THREE
   stubs) and dumps JSON for a list of pose/mode cases (>= 20, < 1e-9 m).
3. Controller-side verification on smooth 30 Hz trajectories under the
   physical model ``p(t) = c(t) - R(t).r`` (operator rotates about a fixed /
   slowly-moving hand pivot; ``r`` = calibrated controller-local offset).
4. Robot-side 30 Hz closed-loop replay reusing the ``b64_live_replay_30hz.py``
   pipeline assembly (real ``build_vr_to_arm_processor`` + placo
   ``SORobotKinematics``, Natural Arc ON) with the mode-specific compensated
   ``pos`` and the matching ``wrist_pivot_mode`` token.
5. Reports the controller-derived translation entering the robot mapping,
   confirming no rotation / double application / branch discontinuity.

Axis mapping (stated once, used consistently)
--------------------------------------------
Flex/nod = rotation about the controller-local X axis. The backend OFF
remap is ``mapped = (-ry, -rx, -rz)``, so backend ``wy`` (flex probe) comes
from a source x-rotation. Roll/doorknob = rotation about the
controller-local Z axis (backend ``wz = -rz``; the thumbstick roll channel
shares this axis). Source->backend position remap is ``(-pz, -px, py)``.

Reference orientations: identity, Rx(+30), Rx(-60), Ry(+30), Ry(-60),
yaw-45 -- results must not overfit one pose. Calibrated offset per hand:
the test fixture ``r = [0.0403, 0.0290, 0.0481]`` m.

Deviations from live production (documented)
--------------------------------------------
1. Grab-yaw is identity for the trajectory sections, so browser deltas are
   world-frame deltas (the yaw inverse transform itself is cross-checked
   against real JS with non-zero yaws in section 2).
2. Idealized 30 Hz cadence with a virtualized ``time.time`` (as in b64), so
   the OneEuro smoother sees identical timing across modes.
3. No robot object: emitted ``{motor}.pos`` (degrees) becomes the next
   observation, hard-clipped to URDF limits.
4. Robot replay covers 2 reference orientations (identity, Rx+30) for every
   sequence; controller-side covers all 6 (robot motion differences are
   already resolved controller-side per R0; the replay confirms end-to-end
   propagation on a representative subset).
5. The singular-pose checks are discrete poses, not a 30 Hz trajectory, and
   are controller-side (+ mapper probe) only.

Example commands (repo root) -- controller + cross-check on Windows::
    _runtime\\windows-venv\\Scripts\\python.exe scripts\\research\\b65_pivot_mode_characterization.py --skip-robot
Full run incl. robot replay on WSL (repo is mounted, venv has the stack)::
    wsl -d Ubuntu-24.04 -- bash -lc "PYTHONPATH=/mnt/c/Users/pavlo/Desktop/telerobot-fork/src \\
      ~/telerobot-venv-0.6/bin/python /mnt/c/Users/pavlo/Desktop/telerobot-fork/scripts/research/b65_pivot_mode_characterization.py"
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE_DEFAULT = Path(__file__).resolve().parent / "b65_pivot_probe.js"

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

R_FIXTURE = (0.0403, 0.0290, 0.0481)  # test-fixture calibrated offset, metres
C0 = (0.31, 1.20, -0.45)  # nominal physical pivot (b62 convention), metres
DT = 1.0 / 30.0
NUMBER_EPSILON = 2.220446049250313e-16  # JS Number.EPSILON

MODES = ("Off", "Roll Only", "Full")

# Reference orientations (controller quats [x,y,z,w]).
def _axis_angle_quat(axis, deg):
    ax = np.asarray(axis, dtype=float)
    ax = ax / float(np.linalg.norm(ax))
    half = math.radians(deg) / 2.0
    s = math.sin(half)
    return [float(ax[0] * s), float(ax[1] * s), float(ax[2] * s), float(math.cos(half))]


R0_SET = {
    "identity": [0.0, 0.0, 0.0, 1.0],
    "rx30": _axis_angle_quat((1, 0, 0), 30.0),
    "rx-60": _axis_angle_quat((1, 0, 0), -60.0),
    "ry30": _axis_angle_quat((0, 1, 0), 30.0),
    "ry-60": _axis_angle_quat((0, 1, 0), -60.0),
    "yaw45": _axis_angle_quat((0, 1, 0), 45.0),
}
ROBOT_R0S = ("identity", "rx30")  # replay subset (see docstring deviation 4)

# Production pipeline defaults (same as b64_live_replay_30hz.py).
MOTORS_6 = ("shoulder_pan", "shoulder_lift", "elbow_flex",
            "wrist_flex", "wrist_roll", "gripper")
ARM5 = MOTORS_6[:5]
Q_START_DEG = [0.0, math.degrees(-0.45), math.degrees(0.80),
               math.degrees(-0.35), 0.0, 0.0]
STEP_SIZES = {"x": 0.5, "y": 0.5, "z": 0.5}
EE_BOUNDS = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
MAX_EE_STEP_M = 0.020
GRIPPER_SPEED_FACTOR = 20.0
PIVOT_HAND = "right"
POS_JUMP_WARN_M = 0.010
ORI_JUMP_WARN_DEG = 5.0
SIGN_FLIP_MIN_DEG = 0.005
CLAMP_EPS_M = 1e-9


# --------------------------------------------------------------------------
# Python mirror of the browser math (labels match controller-axes.js)
# --------------------------------------------------------------------------

def qmul(a, b):
    """multiplyQuaternionsXYZW: a * b, apply b first (exact JS op order)."""
    return [
        a[3] * b[0] + a[0] * b[3] + a[1] * b[2] - a[2] * b[1],
        a[3] * b[1] - a[0] * b[2] + a[1] * b[3] + a[2] * b[0],
        a[3] * b[2] + a[0] * b[1] - a[1] * b[0] + a[2] * b[3],
        a[3] * b[3] - a[0] * b[0] - a[1] * b[1] - a[2] * b[2],
    ]


def qconj(a):
    return [-a[0], -a[1], -a[2], a[3]]


def qinverse_like_three(q):
    """THREE.Quaternion.invert(): conjugate divided by length^2 (= conjugate
    for unit quats; the Node stub negates xyz, identical for unit inputs)."""
    n2 = q[0] * q[0] + q[1] * q[1] + q[2] * q[2] + q[3] * q[3]
    return [-q[0] / n2, -q[1] / n2, -q[2] / n2, q[3] / n2]


def rot_vec_by_quat(v, q):
    """rotateVectorByQuaternionXYZW (exact JS op order)."""
    qx, qy, qz, qw = q[0], q[1], q[2], q[3]
    tx = 2 * (qy * v[2] - qz * v[1])
    ty = 2 * (qz * v[0] - qx * v[2])
    tz = 2 * (qx * v[1] - qy * v[0])
    return [
        v[0] + qw * tx + (qy * tz - qz * ty),
        v[1] + qw * ty + (qz * tx - qx * tz),
        v[2] + qw * tz + (qx * ty - qy * tx),
    ]


def normalize_wrist_pivot_mode_py(value):
    """Mirror of normalizeWristPivotMode in controller-axes.js."""
    if value is True:
        return "Full"
    if value is False or value is None:
        return "Off"
    if not isinstance(value, str):
        return "Off"
    text = value.strip()
    if text in ("Off", "Roll Only", "Full"):
        return text
    if text == "On" or text.lower() in ("true", "on"):
        return "Full"
    return "Off"


def validate_offset_py(offset):
    """Mirror of the pivotOffset validation inside computeGrabDelta: a
    length-3 finite record, else None (exact baseline path)."""
    if offset is None:
        return None
    try:
        seq = list(offset)
    except TypeError:
        return None
    if len(seq) != 3:
        return None
    try:
        nums = [float(seq[0]), float(seq[1]), float(seq[2])]
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(v) for v in nums):
        return None
    return nums


def compute_grab_delta_py(p, q, p0, q0, yaw, offset, mode):
    """Mirror of computeGrabDelta({position, quaternion, grabStartPosition,
    grabStartQuaternion, grabYawQuaternion, pivotOffset, mode}).

    ``mode=None`` exercises the JS ``undefined -> 'Full'`` default.
    """
    r = validate_offset_py(offset)
    eff = "Off" if r is None else normalize_wrist_pivot_mode_py(
        "Full" if mode is None else mode)
    if r is not None and eff == "Roll Only":
        n0 = math.hypot(q0[0], q0[1], q0[2], q0[3])
        nq = math.hypot(q[0], q[1], q[2], q[3])
        q0n = ([q0[0] / n0, q0[1] / n0, q0[2] / n0, q0[3] / n0]
               if n0 > NUMBER_EPSILON else [0.0, 0.0, 0.0, 1.0])
        qn = ([q[0] / nq, q[1] / nq, q[2] / nq, q[3] / nq]
              if nq > NUMBER_EPSILON else list(q0n))
        q0conj = [-q0n[0], -q0n[1], -q0n[2], q0n[3]]
        qrel = qmul(q0conj, qn)
        if qrel[3] < 0:
            qrel = [-qrel[0], -qrel[1], -qrel[2], -qrel[3]]
        twist = [0.0, 0.0, qrel[2], qrel[3]]
        tnorm = math.hypot(twist[2], twist[3])
        if not (tnorm >= 1e-6):
            twist = [0.0, 0.0, 0.0, 1.0]
        else:
            twist = [0.0, 0.0, twist[2] / tnorm, twist[3] / tnorm]
        qtwist = qmul(q0n, twist)
        r_twisted = rot_vec_by_quat(r, qtwist)
        r_ref = rot_vec_by_quat(r, q0n)
        dw = [(p[0] + r_twisted[0]) - (p0[0] + r_ref[0]),
              (p[1] + r_twisted[1]) - (p0[1] + r_ref[1]),
              (p[2] + r_twisted[2]) - (p0[2] + r_ref[2])]
    elif r is not None:
        r_cur = rot_vec_by_quat(r, q)
        r_ref = rot_vec_by_quat(r, q0)
        dw = [(p[0] + r_cur[0]) - (p0[0] + r_ref[0]),
              (p[1] + r_cur[1]) - (p0[1] + r_ref[1]),
              (p[2] + r_cur[2]) - (p0[2] + r_ref[2])]
    else:
        dw = [p[0] - p0[0], p[1] - p0[1], p[2] - p0[2]]
    inv_yaw = qinverse_like_three(yaw)
    return rot_vec_by_quat(dw, inv_yaw)


# --------------------------------------------------------------------------
# Physical model + 30 Hz trajectory builders
# --------------------------------------------------------------------------

def pivot_pose(q_world, c, r):
    """Tracked origin for a hand pivot at ``c``: p = c - R(q).r."""
    rr = rot_vec_by_quat(list(r), list(q_world))
    return [c[0] - rr[0], c[1] - rr[1], c[2] - rr[2]]


def interp_waypoints(waypoints, step):
    out = []
    for a, b in zip(waypoints[:-1], waypoints[1:]):
        dist = abs(b - a)
        n = max(1, int(math.ceil(dist / step))) if dist > 0 else 1
        for k in range(n):
            out.append(a + (b - a) * k / n)
    out.append(waypoints[-1])
    return out


def _local_quats(angles_per_frame, axis):
    return [_axis_angle_quat(axis, a) for a in angles_per_frame]


def build_sequences(step_scale=1.0):
    """Return {name: {'quats_local': [...], 'trans': [...], 'kind': ...}}.

    ``quats_local`` are controller-local rotations (R = R0 . Qlocal);
    ``trans`` is the world-frame pivot translation added to C0.
    """
    seqs = {}

    nod_a = interp_waypoints([0, 45, 0, -45, 0], 1.5 * step_scale)
    seqs["nod"] = {"quats_local": _local_quats(nod_a, (1, 0, 0)),
                   "trans": [(0.0, 0.0, 0.0)] * len(nod_a), "kind": "flex"}

    roll_a = interp_waypoints([0, 90, 0, -90, 0], 2.0 * step_scale)
    seqs["roll"] = {"quats_local": _local_quats(roll_a, (0, 0, 1)),
                    "trans": [(0.0, 0.0, 0.0)] * len(roll_a), "kind": "roll"}

    sw = interp_waypoints([0, 0.08, 0], 0.002 * step_scale)
    seqs["sweep"] = {"quats_local": [_axis_angle_quat((0, 0, 1), 0.0)] * len(sw),
                     "trans": [(s, 0.0, 0.0) for s in sw], "kind": "sweep"}

    # Mixed flex+roll: 2-DOF waypoint interpolation with a per-frame cap.
    wps = [(0.0, 0.0), (30.0, 45.0), (0.0, 0.0)]
    mixed_flex, mixed_roll = [wps[0][0]], [wps[0][1]]
    for (f0, r0), (f1, r1) in zip(wps[:-1], wps[1:]):
        n = max(1, int(math.ceil(max(abs(f1 - f0), abs(r1 - r0))
                                 / (2.0 * step_scale))))
        for k in range(1, n + 1):
            mixed_flex.append(f0 + (f1 - f0) * k / n)
            mixed_roll.append(r0 + (r1 - r0) * k / n)
    mixed_q = [qmul(_axis_angle_quat((1, 0, 0), f),
                    _axis_angle_quat((0, 0, 1), r))
               for f, r in zip(mixed_flex, mixed_roll)]
    seqs["mixed"] = {"quats_local": mixed_q,
                     "trans": [(0.0, 0.0, 0.0)] * len(mixed_q),
                     "kind": "mixed"}

    big_a = interp_waypoints([0, 180, 360], 3.0 * step_scale)
    big_q = _local_quats(big_a, (0, 0, 1))
    seqs["large_roll"] = {"quats_local": big_q,
                          "trans": [(0.0, 0.0, 0.0)] * len(big_q),
                          "kind": "large"}
    # Same rotations, but a contiguous block is branch-negated (q -> -q) to
    # simulate a tracker double-cover crossing: output must not jump.
    flip_q = [list(q) for q in big_q]
    lo, hi = len(flip_q) // 3, 2 * len(flip_q) // 3
    for i in range(lo, hi):
        flip_q[i] = [-flip_q[i][0], -flip_q[i][1],
                     -flip_q[i][2], -flip_q[i][3]]
    seqs["qflip"] = {"quats_local": flip_q,
                     "trans": [(0.0, 0.0, 0.0)] * len(flip_q),
                     "kind": "large"}

    # Nod with a simultaneous lateral translation (translation-additivity).
    n2 = len(nod_a)
    tr = np.interp(list(range(n2)), [0, n2 // 2, n2 - 1], [0, 0.05, 0]).tolist()
    seqs["nod_trans"] = {"quats_local": _local_quats(nod_a, (1, 0, 0)),
                         "trans": [(s, 0.0, 0.0) for s in tr],
                         "kind": "flex_trans"}
    return seqs


def realize_trajectory(r0q, seq, r, yaw, c0=C0):
    """World poses + per-mode browser deltas for one (R0, sequence)."""
    n = len(seq["quats_local"])
    poses_q, poses_p = [], []
    for ql, t in zip(seq["quats_local"], seq["trans"]):
        qw = qmul(list(r0q), list(ql))
        c = [c0[0] + t[0], c0[1] + t[1], c0[2] + t[2]]
        poses_q.append(qw)
        poses_p.append(pivot_pose(qw, c, r))
    p0, q0 = poses_p[0], poses_q[0]
    deltas = {}
    for mode in MODES:
        off = None if mode == "Off" else list(r)
        deltas[mode] = [compute_grab_delta_py(p, q, p0, q0, yaw, off, mode)
                        for p, q in zip(poses_p, poses_q)]
    return {"q": poses_q, "p": poses_p, "deltas": deltas}


def _vnorm(v):
    return float(np.linalg.norm(np.asarray(v, dtype=float)))


def _vdiff(a, b):
    return float(np.linalg.norm(np.asarray(a, dtype=float)
                                - np.asarray(b, dtype=float)))


def summarize_deltas(deltas):
    """Aggregate metrics per mode: net/RMS/path/max-step + cross-mode diffs."""
    arr = {m: np.asarray(d, dtype=float) for m, d in deltas.items()}
    per_mode = {}
    for m, a in arr.items():
        step = np.linalg.norm(np.diff(a, axis=0), axis=1) if len(a) > 1 else np.zeros(0)
        per_mode[m] = {
            "net_m": _vnorm(a[-1]),
            "rms_m": float(np.sqrt(np.mean(np.sum(a ** 2, axis=1)))),
            "max_m": float(np.max(np.linalg.norm(a, axis=1))),
            "path_m": float(np.sum(step)),
            "max_step_m": float(np.max(step)) if len(step) else 0.0,
            "net_vec_m": [float(v) for v in a[-1]],
        }
    pairs = {}
    for a, b in (("Roll Only", "Off"), ("Roll Only", "Full"), ("Full", "Off")):
        d = np.linalg.norm(arr[a] - arr[b], axis=1)
        pairs[f"{a}~{b}"] = {"max_m": float(np.max(d)),
                             "rms_m": float(np.sqrt(np.mean(d ** 2)))}
    return {"per_mode": per_mode, "pairs": pairs}


# --------------------------------------------------------------------------
# Section 2: cross-check vs the real JS implementation
# --------------------------------------------------------------------------

def build_cross_check_cases():
    yaw0 = [0.0, 0.0, 0.0, 1.0]
    yaw45 = _axis_angle_quat((0, 1, 0), 45.0)
    yaw90 = _axis_angle_quat((0, 1, 0), 90.0)
    yawm30 = _axis_angle_quat((0, 1, 0), -30.0)
    r0s = {"I": [0, 0, 0, 1], "RX30": _axis_angle_quat((1, 0, 0), 30.0),
           "RY-60": _axis_angle_quat((0, 1, 0), -60.0)}
    rots = {
        "rx45": _axis_angle_quat((1, 0, 0), 45.0),
        "rz60": _axis_angle_quat((0, 0, 1), 60.0),
        "ry30": _axis_angle_quat((0, 1, 0), 30.0),
        "mix": qmul(_axis_angle_quat((1, 0, 0), 30.0),
                    _axis_angle_quat((0, 0, 1), 40.0)),
        "rx180": _axis_angle_quat((1, 0, 0), 180.0),
        "rz179": _axis_angle_quat((0, 0, 1), 179.0),
    }
    trans = {"zero": [0.0, 0.0, 0.0], "d1": [0.05, -0.03, 0.02]}
    modes = ["Off", "Roll Only", "Full", "On", None]
    yaws = {"y0": yaw0, "y45": yaw45, "y90": yaw90, "ym30": yawm30}
    cases, desc = [], []
    r = list(R_FIXTURE)
    # Core grid: R0 x local-rot x mode at yaw45 with translation.
    for r0n, r0 in r0s.items():
        for rtn, ql in rots.items():
            q = qmul(r0, ql)
            c = [C0[0] + trans["d1"][0], C0[1] + trans["d1"][1],
                 C0[2] + trans["d1"][2]]
            p = pivot_pose(q, c, r)
            p0 = pivot_pose(r0, list(C0), r)
            for m in modes:
                cases.append({"position": p, "quaternion": q,
                              "grabStartPosition": p0,
                              "grabStartQuaternion": r0,
                              "grabYaw": yaw45,
                              "pivotOffset": None if m == "Off" else list(r),
                              "mode": m})
                desc.append(f"{r0n}/{rtn}/{m}/y45/d1")
    # Yaw sweep for one rotation/mode pair.
    q = qmul(r0s["RX30"], rots["mix"])
    p = pivot_pose(q, [C0[0] + 0.05, C0[1] - 0.03, C0[2] + 0.02], r)
    p0 = pivot_pose(r0s["RX30"], list(C0), r)
    for yn, yw in yaws.items():
        for m in ("Roll Only", "Full"):
            cases.append({"position": p, "quaternion": q,
                          "grabStartPosition": p0,
                          "grabStartQuaternion": r0s["RX30"],
                          "grabYaw": yw,
                          "pivotOffset": list(r), "mode": m})
            desc.append(f"RX30/mix/{m}/{yn}/d1")
    # q/-q branch pair + zero-translation roll + null-offset default mode.
    qn = rots["rz60"]
    pn = pivot_pose(qn, list(C0), r)
    p0n = pivot_pose([0, 0, 0, 1], list(C0), r)
    for i, qq in enumerate((qn, [-qn[0], -qn[1], -qn[2], -qn[3]])):
        cases.append({"position": pn, "quaternion": qq,
                      "grabStartPosition": p0n,
                      "grabStartQuaternion": [0, 0, 0, 1],
                      "grabYaw": yaw0, "pivotOffset": list(r),
                      "mode": "Roll Only"})
        desc.append(f"I/rz60{'/-q' if i else ''}/Roll Only/y0/d0")
    cases.append({"position": pn, "quaternion": qn,
                  "grabStartPosition": p0n,
                  "grabStartQuaternion": [0, 0, 0, 1],
                  "grabYaw": yaw0, "pivotOffset": None, "mode": None})
    desc.append("I/rz60/null-offset+default-mode/y0/d0")
    return cases, desc


def run_cross_check(node_bin, probe_path, tmpdir):
    cases, desc = build_cross_check_cases()
    cases_path = Path(tmpdir) / "b65_cases.json"
    out_path = Path(tmpdir) / "b65_probe_out.json"
    cases_path.write_text(json.dumps(cases), encoding="utf-8")
    proc = subprocess.run([node_bin, str(probe_path),
                           str(cases_path), str(out_path)],
                          capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"node probe failed: {proc.stdout}\n{proc.stderr}")
    js_results = json.loads(out_path.read_text(encoding="utf-8"))["results"]
    assert len(js_results) == len(cases), "probe/case count mismatch"
    errs, rows = [], []
    for i, (c, j) in enumerate(zip(cases, js_results)):
        py = compute_grab_delta_py(c["position"], c["quaternion"],
                                   c["grabStartPosition"],
                                   c["grabStartQuaternion"], c["grabYaw"],
                                   c["pivotOffset"], c["mode"])
        err = _vdiff(py, j)
        errs.append(err)
        rows.append({"case": desc[i], "err_m": err,
                     "py_m": py, "js_m": [float(v) for v in j]})
    report = {"n_cases": len(cases), "max_err_m": float(max(errs)),
              "mean_err_m": float(sum(errs) / len(errs)),
              "tol_m": 1e-9,
              "pass": bool(max(errs) < 1e-9), "rows": rows}
    return report


# --------------------------------------------------------------------------
# Section 3: controller-side verification
# --------------------------------------------------------------------------

CHECKS = []


def check(name, ok, detail):
    CHECKS.append({"name": name, "pass": bool(ok), "detail": str(detail)})
    return bool(ok)


def controller_verification(step_scale=1.0, r0_names=None):
    r0_names = r0_names or list(R0_SET)
    seqs = build_sequences(step_scale)
    yaw = [0.0, 0.0, 0.0, 1.0]
    r = list(R_FIXTURE)
    table = {}
    for r0n in r0_names:
        r0q = R0_SET[r0n]
        table[r0n] = {}
        for sname, seq in seqs.items():
            if seq["kind"] == "singular":
                continue
            traj = realize_trajectory(r0q, seq, r, yaw)
            table[r0n][sname] = {
                "n_frames": len(traj["q"]),
                "summary": summarize_deltas(traj["deltas"]),
                "deltas": {m: [[float(v) for v in row] for row in d]
                           for m, d in traj["deltas"].items()},
            }
        T = table[r0n]
        S = lambda s: T[s]["summary"]  # noqa: E731
        # A1 pure nod: Roll==Off, Full residual ~0, Off clearly non-zero.
        check(f"[{r0n}/nod] Roll~Off<1e-9",
              S("nod")["pairs"]["Roll Only~Off"]["max_m"] < 1e-9,
              f"max={S('nod')['pairs']['Roll Only~Off']['max_m']:.3e} m")
        check(f"[{r0n}/nod] Full residual<1e-9",
              S("nod")["per_mode"]["Full"]["max_m"] < 1e-9,
              f"max={S('nod')['per_mode']['Full']['max_m']:.3e} m")
        check(f"[{r0n}/nod] Off non-zero>5mm",
              S("nod")["per_mode"]["Off"]["max_m"] > 0.005,
              f"max={S('nod')['per_mode']['Off']['max_m'] * 1000:.2f} mm")
        # A2 pure roll: Roll==Full, Full residual ~0, Off non-zero.
        check(f"[{r0n}/roll] Roll~Full<1e-9",
              S("roll")["pairs"]["Roll Only~Full"]["max_m"] < 1e-9,
              f"max={S('roll')['pairs']['Roll Only~Full']['max_m']:.3e} m")
        check(f"[{r0n}/roll] Full residual<1e-9",
              S("roll")["per_mode"]["Full"]["max_m"] < 1e-9,
              f"max={S('roll')['per_mode']['Full']['max_m']:.3e} m")
        check(f"[{r0n}/roll] Off non-zero>5mm",
              S("roll")["per_mode"]["Off"]["max_m"] > 0.005,
              f"max={S('roll')['per_mode']['Off']['max_m'] * 1000:.2f} mm")
        # A3 sweep: all modes bit-identical up to fp.
        for pair in ("Roll Only~Off", "Roll Only~Full", "Full~Off"):
            check(f"[{r0n}/sweep] {pair}<1e-12",
                  S("sweep")["pairs"][pair]["max_m"] < 1e-12,
                  f"max={S('sweep')['pairs'][pair]['max_m']:.3e} m")
        check(f"[{r0n}/sweep] net 8cm preserved",
              abs(S("sweep")["per_mode"]["Full"]["path_m"] - 0.16) < 0.005,
              f"path={S('sweep')['per_mode']['Full']['path_m'] * 1000:.1f} mm")
        # A4 mixed: genuine third behavior + continuous.
        dF = S("mixed")["pairs"]["Roll Only~Full"]["max_m"]
        dO = S("mixed")["pairs"]["Roll Only~Off"]["max_m"]
        check(f"[{r0n}/mixed] Roll distinct from Full&Off",
              dF > 1e-6 and dO > 1e-6,
              f"dFull={dF * 1000:.3f}mm dOff={dO * 1000:.3f}mm")
        check(f"[{r0n}/mixed] max step<5mm",
              S("mixed")["per_mode"]["Roll Only"]["max_step_m"] < 0.005,
              f"max_step={S('mixed')['per_mode']['Roll Only']['max_step_m'] * 1000:.3f} mm")
        # A5 large roll: continuous across +-pi; qflip identical.
        for s in ("large_roll", "qflip"):
            check(f"[{r0n}/{s}] max step<10mm",
                  S(s)["per_mode"]["Roll Only"]["max_step_m"] < 0.010,
                  f"max_step={S(s)['per_mode']['Roll Only']['max_step_m'] * 1000:.3f} mm")
        dflip = _vdiff(np.asarray(T["large_roll"]["deltas"]["Roll Only"]),
                       np.asarray(T["qflip"]["deltas"]["Roll Only"]))
        check(f"[{r0n}] qflip identical<1e-12", dflip < 1e-12,
              f"max_diff={dflip:.3e} m")
        # A7 translation additivity: (nod_trans - nod) identical across modes.
        a = np.asarray(T["nod_trans"]["deltas"]["Off"]) \
            - np.asarray(T["nod"]["deltas"]["Off"])
        b = np.asarray(T["nod_trans"]["deltas"]["Roll Only"]) \
            - np.asarray(T["nod"]["deltas"]["Roll Only"])
        c = np.asarray(T["nod_trans"]["deltas"]["Full"]) \
            - np.asarray(T["nod"]["deltas"]["Full"])
        dab = float(np.max(np.linalg.norm(a - b, axis=1)))
        dac = float(np.max(np.linalg.norm(a - c, axis=1)))
        check(f"[{r0n}/nod_trans-nod] translation identical<1e-9",
              dab < 1e-9 and dac < 1e-9,
              f"dRoll={dab:.3e} dFull={dac:.3e} m")
    # A6 singular inputs (reference identity, discrete poses).
    sing = singular_checks()
    return {"table": table, "singular": sing}


def singular_checks():
    r = list(R_FIXTURE)
    yaw = [0.0, 0.0, 0.0, 1.0]
    q0 = [0.0, 0.0, 0.0, 1.0]
    p0 = pivot_pose(q0, list(C0), r)
    poses = {
        "rx180_exact": _axis_angle_quat((1, 0, 0), 180.0),
        "rx179.9": _axis_angle_quat((1, 0, 0), 179.9),
        "rz180": _axis_angle_quat((0, 0, 1), 180.0),
    }
    rows = {}
    for name, q in poses.items():
        c = [C0[0] + 0.002, C0[1], C0[2]]
        p = pivot_pose(q, c, r)
        outs = {}
        for m in MODES:
            off = None if m == "Off" else list(r)
            v = compute_grab_delta_py(p, q, p0, q0, yaw, off, m)
            outs[m] = {"vec": [float(x) for x in v],
                       "finite": bool(all(math.isfinite(x) for x in v))}
        rows[name] = outs
        check(f"[singular/{name}] finite in all modes",
              all(o["finite"] for o in outs.values()),
              f"{{m: {outs[m]['vec']} for m in outs}}".replace(
                  "{m: ", "").replace(" for m in outs}", ""))
        if name == "rx180_exact":
            d = _vdiff(outs["Roll Only"]["vec"], outs["Off"]["vec"])
            check("[singular/rx180] Roll==Off(raw)<1e-9", d < 1e-9,
                  f"diff={d:.3e} m")
    # Negated singular quaternion: identical output.
    q = poses["rx180_exact"]
    qn = [-q[0], -q[1], -q[2], -q[3]]
    p = pivot_pose(q, list(C0), r)
    a = compute_grab_delta_py(p, q, p0, q0, yaw, list(r), "Roll Only")
    b = compute_grab_delta_py(p, qn, p0, q0, yaw, list(r), "Roll Only")
    check("[singular/rx180] q/-q identical<1e-12", _vdiff(a, b) < 1e-12,
          f"diff={_vdiff(a, b):.3e} m")
    return rows


# --------------------------------------------------------------------------
# Section 4: robot-side 30 Hz replay (needs lerobot+placo; lazy imports)
# --------------------------------------------------------------------------

def rotvec_to_quat_xyzw(rotvec):
    rv = np.asarray(rotvec, dtype=float)
    angle = float(np.linalg.norm(rv))
    if angle < 1e-12:
        return [0.0, 0.0, 0.0, 1.0]
    axis = rv / angle
    s = math.sin(angle / 2.0)
    return [float(axis[0] * s), float(axis[1] * s), float(axis[2] * s),
            float(math.cos(angle / 2.0))]


def rotvec_to_matrix(rotvec):
    rv = np.asarray(rotvec, dtype=float)
    angle = float(np.linalg.norm(rv))
    if angle < 1e-12:
        return np.eye(3)
    x, y, z = rv / angle
    skew = np.array(((0.0, -z, y), (z, 0.0, -x), (-y, x, 0.0)))
    return (np.eye(3) + math.sin(angle) * skew
            + (1.0 - math.cos(angle)) * (skew @ skew))


def matrix_to_rotvec_deg(matrix):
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


class VirtualClock:
    def __init__(self):
        self.t = 1_700_000_000.0
        self._real = time.time

    def __enter__(self):
        time.time = self.now
        return self

    def __exit__(self, *exc):
        time.time = self._real
        return False

    def now(self):
        return self.t

    def tick(self):
        self.t += DT


def make_pipeline(mode, observer=None):
    """Production-faithful pipeline assembly (cf. b64_live_replay_30hz.py).

    Natural Arc ON; only the wrist_pivot_mode token varies per run.
    """
    from telerobot.controller.kinematics import SORobotKinematics
    from telerobot.controller.vr_processor import build_vr_to_arm_processor

    kinematics = SORobotKinematics(list(MOTORS_6))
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
        wrist_pivot_mode=mode,
        wrist_pivot_offset=tuple(R_FIXTURE),
        wrist_pivot_hand=PIVOT_HAND,
        natural_wrist_arc=True,
        ee_observer=observer,
    )
    return pipeline, kinematics


def load_urdf_limits_deg():
    import xml.etree.ElementTree as ET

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


def fk_tcp(kinematics, q_deg):
    t = np.asarray(kinematics.forward_kinematics(list(q_deg)), dtype=float)
    return t[:3, 3].copy(), t[:3, :3].copy()


def shared_pivot_at(kinematics, q_deg):
    from telerobot.controller.teleop_math import shared_wrist_pivot

    fk_tcp(kinematics, q_deg)
    robot = getattr(kinematics, "robot")
    flex = np.asarray(robot.get_T_world_frame("wrist_link"), dtype=float)
    roll = np.asarray(robot.get_T_world_frame("gripper_link"), dtype=float)
    flex_axis = flex[:3, :3] @ np.array((0.0, 0.0, 1.0))
    roll_axis = roll[:3, :3] @ np.array((0.0, 0.0, 1.0))
    return shared_wrist_pivot(flex[:3, 3], flex_axis, roll[:3, 3], roll_axis)


def run_robot_closed_loop(packets, mode, limits, clock):
    """Closed loop over prebuilt packets [{pos:[..], rot:[x,y,z,w]}]."""
    holder = {}
    pipeline, kinematics = make_pipeline(
        mode, observer=lambda phase, action: holder.__setitem__(
            phase, {k: float(v) for k, v in action.items()
                    if isinstance(k, str) and k.startswith("ee.")}))
    q = list(Q_START_DEG)
    frames = []
    for i, pkt in enumerate(packets):
        clock.tick()
        action = {"enabled": True, "pos": list(pkt["pos"]),
                  "rot": list(pkt["rot"]), "joystickX": 0.0,
                  "trigger": 0.5}
        obs = {m + ".pos": q[j] for j, m in enumerate(MOTORS_6)}
        holder.clear()
        out = pipeline((dict(action), dict(obs)))
        q_prev = list(q)
        clipped = []
        for j, m in enumerate(MOTORS_6):
            raw = float(out.get(m + ".pos", q[j]))
            lo, hi = limits[m]
            cc = min(max(raw, lo), hi)
            if cc != raw:
                clipped.append(m)
            q[j] = cc
        before = np.array([holder["before"][k] for k in ("ee.x", "ee.y", "ee.z")])
        after = np.array([holder["after"][k] for k in ("ee.x", "ee.y", "ee.z")])
        ori_after = np.array([holder["after"][k]
                              for k in ("ee.wx", "ee.wy", "ee.wz")])
        clip_m = float(np.linalg.norm(after - before))
        tcp, tcp_rot = fk_tcp(kinematics, q)
        pivot, gap = shared_pivot_at(kinematics, q)
        t_des_rot = rotvec_to_matrix(ori_after)
        frames.append({
            "i": i, "pos_in": [float(v) for v in pkt["pos"]],
            "rot_in": [float(v) for v in pkt["rot"]],
            "target_before": [float(v) for v in before],
            "target_after": [float(v) for v in after],
            "ori_after": [float(v) for v in ori_after],
            "clamp_active": bool(clip_m > CLAMP_EPS_M),
            "clip_m": clip_m,
            "q": [float(v) for v in q],
            "dq": [float(q[j] - q_prev[j]) for j in range(5)],
            "tcp": [float(v) for v in tcp],
            "pivot": [float(v) for v in pivot],
            "axis_gap": float(gap),
            "pos_resid_mm": float(np.linalg.norm(after - tcp) * 1000.0),
            "ori_resid_deg": float(matrix_to_rotvec_deg(tcp_rot.T @ t_des_rot)),
            "urdf_clipped": list(clipped),
            "nan_inf": bool((not np.all(np.isfinite(q)))
                            or (not np.all(np.isfinite(tcp)))),
        })
    return frames


def analyze_robot_run(frames, peaks):
    dq = np.array([f["dq"] for f in frames])
    adq = np.abs(dq)
    tcp = np.array([f["tcp"] for f in frames])
    tcp_step = np.linalg.norm(np.diff(tcp, axis=0), axis=1) * 1000.0
    tb = np.array([f["target_before"] for f in frames])
    tb_step = np.linalg.norm(np.diff(tb, axis=0), axis=1) * 1000.0
    piv = np.array([f["pivot"] for f in frames])
    piv_disp = np.linalg.norm(piv - piv[0], axis=1) * 1000.0
    pos_jumps, ori_jumps = [], []
    for i in range(1, len(frames)):
        if tb_step[i - 1] > POS_JUMP_WARN_M * 1000.0:
            pos_jumps.append((i, float(tb_step[i - 1])))
        r0 = rotvec_to_matrix(np.array(frames[i - 1]["ori_after"]))
        r1 = rotvec_to_matrix(np.array(frames[i]["ori_after"]))
        d = matrix_to_rotvec_deg(r0.T @ r1)
        if d > ORI_JUMP_WARN_DEG:
            ori_jumps.append((i, round(d, 3)))
    flips_expected, flips_unexpected = [], []
    for j in range(5):
        prev = 0
        for i, f in enumerate(frames):
            d = f["dq"][j]
            s = 0 if abs(d) < SIGN_FLIP_MIN_DEG else int(np.sign(d))
            if s != 0 and prev != 0 and s != prev:
                near = any(abs(i - p) <= 2 for p in peaks)
                (flips_expected if near else flips_unexpected).append((ARM5[j], i))
            if s != 0:
                prev = s
    active = [f["clamp_active"] for f in frames]
    prox = np.linalg.norm(adq[:, :3], axis=1)

    wrist = np.linalg.norm(adq[:, 3:5], axis=1)
    denom = prox + wrist
    dom = np.divide(wrist, denom, out=np.zeros_like(wrist),
                    where=denom > 1e-9)
    return {
        "n": len(frames),
        "mean_abs_dq_deg": [float(v) for v in adq.mean(axis=0)],
        "max_abs_dq_deg": [float(v) for v in adq.max(axis=0)],
        "prox_path_deg": float(np.sum(prox)),
        "wrist_path_deg": float(np.sum(wrist)),
        "mean_wrist_dominance": float(dom.mean()),
        "pivot_disp_max_mm": float(piv_disp.max()) if len(piv_disp) else 0.0,
        "pivot_disp_final_mm": float(piv_disp[-1]) if len(piv_disp) else 0.0,
        "tcp_path_mm": float(tcp_step.sum()) if len(tcp_step) else 0.0,
        "max_tcp_step_mm": float(tcp_step.max()) if len(tcp_step) else 0.0,
        "max_target_step_mm": float(tb_step.max()) if len(tb_step) else 0.0,
        "pos_jumps": pos_jumps,
        "ori_jumps": ori_jumps,
        "flips_expected": flips_expected,
        "flips_unexpected": flips_unexpected,
        "clamp_frames": int(sum(active)),
        "max_clip_mm": float(max([f["clip_m"] for f in frames]) * 1000.0),
        "nan_frames": [f["i"] for f in frames if f["nan_inf"]],
        "urdf_clip_frames": [(f["i"], f["urdf_clipped"]) for f in frames
                             if f["urdf_clipped"]],
        "max_pos_resid_mm": float(max(f["pos_resid_mm"] for f in frames)),
        "mean_pos_resid_mm": float(np.mean([f["pos_resid_mm"] for f in frames])),
        "max_ori_resid_deg": float(max(f["ori_resid_deg"] for f in frames)),
    }


def mapper_translation_probe(deltas_by_mode, quat_fixed):
    """Feed each mode's compensated pos deltas (fixed orientation) through a
    fresh smoothing-Off mapper and compare backend translation targets.

    Proves the translation component enters the robot mapping identically:
    no rotation, no double application of the offset.
    """
    from telerobot.controller.vr_processor import MapVRActionToRobotAction

    targets = {}
    for mode, deltas in deltas_by_mode.items():
        m = MapVRActionToRobotAction(motion_smoothing="Off")
        seq_targets = []
        for d in deltas:
            out = m.action({"enabled": True, "pos": list(d),
                            "rot": list(quat_fixed), "joystickX": 0.0,
                            "trigger": 0.5})
            seq_targets.append([out["target_x"], out["target_y"],
                                out["target_z"]])
        targets[mode] = seq_targets
    arr = {m: np.asarray(t, dtype=float) for m, t in targets.items()}
    diffs = {}
    for a, b in (("Roll Only", "Off"), ("Roll Only", "Full"),
                 ("Full", "Off")):
        d = np.linalg.norm(arr[a] - arr[b], axis=1)
        diffs[f"{a}~{b}"] = float(np.max(d))
    return {"targets": {m: [[float(v) for v in row] for row in t]
                        for m, t in targets.items()},
            "max_diffs_m": diffs}


def peaks_of(vals):
    peaks = []
    for i in range(1, len(vals) - 1):
        d0 = vals[i] - vals[i - 1]
        d1 = vals[i + 1] - vals[i]
        if abs(d0) > 1e-12 and abs(d1) > 1e-12 and np.sign(d0) != np.sign(d1):
            peaks.append(i)
    return peaks


def robot_replay(step_scale=1.0):
    from telerobot import __file__ as _tloc
    print(f"[robot] telerobot from {_tloc}", flush=True)
    limits = load_urdf_limits_deg()
    seqs = build_sequences(step_scale)
    robot_seqs = ["nod", "roll", "sweep", "mixed", "large_roll", "qflip"]
    yaw = [0.0, 0.0, 0.0, 1.0]
    r = list(R_FIXTURE)
    report = {"sequences": {}}
    clock = VirtualClock()
    with clock:
        for sname in robot_seqs:
            seq = seqs[sname]
            entry = {"kind": seq["kind"], "r0s": {}}
            for r0n in ROBOT_R0S:
                traj = realize_trajectory(R0_SET[r0n], seq, r, yaw)
                packets = {m: [{"pos": d, "rot": q}
                               for d, q in zip(dlist, traj["q"])]
                           for m, dlist in traj["deltas"].items()}
                # Commanded reversal indices from the local-angle profile.
                prof = [math.degrees(2 * math.atan2(
                    math.hypot(q[0], q[1], q[2]), abs(q[3])))
                    for q in seq["quats_local"]]
                run_entry = {"n_frames": len(packets["Off"]),
                             "peaks": peaks_of(prof), "modes": {}}
                for mode in MODES:
                    frames = run_robot_closed_loop(
                        packets[mode], mode, limits, clock)
                    run_entry["modes"][mode] = {
                        "analysis": analyze_robot_run(
                            frames, run_entry["peaks"]),
                        "frames": frames,
                    }
                # Robot-level mode comparisons (TCP paths + joints).
                tcp = {m: np.asarray([f["tcp"] for f in
                                      run_entry["modes"][m]["frames"]])
                       for m in MODES}
                joints = {m: np.asarray([f["q"][:5] for f in
                                         run_entry["modes"][m]["frames"]])
                          for m in MODES}
                comp = {}
                for a, b in (("Roll Only", "Off"), ("Roll Only", "Full")):
                    comp[f"tcp_{a}~{b}_rms_mm"] = float(np.sqrt(np.mean(
                        np.sum((tcp[a] - tcp[b]) ** 2, axis=1))) * 1000.0)
                    comp[f"tcp_{a}~{b}_max_mm"] = float(
                        np.max(np.linalg.norm(tcp[a] - tcp[b], axis=1))
                        * 1000.0)
                    comp[f"joints_{a}~{b}_rms_deg"] = float(np.sqrt(np.mean(
                        (joints[a] - joints[b]) ** 2)))
                run_entry["robot_comparison"] = comp
                entry["r0s"][r0n] = run_entry
                ana = {m: run_entry["modes"][m]["analysis"] for m in MODES}
                print(f"[robot] {sname}/{r0n} n={run_entry['n_frames']} "
                      + " | ".join(
                          f"{m}: prox={a['prox_path_deg']:.1f}d "
                          f"wrist={a['wrist_path_deg']:.1f}d "
                          f"tcp={a['tcp_path_mm']:.1f}mm "
                          f"clamp={a['clamp_frames']} "
                          f"res={a['max_pos_resid_mm']:.2f}mm/"
                          f"{a['max_ori_resid_deg']:.2f}d "
                          f"unexp={len(a['flips_unexpected'])} "
                          f"jmp={len(a['pos_jumps'])}/{len(a['ori_jumps'])}"
                          for m, a in ana.items()), flush=True)
            report["sequences"][sname] = entry
        # Translation-into-mapping probe on the sweep (fixed orientation).
        sweep = seqs["sweep"]
        traj = realize_trajectory(R0_SET["identity"], sweep, r, yaw)
        report["mapper_probe_sweep"] = mapper_translation_probe(
            traj["deltas"], traj["q"][0])
        print("[robot] mapper sweep max diffs (m):",
              {k: f"{v:.3e}"
               for k, v in report["mapper_probe_sweep"]["max_diffs_m"].items()},
              flush=True)
    return report


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--output", default=None)
    ap.add_argument("--node", default="node")
    ap.add_argument("--probe", default=str(PROBE_DEFAULT))
    ap.add_argument("--skip-cross-check", action="store_true")
    ap.add_argument("--skip-robot", action="store_true")
    ap.add_argument("--quick", action="store_true",
                    help="fewer R0s + coarser 30 Hz steps (iteration only)")
    args = ap.parse_args()

    if args.output:
        out_path = Path(args.output)
    elif Path("/home/pavlo").is_dir():
        out_path = Path("/home/pavlo/b65_pivot_mode_characterization_results.json")
    else:
        out_path = Path(tempfile.gettempdir()) / \
            "b65_pivot_mode_characterization_results.json"

    step = 2.0 if args.quick else 1.0
    r0_names = ["identity", "rx30", "ry-60"] if args.quick else list(R0_SET)
    if args.quick:
        globals()["ROBOT_R0S"] = ("identity",)

    report = {"config": {
        "offset_m": list(R_FIXTURE), "pivot_c0_m": list(C0), "dt_s": DT,
        "r0_set": r0_names,
        "robot_r0s": list(ROBOT_R0S) if not args.quick else ["identity"],
        "mapping": "flex=local-X->backend-wy; roll=local-Z->backend-wz; "
                   "pos remap (-pz,-px,py); grab-yaw identity for trajectories",
        "quick": args.quick, "node": args.node, "probe": args.probe,
    }}

    if not args.skip_cross_check:
        if args.quick:
            print("[xcheck] skipped (--quick implies controller focus)", flush=True)
            report["cross_check"] = {"skipped": "quick"}
        else:
            with tempfile.TemporaryDirectory(prefix="b65x_") as tmp:
                report["cross_check"] = run_cross_check(
                    args.node, args.probe, tmp)
            xc = report["cross_check"]
            print(f"[xcheck] n={xc['n_cases']} max_err={xc['max_err_m']:.3e} m "
                  f"(tol 1e-9) -> {'PASS' if xc['pass'] else 'FAIL'}", flush=True)
            check("cross-check<1e-9", xc["pass"],
                  f"max_err={xc['max_err_m']:.3e} m over {xc['n_cases']} cases")
    else:
        report["cross_check"] = {"skipped": True}

    ctrl = controller_verification(step_scale=step, r0_names=r0_names)
    report["controller"] = ctrl
    nfly = sum(1 for s in ("nod", "roll", "sweep", "mixed", "large_roll",
                           "qflip", "nod_trans") for _ in [s])
    print(f"[controller] {len(r0_names)} R0s x {nfly} seqs, "
          f"{sum(len(v) for v in ctrl['table'].values())} runs", flush=True)

    if args.skip_robot:
        report["robot"] = {"skipped": True}
    else:
        report["robot"] = robot_replay(step_scale=step)

    report["checks"] = CHECKS
    npass = sum(1 for c in CHECKS if c["pass"])
    print(f"[checks] {npass}/{len(CHECKS)} PASS", flush=True)
    for c in CHECKS:
        if not c["pass"]:
            print(f"  FAIL {c['name']}: {c['detail']}", flush=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    print(f"wrote {out_path}", flush=True)
    if npass != len(CHECKS):
        print(f"{len(CHECKS) - npass} CHECK(S) FAILED", flush=True)
        return 1
    print("ALL CHECKS PASSED", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

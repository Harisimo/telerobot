"""D2C offline rate-invariance measurement (30 Hz vs 60 Hz OneEuro response).

Measurement only: builds the real production pipeline
(mapper -> MotionSmoother/Balanced OneEuro -> EEReferenceAndDelta ->
EEBoundsAndSafety -> IK) with the same fake-kinematics path as
tests/test_d2a_cadence_parity.py, drives it with an identical synthetic
wall-clock source for three consumption patterns, and quantifies whether
re-processing the same source pose on an intervening 60 Hz tick changes the
effective smoothing response versus 30 Hz.

IK note: the production SO-101 solver (SORobotKinematics) requires the
placo QP stack plus robot hardware description and cannot be constructed in
this offline repo; the affine FakeKinematics from the D2A parity test is
used instead. All rate-invariance metrics are computed on Cartesian
targets upstream of IK, so the substitution cannot bias the answer; IK
outputs are only checked for finiteness.

Run: python -m pytest tests/test_d2c_rate_invariance.py -q
Outputs: %TEMP%\\d2c\\d2c_rate_invariance_results.json + per-pattern CSVs.
"""

from __future__ import annotations

import csv
import json
import math
import os
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

pytest.importorskip("lerobot")

# ----------------------------------------------------------------------------
# Deterministic scenario constants (all seconds / meters).
# ----------------------------------------------------------------------------
STEP_AMP_M = 0.035          # 35 mm mapped step amplitude
RAMP_V_M_S = 0.20           # 200 mm/s constant-velocity segment
T_STEP0 = 0.30              # step starts (after 0.3 s stationary)
T_STEP1 = 0.35              # raised-cosine step ends (50 ms)
T_RAMP0 = 0.55              # ramp starts (200 ms dwell at STEP_AMP)
T_RAMP1 = 0.75              # ramp ends (+40 mm -> 75 mm total)
T_END = 1.35                # run end (0.6 s final hold)
SRC_PERIOD = 1.0 / 36.0     # ~36 distinct source poses/s (27.78 ms)
DUP_GAP = 0.0004            # duplicate re-send ~0.4 ms later
TICK_30 = 0.0335            # 30 Hz consumer tick
TICK_60 = 0.0168            # 60 Hz consumer tick
CLAMP_OFF_M = 10.0          # huge EE step limit => safety clamp isolated (Off)


def ideal_mapped_z(t: float) -> float:
    """Ideal (unsmoothed, latched) mapped target z in meters."""
    if t < T_STEP0:
        return 0.0
    if t < T_STEP1:
        u = (t - T_STEP0) / (T_STEP1 - T_STEP0)
        return STEP_AMP_M * 0.5 * (1.0 - math.cos(math.pi * u))
    if t < T_RAMP0:
        return STEP_AMP_M
    if t < T_RAMP1:
        return STEP_AMP_M + RAMP_V_M_S * (t - T_RAMP0)
    return STEP_AMP_M + RAMP_V_M_S * (T_RAMP1 - T_RAMP0)


def build_source_sends():
    """Duplicate-send wall-clock input: each distinct 36 Hz pose sent twice.

    Returns list of (send_time, pose_z); both sends of a pair carry the
    identical pose value (browser duplication), sampled at the pair start.
    """
    sends = []
    k = 0
    while True:
        t0 = k * SRC_PERIOD
        if t0 > T_END + SRC_PERIOD:
            break
        z = ideal_mapped_z(t0)
        sends.append((t0, z))
        sends.append((t0 + DUP_GAP, z))
        k += 1
    return sends


def tick_grid(dt: float):
    ticks = []
    k = 0
    while True:
        t = k * dt
        if t > T_END + 1e-12:
            break
        ticks.append(t)
        k += 1
    return ticks


def consume_latest(ticks, sends):
    """Latest-wins consumption like production get_fresh_observation.

    Returns per tick (send_index, send_time, pose_z). The server always
    returns the latest frame, fresh or stale; the pipeline runs every tick.
    """
    out = []
    j = 0
    for t in ticks:
        while j + 1 < len(sends) and sends[j + 1][0] <= t + 1e-12:
            j += 1
        out.append((j, sends[j][0], sends[j][1]))
    return out


class FakeKinematics:
    """Same deterministic fake path as test_d2a_cadence_parity.py."""

    def __init__(self):
        self.robot = self

    def forward_kinematics(self, _q):
        transform = np.eye(4)
        transform[:3, 3] = (0.14, 0.0, 0.0)
        return transform

    def inverse_kinematics(self, q_curr, t_des, orientation_weight=0.01):
        del orientation_weight
        self.target = np.asarray(t_des, dtype=float).copy()
        target = np.asarray(q_curr, dtype=float).copy()
        target[0] = float(t_des[0, 3])
        return target

    def get_T_world_frame(self, name):
        from scipy.spatial.transform import Rotation as SciPyRotation

        frame = np.eye(4)
        if name == "wrist_link":
            frame[:3, :3] = SciPyRotation.from_euler("y", 90, degrees=True).as_matrix()
        elif name == "gripper_link":
            frame[:3, 3] = (0.0, 0.1, 0.0)
            frame[:3, :3] = SciPyRotation.from_euler("x", 90, degrees=True).as_matrix()
        else:
            raise KeyError(name)
        return frame


def run_pattern(ticks, consumed, skip_repeats: bool):
    """Drive a fresh production pipeline through every tick.

    skip_repeats=True implements the hypothetical 60 Hz no-repeat variant:
    ticks whose source pose is unchanged skip the pipeline call entirely.
    Returns dict of recorded series.
    """
    from telerobot.controller.vr_processor import build_vr_to_arm_processor

    kinematics = FakeKinematics()
    obs_log: list = []
    pipeline = build_vr_to_arm_processor(
        motor_names=["shoulder_pan", "gripper"],
        kinematics_solver=kinematics,
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        max_ee_step_m=CLAMP_OFF_M,
        gripper_speed_factor=20.0,
        motion_smoothing="Balanced",
        position_scale=1.0,
        rotation_scale=1.0,
        natural_wrist_arc=False,
        ee_observer=lambda phase, action: obs_log.append(
            (phase, {k: float(action[k]) for k in ("ee.x", "ee.y", "ee.z")})
        ),
    )
    # Runtime measurement tap on the production smoother (no src change).
    smoother = pipeline.steps[0]._motion_smoother
    sm_log: list = []
    orig_smooth = smoother.smooth_targets

    def recording_smooth(enabled, targets, now=None, preset=None):
        out = orig_smooth(enabled, targets, now=now, preset=preset)
        sm_log.append(
            (bool(enabled), tuple(float(v) for v in targets),
             float(now), tuple(float(v) for v in out))
        )
        return out

    smoother.smooth_targets = recording_smooth

    clock = {"t": 0.0}
    joint_rows = []
    tick_rows = []
    prev_pose = None
    n_obs_before = 0
    obs = {"shoulder_pan.pos": 0.0, "gripper.pos": 50.0}
    with patch("telerobot.controller.vr_processor.time.time", new=lambda: clock["t"]):
        for idx, t in enumerate(ticks):
            send_idx, send_t, pose_z = consumed[idx]
            pose_key = (float(pose_z),)
            changed = prev_pose is None or pose_key != prev_pose
            executed = changed or not skip_repeats
            row = {
                "tick": idx, "t": float(t), "send_idx": send_idx,
                "send_t": float(send_t), "pose_z": float(pose_z),
                "changed": bool(changed), "executed": bool(executed),
            }
            if executed:
                clock["t"] = float(t)
                packet = {
                    "enabled": True,
                    "pos": [0.0, float(pose_z), 0.0],
                    "rot": [0.0, 0.0, 0.0, 1.0],
                    "joystickX": 0.0,
                    "trigger": 0.5,
                }
                result = pipeline((packet, dict(obs)))
                assert len(obs_log) == n_obs_before + 2, "observer must fire before+after safety"
                before = obs_log[n_obs_before][1]
                after = obs_log[n_obs_before + 1][1]
                assert obs_log[n_obs_before][0] == "before"
                assert obs_log[n_obs_before + 1][0] == "after"
                n_obs_before += 2
                sm = sm_log[-1]
                row.update({
                    "pre_x": before["ee.x"], "pre_y": before["ee.y"], "pre_z": before["ee.z"],
                    "post_x": after["ee.x"], "post_y": after["ee.y"], "post_z": after["ee.z"],
                    "sm_in_z": sm[1][2], "sm_out_z": sm[3][2], "sm_t": sm[2],
                    "j_shoulder": float(result["shoulder_pan.pos"]),
                    "j_gripper": float(result["gripper.pos"]),
                })
                joint_rows.append((float(result["shoulder_pan.pos"]), float(result["gripper.pos"])))
            else:
                row.update({
                    "pre_x": math.nan, "pre_y": math.nan, "pre_z": math.nan,
                    "post_x": math.nan, "post_y": math.nan, "post_z": math.nan,
                    "sm_in_z": math.nan, "sm_out_z": math.nan, "sm_t": math.nan,
                    "j_shoulder": math.nan, "j_gripper": math.nan,
                })
            prev_pose = pose_key
            tick_rows.append(row)
    smoother.smooth_targets = orig_smooth
    return {"ticks": tick_rows, "smoother": sm_log, "joints": joint_rows}


def replay_one_euro_channel(values, times):
    """Recompute dt/alpha/cutoff from preset constants + timestamp series.

    Feeds the recorded post-deadzone inputs through fresh production
    OneEuroFilters and verifies bit-consistent outputs, so the intermediate
    alpha/cutoff values are exact. Returns (stats, max_replay_err).
    """
    from telerobot.controller.smoothing.motion_smoother import MotionSmoother
    from telerobot.controller.smoothing.one_euro import OneEuroFilter
    from telerobot.controller.smoothing.presets import get_preset

    preset = get_preset("Balanced")
    prepared = [MotionSmoother._apply_deadzone(v, preset["position_deadzone"]) for v in values]
    filt = OneEuroFilter(min_cutoff=preset["min_cutoff"], beta=preset["beta"],
                         d_cutoff=preset["d_cutoff"])
    dts, alphas, cutoffs, outs = [], [], [], []
    for v, ts in zip(prepared, times):
        now = float(ts)
        if filt.last_time is None:
            filt.last_time = now
            outs.append(filt.x_filter.filter(float(v), 1.0))
            dts.append(0.0)
            alphas.append(math.nan)
            cutoffs.append(math.nan)
            continue
        dt = max(now - filt.last_time, 1e-6)
        filt.last_time = now
        previous = filt.x_filter.prev_filtered if filt.x_filter.initialized else float(v)
        deriv = (float(v) - previous) / dt
        edx = filt.dx_filter.filter(deriv, OneEuroFilter._alpha(dt, filt.d_cutoff))
        cutoff = filt.min_cutoff + filt.beta * abs(edx)
        outs.append(filt.x_filter.filter(float(v), OneEuroFilter._alpha(dt, cutoff)))
        dts.append(dt)
        alphas.append(OneEuroFilter._alpha(dt, cutoff))
        cutoffs.append(cutoff)
    return {"dt": dts, "alpha": alphas, "cutoff": cutoffs, "out": outs}


def interp_series(rows, key):
    t = np.array([r["t"] for r in rows if r["executed"]], dtype=float)
    v = np.array([r[key] for r in rows if r["executed"]], dtype=float)
    return t, v


def to_grid(t, v, grid):
    return np.interp(grid, t, v, left=v[0], right=v[-1])


def xcorr_lag_ms(grid, filt_g, ideal_g, max_lag_ms=250):
    """Lag (ms) maximizing correlation of filt(t) vs ideal(t - lag).

    Positive lag => filtered response trails the ideal trajectory.
    """
    best_lag, best_c = 0, -np.inf
    for lag in range(-max_lag_ms, max_lag_ms + 1):
        if lag >= 0:
            f, g = filt_g[lag:], ideal_g[: len(ideal_g) - lag]
        else:
            f, g = filt_g[: len(filt_g) + lag], ideal_g[-lag:]
        f = f - f.mean()
        g = g - g.mean()
        denom = math.sqrt(float(f @ f) * float(g @ g))
        c = float(f @ g) / denom if denom > 0 else -np.inf
        if c > best_c:
            best_c, best_lag = c, lag
    return best_lag, best_c


def summarize_pattern(name, res, grid, ideal_g):
    t, post = interp_series(res["ticks"], "post_z")
    _, pre = interp_series(res["ticks"], "pre_z")
    g = to_grid(t, post, grid)
    sm_in = np.array([s[1][2] for s in res["smoother"]], dtype=float)
    sm_out = np.array([s[3][2] for s in res["smoother"]], dtype=float)
    sm_t = np.array([s[2] for s in res["smoother"]], dtype=float)

    # --- step response on 1 ms grid (baseline 0, amplitude STEP_AMP_M)
    post_step = np.where(grid >= T_STEP0)[0]
    t63 = float(grid[post_step[np.where(g[post_step] >= 0.63 * STEP_AMP_M)[0][0]]] - T_STEP0) * 1000.0
    t90 = float(grid[post_step[np.where(g[post_step] >= 0.90 * STEP_AMP_M)[0][0]]] - T_STEP0) * 1000.0
    dwell = (grid >= 0.30) & (grid <= 0.55)
    overshoot = float(g[dwell].max() - STEP_AMP_M)
    steady = float(g[(grid >= 0.50) & (grid <= 0.55)].mean())

    # --- ramp tracking
    rw = (grid >= 0.60) & (grid <= 0.75)
    err = g[rw] - ideal_g[rw]
    ramp_rms = float(np.sqrt(np.mean(err ** 2)))
    ramp_max = float(np.abs(err).max())
    lag_w = (grid >= 0.20)
    lag_ms, lag_c = xcorr_lag_ms(grid[lag_w], g[lag_w], ideal_g[lag_w])

    # --- target velocity on native ticks
    vel = np.diff(post) / np.diff(t)
    peak_v = float(np.abs(vel).max())
    rms_v = float(np.sqrt(np.mean(vel ** 2)))

    # --- per-source-frame convergence during holds (residual closure)
    closures = []
    for lo, hi, c in ((0.42, 0.55, STEP_AMP_M),
                      (0.85, 1.35, STEP_AMP_M + RAMP_V_M_S * (T_RAMP1 - T_RAMP0))):
        k0 = math.ceil(lo / SRC_PERIOD)
        k1 = math.floor(hi / SRC_PERIOD) - 1
        for k in range(k0, k1 + 1):
            r0 = abs(c - np.interp(k * SRC_PERIOD, grid, g))
            r1 = abs(c - np.interp((k + 1) * SRC_PERIOD, grid, g))
            if r0 > 0.0005:
                closures.append(1.0 - r1 / r0)
    closures = np.array(closures, dtype=float)

    # --- smoother replay (z channel) for exact alpha/cutoff
    rep = replay_one_euro_channel(sm_in.tolist(), sm_t.tolist())
    replay_err = float(np.max(np.abs(np.array(rep["out"]) - sm_out)))
    alpha = np.array([a for a in rep["alpha"] if not math.isnan(a)])
    cutoff = np.array([c for c in rep["cutoff"] if not math.isnan(c)])

    n_ticks = len(res["ticks"])
    n_exec = int(sum(1 for r in res["ticks"] if r["executed"]))
    n_changed = int(sum(1 for r in res["ticks"] if r["changed"]))
    clamp_gap = float(np.max(np.abs(np.array(pre) - np.array(post))))
    return {
        "name": name,
        "n_ticks": n_ticks,
        "n_smoother_calls": len(res["smoother"]),
        "n_changed_pose_ticks": n_changed,
        "n_skipped_ticks": n_ticks - n_exec,
        "t63_ms": t63,
        "t90_ms": t90,
        "overshoot_m": overshoot,
        "steady_state_m": steady,
        "final_post_z_m": float(post[-1]),
        "ramp_rms_m": ramp_rms,
        "ramp_max_m": ramp_max,
        "lag_ms": int(lag_ms),
        "lag_corr": float(lag_c),
        "peak_vel_m_s": peak_v,
        "rms_vel_m_s": rms_v,
        "closure_mean": float(closures.mean()),
        "closure_min": float(closures.min()),
        "closure_max": float(closures.max()),
        "closure_n": int(closures.size),
        "alpha_mean": float(alpha.mean()),
        "alpha_min": float(alpha.min()),
        "alpha_max": float(alpha.max()),
        "cutoff_mean": float(cutoff.mean()),
        "cutoff_min": float(cutoff.min()),
        "cutoff_max": float(cutoff.max()),
        "replay_max_err": replay_err,
        "clamp_max_gap_m": clamp_gap,
    }


def test_rate_invariance_30_vs_60():
    sends = build_source_sends()
    ticks30 = tick_grid(TICK_30)
    ticks60 = tick_grid(TICK_60)
    assert len(ticks30) == 41, f"30 Hz grid changed: {len(ticks30)}"
    assert len(ticks60) == 81, f"60 Hz grid changed: {len(ticks60)}"
    assert ideal_mapped_z(0.5) == pytest.approx(STEP_AMP_M)
    n_distinct = len(sends) // 2  # each distinct pose sent exactly twice

    cons30 = consume_latest(ticks30, sends)
    cons60 = consume_latest(ticks60, sends)

    r30 = run_pattern(ticks30, cons30, skip_repeats=False)
    r60 = run_pattern(ticks60, cons60, skip_repeats=False)
    r60nr = run_pattern(ticks60, cons60, skip_repeats=True)

    # --- determinism: identical rerun must be bit-identical
    r30b = run_pattern(ticks30, cons30, skip_repeats=False)
    z1 = [r["post_z"] for r in r30["ticks"] if r["executed"]]
    z2 = [r["post_z"] for r in r30b["ticks"] if r["executed"]]
    assert z1 == z2, "harness is not deterministic"

    # --- finiteness + observer contract + clamp isolation
    for res in (r30, r60, r60nr):
        for row in res["ticks"]:
            for k in ("pre_z", "post_z", "sm_in_z", "sm_out_z", "j_shoulder", "j_gripper"):
                if row["executed"]:
                    assert math.isfinite(row[k]), (k, row)
        assert len(res["smoother"]) == sum(1 for r in res["ticks"] if r["executed"])
        for v in res["smoother"]:
            assert len(v[1]) == 6 and len(v[3]) == 6

    grid = np.arange(0.0, T_END + 1e-9, 0.001)
    ideal_g = np.array([ideal_mapped_z(t) for t in grid])

    s30 = summarize_pattern("30Hz", r30, grid, ideal_g)
    s60 = summarize_pattern("60Hz", r60, grid, ideal_g)
    s60nr = summarize_pattern("60Hz-no-repeat", r60nr, grid, ideal_g)

    for s in (s30, s60, s60nr):
        assert s["clamp_max_gap_m"] == 0.0, f"EE clamp bound in {s['name']}"
        assert s["replay_max_err"] < 1e-12, f"smoother replay mismatch in {s['name']}"

    def grid_post(res):
        t, post = interp_series(res["ticks"], "post_z")
        return to_grid(t, post, grid)

    g30, g60, g60nr = grid_post(r30), grid_post(r60), grid_post(r60nr)
    d_60_30 = g60 - g30
    d_60_nr = g60 - g60nr
    rms_60_30 = float(np.sqrt(np.mean(d_60_30 ** 2)))
    max_60_30 = float(np.abs(d_60_30).max())
    rms_60_nr = float(np.sqrt(np.mean(d_60_nr ** 2)))
    max_60_nr = float(np.abs(d_60_nr).max())

    results = {
        "setup": {
            "step_amp_m": STEP_AMP_M,
            "ramp_v_m_s": RAMP_V_M_S,
            "phases_s": {"hold0": [0.0, T_STEP0], "step": [T_STEP0, T_STEP1],
                         "dwell": [T_STEP1, T_RAMP0], "ramp": [T_RAMP0, T_RAMP1],
                         "hold1": [T_RAMP1, T_END]},
            "source_period_s": SRC_PERIOD,
            "duplicate_gap_s": DUP_GAP,
            "n_distinct_source_poses": n_distinct,
            "n_sends": len(sends),
            "tick_30_s": TICK_30,
            "tick_60_s": TICK_60,
            "smoothing_preset": "Balanced",
            "preset_constants": {"min_cutoff": 2.5, "beta": 0.7, "d_cutoff": 1.0,
                                 "position_deadzone": 0.001, "rotation_deadzone": 0.003},
            "ee_clamp": f"Off (max_ee_step_m={CLAMP_OFF_M}, bounds +/-1 m)",
            "ik": ("FakeKinematics (affine fake from test_d2a_cadence_parity.py): "
                   "production SORobotKinematics needs the placo QP stack, not "
                   "constructible offline; metrics are Cartesian, upstream of IK."),
            "pipeline": ("MapVRActionToRobotAction -> MotionSmoother(Balanced) -> "
                         "EEReferenceAndDelta -> EEBoundsAndSafety -> "
                         "GripperVelocityToJoint -> InverseKinematicsEEToJoints(fake); "
                         "every tick runs the full pipeline (fresh+stale), "
                         "latest-wins consumption, constant FK observation."),
        },
        "patterns": {"30Hz": s30, "60Hz": s60, "60Hz-no-repeat": s60nr},
        "rate_difference_60_vs_30": {
            "rms_m": rms_60_30,
            "max_m": max_60_30,
            "rms_pct_step": 100.0 * rms_60_30 / STEP_AMP_M,
            "max_pct_step": 100.0 * max_60_30 / STEP_AMP_M,
            "lag_diff_ms": s60["lag_ms"] - s30["lag_ms"],
            "t63_diff_ms": s60["t63_ms"] - s30["t63_ms"],
            "t90_diff_ms": s60["t90_ms"] - s30["t90_ms"],
        },
        "duplicate_effect_60_vs_norepeat": {
            "rms_m": rms_60_nr,
            "max_m": max_60_nr,
            "rms_pct_step": 100.0 * rms_60_nr / STEP_AMP_M,
            "max_pct_step": 100.0 * max_60_nr / STEP_AMP_M,
            "lag_diff_ms": s60["lag_ms"] - s60nr["lag_ms"],
        },
        "final_position_diffs_m": {
            "60-30": s60["final_post_z_m"] - s30["final_post_z_m"],
            "60nr-60": s60nr["final_post_z_m"] - s60["final_post_z_m"],
        },
        "answer": ("Filled post-run; see console report and numbers above. "
                   "60 Hz re-processes each ~36 Hz source pose ~2x (fresh + ~1-2 "
                   "stale repeats); compare rate_difference vs duplicate_effect "
                   "to separate cadence from duplicate processing."),
    }

    outdir = Path(os.environ.get("TEMP", os.environ.get("TMP", "/tmp"))) / "d2c"
    outdir.mkdir(parents=True, exist_ok=True)
    with open(outdir / "d2c_rate_invariance_results.json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    for tag, res in (("30hz", r30), ("60hz", r60), ("60hz_norepeat", r60nr)):
        with open(outdir / f"d2c_targets_{tag}.csv", "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["tick", "t_s", "send_idx", "send_t_s", "pose_z_m", "pose_changed",
                        "executed", "pre_x", "pre_y", "pre_z", "post_x", "post_y",
                        "post_z", "sm_in_z", "sm_out_z", "j_shoulder", "j_gripper"])
            for r in res["ticks"]:
                w.writerow([r["tick"], f"{r['t']:.6f}", r["send_idx"], f"{r['send_t']:.6f}",
                            f"{r['pose_z']:.9f}", int(r["changed"]), int(r["executed"]),
                            *[("" if (isinstance(r[k], float) and math.isnan(r[k]))
                                else f"{r[k]:.9f}") for k in
                              ("pre_x", "pre_y", "pre_z", "post_x", "post_y", "post_z",
                               "sm_in_z", "sm_out_z", "j_shoulder", "j_gripper")]])
    assert (outdir / "d2c_rate_invariance_results.json").exists()

    # --- guardrails (generous; the numbers above are the verdict, not these)
    assert abs(s60["final_post_z_m"] - s30["final_post_z_m"]) < 1e-3
    # Skipping stale ticks freezes the filter mid-convergence (it never gets
    # the repeated constant inputs needed to settle), so 60nr must end LOW,
    # not equal: this inequality IS the duplicate-processing finding.
    assert s60nr["final_post_z_m"] < s60["final_post_z_m"] - 1e-3
    assert s60nr["n_skipped_ticks"] > 0

    print("\n[D2C] step63/90 ms | 30Hz %.1f/%.1f  60Hz %.1f/%.1f  60nr %.1f/%.1f" % (
        s30["t63_ms"], s30["t90_ms"], s60["t63_ms"], s60["t90_ms"],
        s60nr["t63_ms"], s60nr["t90_ms"]))
    print("[D2C] lag ms | 30Hz %d  60Hz %d  60nr %d | rampRMS mm 30Hz %.3f 60Hz %.3f 60nr %.3f" % (
        s30["lag_ms"], s60["lag_ms"], s60nr["lag_ms"],
        1e3 * s30["ramp_rms_m"], 1e3 * s60["ramp_rms_m"], 1e3 * s60nr["ramp_rms_m"]))
    print("[D2C] |60-30| rms %.4fmm max %.4fmm (%.2f%% step) | |60-60nr| rms %.4fmm max %.4fmm (%.2f%% step)" % (
        1e3 * rms_60_30, 1e3 * max_60_30, 100.0 * max_60_30 / STEP_AMP_M,
        1e3 * rms_60_nr, 1e3 * max_60_nr, 100.0 * max_60_nr / STEP_AMP_M))
    print("[D2C] closure/interval 30Hz %.3f (N=%d) 60Hz %.3f (N=%d) 60nr %.3f (N=%d)" % (
        s30["closure_mean"], s30["closure_n"], s60["closure_mean"], s60["closure_n"],
        s60nr["closure_mean"], s60nr["closure_n"]))
    print("[D2C] alpha mean 30Hz %.4f 60Hz %.4f | cutoff mean Hz 30Hz %.3f 60Hz %.3f" % (
        s30["alpha_mean"], s60["alpha_mean"], s30["cutoff_mean"], s60["cutoff_mean"]))
    print("[D2C] final z mm 30Hz %.6f 60Hz %.6f 60nr %.6f | out: %s" % (
        1e3 * s30["final_post_z_m"], 1e3 * s60["final_post_z_m"],
        1e3 * s60nr["final_post_z_m"], outdir))

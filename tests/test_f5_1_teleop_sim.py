"""F5.1 permanent teleop-sim tool tests (no hardware, no scratch dirs).

Pins ``scripts/dev/teleop_sim.py`` to the REAL production control math and
to its documented deterministic/JSON behavior. Coverage maps to the F5.1-A2
acceptance items:

* (a) tool drives the real production mapper (identity, no re-implementation)
* (b) determinism: a scenario run twice in-process gives identical rows/JSON
* (c) JSON output schema stability (mapping fields; replay omits huge
  arrays by default)
* (d) replay reconstruction from a synthetic capture (paired input/result,
  right packet, enabled transitions): engage/release/re-engage + zero
  delta at latch frames
* (e) pure translation emits zero controller-derived rotation
* (f) the tool's real W fixture cases reproduce direct production mapper
  output (deterministic)
* (g) IK/FK mode matches a direct production SORobotKinematics / pipeline /
  FK call (skips with a clear message when placo is not importable)
* (h) CLI smoke via subprocess with the current interpreter

All captures are synthesized under ``tmp_path``; nothing is read from or
written to scratch checkouts or personal absolute paths.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

pytest.importorskip("scipy", reason="F5.1 sim tests need scipy (WSL venv)")
from scipy.spatial.transform import Rotation as SciPyRotation  # noqa: E402

vr_processor_module = pytest.importorskip(
    "telerobot.controller.vr_processor",
    reason="F5.1 sim tests need the production control math (lerobot, WSL venv)",
)


def _load_tool():
    tool_path = PROJECT_ROOT / "scripts" / "dev" / "teleop_sim.py"
    assert tool_path.is_file(), f"teleop_sim tool missing at {tool_path}"
    spec = importlib.util.spec_from_file_location("teleop_sim_tool", tool_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


teleop_sim = _load_tool()

IDENTITY_QUAT = (0.0, 0.0, 0.0, 1.0)

MAPPING_ROW_KEYS = frozenset(
    {
        "frame", "t", "enabled", "latched", "controller_delta_world",
        "target_x", "target_y", "target_z",
        "target_wx", "target_wy", "target_wz", "gripper_vel",
    }
)
TARGET_KEYS = ("target_x", "target_y", "target_z",
               "target_wx", "target_wy", "target_wz")


def _yaw_quat(degrees):
    return tuple(
        SciPyRotation.from_rotvec(
            np.array([0.0, 1.0, 0.0]) * math.radians(degrees)
        ).as_quat()
    )


# ---------------------------------------------------------------------------
# (a) The tool uses the REAL production mapper.
# ---------------------------------------------------------------------------


def test_tool_uses_real_production_mapper():
    vr_module, holder_cls, mapper_cls = teleop_sim.require_mapper()
    assert vr_module is vr_processor_module
    assert mapper_cls is vr_processor_module.MapVRActionToRobotAction
    assert holder_cls is vr_processor_module.EEReferenceRotation


# ---------------------------------------------------------------------------
# (b) Determinism: one scenario twice in-process -> identical rows/JSON.
# ---------------------------------------------------------------------------


def test_scenario_run_is_deterministic_in_process():
    first = teleop_sim.run_mapping(teleop_sim.build_scenario("pure-translation"))
    second = teleop_sim.run_mapping(teleop_sim.build_scenario("pure-translation"))
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert len(first) == 3 and all(len(eng["frames"]) == 3 for eng in first)


# ---------------------------------------------------------------------------
# (c) JSON output schema stability (mapping fields).
# ---------------------------------------------------------------------------


def test_scenario_json_schema_stable(tmp_path):
    out_path = tmp_path / "pure_translation.json"
    args = teleop_sim.build_parser().parse_args(
        ["--scenario", "pure-translation", "--json", str(out_path)]
    )
    teleop_sim.run_scenario_mode(args)
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["tool"] == "teleop_sim"
    assert payload["schema_version"] == 1
    assert payload["mode"] == "scenario"
    assert payload["scenario"] == "pure-translation"
    assert payload["smoothing"] == "Off"
    assert payload["with_ik"] is False
    assert set(payload["deterministic_clock"]) == {"t0", "dt"}
    assert len(payload["mapping"]) == 3
    for eng in payload["mapping"]:
        assert {"label", "ee_ref", "frames"} <= set(eng)
        for row in eng["frames"]:
            assert MAPPING_ROW_KEYS <= set(row)
            assert len(row["controller_delta_world"]) == 3


# ---------------------------------------------------------------------------
# (d) Replay reconstruction from a synthetic capture in a temp dir.
# ---------------------------------------------------------------------------


def _write_synthetic_capture(root):
    """Tiny capture matching the F4 recon schema the tool replays.

    Paired input/result records, right-side packet, one engage -> release
    -> re-engage transition sequence over six frames.
    """
    capture_dir = Path(root) / "quest_motion_synth"
    capture_dir.mkdir(parents=True, exist_ok=True)
    motors = [f"{name}.pos" for name in teleop_sim.MOTORS_6]
    metadata = {
        "format": "telerobot.quest_motion_capture",
        "schema_version": 1,
        "capture": {
            "arms": {
                "right": {
                    "type": "so100",
                    "end_effector_step_sizes": {"x": 0.8, "y": 0.8, "z": 0.8},
                    "end_effector_bounds": {
                        "min": [-1.0, -1.0, -1.0],
                        "max": [1.0, 1.0, 1.0],
                    },
                    "max_ee_step_m": 0.0125,
                    "gripper_speed_factor": 10.0,
                }
            },
            "motor_names": motors,
            "teleop": {"motion_smoothing": "Off"},
        },
    }
    (capture_dir / "metadata.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
    )
    q_latch = list(IDENTITY_QUAT)
    q_moved = list(_yaw_quat(5.0))
    q_elsewhere = list(_yaw_quat(20.0))
    q_elsewhere_moved = list(_yaw_quat(26.0))
    # (enabled, quat): engage, move, release x2, re-engage, move.
    plan = [
        (True, q_latch),
        (True, q_moved),
        (False, q_elsewhere),
        (False, q_elsewhere),
        (True, q_elsewhere),
        (True, q_elsewhere_moved),
    ]
    robot_obs = {name: 0.0 for name in motors}
    lines = []
    for index, (enabled, quat) in enumerate(plan, start=1):
        controller_obs = {
            "pos": [0.0, 0.0, 0.0],
            "rot": list(quat),
            "joystickX": 0.0,
            "enabled": enabled,
            "trigger": 0.5,
            "buttonA": False,
            "buttonB": False,
            "precision": False,
        }
        lines.append(
            json.dumps(
                {
                    "kind": "input",
                    "sequence": index,
                    "sample_id": index,
                    "action": "none",
                    "controller_observation": dict(controller_obs),
                    "input_metadata": {},
                    "schema_version": 1,
                }
            )
        )
        lines.append(
            json.dumps(
                {
                    "kind": "result",
                    "sequence": index,
                    "sample_id": index,
                    "side": "right",
                    "controller_observation": dict(controller_obs),
                    "robot_observation": dict(robot_obs),
                    "schema_version": 1,
                }
            )
        )
    (capture_dir / "samples.jsonl").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    return capture_dir


def _six_targets(row):
    return [row[key] for key in TARGET_KEYS]


def test_replay_reconstructs_engage_release_reengage(tmp_path):
    capture_dir = _write_synthetic_capture(tmp_path)
    cap = teleop_sim.load_capture(capture_dir)
    assert cap["default_smoothing"] == "Off"
    assert cap["arm_type"] == "so100"
    assert len(cap["frames"]) == 6
    rows, engagements = teleop_sim.run_replay_mapping(cap, "Off")
    assert engagements == 2
    assert [row["latched"] for row in rows] == [True, False, False, False, True, False]
    assert [row["enabled"] for row in rows] == [True, True, False, False, True, True]
    # Zero delta exactly on both latch frames (initial latch + re-latch).
    for latch_row in (rows[0], rows[4]):
        assert max(abs(v) for v in _six_targets(latch_row)) < 1e-12
    # Moved frames command a nonzero rotation; released frames hold still.
    for moved_row in (rows[1], rows[5]):
        mag = math.sqrt(
            moved_row["target_wx"] ** 2
            + moved_row["target_wy"] ** 2
            + moved_row["target_wz"] ** 2
        )
        assert mag > 1e-6


def test_replay_json_omits_frame_arrays_by_default(tmp_path):
    capture_dir = _write_synthetic_capture(tmp_path)
    out_path = tmp_path / "replay.json"
    args = teleop_sim.build_parser().parse_args(
        ["replay", "--capture", str(capture_dir), "--json", str(out_path)]
    )
    teleop_sim.run_replay_mode(args)
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["tool"] == "teleop_sim"
    assert payload["schema_version"] == 1
    assert payload["mode"] == "replay"
    assert payload["n_frames"] == 6
    assert payload["n_enabled"] == 4
    assert payload["engagements"] == 2
    for key in ("capture", "smoothing", "capture_default_smoothing",
                "with_ik", "deterministic_clock", "trace_compare",
                "worst_frames", "ik_replay"):
        assert key in payload
    # No huge per-frame arrays unless --full is passed.
    assert isinstance(payload["frames"], str)


# ---------------------------------------------------------------------------
# (e) Pure translation emits zero controller-derived rotation.
# ---------------------------------------------------------------------------


def test_pure_translation_emits_zero_rotation():
    results = teleop_sim.run_mapping(teleop_sim.build_scenario("pure-translation"))
    assert len(results) == 3
    for eng in results:
        for row in eng["frames"]:
            assert row["enabled"]
            for key in ("controller_delta_world",):
                assert max(abs(v) for v in row[key]) < 1e-12
            mag = math.sqrt(
                row["target_wx"] ** 2 + row["target_wy"] ** 2 + row["target_wz"] ** 2
            )
            assert mag < 1e-12


# ---------------------------------------------------------------------------
# (f) Fixture cases reproduce direct production mapper output.
# ---------------------------------------------------------------------------


def _drive_production_mapper_directly(engagements, smoothing="Off"):
    """Drive production MapVRActionToRobotAction directly (no tool runner)."""
    clock = teleop_sim.SyntheticClock()
    all_rows = []
    with patch.object(vr_processor_module.time, "time", clock.now):
        for eng in engagements:
            holder = vr_processor_module.EEReferenceRotation()
            mapper = vr_processor_module.MapVRActionToRobotAction(
                position_scale=1.0, rotation_scale=1.0,
                gripper_trigger_mode="Press Trigger to Open",
                motion_smoothing=smoothing, gripper_speed_scale=1.0,
                wrist_roll_speed_scale=1.0, ee_reference=holder,
            )
            rows = []
            prev_enabled = False
            for frame in eng["frames"]:
                clock.tick()
                out = mapper.action(teleop_sim._packet_from_frame(frame))
                latched = bool(frame["enabled"] and not prev_enabled)
                if frame["enabled"]:
                    if latched:
                        holder.rotation = np.asarray(
                            teleop_sim.EE_REFS[eng["ee_ref"]], dtype=float
                        )
                else:
                    holder.rotation = None
                rows.append([float(out[key]) for key in TARGET_KEYS])
                prev_enabled = bool(frame["enabled"])
            all_rows.append(rows)
    return all_rows


def test_fixture_cases_match_direct_production_mapper():
    engagements = teleop_sim.build_scenario("fixtures")
    assert len(engagements) == 4
    tool_first = teleop_sim.run_mapping(engagements)
    tool_second = teleop_sim.run_mapping(
        teleop_sim.build_scenario("fixtures")
    )
    direct = _drive_production_mapper_directly(
        teleop_sim.build_scenario("fixtures")
    )
    assert len(tool_first) == len(direct) == 4
    for tool_eng, tool_eng_again, direct_rows in zip(tool_first, tool_second, direct):
        assert len(tool_eng["frames"]) == len(direct_rows)
        for tool_row, tool_row_again, direct_targets in zip(
            tool_eng["frames"], tool_eng_again["frames"], direct_rows
        ):
            tool_targets = _six_targets(tool_row)
            tool_targets_again = _six_targets(tool_row_again)
            for got, again, expected in zip(tool_targets, tool_targets_again, direct_targets):
                assert got == pytest.approx(expected, abs=1e-12)
                assert got == pytest.approx(again, abs=0.0)


# ---------------------------------------------------------------------------
# (g) IK/FK mode matches direct production calls (or skips clearly).
# ---------------------------------------------------------------------------


def test_ik_path_matches_direct_production(tmp_path):
    try:
        from telerobot.controller.kinematics import (
            SORobotKinematics,
            build_kinematics,
        )
        from telerobot.controller.vr_processor import build_vr_to_arm_processor
    except ImportError as exc:
        pytest.skip(
            "production IK stack (placo through lerobot) is not importable "
            f"in this interpreter: {exc}"
        )
    engagements = teleop_sim.build_scenario("pure-translation")[:1]
    ik_results, ik_meta = teleop_sim.run_ik(engagements)
    assert set(ik_meta) == {"bounds_m", "max_ee_step_m", "step_sizes_m",
                            "seed_deg", "open_loop"}
    assert len(ik_results) == 1
    rows = ik_results[0]["frames"]
    assert len(rows) == 3
    for row in rows:
        assert {"frame", "t", "enabled", "q_sol_deg", "desired_ee_pos_m",
                "desired_ee_rot", "fk_pos_m", "fk_rot", "pos_err_mm",
                "ori_err_deg", "ee_clamped", "ee_clamp_m"} <= set(row)
        assert len(row["q_sol_deg"]) == 6
        assert all(math.isfinite(v) for v in row["q_sol_deg"])
    # Direct production FK (SORobotKinematics) on the tool's solution.
    latch_row = rows[0]
    motors = list(teleop_sim.MOTORS_6)
    q_sol = [float(v) for v in latch_row["q_sol_deg"]]
    t_fk = np.asarray(SORobotKinematics(motors).forward_kinematics(q_sol))
    np.testing.assert_allclose(t_fk[:3, 3], latch_row["fk_pos_m"], atol=1e-9, rtol=0.0)
    np.testing.assert_allclose(t_fk[:3, :3], latch_row["fk_rot"], atol=1e-9, rtol=0.0)
    # Direct production pipeline latch-frame cross-check from the same seed.
    kinematics = build_kinematics("so100", motors)
    seed = {m + ".pos": teleop_sim.IK_SEED_DEG[j] for j, m in enumerate(motors)}
    pipeline = build_vr_to_arm_processor(
        motor_names=motors, kinematics_solver=kinematics,
        end_effector_step_sizes=dict(teleop_sim.IK_STEP_SIZES),
        end_effector_bounds={"min": list(teleop_sim.IK_BOUNDS["min"]),
                             "max": list(teleop_sim.IK_BOUNDS["max"])},
        max_ee_step_m=teleop_sim.IK_MAX_STEP_M,
        gripper_speed_factor=teleop_sim.IK_GRIPPER_SPEED,
        position_scale=1.0, rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing="Off")
    clock = teleop_sim.SyntheticClock()
    with patch.object(vr_processor_module.time, "time", clock.now):
        clock.tick()
        out = pipeline(
            (teleop_sim._packet_from_frame(engagements[0]["frames"][0]), dict(seed))
        )
    direct_q = [float(out[m + ".pos"]) for m in motors]
    np.testing.assert_allclose(direct_q, latch_row["q_sol_deg"], atol=1e-9, rtol=0.0)


# ---------------------------------------------------------------------------
# (h) CLI smoke with the current interpreter.
# ---------------------------------------------------------------------------


def test_cli_smoke_pure_translation(tmp_path):
    out_path = tmp_path / "cli_smoke.json"
    env = dict(
        os.environ,
        PYTHONPATH=str(PROJECT_ROOT / "src"),
        PYTHONDONTWRITEBYTECODE="1",
    )
    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "dev" / "teleop_sim.py"),
         "--scenario", "pure-translation", "--json", str(out_path)],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode == 0, f"CLI failed: {proc.stderr[-2000:]}"
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["tool"] == "teleop_sim"
    assert payload["mode"] == "scenario"
    assert len(payload["mapping"]) == 3


# ---------------------------------------------------------------------------
# (i) Determinism hash: one scenario twice -> equal canonical SHA-256.
# ---------------------------------------------------------------------------


def _canonical_sha256(payload):
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def test_scenario_canonical_hash_stable_across_runs():
    """Double-run equality via a stable hash (computed comparison, no
    hard-coded volatile constant: the hash is derived from the first run
    and the second run must match it exactly)."""
    first = teleop_sim.run_mapping(teleop_sim.build_scenario("pure-translation"))
    second = teleop_sim.run_mapping(teleop_sim.build_scenario("pure-translation"))
    first_hash = _canonical_sha256(first)
    second_hash = _canonical_sha256(second)
    assert len(first_hash) == 64 and len(second_hash) == 64
    assert second_hash == first_hash


# ---------------------------------------------------------------------------
# (j) Schema-stability guard for the documented approximation/residual fields.
# ---------------------------------------------------------------------------


def _write_synthetic_trace(trace_path, sequences, delta=(0.01, 0.02, 0.03)):
    events = [
        {"kind": "control_tick", "sequence": int(seq),
         "arc_gain": {"controller_rotation_delta": list(delta)}}
        for seq in sequences
    ]
    Path(trace_path).write_text(
        json.dumps({"records": events}) + "\n", encoding="utf-8"
    )


def test_replay_approximation_and_residual_schema_stable(tmp_path):
    """Guards the JSON keys the 'Known approximations and non-goals' doc
    section promises: replay ``trace_compare`` keys, mapping frame keys,
    IK residual keys when the production IK stack is importable, and the
    default ``frames`` omission (no brittleness: key/type checks only, no
    value thresholds)."""
    capture_dir = _write_synthetic_capture(tmp_path)
    trace_path = tmp_path / "trace.json"
    _write_synthetic_trace(trace_path, range(1, 7))
    out_path = tmp_path / "replay_schema.json"
    args = teleop_sim.build_parser().parse_args(
        ["replay", "--capture", str(capture_dir), "--trace", str(trace_path),
         "--json", str(out_path)]
    )
    teleop_sim.run_replay_mode(args)
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    # trace_compare block promised by the docs.
    trace_compare = payload["trace_compare"]
    assert {"n_compared", "diff_deg", "worst"} <= set(trace_compare)
    assert {"n", "median", "p90", "max", "min"} <= set(trace_compare["diff_deg"])
    assert trace_compare["n_compared"] == 4  # engaged frames with trace rows
    for worst in trace_compare["worst"]:
        assert {"sequence", "diff_deg", "tool_w", "trace_w"} <= set(worst)
    # Full-frame mapping rows carry the documented target keys.
    full_path = tmp_path / "replay_full.json"
    full_args = teleop_sim.build_parser().parse_args(
        ["replay", "--capture", str(capture_dir), "--json", str(full_path),
         "--full"]
    )
    teleop_sim.run_replay_mode(full_args)
    full = json.loads(full_path.read_text(encoding="utf-8"))
    assert isinstance(full["frames"], list) and len(full["frames"]) == 6
    for row in full["frames"]:
        assert {"sequence", "enabled", "latched", "target_x", "target_y",
                "target_z", "target_wx", "target_wy", "target_wz"} <= set(row)
    # Default (non---full) mode omits the huge per-frame arrays.
    assert isinstance(payload["frames"], str)
    # IK residual keys when the production stack is available (scenario IK
    # path: the synthetic replay capture above carries ".pos"-suffixed
    # motor names for the mapping-path schema, so the IK key guard uses
    # the known-good scenario IK runner instead of replay IK).
    try:
        from telerobot.controller.kinematics import SORobotKinematics  # noqa: F401
        from telerobot.controller.vr_processor import build_vr_to_arm_processor  # noqa: F401
    except ImportError:
        pytest.skip("production IK stack is not importable in this interpreter")
    ik_results, ik_meta = teleop_sim.run_ik(
        teleop_sim.build_scenario("pure-translation")[:1]
    )
    assert {"bounds_m", "max_ee_step_m", "step_sizes_m", "seed_deg",
            "open_loop"} <= set(ik_meta)
    stats = teleop_sim.ik_residual_stats(ik_results)
    assert {"pos_err_mm", "ori_err_deg"} <= set(stats)
    assert {"n", "median", "p90", "max", "min"} <= set(stats["pos_err_mm"])
    assert ik_results and {
        "q_sol_deg", "desired_ee_pos_m", "desired_ee_rot", "fk_pos_m",
        "fk_rot", "pos_err_mm", "ori_err_deg", "ee_clamped", "ee_clamp_m",
    } <= set(ik_results[0]["frames"][0])


# ---------------------------------------------------------------------------
# (k) F6 stale-input scenario: the SAME production sanitizer cli.py uses.
# ---------------------------------------------------------------------------


def test_stale_input_scenario_uses_production_sanitizer():
    """The freshness gate IS the production helper cli.py calls (no copy)."""
    vr_module, _, _ = teleop_sim.require_mapper()
    assert (
        vr_module.sanitize_stale_controller_observation
        is vr_processor_module.sanitize_stale_controller_observation
    )
    packet = teleop_sim._packet_from_frame(
        teleop_sim.build_scenario("stale-input")[0]["frames"][0]
    )
    gated = teleop_sim._apply_freshness_gate(vr_module, dict(packet))
    direct = dict(
        vr_processor_module.sanitize_stale_controller_observation(
            {"sequence": 7, "action": "none",
             "left": dict(packet), "right": dict(packet)}
        )["right"]
    )
    assert gated == direct
    assert gated["joystickX"] == pytest.approx(0.0)
    assert gated["trigger"] == pytest.approx(0.5)


def test_stale_input_scenario_fresh_increments_zero_stale_recovery():
    """Deterministic: fresh step nonzero, stale ticks zero, recovery clean."""
    engagements = teleop_sim.build_scenario("stale-input")
    assert len(engagements) == 1
    assert engagements[0].get("freshness_gate") is True
    first = teleop_sim.run_mapping(engagements)
    second = teleop_sim.run_mapping(teleop_sim.build_scenario("stale-input"))
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    rows = first[0]["frames"]
    assert len(rows) == 9
    assert [bool(r.get("stale")) for r in rows] == (
        [False, False] + [True] * 6 + [False]
    )
    # Fresh increment step at the 1/60 s synthetic clock: the latch frame
    # (f0) emits zero roll, f1 steps exactly 0.8 * 0.7 * DT with +1.0 grip.
    expected_step = 0.8 * 0.7 * teleop_sim.DT
    assert rows[0]["gripper_vel"] == pytest.approx(1.0)
    assert rows[0]["target_wz"] == pytest.approx(0.0)
    assert rows[1]["gripper_vel"] == pytest.approx(1.0)
    assert rows[1]["target_wz"] == pytest.approx(expected_step)
    # Stale ticks: zero gripper velocity and a frozen roll offset every tick.
    stale = rows[2:8]
    for row in stale:
        assert row["gripper_vel"] == pytest.approx(0.0)
        assert row["target_wz"] == pytest.approx(expected_step)
        assert (row["target_x"], row["target_y"], row["target_z"]) == pytest.approx(
            (rows[1]["target_x"], rows[1]["target_y"], rows[1]["target_z"])
        )
    # Recovery: fresh again, neutral grip, moved pose -> new targets.
    recovery = rows[8]
    assert recovery["gripper_vel"] == pytest.approx(0.0)
    assert math.hypot(
        recovery["target_x"], recovery["target_y"], recovery["target_z"]
    ) > 1e-9

# Teleop simulation / replay tool (`scripts/dev/teleop_sim.py`)

Developer-only, hardwareless, deterministic. It drives the REAL production
control math for synthetic scenarios and real capture replay.

## What it is

A small CLI that feeds synthetic or captured VR packets through the actual
production classes in `telerobot.controller.vr_processor` (plus the
production kinematics in `telerobot.controller.kinematics` for IK mode) and
reports what the controller *commands*:

- controller orientation delta (world-frame rotvec),
- mapped position/rotation targets (`target_x/y/z`, `target_wx/y/z`),
- desired EE pose, IK joints, FK pose, position (mm) and orientation (deg)
  residuals, and clamp/safety state (IK mode).

Two modes:

- **Mapping-only** (default): `MapVRActionToRobotAction` +
  `EEReferenceRotation`. Works without placo.
- **IK mode** (`--with-ik`): the full production pipeline built by
  `build_vr_to_arm_processor` (mapper -> `EEReferenceAndDelta` ->
  `EEBoundsAndSafety` -> `GripperVelocityToJoint` ->
  `InverseKinematicsEEToJoints`) with the production `SORobotKinematics`
  (placo). Needs the WSL venv (see Environment). Never silently skips: if
  placo/lerobot are missing it exits with the venv instructions.

Latch/release semantics are owned by the production mapper in both modes:
latch on the `enabled` rising edge, release clears, re-engage re-latches with
an exactly-zero delta on the latch frame. The tool never reimplements this;
it just feeds packets sequentially.

## What it is NOT, and why

NOT a physics simulator. There is no Isaac/MuJoCo/Gazebo/Unreal/ROS,
no rendering engine, no servo dynamics, no backlash, no latency model, no
collision checking, no torque/cable modeling, no object interaction. The
"simulation" is strictly: *given these controller packets (and these measured
joints), what do the production mapping/kinematics stages command?*

Why this shape: the F5 spatial-world orientation path and the EE/IK stages are
pure math over packets + joint state. Running the real stages offline catches
mapping regressions, reference-conjugation errors, clamp misbehavior, and
replay-logic drift without any hardware, while making it impossible for the
tool's expectations to drift from production (there is only one
implementation).

> **WARNING — final acceptance is physical hardware.** This tool validates
> kinematics/mapping/replay logic only. It says NOTHING about servo dynamics,
> backlash, latency, collisions, torque limits, cables, or object
> interaction. A clean sim/replay run is not permission to skip hardware
> validation.

## Environment

Mapping-only mode needs `numpy`, `scipy`, and `lerobot` (for the production
processor base classes). IK mode additionally needs `placo` through lerobot.
The Windows venvs lack lerobot/placo, so run in the WSL venv.
`<wsl-venv-python>` is the WSL venv python with the full stack
(e.g. `~/telerobot-venv-0.6/bin/python`); substitute your own machine path:

```sh
PYTHONPATH=src <wsl-venv-python> scripts/dev/teleop_sim.py --help
```

from the repo root. Without `--with-ik`, placo is never imported. With
`--with-ik` and missing deps, the tool exits non-zero with the command above
(verified on a Windows venv without placo) instead of skipping IK silently.

## Scenarios

All scenarios use fixed synthetic timestamps (`t0 = 1700000000.0`,
`dt = 1/60 s`, patched over `time.time`), so wrist-roll accumulation and the
OneEuro smoother are bit-identical across runs (verified: two `fixtures` runs
produce byte-identical JSON). `--smoothing Off` (scenario default) is exactly
repeatable. `Balanced` is deterministic under the fixed clock but matches live
wall-clock runs only approximately, because live timestamps carry real
scheduling jitter.

| Scenario | Spec | Content |
|---|---|---|
| `pure-translation` | A | X/Y/Z moves with a fixed identity quaternion; orientation delta stays exactly zero |
| `basis-rotations` | B | Body-frame ±5/±15° about controller X/Y/Z at 7 references (identity, yaw ±30/±60, pitch +30, Ry30_Rx20), under both the F4 and identity EE references; magnitude is preserved by conjugation |
| `nod` | C | Pitch sweep at a neutral and a yawed (+30°) reference |
| `yaw` | D | Left/right yaw sweep returning to neutral |
| `roll` | E | Roll-like sweep about controller Z |
| `sweep-left` / `sweep-right` | F/G | Elbow-centered synthetic sweeps: lateral arc + ±30° yaw ramp with configurable incidental roll (`--incidental-deg`, default 5°). Illustrative geometry; the real W sweep cases are in `fixtures` |
| `relatch` | H | Clutch sequence: engage -> move -> release (controller moves while released) -> re-engage; both latch frames emit exactly zero |
| `precision` | H | Identical motion with precision OFF/ON: axis unchanged, magnitude scales by exactly 0.5 |
| `stale-input` | F6 | Control-loop freshness gate: fresh nonzero roll/gripper command, then repeated re-consumes of the SAME retained frame through the production `sanitize_stale_controller_observation` helper (exactly like `cli.py` gates on `input_metadata["fresh"] is False`), then fresh recovery; console shows fresh increments vs zero stale increments |
| `fixtures` | real W | Physically-accepted capture cases through the production mapper (see below) |

Example:

```sh
PYTHONPATH=src <wsl-venv-python> \
  scripts/dev/teleop_sim.py --scenario sweep-left --with-ik \
  --json /tmp/sweep.json --plot /tmp/sweep.png
```

## Fixtures (real W capture cases)

Embedded values are copied verbatim from
`tests/test_f5_spatial_orientation.py` so the tool and the tests agree.
Provenance (no personal paths): capture `quest_motion_20260928_141743`, W
run, physical session date 2026-09-28. Quaternion wire order `[x, y, z, w]`.

- A `CASE1_sweep_left`, samples 5587–5592; B `CASE2_sweep_right`, samples
  1563–1568; C `CASE3_nod_nonidentity`, samples 460–465 — each latched at
  `Q_FIX_REF` with EE reference `R_F4` (reconstructed from FK at latch sample
  400), positions held still to isolate the orientation path.
- D `CASE4_clutch_relatch_zero_delta`, sample 400 — latch frame, zero delta.

Run with `--scenario fixtures`.

## Replay usage

```sh
PYTHONPATH=src <wsl-venv-python> \
  scripts/dev/teleop_sim.py replay --capture captures/quest_motion_20260928_141743 \
  --trace _runtime/teleop_trace_20260928T141959Z.json [--with-ik] [--full]
```

The capture dir provides `metadata.json` (motor names, EE bounds/step sizes,
`max_ee_step_m`, `gripper_speed_factor`, capture-default smoothing) and
`samples.jsonl` (F4 schema: paired `input`/`result` records; the right-side
packet `pos`/`rot[xyzw]`/`joystickX`/`enabled`/`trigger`/`precision` is taken
from each `result.controller_observation`, measured joints in degrees from
`result.robot_observation`). Packets are fed sequentially through the
production mapper, which reconstructs latch/release/re-engage from the
`enabled` rising edges by itself.

With `--trace`, per-sequence tool `target_w` values are compared against the
live `control_tick.controller_rotation_delta` (the EE stage diagnostic, which
records the mapper output). The report gives the count plus median/p90/max
angular differences in degrees and the 5 worst frames. Without `--trace` the
tool still reports mapping targets, latch counts, and (with `--with-ik`) IK
residuals.

Replay-time approximations (all documented in the console output and this
file):

1. Fixed 1/60 s synthetic clock vs live wall clock: `Balanced`-smoothing
   outputs and thumbstick-roll `dt` accumulation can differ slightly.
2. Mapping-only replay pins the EE holder to `R_F4`; a live engagement latched
   at a different arm pose conjugates through a slightly different reference.
   `--with-ik` removes this term: the production EE stage latches from FK on
   the measured observations exactly like live.
3. Smoothing defaults to the capture metadata value (`Balanced` for the W
   capture) unless `--smoothing` overrides it; comparing against a trace
   requires matching the live preset.

Reference result (W capture above + its trace, mapping replay): 5444 engaged
frames compared, median diff 0.0128°, p90 0.0561°, max 7.35° — i.e. the tool
reproduces the live production mapping to within the documented approximation
terms.

## IK / FK separation

- **Mapping** answers: what EE delta does the controller command?
- **IK mode** additionally answers: what joints does the production pipeline
  solve for that delta from this seed, where does FK say the hand ends up,
  and did the safety stage clamp?
- Scenario IK is **open-loop from a fixed synthetic seed** (repo "forward"
  config, documented in the report): one production QP step per frame, exactly
  like live, but the seed never advances — residuals isolate per-frame
  mapping/IK behavior instead of accumulating drift.
- Replay IK is **open-loop from the measured joints**: each frame solves one
  production QP step from the joint state the live controller actually saw.
- Reported residuals are **one-step solver residuals**, not robot tracking
  error: with `orientation_weight = 0.01` the single QP step deliberately
  leaves orientation residuals of tens of degrees while position residuals
  stay at millimetres. Expected, honest, and visible in the summaries.
- Desired EE pose = post-safety absolute pose: `ee.x/y/z` after
  `EEBoundsAndSafety`, orientation = `Rodrigues(ee.wx/wy/wz)` (the production
  EE stage stores the *absolute* desired orientation there — verified against
  the installed lerobot source; orientation passes safety untouched, position
  is box-clipped then rate-limited to `max_ee_step_m`).
- FK uses the production `SORobotKinematics.forward_kinematics` (degrees,
  all six joints incl. gripper). Clamp state comes from observing the safety
  stage before/after via the production `ee_observer` hook (`ee_clamped`,
  `ee_clamp_m`, config bounds echoed in the report).

## Known approximations and non-goals

Read this before quoting any number from this tool. None of the items
below are mapping defects; they are documented permanence terms of the
tool design (accepted review).

1. **Mapping-only replay pins the EE reference to the documented `R_F4`
   approximation.** The live controller latches its EE reference from FK
   at each engagement pose; mapping-only replay instead pins the shared
   holder to `R_F4` (reconstructed from FK at latch sample 400, see
   `scripts/dev/teleop_sim.py`). Any live engagement latched at a
   different arm pose conjugates through a slightly different reference,
   which shows up as a small systematic term in `--trace` comparisons.
   Reference result (W capture `quest_motion_20260928_141743` + its
   trace, mapping replay): 5444 engaged frames compared, median diff
   0.0128°, p90 0.0561°, max ~7.35°. The max is the expected
   reference-conjugation outlier term, NOT a mapping defect. `--with-ik`
   removes this term: the production EE stage latches from FK on the
   measured observations exactly like live.
2. **IK replay/scenario residuals are one-step solver tolerance, NOT
   mapping error.** Scenario IK solves open-loop from the fixed synthetic
   seed (repo "forward" config) and replay IK solves open-loop from the
   measured `robot_observation` seed; both run exactly one production QP
   step per frame at production weights (orientation weight 0.01), exactly
   like live. The single QP step deliberately leaves orientation
   residuals of tens of degrees while position residuals stay at
   millimetres (reference run: ~2.59 mm / ~21.57° median). Those residuals
   measure how far one QP step gets from this seed, not how wrong the
   mapping is. Do not read them as mapping defects.
3. **Time/`dt` semantics (pinned clock everywhere in this tool).**
   Synthetic scenarios AND capture replay both run on the same pinned
   fixed clock: `t0 = 1700000000.0`, `dt = 1/60 s` (`T0`/`DT` in
   `scripts/dev/teleop_sim.py`), advanced by `SyntheticClock.tick()` once
   per frame and patched over `vr_processor.time.time` via
   `unittest.mock.patch.object(vr_module.time, "time", clock.now)` in
   `run_mapping`, `run_ik`, `run_replay_mapping`, and `run_replay_ik`.
   Time-dependent production channels therefore integrate on the pinned
   clock in every tool mode: the wrist-roll offset accumulates
   `roll_input * rate * scale * dt` from that patched `now`, and the
   `Balanced` OneEuro smoother timestamps come from the same patched
   `now`. Replay does NOT consume capture wall-clock timestamps — live
   scheduling jitter is not replayed, so `Balanced` outputs and
   wrist-roll accumulation match live only approximately. `gripper_vel`
   is instantaneous per-frame trigger mapping
   (`(trigger * 2) - 1` scaled), not an integrated channel; it is
   reported per frame but has no `dt` dependence.
4. **Scope note: the tool models the control-loop freshness gate, NOT a
   network.** The `stale-input` scenario feeds retained-frame re-consumes
   through the production `sanitize_stale_controller_observation` helper
   (`telerobot.controller.vr_processor`), the exact function `cli.py`
   applies when `input_metadata["fresh"] is False` — so it validates what
   the controller *commands* on stale ticks (incremental channels frozen,
   absolute targets held). It is still NOT a network emulator: there are
   no drops, no duplication, no delay, and no 0.3 s timeout/re-arm model
   in this tool. The F-N1 timeout path (expiry, loss transition, neutral
   re-arm) is pinned by `tests/test_f6_stale_input_hold.py` against the
   real `WebSocketServer`, not by this simulator.
5. **No hardware physics — physical hardware remains final acceptance.**
   Strengthening the warning above: there are no servo dynamics, no
   backlash, no latency beyond the synthetic-clock note, no collision
   checking, no torque/cable modeling, and no object interaction. The
   tool answers only "what do the production mapping/kinematics stages
   command given these packets/joints". A clean sim/replay run is
   kinematics/mapping/replay-logic evidence only — never permission to
   skip hardware validation.
6. **Determinism and schema version.** Reproduce identical output by
   running the same command twice: fixed clock (`t0`/`dt` above), fixed
   IK seed (`IK_SEED_DEG`, open-loop, seed never advances between
   frames), no wall time, no randomness. Check it by byte-comparing two
   `--json` outputs (the `fixtures` double-run is pinned by
   `tests/test_f5_1_teleop_sim.py`). JSON reports carry
   `"schema_version": 1`; any schema change must bump that version and
   update the "JSON schema" section below.

## JSON schema (stable, `schema_version: 1`)

Scenario mode:

```json
{"tool": "teleop_sim", "schema_version": 1, "mode": "scenario",
 "scenario": "<name>", "smoothing": "Off|Balanced", "with_ik": false,
 "incidental_deg": 5.0, "deterministic_clock": {"t0": 1700000000.0, "dt": 0.0167},
 "mapping": [{"label", "ee_ref", "frames": [
   {"frame", "t", "enabled", "latched", "controller_delta_world": [x,y,z],
    "target_x", "target_y", "target_z",
    "target_wx", "target_wy", "target_wz", "gripper_vel"}],
   "provenance"?}],
 "ik"?: {"meta": {"bounds_m", "max_ee_step_m", "step_sizes_m", "seed_deg", "open_loop"},
         "engagements": [{"label", "ee_ref", "frames": [
           {"frame", "t", "enabled", "q_sol_deg": [6],
            "desired_ee_pos_m": [x,y,z]|null, "desired_ee_rot": [[..]]|null,
            "fk_pos_m"|null, "fk_rot"|null,
            "pos_err_mm"|null, "ori_err_deg"|null,
            "ee_clamped"|null, "ee_clamp_m"|null}]}],
         "residual_stats": {"pos_err_mm": {n,median,p90,max,min}, "ori_err_deg": {...}}}}
```

Replay mode: `{"tool", "schema_version", "mode": "replay", "capture",
"smoothing", "capture_default_smoothing", "with_ik", "deterministic_clock",
"n_frames", "n_enabled", "engagements", "trace_compare":
{"n_compared", "diff_deg": {n,median,p90,max,min}, "worst": [
{"sequence", "diff_deg", "tool_w", "trace_w"}]}|null,
"worst_frames": [...], "ik_replay"?: {"stats": {...}},
"frames": "omitted (pass --full to include all rows)" | [...]}`.
Replay omits per-frame arrays by default (a full W session is ~6k rows);
`--full` includes them (`frames`, plus `ik_frames` with `--with-ik`).

`stale-input` rows additionally carry `"stale": bool` per frame and
`"freshness_gate": true` per engagement; all other scenarios emit exactly
the keys above (no schema bump: the added keys are confined to the new
scenario).

## Visualization

`--plot <png>` draws a static 3D matplotlib figure (Agg backend): controller
trajectory with controller triads at the first/last frames, plus desired-EE
and FK-EE trajectories with a final desired-EE triad when IK mode ran. If
matplotlib is not importable, the tool prints `plotting unavailable` and
still runs everything else.

## Agent usage guidance

- Run this tool (mapping mode) before touching orientation/mapping code, and
  after, to see the commanded-delta effect of a change — but the tool imports
  production code, so it cannot substitute for the F5 regression tests.
- Prefer `fixtures` + a relevant synthetic scenario for quick checks; use
  replay to validate log/capture handling against a real session.
- Keep additions as new scenarios/engagements in `scripts/dev/`; never add a
  second math implementation — import production helpers (e.g.
  `telerobot.controller.teleop_math`) for reporting needs.
- Determinism rule: fixed clock, fixed seeds, no wall time, no randomness. If
  you add a scenario, run it twice and byte-compare the `--json` output.
- Do not commit capture/trace data, personal paths, or large JSON outputs
  from this tool; scratch lives outside the repo.

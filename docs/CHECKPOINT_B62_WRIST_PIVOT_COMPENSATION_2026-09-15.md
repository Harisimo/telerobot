# Checkpoint B6.2 — Wrist Pivot Compensation (Handoff)

Browser-side wrist-pivot compensation on the B6.1 base: fixes the B6.1
frame-semantics bug (backend corrected an already grab-relative delta),
moves the correction onto absolute poses in `controller-axes.js`, leaves the
backend mapper consuming the relative delta with no pivot math, and adds the
clamp schema-v2 migration, the OFF/ON counterfactual A/B diagnostic, outage
telemetry, and reset-logging cleanup. Orientation control is explicitly
unchanged: B6.3 (reduced/realizable orientation control) is NOT implemented.

## Checkpoint identity

- Parent (B6.1): `c3ea515d1b65184117adfd9e659bc56644c999e0`
  (`Checkpoint B6.1: validate wrist pivot calibration`),
  tag `checkpoint-b61-wrist-pivot-calibration-2026-09-14`; status
  "physically accepted".
- Branch: `telerobot-teleop-and-ik` (local only — no push in this flow).
- HEAD at handoff-doc time was still `c3ea515`; nothing was staged/committed/tagged
  at handoff-doc time. The B6.2 commit itself is a LATER step, not part of this task.
- This doc (`docs/CHECKPOINT_B62_WRIST_PIVOT_COMPENSATION_2026-09-15.md`) is the
  only file added in this task.

## Purpose

Wrist rotations about the wrong pivot point inject false translation into the
teleop delta (tens of mm). B6.1 validated the calibration capture/storage
path; B6.2 wires the captured per-hand offset into the live production path
with safe toggle/relatch semantics, default Off, and a diagnostic that proves
the improvement from the same real Quest poses.

## The frame-semantics bug being fixed

- Defective semantics: the backend applied `p + R*r` style correction to a
  delta that was ALREADY grab-relative and grab-yaw-rotated — i.e. it rotated
  an offset by the live orientation and added it to a relative vector, which
  double-corrects / mis-frames the compensation.
- Corrected architecture (verified in tree):
  absolute current pose -> `currentPivot = p + R*r`;
  absolute grab/reference pose -> `referencePivot = p0 + R0*r`;
  difference -> existing grab-yaw transform -> existing packet -> backend
  mapper. The backend no longer corrects (see `vr_processor.py` comment:
  "applying it to an already grab-relative delta would double-correct").
  No double correction: OFF (or null offset) is the exact original delta path
  with no pivot math at all.

## Exact locations (verified)

- Browser production path:
  `src/telerobot/web_ui/js/components/controller-axes.js` — pure helper
  `computeGrabDelta` (line ~20; `pivotOffset` null = exact B6.1 baseline),
  tick OFF/ON branches sharing that helper (lines ~901-952), grab latch
  `onGripDown` (line ~722: copies absolute pose/quaternion, latches
  `grabPivotConfigKey`, resets the A/B run), mid-grip relatch on
  mode/offset-key change (lines ~918-931: reference resets to the CURRENT
  absolute pose, delta exactly zero that frame, `grabYawQuaternion` kept).
- Effective config: `src/telerobot/web_ui/js/websocket-manager.js`
  `getEffectiveWristPivotConfig(hand)` (line ~1123) + `_validWristPivotOffset`
  (strict per-hand: missing/malformed/NaN/Inf/wrong-shape -> null, never the
  opposite hand).
- Backend: `src/telerobot/controller/vr_processor.py` consumes the relative
  delta only (no pivot math; `positional_source = pos`); `set_wrist_pivot_state`
  / `update_runtime_settings` track requested state per hand and relatch via
  the established `reset_input_state()` primitive on toggle/calibration change.
- `src/telerobot/controller/teleop_math.py`: `apply_pivot_correction` is a
  calibration/math helper ONLY — header states no live caller; live correction
  is browser-side.
- Module versions: `controller-axes.js?v=10`, `websocket-manager.js?v=10`
  (`src/telerobot/web_ui/index.html` lines 17/23; `websocket-panel.js?v=10` too).

## Semantics / safety contract

- OFF baseline: `pivotOffset` null follows the exact original
  `position - grabStartPosition` + grab-yaw path. Runtime setting On/Off with
  default **Off** preserved (`launcher/launcher_options.py`:
  `"wrist_pivot_compensation": "Off"`).
- Per-hand calibration; missing/invalid -> baseline (offset null); never the
  opposite hand (both `getEffectiveWristPivotConfig` and
  `getDiagnosticPivotOffset` index only `...[this.hand]`).
- Toggle/relatch: OFF->ON, ON->OFF, and calibration replacement while ON all
  relatch the reference (browser mid-grip key change; backend
  `reset_input_state()`), so the toggle itself generates no motion.
  Calibration change while OFF causes no interruption. B5/B5.1 continuity
  (rearm/reference) behavior preserved — reset behavior unchanged.

## Orientation explicitly unchanged / B6.3 boundary

- Rotation path untouched (Euler-delta display + raw quaternion forwarding as
  before). No B6.3 code exists in the tree (grep for `B6.3`/`b63` finds no
  implementation).
- Offline FK motivation (`scripts/research/b6_fk_characterization.py`, run
  offline): wrist_flex +/-30 deg TCP displacement min 41.62 / median 62.07 /
  max 82.52 mm; wrist_roll +/-90 deg min 4.09 / median 7.90 / max 11.18 mm.

## Production-path replay (non-zero grab yaw, real ~69 mm fixture)

- OFF sweep approx 49.70 mm at 0 / +/-45 / +/-90 deg grab yaw.
- ON residual approx floating-point zero (ON residual = 0 at +90 deg).
- Legacy defective semantics approx 35 mm at +/-45, approx 64 mm at +/-90.
- Intentional translation preserved to numerical noise.

## Real Quest A/B diagnostic runs (3x)

Browser-side OFF/ON counterfactual from the SAME real Quest poses per grip:

| run | frames | off_rms | on_rms | off_max | on_max | reduction |
| --- | --- | --- | --- | --- | --- | --- |
| A | 619 | 38.266 | 20.382 | 99.148 | 46.637 | 46.7% |
| B | 667 | 37.002 | 18.901 | 87.888 | 46.582 | 48.9% |
| C | 735 | 38.077 | 20.022 | 87.177 | 46.825 | 47.4% |

(All mm except reduction %.) Aggregate OFF RMS approx 37.8 mm, ON RMS approx
19.8 mm, average reduction approx 47.7%; consistent across runs.

## Subjective physical result

After longer use with compensation enabled, the user reported wrist control
felt better — consistent with the objective diagnostic above.

## Clamp schema-v2 migration

- Root cause: legacy explicit `Off` values in `runtime_settings.yaml` /
  `config.yaml` predating the High defaults; a stored `Off` was the old
  default, not an intentional user choice.
- `SETTINGS_SCHEMA_VERSION = 2` (`launcher/launcher_options.py:45`);
  `RUNTIME_SETTINGS_SCHEMA_VERSION = 2` (`src/telerobot/cli.py:419`).
- Marker-gated migration ONLY for marker-less legacy docs (`Off` -> `High` on
  the two clamp keys); schema-v2 explicit Off/Low/Medium/High/Custom remain
  authoritative. Never `if clamp == Off` heuristics.
- Writers emit markers: `settings_schema: 2` (config.yaml via
  `launcher/config_writer.py`, `launcher/linux_config_writer.py`) and
  `runtime_settings_schema: 2` (runtime_settings.yaml via `cli.py`).
- Current user installation now High/High. The migrated local files
  (`runtime_settings.yaml`, `config.yaml`) are machine-local (gitignored) and
  are NOT part of the commit.

## Diagnostic facility (A/B)

- Browser accumulates BOTH hypothetical paths from each same raw pose during a
  grip (`accumulatePivotAbSample`; production delta untouched); emitted once on
  grip release via `onGripUp` only if `run.frames >= 5`
  (`controller-axes.js:680`).
- Fields: `off_rms_mm` / `on_rms_mm` / `off_max_mm` / `on_max_mm` /
  `reduction_pct` / `frames` (+ net/path companions, hand, mode).
- Backend `_handle_wrist_pivot_ab` (`websocket_server.py`): malformed payloads
  produce no output/state change; normal `print` output ONLY with
  `TELEROBOT_PIVOT_AB=1`, otherwise DEBUG. Works Dummy/No-Robot; never changes
  robot commands.

## Outage telemetry

- `src/telerobot/outage_telemetry.py`: `FrameTelemetryRing` capacity 90
  (~3 s @ 30 Hz), one compact JSON-safe snapshot per successful frame, no
  per-frame writes/logs/reads, no extra robot reads/FK/IK.
- Dumped once on the FIRST new outage to
  `_runtime/teleop_outage_<UTC>.json` (gitignored); `telemetry_dump_written`
  flag — retries/later failures do not re-dump.

## Reset logging

- Routine `reset.requested` lines are DEBUG-only (e.g. `auto_after_episode`,
  dataset_pose, vr_action); failures/warnings stay visible. Reset behavior
  unchanged.

## USB fault (NOT a B6.2 fault)

- Separately discovered physical wrist-camera connector/cable-chain fault:
  connector replaced/repositioned, cable given more freedom; vigorous shaking
  no longer reproduces the outage.
- Explicit statement: the earlier USB/motor-communication outage was a physical
  cable issue, NOT demonstrated to be a B6.2 fault. USB/serial behavior
  unchanged; outage telemetry preserved for future diagnosis.

## B6.3 (next, NOT implemented)

- Next planned stage: B6.3 reduced/realizable orientation control. Nothing for
  it is in this tree.

## Intended B6.2 commit set (for the LATER stage/commit step)

Include (34 modified tracked files): the launcher files
(`launcher/config_writer.py`, `launcher/headless_browser_supervisor.py`,
`launcher/launcher_options.py`, `launcher/launcher_settings.py`,
`launcher/launcher_settings_repository.py`, `launcher/linux_config_writer.py`,
`launcher/supervisor_snapshot.py`, `launcher/teleop_settings_contract.py`,
`launcher/web_dashboard/app.js`, `launcher/web_dashboard/dashboard_view.js`,
`launcher/web_dashboard/index.html`, `launcher/windows_physical_runtime.py`,
`install/setup_windows.ps1`); backend (`src/telerobot/cli.py`,
`src/telerobot/config.py`, `src/telerobot/controller/controller.py`,
`src/telerobot/controller/teleop_math.py`,
`src/telerobot/controller/vr_processor.py`,
`src/telerobot/server/websocket_server.py`); WebXR
(`src/telerobot/web_ui/index.html`, `controller-axes.js`,
`websocket-panel.js`, `websocket-manager.js`); tests
(`test_b1_joint_clamp.py`, `test_b2_ee_clamp.py`, `test_b4_scene_layout.js`,
`test_b4_webxr_panel.js`, `test_b5_rearm_action_safety.py`,
`test_b61_production_paths.js`, `test_b61_runtime_settings.py`,
`test_b6_teleop_math.py`, `test_c1_ui_integration.py`,
`test_teleop_settings_contract.py`, `test_windows_physical_runtime.py`); new
files (`src/telerobot/outage_telemetry.py`,
`tests/test_b62_browser_pivot_path.js`,
`tests/test_b62_clamp_schema_migration.py`,
`tests/test_b62_outage_telemetry.py`, `tests/test_b62_runtime_settings.py`,
`tests/test_b62_wrist_pivot_ab.js`, `tests/test_b62_wrist_pivot_ab.py`) + this
handoff doc. Stage explicitly by path, never `git add -A`.

Must remain UNCOMMITTED (machine-local / unrelated):
`.runtime_settings_applied.json`, `AGENTS.md`,
`docs/CHECKPOINT_B5_HANDOFF_2026-09-12.md`, `runtime_settings.yaml`,
`config.yaml`, `wrist_pivot_calibration.yaml`, `_runtime/`, `.runtime/`,
`captures/`, `checkpoints/`, caches/logs/envs/ZIPs.

## Validation (runs performed 2026-09-15, recorded verbatim)

Python (WSL `/home/pavlo/telerobot-venv-0.6/bin/python`, from
`/mnt/c/Users/pavlo/Desktop/telerobot-fork`,
`PYTHONDONTWRITEBYTECODE=1 ... -m pytest <17 files> --import-mode=importlib
-p no:cacheprovider`):

```text
============= 2 failed, 208 passed, 6 skipped, 1 warning in 32.31s =============
```

- 6 skipped, all `node is not available` (WSL has no node) — 2 in
  `test_b1_joint_clamp.py`, 4 in `test_c1_ui_integration.py` — environmental,
  unrelated.
- The two failures are the pre-characterized `windows_path_to_wsl` `/tmp`
  environmental pair, unrelated to B6.2 (both `ValueError: Recording path
  must be on a Windows drive: /tmp/...` when run under WSL):
  - `tests/test_windows_physical_runtime.py::WindowsPhysicalRuntimeTests::test_windows_native_bridge_urls_and_frequency_reach_backend_config`
  - `tests/test_teleop_settings_contract.py::TeleopSettingsContractTests::test_owner_persists_stopped_frequency_and_keeps_restart_interlock`
- Resolved (test isolation hardened; NO production change): the earlier
  order-dependence of
  `test_b62_wrist_pivot_ab.py::test_without_flag_emits_one_debug_record_and_no_stdout`
  (`assert 2 == 1` when run after `test_b62_runtime_settings.py`, passing
  alone) is fixed. Root cause was test-side only: pytest attaches its capture
  handler directly to non-propagating loggers as well as to root, so the
  test's temporary `propagate=True` on the `telerobot.cli` logger delivered
  the single production DEBUG emission to the same capture handler twice
  (only once the logger had been initialized by an earlier test; virgin in
  the alone-run). The test now keeps `propagate=False` and observes the
  single emission via a directly-attached private handler, snapshotting and
  restoring the logger's level/propagate/handlers — so it proves exactly one
  DEBUG record and no stdout regardless of run order. The reproducer pair
  (`test_b62_runtime_settings.py` + `test_b62_wrist_pivot_ab.py`) is now 13
  passed, both orders. `test_b62_outage_telemetry.py` now also restores its
  scratch logger's level. `test_b62_runtime_settings.py` needed no change
  (no logger-state mutations; it only triggers first-time `get_logger()`
  initialization). Production code emits exactly one DEBUG line — unchanged.

JS (Windows `node v24.14.1`): `node --check` clean on all changed/new JS
(`controller-axes.js`, `websocket-manager.js`, `websocket-panel.js`,
`test_b62_browser_pivot_path.js`, `test_b62_wrist_pivot_ab.js`,
`test_b4_scene_layout.js`, `test_b4_webxr_panel.js`,
`test_b61_production_paths.js`). `node --test` on the 12-file B6.2/B6.1/B5/B4
set: 12 pass / 0 fail. B3 haptics: `tests/test_b3_haptics_node.cjs` ->
`B3 haptics Node behavior: OK`; `tests/test_b4_haptics.js` -> 1 pass.

`python -m py_compile` on all changed/new Python files: OK.
`git diff --check`: clean (only pre-existing LF/CRLF warnings).

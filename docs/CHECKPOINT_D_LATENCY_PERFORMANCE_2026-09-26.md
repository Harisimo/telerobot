# Checkpoint D — Latency / Performance (D1–D4)

Date: 2026-09-26. Branch: `telerobot-teleop-and-ik` (local only — NO PUSH in this flow).

## Checkpoint identity

- Checkpoint artifact: `checkpoints/TeLeRobot-D-Latency-Performance-2026-09-26-<shortsha>.zip` (where `<shortsha>` is the short hash of this checkpoint commit) with tag `checkpoint-d-latency-performance-2026-09-26`.
- (Note: a commit cannot embed its own SHA; the exact `<shortsha>` is filled in by the follow-up doc commit.)
- Doc path: `docs/CHECKPOINT_D_LATENCY_PERFORMANCE_2026-09-26.md`.
- Previous baseline: B7.1 salvaged hardening (`docs/CHECKPOINT_B7_1_HANDOFF_2026-09-23.md`).

## D-series summary

- D1 — Diagnostic observability / trace infrastructure. D1B diagnostic rings plus
  browser send-timing records plus PC upload, now productized as Teleop Trace
  behind Debug Mode.
- D2 — 60 Hz backend cadence with rate-normalized safety behavior.
- D3 — Quest ~72 Hz input sampling with per-render-frame coalescing; substantial
  measured input-latency reduction.
- D4 — Feetech transaction diagnosis plus safe single-arm duplicate clamp-read
  elimination. D4C: same-tick `Present_Position` reuse, 1.5 ms threshold,
  fail-safe fresh-read fallback; 2 reads + 1 write → 1 read + 1 write on the
  normal path; differential-tested.

## Facts recorded

- Slow Feetech stalls were successful first-attempt complete reads — not
  retries, not timeouts, not partials.
- The remaining lower-level stall source cannot be separated at our software
  seam.
- Bi (dual-arm) D4C reuse is intentionally DISABLED / fail-closed (shared-
  timestamp risk plus vendor connection-guard bypass); single-arm only.
- The wrist-pivot compensation/calibration feature was removed entirely; Natural
  Arc is unaffected. Re-verify acceptance: physical test passed.
- Debug Mode now owns Teleop Trace: the launcher toggle `debug_logs` (label
  "Debug Mode") drives `TELEROBOT_DEBUG` (unchanged) and, newly,
  `TELEROBOT_D1B_DIAGNOSTICS=1` at backend spawn. Internal keys, schemas, and
  endpoint are unchanged. Trace filenames are
  `teleop_trace_<UTC>.json` / `teleop_trace_browser_<UTC>.json`. Debug Mode OFF
  means no instrumentation, no rings, no Teleop Trace UI. The setting is applied
  on next backend start (the toggle is stopped-only in the launcher; no hot
  switching).
- `Run_UI_D1B.bat` removed; only `Run_UI.bat` ships.
- Final physical acceptance passed before closeout (single-arm build;
  Standard/Arc/wrist roll/clutch/gripper behaved normally; no weird issues;
  D4C accepted).
- Known limitation: on Windows the `debug_logs` toggle is not persisted in
  `config.yaml` (existing lossy behavior; intentionally unchanged to avoid
  schema risk).

## Explicit non-claims

The following are NOT claimed by this checkpoint:

- All servo stutters eliminated.
- Arc/Standard feel parity solved.
- 60 Hz clamp-feel issue solved.
- Left/right workspace/IK asymmetry solved.

## Post-D follow-ups (recorded, not solved)

- Standard vs Natural Arc subjective responsiveness/gain difference.
- 60 Hz safety clamps feel substantially worse/more restrictive physically
  despite mathematical rate normalization.
- Robot behaves better in one workspace direction (future IK/workspace
  investigation).
- Controller-control polish: Precision Mode; universal Gripper Speed
  Slow/Normal/Fast; universal Wrist Roll Speed setting; alternative mapping
  thumbstick Y → gripper, A/B → wrist roll.

## Known limitations

- Offline-only trace/timing characterization for live behavior (idealized
  timing, unloaded arm).
- Remaining lower-level Feetech stall source is below our software seam and
  unaddressed.
- D4C single-arm only; dual-arm path keeps the original 2-read behavior.
- `debug_logs` toggle not persisted in `config.yaml` on Windows (see above).

## Next sequence

Post-D follow-ups above → controller-control polish items → future
IK/workspace investigation — each as its own bounded checkpoint.

(End of file)

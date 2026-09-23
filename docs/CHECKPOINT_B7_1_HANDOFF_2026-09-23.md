# TeLeRobot B7.1 — Salvaged Hardening

Date: 2026-09-23. Branch: `b7.1-salvaged-hardening` (local only — NO PUSH in this flow).

Base: `277ecaa57315983375fb1b0f566c28e8dc34722c`

## Purpose

Return to physically accepted B7 after abandoning B8, preserving only verified
non-control hardening. B7.1 keeps the B7 control path byte-identical and
salvages diagnostics plus test coverage that do not alter runtime behaviour.

## Runtime change

`src/telerobot/cli.py` — first-post-recovery DEBUG diagnostics enrichment only.
The existing `control.first_command_after_rearm` DEBUG line is extended with
`first_req_vs_meas`, `first_sent_vs_meas`, `frame`, `frame_enabled`, and
`enabled_sides`. Diagnostics-only: no control-flow changes, no state mutation,
no authority/grip/clutch/quaternion/Arc/wrist-pivot/IK/mapping/source-selection
changes.

## Test hardening

- Grip-probe vector compatibility (`tests/test_b7_grip_probe.js`): harness
  `Vector3.set` compatibility shim; production probe path unchanged.
- B5 rearm pulse test (`tests/test_b5_stutter_toggle.js`, t12): a server
  `controller_rearm_required` notice mid-cycle is handled by the production
  neutral-handshake path (pulse cleared, action-free neutral frame, sequence
  namespace preserved, socket stays connected).
- B5 ownership/rearm safety cases (`tests/test_b5_rearm_action_safety.py`):
  runtime-settings owner gating, quiet input-timeout rearm, unexpected-release
  loss, stale non-owner frame after timeout, old-owner authorization after
  new-rearm-owner.
- B5.1 measured-state recovery continuity T7
  (`tests/test_b51_rearm_reference_continuity.py`): CASE E — robot moved while
  control was absent; resume holds the CURRENT measured joints
  (`first_sent_vs_meas` near-zero) with no stale catch-up toward pre-loss pose.
- B6.2 runtime scale relatch test (`tests/test_b62_runtime_settings.py`):
  `test_scale_change_relatches_without_jump` — a scale change relatches the
  position reference so the next identical input produces zero displacement.

## Explicitly NOT included

- Raw WebXR authority.
- Hand tracking.
- trackedSources controller authority.
- Controller visualization.
- B8 release tombstones/epochs.
- B8 clutch redesign.
- B8 mapper relatch.
- B8 orientation changes.
- B8 Natural Arc changes.

## Physical acceptance

User tested real Quest + SO-101: "It works like before."

B7.1 is the forward product baseline.

## Next planned work

- Latency/performance optimization.
- LeLab integration investigation/integration.

## Checkpoint identity

- Implementation commit: the commit carrying this document, message
  `checkpoint: B7.1 salvaged hardening` (a commit cannot embed its own SHA;
  SHA recorded in the checkpoint report).
- Tag: `checkpoint-b7.1-salvaged-hardening-2026-09-23` (on that commit).
- Previous baseline: `277ecaa57315983375fb1b0f566c28e8dc34722c`.
- Doc path: `docs/CHECKPOINT_B7_1_HANDOFF_2026-09-23.md`.
- ZIP (from the committed tree via `git archive`, not the working tree):
  `TeLeRobot-B7.1-Salvaged-Hardening-2026-09-23-<shortsha>.zip`
  where `<shortsha>` is the first 8 chars of the tagged checkpoint commit SHA.

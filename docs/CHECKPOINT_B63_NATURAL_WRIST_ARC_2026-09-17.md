# Checkpoint B6.3 — Natural Wrist Arc / Wrist Teleop (Handoff)

Date: 2026-09-17. Branch: `telerobot-teleop-and-ik` (local only — NO PUSH in this flow).

## Checkpoint identity

- Baseline B6.2 commit: `91cd01efaf0564a9df5f7fa053011d54e311d6b2`; tag
  `checkpoint-b62-wrist-pivot-compensation-2026-09-15`.
- Final B6.3 commit: this checkpoint commit (see annotated tag
  `checkpoint-b63-natural-wrist-arc-2026-09-17`) — note that a commit cannot
  embed its own SHA; the exact SHA is reported in the checkpoint report.
- ZIP path: `checkpoints/TeLeRobot-B6.3-Natural-Wrist-Arc-2026-09-17-<shortsha>.zip`
  (where `<shortsha>` is the first 7 chars of the new commit), produced via
  `git archive` from the committed tree. A note on hashes: the ZIP SHA-256 is
  recorded in the sibling `<zip>.sha256` file and the checkpoint report
  (a hash cannot be embedded in the archive it describes).

## User-facing features

- Natural Wrist Arc Off/On.
- Wrist Pivot Compensation Off/On (On = preserved B6.2 Full browser-side
  absolute-pose correction).
- Mutual exclusion: Natural Arc On ⇒ Wrist Pivot effective Off. The UI
  disables/greys the pivot control with "Unavailable with Natural Wrist Arc".
  There is no auto re-enable: turning Natural Arc back Off does not
  automatically restore a previous pivot On state. The canonical rule is
  enforced at load / validate / merge / apply / persist / browser layers.

## Removed / shelved

- Roll Only removed after unsuccessful physical testing. Any stale
  `"Roll Only"` value normalizes to Off; `"Full"` / `true` / `"On"` normalize
  to On.
- Reduced Wrist Orientation shelved under `experimental/reduced_wrist_orientation/`.
  There is no production path to the shelved code.

## UI cleanup / colors

- Readable full-width wrist rows on desktop + Quest.
- Distinct Quest Control-tab family colors: scale #3F51B5, trigger #E91E63,
  smoothing #2196F3, grip #009688, pivot #795548, arc #2E7D32,
  joint clamp #546E7A, EE clamp #37474F, custom #607D8B.
- Disabled pivot renders grey #888888.

## Natural Arc geometry summary

- Single shared wrist pivot (flex/roll axis intersection gap ~1.73e-7 m).
- `d_local = R0ᵀ(p0−C0)`: the grab-time controller-to-pivot offset expressed in
  the grab orientation frame.
- Target: `C0 + translation + R_target·d_local`, where `C0` is the engagement
  (grab) pivot center, `translation` is the controller translation since grab,
  and `R_target` is the live orientation applied to the local offset.
- Zero-jump engagement: enabling/engaging the arc produces no position jump.
- Translation is added once, unrotated. There is no blended / two-pivot code.

## Physical observations (authoritative)

ACCEPTED:

- Natural Wrist Arc useful: natural arc nod, close-object precision, freer
  lateral/base motion.
- B6.2 Full pivot useful in standard / fixed-TCP teleop.

REJECTED:

- Roll Only: no useful improvement.
- Pivot + Natural Arc combined behavior: degraded feel.

## Validation results

- WSL battery: 257 passed / 2 known environmental WSL `/tmp`
  `windows_path_to_wsl` failures / 6 skipped / 393 subtests.
- Experimental: 12 passed.
- Native Windows M1+pytest-env: 18 passed with
  `M1 PASS discovered=11 posts=12 guard=clean`.
- Node: 15/15 suites.
- `node --check` clean; 33-file compile clean; `git diff --check` clean.

## Known limitations

- Offline-only simulation for live behavior (single-QP-step IK, idealized
  timing/limits, unloaded placo).
- Static-hold Cartesian wander amplified by the arc (~2.9 mm, bounded).
- Orientation shocks bypass position-only EE rate limiting (pre-existing).
- Full-360° doorknob beyond SO101 tracking (all modes).
- Pivot On requires a valid per-hand calibration (label shows
  `(no calibration → Off)`).

## Exact next roadmap

- B7 Configurable Controller Mapping (Standard / Alternative / Custom,
  remappable clutch, safer incremental gripper options).
- B8 Control Point Visualization (browser-only MVP, adjustable point later
  only if justified).
- Alternate / cold-swappable IK backends (investigate Pyroki / Pink as
  appropriate, clean abstraction, cold-swappable selection, keep proven IK as
  default/fallback, no hot switching while controlling).
- Final Checkpoint B hardening — end-to-end latency (instrument
  Quest → browser → websocket → backend tick → IK → serial, minimize
  systematically, preserve safety / rearm / ownership).

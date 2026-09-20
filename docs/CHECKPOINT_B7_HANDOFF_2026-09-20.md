# B7 final checkpoint — physically accepted 2026-09-20

Date: 2026-09-20. Branch: `telerobot-teleop-and-ik` (local only — NO PUSH in this flow).

**B7 IS physically accepted.** This document closes B7. Previous snapshot:
`docs/CHECKPOINT_B7_PRE_HARDWARE_2026-09-18.md` (tag
`checkpoint-b7-pre-hardware-2026-09-18`, explicitly NOT physically accepted)
is superseded by this checkpoint, whose tag is
`checkpoint-b7-configurable-controller-mapping-2026-09-20`. That pre-hardware
tag is left untouched.

## Checkpoint identity

- Implementation commit: the commit carrying this document, message
  `B7: finalize configurable controller mapping` (SHA recorded in the
  finalization report; a commit cannot embed its own SHA).
- Tag: `checkpoint-b7-configurable-controller-mapping-2026-09-20`
  (annotated, on that commit).
- Previous baseline: `7ad4862` (B7 pre-hardware handoff).
- Doc path: `docs/CHECKPOINT_B7_HANDOFF_2026-09-20.md`.

## Final B7 feature set

- Schemes Standard / Alternative / Custom with durable `control_scheme` /
  `control_bindings` through launcher config, `runtime_settings.yaml`, WS
  state/ack, desktop dashboard, and Quest panel.
- Browser-side `bindings.js` resolver -> unchanged logical fields
  (`enabled`/`trigger`/`joystickX`) -> unchanged wire protocol -> existing
  ownership / rearm / safety pipeline.
- Trigger-as-Clutch hysteresis 0.6/0.4, fresh-engage gating, exact 0.5
  neutral pin; digital gripper on the existing velocity path; digital wrist
  roll on the existing `joystickX` path; whole-Standard fallback for invalid
  Custom maps; gripper continuity hold across mapping changes (clutch-pin
  exception); malformed input fails neutral.
- Analog Grip support (gamepad `buttons[1].value` -> `gripAnalogValue`,
  exactly like the trigger path) with a silent-by-default diagnostic Grip
  probe (`window.__telerobotGripProbe.<hand>()`, opt-in only).
- Multi-source analog arbitration, digital-interrupt refinement, and
  mapping-editor suspension (see rules below).
- Visual inspection harness (`b7_visual`) and dashboard Return-to-start-pose
  fix (see below).

## Final six-row Custom matrix

Custom drafts always show exactly six binding rows (`grip, trigger,
face_primary, face_secondary, thumbstick_y, thumbstick_x`):

| Row | Label | Compatibility |
| --- | --- | --- |
| grip | Grip | none / Clutch / Gripper Analog |
| trigger | Trigger | none / Clutch / Gripper Analog |
| face_primary | A/X | none / Clutch / Open / Close / Roll L/R |
| face_secondary | B/Y | none / Clutch / Open / Close / Roll L/R |
| thumbstick_y | Thumbstick Up/Down | none / Gripper Analog / Wrist Roll Analog |
| thumbstick_x | Thumbstick Left/Right | none / Gripper Analog / Wrist Roll Analog |

## Clutch rules

- Exactly one Clutch is the ONLY hard rule. A draft with zero Clutch (e.g.
  after cycling the holder row away) is invalid: inline reason shown, Apply
  blocked and sends zero backend traffic. Repairing on another eligible row
  re-enables Apply (exactly one Apply per accepted draft).
- No `Clutch Input:` selector anywhere (single Clutch representation); the
  holder row reads `<base> — Clutch` with no action suffix.
- Clutch moves are surgical: landing on Clutch transfers previous holder ->
  none and chosen -> engage with all other keys byte-identical (snapshotted
  page-side on every Grip->Trigger->A/X->B/Y transition).
- The single `Controller Mapping >` nav row is the only way to open the
  mapping editor (the old Custom-only Edit Mapping row is removed); scheme
  cycling never auto-opens the editor. Non-analog-effective Trigger row and
  Arc/Pivot rows (Natural Arc On) stay visible but greyed/disabled and are
  never raycast targets.

## Duplicate / mixed amber warnings

- Duplicate holders of any non-Clutch (analog) action are legal:
  warning-only amber, Apply stays enabled, runtime arbitrates
  deterministically (see arbitration below).
- Exception: `grip`+`trigger` and `grip`+axis double-Gripper-Analog drafts
  are rejected with an inline reason and blocked Apply (zero backend
  traffic); these specific analog conflicts are hard rejects, everything
  else duplicate/mixed is amber.

## Analog arbitration

- Last intentionally moved wins. Each analog action (`gripper_analog`,
  `wrist_roll_analog`) tracks an owner plus per-source last values.
- `ANALOG_SOURCE_EPSILON = 0.01` (output units): sub-epsilon wiggle never
  steals ownership (10x above the 0.001 gripper-continuity hold epsilons,
  10000x above the 1e-6 float-sanitizer band, far below intentional motion).
- Malformed values fail neutral: just-outside-range clamps into range
  (1+5e-7 -> 1, -5e-7 -> 0); just outside the 1e-6 band (e.g. 2.5) is
  malformed -> 0.5 neutral.
- Digitals never steal analog ownership by themselves; only a deliberate
  analog re-move (beyond epsilon from the release baseline) reacquires.
- Mapping change clears per-action arbitration (owner/last) for both analog
  actions; the next sample re-establishes baselines.
- Thumbstick Y sign: WebXR raw `axis[1]` negative = up
  (`THUMBSTICK_Y_UP_SIGN = -1`, one shared constant in `bindings.js` and the
  `resolver.py` mirror; flip both if hardware ever shows inverted up/down).

## Digital-interrupt semantics

- A digital gripper press INTERRUPTS analog ownership: the rising edge
  clears the owner and the digital wins while held.
- Release falls to exactly 0.5 neutral hold — no resume of the previous
  analog owner.
- A deliberate analog re-move reacquires ownership (proven for Grip,
  Trigger, and Thumbstick U/D analog sources).
- Holding both digitals holds neutral 0.5; a single digital still wins on
  partial release; final release falls to neutral 0.5.
- Digital-only behavior is unchanged.
- Contract correction (phase b proved the old one wrong): with the trigger
  as clutch, digital gripper actions on OTHER inputs still synthesize — the
  single-action-per-input rule already keeps the engage-bound trigger out of
  every gripper set, so no pin is needed (`bindings.js sample()` + the
  `resolver.py` mirror; fuzz oracle updated to match). The wire still rests
  at 0.5 with no digital active.

## Grip / Trigger analog semantics

- Wire = sanitized raw source value per frame (Grip-analog sweep and
  Trigger-analog reference series match exactly).
- 0.5 = hold-neutral (zero velocity); the backend gripper is
  velocity-driven (wire > 0.5 opens, < 0.5 closes, == 0.5 holds).
- Raw 0.0 / 1.0 = full-scale opposite directions per mode (released
  finger-off 0.0 is a full-scale direction command, NOT neutral).
- Grip == Trigger: the two analog feeds are interchangeable sources proven
  to parity (MX-H Grip sweep vs MX-I Trigger reference).

## Mapping-editor suspension / rearm

- `mappingEditorActive` (websocket-manager flag, set by panel entry/exit
  hooks): opening the editor forces an immediate release — robot holds
  (`engaged===false`, `enabled:false`, trigger 0.5, joystickX 0, no motion
  frames) even with the clutch held.
- While open, ALL inputs held at once (Grip + Trigger 1.0 + A/X + B/Y +
  both stick axes) produce zero robot control output (wire pinned
  page-side, server-side zero/hold).
- Exit discards the draft (Back / Control / General / Recording tabs: zero
  backend traffic, applied map unchanged, still no motion) and requires
  release + a FRESH Clutch press before motion resumes.
- Proven under Standard throughout (no Standard exemption) plus one Custom
  map (MS-A: Grip clutch, Trigger analog, A/X Open) for analog + digital
  takeover across the exit boundary.

## Visual harness improvements

- Straight-on inspection camera: the driver frames the active production
  panel and captures a padded panel-only close-up at 2x (1280x900 1x
  viewport, CDP `Page.captureScreenshot`); capture is test framing only,
  never a production UI change.
- Framing invariants (objective, no pixel diffs): facing dot, centering,
  occupancy %, min row height, corner margins/clipping. Thresholds
  calibrated from the green straight-on run.
- `RECAPTURE_REQUIRED`: persisted into `visual_manifest.json` and surfaced
  in `visual_report.html` whenever a `visual:framing:*` invariant fails.
- Inspection vs VR Context: `inspection` views frame straight-on for review;
  `context` views keep the original headset pose to prove the framing rig
  did not disturb production.
- Before/after: the same production page states (Controls
  Standard/Alternative/Custom, each Custom clutch row state, analog-axis
  draft, long axis-label preset, Natural Arc Off/On) captured under both
  views with manifest geometry + computed style evidence per PNG.

## Dashboard Return to start pose fix

- Session-key decoupling: `PolicyPoseReadiness.reset_context_key()` binds
  the server-start reset slot to the live backend session ONLY
  (`(backend_session_id,)`), never to dataset state — the reset returns to
  the connect-time start pose and must not require a validated dataset
  selection. Policy/pose paths keep the dataset-bound `context_key()`.
- Friendly errors: `server_not_running`, `reset_blocked_while_recording`,
  `reset_protocol_disabled`, `reset_unavailable`,
  `motor_interlock_active`, `reset_not_verified`.
- `policy.reset_status` UX: the robot section renders the polled reset
  state (`idle/preparing/...`) with last-status edge tracking
  (`lastResetStatus`).
- Hardwareless fake-robot coverage: the harness reset pulse runs the REAL
  `controller.soft_reset` trajectory to the connect-time start pose with
  accelerated timing (`duration_s=0.06, steps=3`); trajectory shape and
  fail-closed semantics unchanged. New tests: `tests/test_server_reset_pose.py`
  (pose target/ordering) and `tests/test_server_reset_dashboard.py`
  (dashboard admission/status UX).

## Physical acceptance results (accepted 2026-09-20)

Hardware pass on 2026-09-20 accepted ALL of: Standard/Alternative sanity,
Custom mapping, Clutch editing/validation, Grip Analog, Trigger Analog,
thumbstick analog, analog+digital coexistence, mapping-page suspension,
safe editor return, and UI/layout.

CAVEAT: dashboard Return to start pose was NOT physically re-tested in the
final pass — it is accepted via the hardwareless fake-robot coverage above,
not via a physical press.

## Known issue (not fixed, follow-up)

A separate camera-hotplug issue remains open and is explicitly NOT part of
B7: out of scope for this checkpoint, follow-up only.

## Next milestone

B8 = Control Point Visualization.

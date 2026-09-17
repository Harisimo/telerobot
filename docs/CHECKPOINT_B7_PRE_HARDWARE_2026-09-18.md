# B7 pre-hardware safety snapshot — NOT physically accepted

Date: 2026-09-18. Branch: `telerobot-teleop-and-ik` (local only — NO PUSH in this flow).

**B7 has NOT yet received physical acceptance.**

## Checkpoint identity

- Implementation commit (commit 1): `5954ea9485dd4db07ae7470b59b52d7f8c68239b`
  message `checkpoint: B7 pre-hardware controller mapping and teleop harness`.
- Handoff/snapshot commit: the commit containing this document, identified by the tag `checkpoint-b7-pre-hardware-2026-09-18` (a commit cannot embed its own SHA;
  message `docs: B7 pre-hardware checkpoint handoff (not physically accepted)`).
- Tag: `checkpoint-b7-pre-hardware-2026-09-18`.
- Previous baseline: `dd0a99459aa042998334772bc6097f4ba2381a9d` (B6.3,
  tag `checkpoint-b63-natural-wrist-arc-2026-09-17`).
- Doc path: `docs/CHECKPOINT_B7_PRE_HARDWARE_2026-09-18.md`.
- ZIP (from the committed tree via `git archive`, not the working tree):
  `checkpoints/TeLeRobot-B7-Pre-Hardware-2026-09-18-<shortsha>.zip`
  where `<shortsha>` is the first 8 chars of the tagged snapshot commit SHA.

## B7 architecture summary

- Browser-side `bindings.js` resolver -> existing logical fields
  `enabled/trigger/joystickX` -> unchanged wire protocol -> existing
  ownership/rearm/safety pipeline.
- Schemes: Standard / Alternative / Custom.
- Durable `control_scheme` / `control_bindings` through launcher config,
  `runtime_settings.yaml`, WS state/ack, desktop dashboard and Quest panel.
- Trigger-as-clutch hysteresis 0.6/0.4, fresh-engage gating and exact 0.5
  neutral pin.
- Digital gripper via the existing velocity path.
- Digital wrist roll via the existing `joystickX` path.
- Whole-Standard fallback for invalid Custom maps.
- Gripper continuity hold across mapping changes (clutch-pin exception).
- Malformed input fails neutral.

## Major B7 bug-hunt fixes

- Stale physical-input clearing on controller/missing-gamepad loss.
- `object3D` loss forces release.
- Resolver transitions after output synthesis.
- Fresh-engage on every effective mapping change.
- Gripper continuity + stick-axis signature.
- Stick-reserve validation rule.
- vr-button release threshold <= 0.1.
- Panel-grab engage suppression registry (trigger pinning stays vr-button-only).
- Quest panel revision reset on reconnect.
- Desktop snapshot effective-from-applied.
- Runtime-file partial-draft preservation.
- Supervisor VR-consume durable persistence.
- Ack single-application + pending gate.
- Universal continuity release (Standard no longer exempt).
- Frozen Standard parity retained throughout.

## Natural Wrist Arc persistence fix

- `launcher/headless_browser_supervisor.py` `_consume_runtime_settings_result`
  VR branch now persists `_DURABLE_TELEOP_FIELDS | _RUNTIME_CLAMP_FIELDS`
  instead of the hand-spelled subset that omitted `natural_wrist_arc`.

## Permanent hardwareless harness architecture

`tests/integration/teleop/` components:

- `no_hardware` guard, `fake_robot` sink, `backend_stack`, resolver mirror,
  invariants registry, scenarios API/server, runner CLI fast/soak/artifacts,
  `serve_browser` WSL entry, `browser_suite` orchestrator, `browser_driver`
  Node CDP driver, `scenarios_browser` pack.
- Entry suites: `tests/test_teleop_integration_fast.py`,
  `docs/TELEOP_TEST_HARNESS.md`.

Commands (see `docs/TELEOP_TEST_HARNESS.md` for `<wsl-venv-python>` / `<repo>`
placeholders):

- fast (backend only, CI-friendly):
  `wsl -e bash -lc "cd <repo> && PYTHONPATH=src <wsl-venv-python> -m pytest tests/test_teleop_integration_fast.py --import-mode=importlib -p no:cacheprovider -q"`.
- runner fast: `<wsl-venv-python> -m tests.integration.teleop.runner --fast`.
- fast + browser: `.../runner --fast --browser` (or `TELEROBOT_BROWSER_INTEGRATION=1`).
- browser suite native Windows (owns WSL/Node/headless Chrome itself).
- smoke: canonical `full_stack_smoke` scenario.
- soak: runner soak mode with reproduce-seed flags (see harness doc).

## Real production modules exercised

- Real `WebSocketServer`, `SingleController`,
  `build_vr_to_arm_processor` full chain, `build_kinematics` + SO101 URDF,
  `control_bindings` resolution, real `web_ui` page +
  `bindings.js` / `controller-axes.js` / `websocket-manager.js` /
  `websocket-panel.js` / `vr-button.js` in headless Chrome.

## Fake boundaries

- Synthetic XR gamepad/pose (input), `FakeRobotActionSink` (output; never
  serial), logic/wall clocks, orchestration.
- Documented launcher-parity differences: no supervisor/dashboard;
  `cli.py` has no robot-injection seam; `--dummy` still constructs real
  SOFollower.

## Browser integration status

- Headless Chrome 149 + raw CDP (Node built-ins, no npm), SwiftShader.
- 8/8 scenarios.
- Canonical `full_stack_smoke` 20/20 steps.

## Soak results

- 200k frames seed 1337 (PASS).
- 500k frames seed 20260917 (PASS ~56.6 s).
- 500k frames seed 4242 (PASS ~56.2 s).
- Zero violations.
- Fixed harness-model gap: production roll-enables-control + bounded
  convergence; regression `b7_roll_settle_hold`.

## Additional production bugs found by the harness (all fixed, with regressions)

- (a) Tick-path engage phantom frame in `controller-axes.js` (display computed
  before resolver sample -> first enabled frame carried absolute pose,
  ~1.2 m IK wind-up).
- (b) Quest panel `onMappingDoneAction` re-sent applied mappings outside the
  pending protocol, latching the server one-in-flight guard.
- (c) `_syncInteractiveTargets` blind deactivate/reactivate let the 1 Hz
  dataset poll cancel in-progress mapping-row presses.

## Software validation results

- 22/22 Node suites (frozen parity 85 records / 13 scenarios).
- Fast suite: 2 passed / 1 skipped / 15 subtests.
- Full WSL suite: 13 failed / 1258 passed / 56 skipped / 2 errors
  (all pre-existing/known).
- Native focused: 203 passed / 35 skipped.
- Browser: 8/8 + smoke 20/20.
- `git diff --check` clean.
- Golden SHA unchanged: `740D48CA4F59CD7EF899C9D47BDB2636CCF4CF36D56F3674F4B7CFB1CD7181C0`.

## Known pre-existing test failures

- 3x `/tmp windows_path_to_wsl`.
- 8x `ProcessorStepRegistry` order-dependence.
- loop_timing cadence.
- usb `CREATE_NO_WINDOW`.
- release_hygiene WSL-path findings.
- headless_windows_main provenance location sensitivity.

## Remaining hardware-only uncertainties

- Actual Quest tracking.
- Physical gamepad axis polarity (software convention confirmed raw
  axes/up-negative; device polarity untested).
- Servo/bus behavior.
- Physical IK quality.
- Torque/contact.
- Camera pipelines.
- Real headset timing/focus vs headless SwiftShader.
- Browser-level two-client UI not implemented (ownership covered at
  real-socket level).

## Explicit acceptance statement

**B7 has NOT yet received physical acceptance.**

## Tomorrow's physical acceptance checklist (compact)

1. Unloaded stick Y-sign check with a stick-engage Custom map.
2. Clutch identity grip/trigger with gripper exactly neutral.
3. 20x grip press/release with no stuck engage and fresh-press after
   controller loss/reconnect.
4. Standard gripper idle direction (released trigger = close-direction)
   understood.
5. Panel click/drag drill under Standard/Alternative + face/stick-engage
   suppression unloaded.
6. Scheme switch while engaged: immediate stop, no jump, gripper continuity,
   fresh engage.
7. Invalid Custom fallback banner.
8. Grip held through reconnect requires fresh press, no jump.
9. Second-tab ownership rejection/handoff.
10. Alternative digital open/close/both/release.
11. Custom maps: trigger clutch, A/X engage, stick engage, digital
    gripper/roll.
12. Trigger-engage panel-click drill.
13. Arc/scheme persistence across supervisor restart.

## Next sequence

Physical B7 acceptance -> final B7 checkpoint -> visual/UI regression support
in the harness -> B8.

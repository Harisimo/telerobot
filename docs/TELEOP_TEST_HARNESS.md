# Teleop hardwareless test harness

Permanent, reusable, hardware-free integration harness for the Quest
teleoperation path. No hardware, no serial ports, no robot connections.

## Architecture: what is real and what is synthetic

Input boundary: **synthetic Quest**. Fake Gamepad objects, synthetic poses,
and synthetic ray/trigger/grab events shaped exactly like the A-Frame events
the real components emit (`gripdown`/`gripup`, `abuttondown/up`,
`thumbstickmoved`, polled trigger button 0, `raycaster-intersected` +
`triggerchanged` for UI clicks, `grab-start`/`grab-end` for panel drags).
Only the XR hardware is faked.

Everything between is **production**:

- the real production page served from `src/telerobot/web_ui/` (real A-Frame
  scene, all real UI components, the real `bindings.js` resolver, the real
  websocket manager) in headless Chrome;
- a REAL websocket to the REAL backend (`WebSocketServer(use_ssl=False)`:
  ownership, rearm, sequence, runtime-settings accept/ack, calibration
  suspension, reset suppression, stale-action suppression, loss transitions);
- the real `SingleController` including the real `update_runtime_settings`
  effective-mapping transaction and the real `release_teleop_input` /
  `process_vr_observation` paths;
- the real `build_vr_to_arm_processor` (via the controller's own
  `_build_processor` path) + `build_kinematics("so101", ...)`;
- `effective_control_config` resolution for the browser-resolver mirror;
- the B7 scenario pack: Standard / Alternative / Custom-clutch frozen
  behavior, invalid-Custom fallback, mapping transitions, reconnect and
  continuity, two-client ownership, calibration, runtime settings
  apply/reject, gripper-state simulation, real-socket loopback, and the
  seeded randomized long run.

Output boundary: **fake SO-101**. `FakeRobotActionSink` (records every
outbound action; measured joint state; optional immediate-follow; gripper
0..100 position model with clipping/velocity semantics; release/reset/
settings records). Fake: also the `BrowserResolverMirror` of `bindings.js`
(backend pack only), logic clocks (accelerated) or 30 Hz pacing (realtime),
fault injection on the connection send path only.

## What it does NOT test

- actual Quest tracking or hand poses;
- actual WebXR Gamepad axis conventions;
- servo / bus behavior;
- physical IK quality beyond sign/motion conventions;
- torque / contact / physics behavior (the gripper sim is
  direction/velocity only).

## Commands

Placeholders used below (substitute your own machine paths): `<wsl-venv-python>`
is the WSL venv python with the full stack (e.g. `~/telerobot-venv-0.6/bin/python`);
`<repo>` is this checkout in WSL path form (e.g. `/mnt/c/Users/<you>/telerobot-fork`).

WSL python: `<wsl-venv-python>`.
The backend harness runs under WSL and skips cleanly natively (missing
lerobot/torch/placo). The browser suite runs **natively** on Windows
(it owns WSL via `wsl.exe`, Node, and headless Chrome itself).

```bash
# fast suite (CI-friendly, backend only, minutes or less)
wsl -e bash -lc "cd <repo> && PYTHONPATH=src \
  <wsl-venv-python> -m pytest tests/test_teleop_integration_fast.py \
  --import-mode=importlib -p no:cacheprovider -q"

# runner fast mode (backend only; same set, explicit runner)
wsl -e bash -lc "cd <repo> && PYTHONPATH=src \
  <wsl-venv-python> -m tests.integration.teleop.runner --fast"

# runner fast + opt-in browser set (backend first, then the real-browser
# scenarios including full_stack_smoke; skips cleanly without prereqs)
wsl -e bash -lc "cd <repo> && PYTHONPATH=src \
  <wsl-venv-python> -m tests.integration.teleop.runner \
  --fast --browser"
# same via env flag (no --browser needed):
#   TELEROBOT_BROWSER_INTEGRATION=1 .../runner --fast

# browser suite, native Windows (default: all scenarios in registry order)
python tests/integration/teleop/browser_suite.py
python tests/integration/teleop/browser_suite.py --scenario full_stack_smoke
python tests/integration/teleop/browser_suite.py --list
# force SwiftShader software WebGL on the first attempt:
python tests/integration/teleop/browser_suite.py --scenario full_stack_smoke --swiftshader

# fast pytest with the browser set opted in (native; WSL-provided backend):
#   TELEROBOT_BROWSER_INTEGRATION=1 python -m pytest tests/test_teleop_integration_fast.py -q
# single browser scenario through pytest:
#   TELEROBOT_BROWSER_INTEGRATION=1 TELEROBOT_BROWSER_SCENARIO=full_stack_smoke \
#     python -m pytest tests/test_teleop_integration_fast.py -q

# single scenario / list (backend runner)
wsl -e bash -lc "cd <repo> && PYTHONPATH=src \
  <wsl-venv-python> -m tests.integration.teleop.runner \
  --scenario b7_standard --seed 7"
wsl -e bash -lc "cd <repo> && PYTHONPATH=src \
  <wsl-venv-python> -m tests.integration.teleop.runner --list"

# soak (explicit opt-in; stops on first violation; exits nonzero)
wsl -e bash -lc "cd <repo> && PYTHONPATH=src \
  <wsl-venv-python> -m tests.integration.teleop.runner \
  --soak --frames 200000 --seed 1337"

# guard self-tests (prove every tripwire trips; WSL backend python)
wsl -e bash -lc "cd <repo> && PYTHONPATH=src \
  <wsl-venv-python> -c \
  \"from tests.integration.teleop.no_hardware import self_test; \
   import json; print(json.dumps(self_test(), indent=1))\""

# artifact self-test (proves nonzero exit + artifact bundle)
wsl -e bash -lc "cd <repo> && PYTHONPATH=src \
  <wsl-venv-python> -m tests.integration.teleop.runner \
  --scenario b7_standard --inject-violation --artifacts-dir _runtime/teleop_artifacts; echo exit=$?"
```

CI stays on the backend fast path by default: the browser set (including
`full_stack_smoke`) only runs with `--browser` / `TELEROBOT_BROWSER_INTEGRATION=1`,
and every browser entry point skips cleanly (exit 0) when Node, Chrome/Chromium,
or WSL are unavailable.

Deterministic reproduction: `--scenario <name> --seed <n> --frames <m>`
replays the seeded schedule; the accelerated logic clock never sleeps, so
backend reruns are wall-clock independent. Browser reruns use the same seed
for both sides (driver actions + server fault RNG).

## Canonical smoke: `full_stack_smoke`

`full_stack_smoke` is the smoke test for future stages: one named scenario,
registered in the browser scenario pack (`BROWSER_ORDER` /
`BROWSER_SCENARIOS`) and runnable via the documented browser suite command
(`browser_suite.py --scenario full_stack_smoke`), that chains the whole
teleop story in a single backend + page lifetime through the REAL production
page + REAL WebSocket + REAL backend pipeline + fake robot sink, with an
assertion at every step:

1. start hardwareless backend (real controller/pipeline + fake robot sink)
2. fake robot ready (server `ready` log entry)
3. open the production browser page (real assets, synthetic XR only)
4. connect websocket + handshake (through the real UI)
5. synthetic Grip Engage (Standard)
6. synthetic controller translation
7. a real action reaches the fake robot and moves the position path
8. release Grip
9. robot holds (no further position motion)
10. switch to Alternative through the real UI
11. no action produced solely by the switch
12. A/X Close through the synthetic gamepad -> close-direction gripper excursion
13. release -> neutral/hold
14. Trigger-as-Clutch Custom map through the real Controller Mapping nav
15. UI interaction (real panel-button click + real panel grab-drag) while held
16. no motion while the UI interaction is active (clutch suppressed)
17. socket disconnect through the real UI (General tab Disconnect toggle;
    only the click ray is synthetic) while the clutch is held
18. socket reconnect through the real UI while the mapped clutch input is
    still held
19. fresh engagement required (no motion until release+repress; the
    re-engaged path is then proven to move again)
20. clean shutdown of browser/backend with no leaked processes

Page-side steps (3-6, 8, 10, 12-15, 17-19) are asserted in
`browser_driver.mjs` (`scen_full_stack_smoke`, one `result.steps` entry per
step); orchestrator/server-side steps (1, 2, 7, 9, 11, 16, 20) are asserted
in `browser_suite.py` over the server JSONL and process state. The suite
prints a compact per-step `PASS/FAIL` summary (merged, sorted by step number)
and any step failure lands in the failure artifact next to the driver output
and server log. Suite phase windows (`smoke_engaged_move`,
`smoke_released_hold`, `smoke_switch_hold`, `smoke_alt_close`,
`smoke_alt_neutral`, `smoke_ui_suppressed`, `smoke_reconnect_hold`,
`smoke_reengaged_move`) are the server-side evidence for the steps.

## Clutch regression: `browser_custom_matrix` + `browser_clutch_stress`
## + `browser_gripper_precedence` + `browser_mapping_suppression`

6-row row-based Clutch model (the harness asserts this end to end):

- Clutch is a normal action on eligible rows (grip/trigger/faces): cycling
  a row through its compatibility actions includes Clutch, and landing on
  it surgically transfers (previous holder → none, chosen → engage, all
  other keys byte-identical); cycling the holder away yields an invalid
  draft (inline reason, Apply blocked). Exactly one clutch is the only hard
  rule; duplicate holders of any other (analog) action are legal —
  warning-only (amber, Apply stays enabled) and arbitrated deterministically
  at runtime (compat: grip = none/Clutch/Gripper Analog; trigger
  = none/Clutch/Gripper Analog; faces = none/Clutch/Open/Close/Roll L/R;
  axes = none/Gripper Analog/Wrist Roll Analog).
- No `Clutch Input:` selector anywhere (single Clutch representation); the
  holder row reads `<base> — Clutch` (no action suffix).
- 6 binding rows (`grip, trigger, face_primary, face_secondary,
  thumbstick_y, thumbstick_x`), all visible in every draft.
- Nav-only opener, no auto-open: the single `Controller Mapping  >` nav row
  is the only way to open the mapping editor (the old Custom-only Edit
  Mapping row is removed); scheme cycling never auto-opens the editor.
- Visible + disabled rows: the Trigger row (non-analog effective mapping)
  and the Arc/Pivot rows (Natural Arc On) stay visible but greyed/disabled
  and never raycast targets; the mapping nav row stays always visible.
- Concise status/layout: the mapping status/notice lines stay short (the
  suite asserts <= 80 chars); title 0.12 / inputs from 0.02 with dynamic
  notice/status/Apply/Back seats, no overlap, and no mapping row is
  duplicated or clipped.
- Grip probe readout: `window.__telerobotGripProbe.<hand>()` exposes the
  read-only grip-analog snapshot (min/cur/max/changes, logged per change as
  `[telerobot][grip-probe]`); `browser_custom_clutch` captures it after a
  deliberate unbound-grip press and the suite asserts its presence + shape.

Two permanent production-code-driven browser regressions for the physical
clutch failures (the harness previously missed them: no browser scenario
pressed Grip and asserted `enabled:true` + motion under Alternative/Custom,
no scenario drove Custom face/stick clutches, UI suppression was a momentary
pulse, and draft edits were unobserved):

- `browser_custom_matrix` (one backend + page lifetime, 9 Custom maps (MX-A, MX-B, MX-C, MX-D, MX-E, MX-G, MX-J, MX-H, MX-I) each
  built via real row cycling + real Apply, each asserted Custom-effective
  with no fallback and zero `invalid control bindings` backend warnings):
  (a) Grip clutch + A=close/B=open + Thumbstick L/R = Wrist Roll Analog
  (grip press proves `enabled:true` + arm travel; A/B prove gripper
  excursions; stick X drives `joystickX` with correct sign);
  (b) Trigger clutch with the A/B + L/R mappings built FIRST in the same
  draft, then the Grip→Trigger clutch move with the A/B + L/R bindings
  proven byte-identical via page snapshot before/after; trigger 1.0 proves
  `enabled:true` + travel with the packet trigger pinned at 0.5, A/B
  excursions, release disengages;
  (c) clutch move walk Grip→Trigger→A/X→B/Y with EVERY transition
  snapshotted page-side: only the old holder became `none` and the new
  holder became `engage`, all other keys byte-identical (the real-browser
  regression for mappings being cleared); then B/Y engage + move;
  (d) Thumbstick U/D = Gripper Analog under a Grip clutch: stick Y drives
  wire `trigger` (up → open, down → close), neutral 0.5 at rest;
  (e) Thumbstick L/R = Wrist Roll Analog under a Grip clutch: stick X
  drives `joystickX` both directions;
   (f) Grip-clutch analog isolation + grip action cycle: the squeeze
   sweep never leaks onto the wire trigger (pinned 0.5 neutral) and the
   grip row cycles exactly None/Clutch/Gripper Analog (Open/Close absent)
   with no `Clutch Input:` selector (walk discarded via Back, zero backend
   traffic);
  (g) exactly one Clutch: holder-away → invalid draft (inline reason,
  Apply sends zero); repair on another eligible row → exactly one Apply,
  then trigger engage + move (MX-G);
   (g2) analog-conflict rejects: grip+trigger and grip+axis double-Gripper-Analog drafts rejected with inline reason + blocked Apply (zero backend traffic); repair as MX-J (A/X clutch + Grip analog) with exactly one Apply, then face-engage + move;
   (h) MX-H Grip-analog sweep: Trigger clutch + Grip=Gripper Analog sweep 0/0.25/0.5/0.75/1 (malformed 2.5 → 0.5 neutral) with the wire trigger following the sanitized grip per frame, matching the Trigger-analog reference;
   (i) MX-I Trigger-analog reference: Grip clutch + Trigger=Gripper Analog driven with the same values; the H and I wire series match exactly (parity exact for real gamepad inputs (numbers); the mirror additionally coerces numeric strings via float() while the browser resolver treats non-numbers as malformed → neutral — pre-existing, unreachable from hardware, pinned by tests on both sides);
   (j) draft-editing hygiene: the run's ack delta is exactly the 9 Applies
   with zero `invalid control bindings` console/backend warnings.
- `browser_clutch_stress` (resolver-state stress for the controller-axes UI
  gate; ~120 bounded engage/release cycles: 60 Alternative grip + 60 Custom
  trigger): `uiHoldStart`/`uiHoldStream`/`uiHoldEnd` driver primitives keep a
  REAL manager UI interaction genuinely active for ~600ms windows while clutch
  presses stream on the real path. Asserts 100% intended-engage and release
  rates page-side, server-side `enabled:true` + motion on sampled windows
  (including Alternative exemption windows under live UI holds), zero motion
  during genuine Custom suppression windows, and poll-lease drain + working
  re-engage after every trigger release.
- `browser_gripper_precedence` (kept out of the matrix so the matrix
  ack/phase shape stays stable; 4 Custom maps GP-A/B/C/D, ack delta exactly
  4): real-gamepad gripper arbitration precedence end to end — a digital
  gripper press INTERRUPTS analog ownership (rising edge clears the owner):
  (A) Trigger analog 0.25 active under a Grip clutch, digital Open takes
  over at 1.0 while held, release falls to exactly 0.5 neutral hold (no
  resume), deliberate re-move to 0.6 reacquires, back to 0.25 closes;
  (B) Thumbstick U/D analog 0.75 under a Grip clutch, digital Close takes
  over at 0.0, release falls to exactly 0.5 neutral hold (no resume),
  deliberate re-move to 0.25 reacquires, back to 0.75 re-opens;
  (C) Grip analog under a Trigger clutch: 0.75 active, close-drive to 0.0,
  Open takes over at 1.0 from fully closed, release falls to exactly 0.5
  neutral hold (no resume), deliberate re-move to 0.75 reacquires, grip 0.0
  closes (also proves the Grip analog feed end to end: fake button[1]
  value → production `gripAnalogValue` → wire trigger);
  (D) Trigger clutch with Grip + U/D analog holders plus A/X Open and B/Y
  Close: grip 0.25 owns and closes fully, stick 0.75 steals as last mover
  and opens from closed, grip 0.0 steals back and closes fully, digital
  wins while held from closed, release falls to exactly 0.5 neutral hold
  with ownership cancelled, deliberate grip re-move to 0.25 reacquires and
  closes, both digitals hold neutral 0.5, single digital still wins on
  partial release, final release falls to neutral 0.5 and a final
  deliberate grip re-move to 0.0 reacquires and closes. Exact wire values
  page-side per step; open/close directions from the server JSONL
  excursion (same metric as `browser_alternative`) — excursions are
  asserted only for post-re-move drive phases, while the release windows
  use a tail-free steadiness selector so post-window re-moves cannot
  contaminate them. Note: the backend gripper is velocity-driven
  (wire > 0.5 opens, < 0.5 closes, == 0.5 holds), which is why every
  open-excursion is preceded by a full close-drive — a sustained 0.75
  would otherwise saturate the gripper at 100 before the Open press and
  leave zero excursion.
- `browser_mapping_suppression` (mapping-editor suspension, Standard scheme
  throughout A-D so the no-Standard-exemption rule is proven; the Custom
  scheme switch precedes part E exactly like the matrix preamble, then the
  ack delta is exactly the single MS-A Apply): (A) engage → open the editor via the real nav row with
  the clutch held → immediate release, robot holds (`engaged===false`,
  `enabled:false`, trigger 0.5, joystickX 0, no motion frames); (B) Grip +
  Trigger 1.0 + A/X + B/Y + both stick axes held at once while open → zero
  robot control output (wire pins page-side, server-side zero/hold);
  (C) exit via Back with the clutch held → still no motion, release + fresh
  press → motion resumes; (D) same exit discipline via the Control/General/
  Recording tabs (discard loop: zero backend traffic, applied map unchanged,
  no motion until release + fresh press each time); (E) one Custom map
  (MS-A: Grip clutch, Trigger analog, A/X Open): analog 0.75 + digital 1.0
  takeover, then neutral 0.5 while open, resume after exit + fresh press.

Corrected contract (phase b proved the old one wrong): with the trigger as
the clutch, digital gripper actions on OTHER inputs still synthesize — the
single-action-per-input rule already keeps the engage-bound trigger out of
every gripper set, so no pin is needed (`bindings.js sample()` + the
`resolver.py` mirror; fuzz oracle updated to match). With no digital active
the wire still rests at 0.5, and the manager still neutralizes the wire
trigger to 0.5 while a VR-button interaction is held (panel-grab holds
suppress engage without neutralizing). Revert: restore the
`bindings.trigger === 'engage'` → `0.5` first branch in both files and the
two `pin`/`0.5` oracles in `tests/test_b7_resolver_fuzz.js`.

Also covered elsewhere: Alternative A/B/both/neutral + analog roll + unused
trigger (`browser_alternative`, incl. the grip-engage + travel window);
Standard frozen parity (`browser_standard`); scheme-switch engaged release
(`browser_scheme_switch`); reconnect-while-held fresh engage (smoke steps
17-19). Known gap (noted, not covered): the left-hand X/Y face inputs are not
driven directly -- they share the `face_primary`/`face_secondary` binding IDs
with the right-hand A/B inputs the matrix does drive, so the bindings are
proven but the per-hand event routing is not.

## Failure artifacts

On failure a compact artifact directory is written under a gitignored path
(`_runtime/teleop_artifacts/<timestamp>-<scenario>-<seed>/`) and printed:
`artifact.json` (scenario, seed, ownership, effective settings, last input
events / outbound packets / robot commands, exception text incl. the merged
smoke-step table on smoke failures), `exception.txt`, plus -- for browser
scenarios -- the driver output JSON, server JSONL, and both stdout captures
(first attempt and SwiftShader retry where applicable). Fast and soak runs
stop on the first violation.

## B7 visual inspection artifacts

The permanent `b7_visual` browser scenario captures the same real production
`src/telerobot/web_ui/` page used by the functional scenarios. Only XR input
is synthetic; the A-Frame scene, production components, WebSocket, backend,
and settings UI are not replaced. Run it from native Windows (the browser
orchestrator owns the WSL backend):

```powershell
python tests/integration/teleop/browser_suite.py --scenario b7_visual --swiftshader
```

The successful run is retained under
`_runtime/teleop_artifacts/<timestamp>-b7_visual-<seed>/visual/` and contains:

- `visual_manifest.json`: one entry per PNG with scenario/state, viewport,
  mapping/Arc/Pivot state, draft/applied mapping summary, timestamp, semantic
  element geometry, visibility/disabled/interactivity, computed style/color,
  and layout warnings;
- `visual_report.html`: a dependency-free contact sheet/report that opens all
  captured images and exposes each entry's metadata; and
- PNGs for Controls Standard/Alternative/Custom, each Custom clutch row
  state, the analog-axis draft, the long axis-label preset mapping, and
  Natural Arc Off/On.

To review a run, open `visual_report.html` in a browser or open the individual
PNGs from the same directory in an image viewer. The intended agent workflow
is: run the visual scenario, open the report/contact sheet, visually inspect
for duplicate controls, clipping, overlap, spacing, selected/disabled style,
and then use the manifest's DOM/world-position metadata and warnings as
objective supporting evidence. Browser failure artifacts also include
`visual/failure-current.png`, the current layout metadata, and the existing
driver/server/action logs.

The driver fixes the render/audit viewport at 1280x900 (1x), frames the active
production panel, and uses CDP `Page.captureScreenshot` to emit a padded
panel-only close-up at 2x scale. The manifest records both the viewport and the
exact screenshot clip/output dimensions. Capture is reusable from any browser
scenario via the page-side `captureVisual(name, metadata)` helper. The visual sanity pass
checks duplicate visible labels/nav rows, mapping-row world-position overlap,
Apply/Back ordering, Natural Arc's disabled Pivot convention, and records
selected/normal/disabled styles without brittle pixel comparisons. There is
no baseline or pixel-perfect CI gate yet; approved references and tolerant
opt-in diffs can be added later without making renderer differences flaky.

Headless Chrome/SwiftShader is useful for DOM layout, clipping/overlap,
relative positioning, CSS colors, enabled/disabled state, and panel
organization, but it is not proof of exact Quest appearance, stereoscopic
comfort, physical size, headset antialiasing, Quest Browser quirks, ray
comfort, or human ergonomics. A future B8 visualization suite can reuse the
same CDP capture/manifest/report seam and add scenario-specific states or
approved references without changing production UI logic.

## No-hardware guarantee

Every harness entry point wraps itself in `no_hardware.guard()` -- the
backend fast suite (`guarded_stack`), the scenario runner (whole `main`, so
fast + soak + single-scenario are covered), the browser suite (native
orchestrator), and the WSL browser backend (`serve_browser.main` plus the
per-connection `serve_forever` guard). The guard:

- patches `serial.Serial` / `serial.serial_for_url` construction and
  `serial.tools.list_ports.comports` enumeration to raise `NoHardwareError`
  naming the offending call;
- patches the real SO-101 constructors and `connect()` (`SOFollower`,
  `BiSOFollower`, incl. vendored copies already imported) to raise
  `NoHardwareError` naming the class path;
- aborts hardwareless mode loudly when a real robot port is supplied: any
  non-empty value passed to `reject_real_robot_port(port, source=...)`, any
  non-empty `ROBOT_PORT_ENV_VARS` variable (`TELEROBOT_ROBOT_PORT`,
  `TELEROBOT_{RIGHT,LEFT,LEADER,FOLLOWER}_PORT`, `ROBOT_PORT`, `SO101_PORT`,
  `LEADER_PORT`, `FOLLOWER_PORT`) via `ensure_no_real_robot_port()` and on
  `guard()` entry -- so the test path can never silently drop back to
  production hardware;
- fails closed outside the guard: `assert_no_hardware_active()` raises when
  the guard is not engaged, and `TeleopStack` / `run_server` require it.

`no_hardware.self_test()` proves each tripwire trips (serial, serial_for_url,
comports, SOFollower/BiSOFollower `__init__` + `connect`, config-port
rejection, env-port rejection, `guard()` entry abort on an env port,
fail-closed outside the guard) and returns the raised messages; the fast
suite (`b7_no_hardware_selftest` scenario + `test_no_hardware_guard_trips`)
asserts it stays green.

## Adding a scenario

Backend (logic-clock) scenario:

```python
from tests.integration.teleop.scenarios import scenario

@scenario("my_check", fast=True, description="one line")
def my_check(ctx):
    ctx.engage(pos=[0.0, 0.0, 0.0])   # neutral handshake + engage
    out = ctx.pump(ctx.press(), pos=[0.02, 0.0, 0.0])
    ctx.check(out["outcome"] == "dispatched", "must dispatch")
    return {"ok": True}
```

Context primitives: `pump / move_pose / set_settings / socket_loss /
backend_restart / transfer_ownership / wait_frames / engage / neutral /
press / check / assert_hold / assert_moved / fail`. Scenarios are plain
callables in `scenarios_b7.py` (B7 pack) registered by name; `--list`
shows them.

Browser (real-page) scenario:

1. add a `scen_<name>(h, result, opts)` function in `browser_driver.mjs`
   using the page-side helpers (`readState / settle / clickRow / setScheme /
   tapMappingRow / ensureConnected`, the `window.__teleop` synthetic-XR API,
   `phaseSeq` windows, `fail`), register it in `SCENARIOS`;
2. add the name to `BROWSER_ORDER` + `BROWSER_SCENARIOS` in
   `scenarios_browser.py` (description, `expects`, invariant names);
3. add the server-side analysis in `browser_suite.analyze()` (frame/packet
   agreement, motion/hold/direction metrics over the recorded phase
   windows). Keep new page-side code to synthetic-XR shaping only -- never
   duplicate production JS/Python logic; drive the real components through
   their real events.

## Adding an invariant

```python
from tests.integration.teleop import invariants

@invariants.register("my_rule")
def my_rule(*, flag, delta):
    if flag and delta > 0:
        return ["rule broken"]
    return []
```

Each check returns violation strings (empty = pass); the runner reports
the first violation with reproduction data (scenario, seed, frames,
ownership, packets). Keep checks pure and reusable across stages.

## Normal launcher parity

Production launch: `Run_UI.bat` -> `pythonw -m launcher.headless_windows_main`
-> dashboard `https://127.0.0.1:8770` -> dashboard Start -> WSL backend
`python -u -m telerobot.cli [--dummy] --config config.yaml` (see
`launcher/windows_backend_process.py`), with real `load_robot` /
`SOFollower` construction, cameras, and supervisor ownership/shutdown.
Harness launch: separate WSL `serve_browser.py` (real `WebSocketServer` +
`SingleController` + fake robot sink), a local static page server for
`src/telerobot/web_ui/`, and headless Chrome owned by `browser_driver.mjs`.

| Aspect | Production launcher | Harness |
|---|---|---|
| Processes / supervision | `pythonw` supervisor + WSL `telerobot.cli` backend, action-secret handoff, lifecycle identity, ordered shutdown | Native `browser_suite.py` owns WSL `serve_browser.py` + page server + Node/Chrome directly; no supervisor |
| Settings source | `config.yaml` + `runtime_settings.yaml` merged in `cli.py` (`resolve_startup_runtime_settings`, pre/post-connect apply) | Synthetic runtime packets via `server._accept_runtime_settings` + direct `controller.update_runtime_settings` |
| Browser page | Dashboard (`launcher/web_dashboard`) + Quest WebXR page over TLS/cameras | Real `web_ui` page only, served over plain local HTTP with stubbed `/cameras` + `/api/control-terminal` |
| Robot | Real `SOFollower` (even `--dummy` still constructs it via `load_robot`; it only skips `connect()`) | `FakeRobotActionSink` only |
| Ports | Dashboard 8770; teleop websocket per production wiring | Backend fixed at 8080 (the page hardcodes `ws://<host>:8080`); page server on an ephemeral port |

The harness does NOT exercise the dashboard/supervisor launch stack.
`--dummy` has no robot-injection seam: the smallest viable seam would be a
robot-injection point after `load_robot` in `cli.py`. That is intentionally
not implemented, to avoid contaminating production code.

## Production vs test-owned code

`tests/integration/teleop/*` classification:

| File(s) | Class | Notes |
|---|---|---|
| `fake_robot.py`, `synthetic_input.py`, `invariants.py`, `scenarios_b7.py`, `scenarios_browser.py`, `runner.py`, `browser_suite.py`, `browser_driver.mjs`, `no_hardware.py`, artifact writers | Test infrastructure | Fake robot, synthetic input, invariants, scenarios, runner, orchestration, artifacts |
| `resolver.py` | Deliberate mirror | Documented mirror of `bindings.js`; kept until a JS-in-Python / CDP-backed resolver exists; parity covered by `tests/test_b7_bindings_parity.py` |
| `backend_stack.py`, `serve_browser.py` (pump + settings-apply loop) | Deliberate re-sequencing | Re-sequences `cli.py`'s teleop pump / settings-apply with documented SHORTCUTS, because `cli.py` is not factored into an importable step function |
| `position_scales` in `backend_stack.py` | Deliberate duplication | Duplicates the small `cli.py precision_mode_to_runtime_scales` helper |
| apply/ack block in `serve_browser.py` + `backend_stack.py` | Deliberate duplication | The two files duplicate each other's apply/ack block (logic-clock vs wall-clock backends) |

Rule: production modules (`WebSocketServer`, `SingleController`,
`build_vr_to_arm_processor`, `build_kinematics`, `control_bindings`
resolution, the real `web_ui` page and `bindings.js`) are imported and
executed; mirrors are documented and parity-tested; no new copies of
production semantics should be added.

## Environment notes

- Browser runs need the SwiftShader retry under `--disable-gpu` (the suite
  retries once with `--enable-unsafe-swiftshader`; `--swiftshader` forces it
  on the first attempt).
- Port 8080 must be free (the page hardcodes it). WSL teardown can lag;
  retry or probe before re-running.
- Native Windows has no pytest; native skip is proven via `unittest`. The
  WSL venv (`<wsl-venv-python>`) is the full-stack
  interpreter.

## Future seams (documented only, not implemented)

- **B8 visualization**: scenario event/pump logs + artifact bundles are
  JSON-serializable for later replay rendering.
- **IK comparison**: `TeleopStack` exposes `max_arm_delta /
  max_pos_delta / grip_delta` helpers; future checks can log EE targets
  vs achieved joints.
- **Latency timing**: synthetic client timestamps can ride the
  `sequence` field; the runner records per-frame ordering already.
- **Plugin re-hosting**: scenarios are plain callables behind a
  name registry, so a future plugin host can import `SCENARIO_REGISTRY`.
- **HIL takeover**: seam documented as `b7_supervisor_takeover`
  placeholder (fake policy, takeover events, stale-policy suppression,
  return-to-policy) -- not implemented here.

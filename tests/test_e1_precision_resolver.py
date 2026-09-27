"""E1 browser-resolver precision coverage (no hardware).

Runs the production ``src/telerobot/web_ui/js/bindings.js`` under node
(via subprocess, skipped cleanly when node is unavailable -- the same
convention as test_b7_bindings_parity.py) through scripted precision
scenarios and asserts the documented edge/rearm/session semantics:

* default OFF; digital first edge ON; held digital no retrigger;
  release/rearm; second edge OFF;
* trigger-analog threshold crossing toggles exactly once; held analog no
  retrigger; neutral rearm required;
* stick-analog magnitude crossing toggles (direction-agnostic);
* no synthetic toggle on setConfig/preset change; active state preserved
  across mapping changes; held input must read neutral once;
* session-global state shared between two resolver instances;
* forceRelease lifecycle reasons reset to OFF; mapping-editor,
  UI-interaction, and missing-object3d reasons preserve (missing-object3d
  is a pose/engage suspension, not a lifecycle boundary);
* suspension inhibit (setPrecisionInhibited): no toggle/edge/state change
  while set; held-through input rearms on neutral; next crossing toggles once;
* UI-consumed trigger (triggerUiConsumed): released-for-precision-only with a
  trigger-only rearm gate; other precision inputs unaffected; strict === true;
* Standard binds face_primary to precision_toggle; Alternative binds the
  trigger to precision_toggle (edge/rearm) with A/B on roll; Custom accepts
  precision_toggle on digital and analog inputs.
* face_primary is the shared A/X abstraction: right A and left X drive the
  same logical input and toggle the same global mode (see the X-side pin in
  test_e1_precision_mode.py).
"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

BINDINGS_JS = PROJECT_ROOT / "src" / "telerobot" / "web_ui" / "js" / "bindings.js"

RUNNER_CJS = r"""
const fs = require('node:fs');
const [bindingsPath, outPath] = process.argv.slice(2);
console.warn = () => {};
const Bindings = require(bindingsPath);
const results = {};
function check(name, cond, extra) {
  results[name] = { pass: cond === true, extra: extra === undefined ? null : extra };
}
function neutral() {
  return { grip: false, gripAnalog: 0, trigger: 0, buttonA: false,
           buttonB: false, joystickX: 0, joystickY: 0 };
}
function stdResolver() {
  const r = Bindings.createResolver();
  r.setConfig({ scheme: 'Standard' });
  return r;
}

// --- Standard preset shape ---
const std = Bindings.standardBindings();
check('standard_face_primary_is_precision', std.face_primary === 'precision_toggle', std);
const alt = Bindings.alternativeBindings();
check('alternative_trigger_is_precision',
  alt.trigger === 'precision_toggle' && alt.grip === 'engage', alt);
check('alternative_bindings', alt.face_primary === 'wrist_roll_right'
  && alt.face_secondary === 'wrist_roll_left'
  && alt.thumbstick_y === 'gripper_analog' && alt.thumbstick_x === 'none', alt);
check('precision_compatible_everywhere',
  Bindings.INPUT_IDS.every((id) => Bindings.isCompatible(id, 'precision_toggle')),
  Bindings.COMPATIBILITY);

// --- default OFF; digital edge; hold; rearm; second edge ---
Bindings._resetPrecisionForTests();
{
  const r = stdResolver();
  check('default_off', r.sample(neutral()).precision === false
    && Bindings.isPrecisionActive() === false);
  const first = r.sample(Object.assign(neutral(), { buttonA: true }));
  check('digital_first_edge_on', first.precisionToggled === true
    && first.precision === true && Bindings.isPrecisionActive() === true);
  const held = r.sample(Object.assign(neutral(), { buttonA: true }));
  check('held_digital_no_retrigger', held.precisionToggled === false
    && held.precision === true);
  const released = r.sample(neutral());
  check('release_keeps_state', released.precisionToggled === false
    && released.precision === true);
  const second = r.sample(Object.assign(neutral(), { buttonA: true }));
  check('second_edge_off', second.precisionToggled === true
    && second.precision === false && Bindings.isPrecisionActive() === false);
}

// --- analog trigger: cross once, hold, band, rearm ---
Bindings._resetPrecisionForTests();
{
  const bindings = { grip: 'engage', trigger: 'precision_toggle',
    face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none' };
  const r = Bindings.createResolver();
  r.setConfig({ scheme: 'Custom', bindings: bindings });
  r.sample(neutral());
  const cross = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  const hold = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  const band = r.sample(Object.assign(neutral(), { trigger: 0.5 }));
  const activeAfterBand = Bindings.isPrecisionActive();
  const release = r.sample(Object.assign(neutral(), { trigger: 0.3 }));
  const recross = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  check('trigger_cross_once', cross.precisionToggled === true && cross.precision === true,
    { cross: cross.precisionToggled, hold: hold.precisionToggled,
      band: band.precisionToggled, release: release.precisionToggled,
      recross: recross.precisionToggled });
  check('trigger_hold_band_no_retrigger',
    hold.precisionToggled === false && band.precisionToggled === false
    && release.precisionToggled === false && activeAfterBand === true);
  check('trigger_rearm_retoggles',
    recross.precisionToggled === true && recross.precision === false);
}

// --- E1.1 Alternative: trigger toggles precision, never engages, gripper
// synthesis untouched (stick-Y holder), A/B roll preserved ---
Bindings._resetPrecisionForTests();
{
  const r = Bindings.createResolver();
  r.setConfig({ scheme: 'Alternative' });
  r.sample(neutral());
  const on = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  const held = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  r.sample(neutral());
  const off = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  check('alternative_trigger_toggles',
    on.precisionToggled === true && on.precision === true
    && held.precisionToggled === false
    && off.precisionToggled === true && off.precision === false);
  check('alternative_trigger_never_engages',
    on.enabled === false && held.enabled === false && off.enabled === false);
  check('alternative_trigger_leaves_gripper_synthesis',
    on.trigger === 0.5 && held.trigger === 0.5);
  r.sample(neutral());
  const rollA = r.sample(Object.assign(neutral(), { buttonA: true }));
  const rollB = r.sample(Object.assign(neutral(), { buttonB: true }));
  check('alternative_faces_still_roll',
    rollA.joystickX === 1.0 && rollB.joystickX === -1.0);
}

// --- E1.3 suspension inhibit: no toggle/edge/state change while set; an
// input held through the suspension cannot toggle until it reads neutral
// once after resume; the next crossing toggles exactly once ---
Bindings._resetPrecisionForTests();
{
  const r = Bindings.createResolver();
  r.setConfig({ scheme: 'Alternative' });
  r.sample(neutral());
  r.setPrecisionInhibited(true);
  const crossed = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  const held = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  r.sample(neutral());
  const recross = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  check('inhibit_no_toggle_no_edge',
    crossed.precisionToggled === false && crossed.precision === false
    && held.precisionToggled === false && held.precision === false
    && recross.precisionToggled === false && recross.precision === false
    && Bindings.isPrecisionActive() === false);
  r.setPrecisionInhibited(false);
  const stillHeld = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  const released = r.sample(neutral());
  const retoggle = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  check('inhibit_resume_held_no_toggle',
    stillHeld.precisionToggled === false && stillHeld.precision === false);
  check('inhibit_release_repress_single_toggle',
    released.precisionToggled === false
    && retoggle.precisionToggled === true && retoggle.precision === true
    && Bindings.isPrecisionActive() === true);
}

// --- E1.5 UI-consumed trigger: counts as released for precision only
// (per-input rearm latch); other precision-bound inputs toggle normally
// while it is consumed; held-through never edges; neutral rearms; the next
// deliberate press toggles exactly once ---
Bindings._resetPrecisionForTests();
{
  const bindings = { grip: 'engage', trigger: 'precision_toggle',
    face_primary: 'precision_toggle', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none' };
  const r = Bindings.createResolver();
  r.setConfig({ scheme: 'Custom', bindings: bindings });
  r.sample(neutral());
  const consumed = r.sample(Object.assign(neutral(), { trigger: 0.7, triggerUiConsumed: true }));
  const consumedHeld = r.sample(Object.assign(neutral(), { trigger: 0.7, triggerUiConsumed: true }));
  check('consumed_trigger_no_toggle_no_edge',
    consumed.precisionToggled === false && consumed.precision === false
    && consumedHeld.precisionToggled === false && consumedHeld.precision === false
    && Bindings.isPrecisionActive() === false);
  const faceEdge = r.sample(Object.assign(neutral(), { buttonA: true, trigger: 0.7, triggerUiConsumed: true }));
  check('other_input_toggles_while_consumed',
    faceEdge.precisionToggled === true && faceEdge.precision === true
    && Bindings.isPrecisionActive() === true);
  const heldAfter = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  check('held_after_consume_end_no_edge',
    heldAfter.precisionToggled === false && heldAfter.precision === true);
  r.sample(neutral());
  const fresh = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  check('consume_release_rearm_fresh_single_toggle',
    fresh.precisionToggled === true && fresh.precision === false
    && Bindings.isPrecisionActive() === false);
}

// --- E1.5 consume flag is strict: only === true consumes (absent and
// non-true values behave unconsumed) ---
Bindings._resetPrecisionForTests();
{
  const r = Bindings.createResolver();
  r.setConfig({ scheme: 'Alternative' });
  r.sample(neutral());
  const loose = r.sample(Object.assign(neutral(), { trigger: 0.7, triggerUiConsumed: 1 }));
  check('non_true_consume_flag_acts_unconsumed',
    loose.precisionToggled === true && loose.precision === true);
}

// --- E1.3 missing-object3d keeps Precision (pose/engage suspension, not a
// lifecycle boundary): level preserved, neutral/rearm required, no synthetic
// toggle ---
Bindings._resetPrecisionForTests();
{
  const r = stdResolver();
  r.sample(neutral());
  r.sample(Object.assign(neutral(), { buttonA: true }));
  r.forceRelease('missing-object3d');
  const keptMissing = Bindings.isPrecisionActive() === true;
  const held = r.sample(Object.assign(neutral(), { buttonA: true }));
  r.sample(neutral());
  const retoggle = r.sample(Object.assign(neutral(), { buttonA: true }));
  check('missing_object3d_keeps_on', keptMissing === true);
  check('missing_object3d_requires_neutral',
    held.precisionToggled === false && held.precision === true
    && retoggle.precisionToggled === true && retoggle.precision === false);
}

// --- stick magnitude, direction agnostic ---
Bindings._resetPrecisionForTests();
{
  const bindings = { grip: 'engage', trigger: 'none',
    face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'precision_toggle' };
  const r = Bindings.createResolver();
  r.setConfig({ scheme: 'Custom', bindings: bindings });
  r.sample(neutral());
  const pos = r.sample(Object.assign(neutral(), { joystickX: 0.7 }));
  r.sample(neutral());
  const neg = r.sample(Object.assign(neutral(), { joystickX: -0.7 }));
  check('stick_magnitude_direction_agnostic',
    pos.precisionToggled === true && neg.precisionToggled === true
    && Bindings.isPrecisionActive() === false, { pos: pos.precision, neg: neg.precision });
}

// --- no synthetic toggle on mapping change; state preserved; rearm ---
Bindings._resetPrecisionForTests();
{
  const r = stdResolver();
  r.sample(neutral());
  r.sample(Object.assign(neutral(), { buttonA: true }));
  const changed = r.setConfig({ scheme: 'Alternative' });
  const held = r.sample(Object.assign(neutral(), { buttonA: true }));
  r.setConfig({ scheme: 'Standard' });
  const stillHeld = r.sample(Object.assign(neutral(), { buttonA: true }));
  const rearmed = r.sample(neutral());
  const retoggle = r.sample(Object.assign(neutral(), { buttonA: true }));
  check('mapping_change_no_synthetic_toggle',
    changed.changed === true && held.precisionToggled === false
    && stillHeld.precisionToggled === false
    && rearmed.precisionToggled === false
    && held.precision === true && stillHeld.precision === true,
    { held: held.precisionToggled, stillHeld: stillHeld.precisionToggled });
  check('neutral_rearm_then_retoggle',
    retoggle.precisionToggled === true && retoggle.precision === false);
}

// --- session-global sharing between two resolvers ---
Bindings._resetPrecisionForTests();
{
  const left = stdResolver();
  const right = stdResolver();
  left.sample(neutral());
  right.sample(neutral());
  left.sample(Object.assign(neutral(), { buttonA: true }));
  const observed = right.sample(neutral());
  check('shared_between_resolvers',
    Bindings.isPrecisionActive() === true && observed.precision === true
    && observed.precisionToggled === false);
}

// --- simultaneous two-hand edges toggle twice (documented: no shared
// frame clock, each edge toggles unconditionally, last sample wins) ---
Bindings._resetPrecisionForTests();
{
  const left = stdResolver();
  const right = stdResolver();
  left.sample(neutral());
  right.sample(neutral());
  const first = left.sample(Object.assign(neutral(), { buttonA: true }));
  const second = right.sample(Object.assign(neutral(), { buttonA: true }));
  check('simultaneous_edges_toggle_twice_net_off',
    first.precisionToggled === true && second.precisionToggled === true
    && Bindings.isPrecisionActive() === false,
    { first: first.precision, second: second.precision });
}

// --- malformed precision inputs fail neutral and cannot toggle ---
Bindings._resetPrecisionForTests();
{
  const bindings = { grip: 'engage', trigger: 'precision_toggle',
    face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'precision_toggle' };
  const r = Bindings.createResolver();
  r.setConfig({ scheme: 'Custom', bindings: bindings });
  r.sample(neutral());
  const nanTrigger = r.sample(Object.assign(neutral(), { trigger: NaN }));
  const badStick = r.sample(Object.assign(neutral(), { joystickX: 2.5 }));
  const negStick = r.sample(Object.assign(neutral(), { joystickX: -100 }));
  check('malformed_precision_fails_neutral',
    nanTrigger.precisionToggled === false && nanTrigger.precision === false
    && badStick.precisionToggled === false && negStick.precisionToggled === false
    && Bindings.isPrecisionActive() === false);
  const cross = r.sample(Object.assign(neutral(), { trigger: 0.7 }));
  check('valid_cross_after_malformed_toggles_once',
    cross.precisionToggled === true && cross.precision === true);
}

// --- forceRelease reasons ---
Bindings._resetPrecisionForTests();
{
  const r = stdResolver();
  r.sample(neutral());
  r.sample(Object.assign(neutral(), { buttonA: true }));
  r.forceRelease('mapping-editor-open');
  const keptEditor = Bindings.isPrecisionActive() === true;
  r.forceRelease('ui-button-interaction');
  const keptUi = Bindings.isPrecisionActive() === true;
  r.forceRelease('connection:closed');
  const clearedConn = Bindings.isPrecisionActive() === false;
  r.sample(neutral());
  r.sample(Object.assign(neutral(), { buttonA: true }));
  r.forceRelease('controller-disconnected');
  const clearedDisc = Bindings.isPrecisionActive() === false;
  check('force_release_reasons', keptEditor && keptUi && clearedConn && clearedDisc,
    { keptEditor, keptUi, clearedConn, clearedDisc });
}

// --- Custom validation accepts precision on digital + analog ---
{
  const bindings = { grip: 'engage', trigger: 'precision_toggle',
    face_primary: 'precision_toggle', face_secondary: 'none',
    thumbstick_y: 'precision_toggle', thumbstick_x: 'wrist_roll_analog' };
  const validated = Bindings.validateBindings(bindings);
  const resolved = Bindings.resolveEffectiveConfig('Custom', bindings);
  check('custom_precision_valid', validated.valid === true
    && resolved.fallback === false && resolved.scheme === 'Custom',
    validated.errors);
}

fs.writeFileSync(outPath, JSON.stringify(results));
console.log('E1-PRECISION-RESOLVER PASS checks=' + Object.keys(results).length);
"""


def _run_node_scenarios():
    if shutil.which("node") is None:
        return None
    with tempfile.TemporaryDirectory(prefix="e1_precision_") as tmpdir:
        runner = Path(tmpdir) / "runner.cjs"
        output = Path(tmpdir) / "results.json"
        runner.write_text(RUNNER_CJS, encoding="utf-8")
        completed = subprocess.run(
            ["node", str(runner), str(BINDINGS_JS), str(output)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if completed.returncode != 0:
            raise AssertionError(
                "precision resolver node harness failed:\n"
                f"stdout: {completed.stdout}\nstderr: {completed.stderr}"
            )
        return json.loads(output.read_text(encoding="utf-8"))


class PrecisionResolverJsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = _run_node_scenarios()
        if cls.results is None:
            raise unittest.SkipTest("node unavailable; JS resolver checks skipped")

    def test_js_precision_scenarios(self):
        failed = {
            name: entry
            for name, entry in self.results.items()
            if not entry.get("pass")
        }
        self.assertEqual(
            len(self.results), 35, f"harness check count changed: {self.results}"
        )
        self.assertEqual(failed, {}, f"JS precision checks failed: {failed}")


if __name__ == "__main__":
    unittest.main()

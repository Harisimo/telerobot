"""Shared Movement Clamps dropdown and its layout (revision contract).

The Teleoperation Controls clamp controls became ONE shared
``select#teleop-movement-clamps`` labeled ``Movement Clamps``. The canonical
mode order is the server-provided snapshot option list
(``options.joint_movement_clamp`` / ``options.end_effector_movement_clamp``),
cached on ``state.teleopOptions`` — no dashboard-side enum. Each selection
writes the SAME mode token to BOTH backend fields
(``joint_movement_clamp`` and ``end_effector_movement_clamp``) through the
unchanged ``POST /api/v1/teleop/settings`` save path with identical payload
keys and the same cm/mm custom conversion, exactly once per change.

A legacy snapshot whose joint/EE fields disagree renders a transient
``Mixed`` ``<option>`` (display-only, selected while the pair disagrees,
never written back); picking any canonical mode writes that token to BOTH
backend fields and drops the transient option. ``Mixed`` never appears in
any POST body.

Node harnesses drive the REAL dashboard JS (``app.js`` select-change path,
``dashboard_view.js`` snapshot render) with a minimal DOM, following the
``test_gh_diagnostic_capture_ui.py`` pattern. Static assertions pin the
markup/stylesheet/payload contracts. No new framework.

Operator-list mapping (clamp half):
  1.  Exactly ONE clamp mode select in markup; no separate joint/EE ids.
  2.  Canonical order (each change posts the same token to BOTH fields).
  3.  No new backend field/API (payload key set unchanged).
  4.  Custom reveals BOTH custom rows; any preset hides both.
  5.  Both custom rows usable together (values post with own keys).
  6.  Joint custom preserved across Custom->preset->Custom (deg passthrough).
  7.  EE custom preserved across Custom->preset->Custom (mm->cm /10).
  8.  Ranges/attrs unchanged (0.1-100 deg / 1-1000 mm).
  9.  Live update unchanged (running posts; pending/disconnect disable;
      clamp is not restart-gated).
  10. Mismatched snapshot renders the transient Mixed option with ZERO
      writes; selecting a canonical mode posts both fields equally.
  11. Both-missing defaults to Medium; one-missing uses the present mode.
  12. Structural no-overlap contract at normal and narrow widths (full-width
      rows, flex-wrap, min-width:0/max-width:100%, no absolute/fixed-offset/
      hidden/truncation) + a DOM harness showing both custom rows
      simultaneously filled/usable with long labels.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "launcher" / "web_dashboard"

ORDER = ["Off", "Low", "Medium", "High", "Custom"]

EXPECTED_PAYLOAD_KEYS = {
    "workspace_scale",
    "gripper_trigger_mode",
    "motion_smoothing",
    "gripper_speed_mode",
    "wrist_roll_speed_mode",
    "natural_wrist_arc",
    "joint_movement_clamp",
    "joint_movement_clamp_custom_deg",
    "end_effector_movement_clamp",
    "end_effector_movement_clamp_custom_cm",
    "teleop_frequency",
    "control_scheme",
    "control_bindings",
}

SHARED_SELECT_ID = "teleop-movement-clamps"

# Separate per-clamp element ids from the pre-revision dashboard. None of
# these may appear anywhere in the dashboard bundle anymore.
RETIRED_CLAMP_IDS = (
    "teleop-joint-movement-clamp",
    "teleop-end-effector-movement-clamp",
)

# Cycle-button era identifiers. The dropdown revision removed the shared
# mode button, the scheme cycle button, and every "[ X ]" bracket label for
# these controls; none may remain anywhere in the dashboard bundle.
RETIRED_CYCLE_IDS = (
    "teleop-control-scheme-cycle",
    "clamp-cycle-button",
    "cycleSharedClamp",
    "cycleControlScheme",
    "renderSharedClampButton",
    "clampModeOf",
    "dataset.clampOptions",
)

DASHBOARD_FILES = (
    "index.html",
    "app.js",
    "dashboard_view.js",
    "dashboard_core.js",
    "edit_guard.js",
    "styles.css",
)


def _node() -> str | None:
    return shutil.which("node")


def _run_harness(harness: str, pass_marker: str, prefix: str) -> str:
    if _node() is None:
        raise unittest.SkipTest("node is not available")
    with tempfile.TemporaryDirectory(prefix=prefix) as raw:
        directory = Path(raw)
        for name in ("dashboard_core.js", "dashboard_view.js", "edit_guard.js", "app.js"):
            (directory / name).write_text(
                (DASHBOARD / name).read_text(encoding="utf-8"),
                encoding="utf-8",
            )
        (directory / "harness.mjs").write_text(harness, encoding="utf-8")
        (directory / "package.json").write_text(
            '{"type": "module"}', encoding="utf-8"
        )
        completed = subprocess.run(
            [_node(), "harness.mjs"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=90,
        )
    assert completed.returncode == 0, (
        f"harness failed:\n{completed.stdout}\n{completed.stderr}"
    )
    assert pass_marker in completed.stdout, (
        f"pass marker missing:\n{completed.stdout}\n{completed.stderr}"
    )
    return completed.stdout


SELECT_PRELUDE = r'''
// Minimal DOM driving the REAL app.js shared-clamp select path: changing the
// single Movement Clamps select writes the same server-provided mode to BOTH
// backend fields through the shared teleop auto-save POST. Snapshot/log
// polls stay offline (fetch rejects GETs); only command POSTs succeed.
const ORDER = ["Off", "Low", "Medium", "High", "Custom"];
const SCHEME_ORDER = ["Standard", "Alternative", "Custom"];
const STANDARD_BINDINGS = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
const posts = [];
const registry = new Map();
const documentListeners = new Map();
const teleopPanel = { contains: (target) => typeof target?.id === "string" && target.id.startsWith("teleop-") };
class FakeOption {
  constructor(value, text) {
    this.tagName = "OPTION";
    this.value = String(value);
    this.textContent = String(text);
    this._select = null;
  }
  remove() {
    if (this._select) {
      this._select.options = this._select.options.filter((item) => item !== this);
    }
  }
}
class FakeElement {
  constructor(id, tag = "DIV", type = "") {
    this.id = id; this.tagName = tag; this.type = type;
    this._value = ""; this.checked = false; this.disabled = false; this.hidden = false;
    this.textContent = ""; this.dataset = {}; this.options = []; this.listeners = {};
    this.classList = { toggle() {}, add() {}, remove() {} };
    // Strict <select> semantics: assigning a value with no matching <option>
    // drops the selection to "" (mirrors a real browser and edit_guard).
    Object.defineProperty(this, "value", {
      get: () => this._value,
      set: (next) => {
        const text = next === undefined || next === null ? "" : String(next);
        if (text !== "" && this.tagName === "SELECT" && this.options.length
            && !this.options.some((option) => String(option.value) === text)) {
          this._value = "";
          return;
        }
        this._value = text;
      },
      configurable: true,
    });
  }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  dispatchEvent(event) {
    for (const fn of documentListeners.get(event.type) ?? []) fn.call(document, event);
    for (const fn of this.listeners[event.type] ?? []) fn.call(this, event);
    return true;
  }
  matches(selector) { return selector.split(",").map((item) => item.trim()).includes(this.tagName.toLowerCase()) || selector.includes(this.tagName.toLowerCase()); }
  setAttribute() {} removeAttribute() {} closest() { return null; }
  replaceChildren() { this.options = []; }
  append(...children) {
    for (const child of children) {
      if (child && child.tagName === "OPTION") { child._select = this; this.options.push(child); }
    }
  }
  remove() {} click() {}
}
function byIdStub(id) { if (!registry.has(id)) registry.set(id, new FakeElement(id)); return registry.get(id); }
globalThis.document = {
  getElementById: byIdStub,
  addEventListener(type, fn) { (documentListeners.get(type) ?? documentListeners.set(type, []).get(type)).push(fn); },
  createElement: (tag) => (String(tag).toUpperCase() === "OPTION" ? new FakeOption("", "") : new FakeElement("")),
  createTextNode: (t) => ({ textContent: t }),
  querySelector: (selector) => selector === "#control-panel > details.panel" ? teleopPanel : null,
  querySelectorAll: () => [],
  body: new FakeElement("body"), title: "",
};
globalThis.window = { addEventListener() {}, confirm: () => true, open: () => null, clearTimeout: () => {}, setTimeout: () => 0 };
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET").toUpperCase() === "POST") {
    posts.push({ url: String(url), body: String(options.body ?? "") });
    return { ok: true, status: 200, json: async () => ({}) };
  }
  throw new Error("poll unavailable");
};
function seedSelect(id, value, values) {
  const el = byIdStub(id); el.tagName = "SELECT"; el.type = "select-one";
  el.replaceChildren();
  for (const item of values) el.append(new FakeOption(item, item));
  el.value = value;
}
function seedNumber(id, value) { const el = byIdStub(id); el.tagName = "INPUT"; el.type = "number"; el.value = value; }
seedSelect("teleop-workspace-scale", "1:1 (Normal)", ["1:1 (Normal)", "2:1 (Wide)"]);
seedSelect("teleop-gripper-trigger", "Press Trigger to Open", ["Press Trigger to Open"]);
seedSelect("teleop-motion-smoothing", "Balanced", ["Balanced", "Responsive"]);
seedSelect("teleop-gripper-speed", "Normal", ["Normal"]);
seedSelect("teleop-wrist-roll-speed", "Normal", ["Normal"]);
seedSelect("teleop-natural-wrist-arc", "Off", ["Off", "On"]);
seedSelect("teleop-movement-clamps", "Off", ORDER);
byIdStub("teleop-joint-custom-row").hidden = true;
seedNumber("teleop-joint-custom-deg", "10");
byIdStub("teleop-ee-custom-row").hidden = true;
seedNumber("teleop-end-effector-custom-cm", "100");
seedNumber("teleop-frequency", "30");
seedSelect("teleop-control-scheme", "Standard", SCHEME_ORDER);
await import("./app.js");
const core = await import("./dashboard_core.js");
// The import-time refresh() fails its poll asynchronously and disables
// controls; let it settle first, then restore the enabled baseline.
for (let turn = 0; turn < 25; turn += 1) await Promise.resolve();
core.state.serverStatus = "idle";
core.state.revision = 1;
core.state.teleopOptions = {
  joint_movement_clamp: [...ORDER],
  end_effector_movement_clamp: [...ORDER],
  control_scheme: [...SCHEME_ORDER],
  control_scheme_presets: { Standard: { ...STANDARD_BINDINGS } },
};
core.state.appliedMapping = { scheme: "Standard", bindings: { ...STANDARD_BINDINGS } };
core.state.mappingDraftActive = false;
core.state.lastClampModes = undefined;
core.state.lastTeleopSettings = undefined;
for (const el of registry.values()) el.disabled = false;
const fail = (msg) => { console.log(`CLAMP-SELECT FAIL ${msg}`); process.exit(1); };
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const settingPosts = () => posts.filter((post) => post.url === "/api/v1/teleop/settings");
async function sendChange(id, value) {
  const before = settingPosts().length;
  const control = byIdStub(id);
  // A save parks its controls disabled until the next snapshot render
  // re-enables them; the offline harness has no poll, so restore the
  // enabled state the live dashboard would be in before each user change.
  for (const node of registry.values()) node.disabled = false;
  control.value = value;
  if (control.value !== String(value)) fail(`${id}=${value} is not an offered option`);
  control.dispatchEvent({ type: "change", target: control, isTrusted: true });
  await sleep(150);
  const fresh = settingPosts().slice(before);
  if (fresh.length !== 1) fail(`${id}=${value} expected exactly 1 settings POST, saw ${fresh.length}`);
  return JSON.parse(fresh[0].body).payload;
}
const valueOfShared = () => byIdStub("teleop-movement-clamps").value;
__BODY__
'''

VIEW_PRELUDE = r'''
// Minimal DOM driving the REAL dashboard_view.js snapshot render for the
// shared Movement Clamps select: mode order, transient Mixed option,
// custom-row visibility, and disabled/pending gating. The render path never
// writes: any fetch call fails the harness.
let fetchCalls = 0;
globalThis.fetch = async () => { fetchCalls += 1; throw new Error("render must not fetch"); };
const registry = new Map();
class El {
  constructor(id, tag = "DIV", type = "") {
    this.id = id; this.tagName = tag; this.type = type; this.value = "";
    this.checked = false; this.disabled = false; this.hidden = false;
    this.textContent = ""; this.dataset = {}; this.options = [];
    this.classList = { toggle() {}, add() {}, remove() {} };
  }
  replaceChildren(...children) { this.options = []; this.children = []; for (const child of children) this.append(child); }
  append(...children) { for (const child of children) { (this.children ??= []).push(child); if (child.tagName === "OPTION") { child._select = this; this.options.push(child); } } }
}
function removeOption(option) {
  for (const el of registry.values()) {
    const index = el.options.indexOf(option);
    if (index !== -1) el.options.splice(index, 1);
  }
}
const byId = (id) => { if (!registry.has(id)) registry.set(id, new El(id)); return registry.get(id); };
globalThis.document = {
  getElementById: byId,
  createElement: (tag) => {
    const el = new El("", String(tag).toUpperCase());
    if (el.tagName === "OPTION") el.remove = () => removeOption(el);
    return el;
  },
  querySelectorAll: () => [],
};
globalThis.window = {};
const core = await import("./dashboard_core.js");
const view = await import("./dashboard_view.js");
const { state } = core;
const { renderTeleop } = view;
const fail = (msg) => { console.log(`CLAMP-VIEW FAIL ${msg}`); process.exit(1); };
const check = (name, cond, detail = "") => { if (!cond) fail(`${name} ${detail}`); };
for (const id of ["teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed", "teleop-wrist-roll-speed", "teleop-natural-wrist-arc", "teleop-control-scheme"]) { const el = byId(id); el.tagName = "SELECT"; el.type = "select-one"; }
{ const el = byId("teleop-movement-clamps"); el.tagName = "SELECT"; el.type = "select-one"; }
for (const id of ["teleop-binding-grip", "teleop-binding-trigger", "teleop-binding-face_primary", "teleop-binding-face_secondary", "teleop-binding-thumbstick_y", "teleop-binding-thumbstick_x"]) { const el = byId(id); el.tagName = "SELECT"; el.type = "select-one"; }
for (const id of ["teleop-binding-grip-label", "teleop-binding-trigger-label", "teleop-binding-face_primary-label", "teleop-binding-face_secondary-label", "teleop-binding-thumbstick_y-label", "teleop-binding-thumbstick_x-label"]) byId(id);
for (const id of ["teleop-joint-custom-deg", "teleop-end-effector-custom-cm", "teleop-frequency"]) { const el = byId(id); el.tagName = "INPUT"; el.type = "number"; }
for (const id of ["teleop-joint-custom-row", "teleop-ee-custom-row", "teleop-status", "teleop-controls-main", "teleop-mapping-subpage", "teleop-control-bindings", "teleop-mapping-notice", "teleop-control-mapping-status", "teleop-mapping-summary", "teleop-mapping-open", "teleop-mapping-back", "teleop-mapping-apply", "teleop-gripper-trigger-row", "teleop-gripper-speed-row", "teleop-wrist-roll-speed-row"]) byId(id);
const OPTIONS = {
  workspace_scale: ["1:1 (Normal)"], gripper_trigger_mode: ["Press Trigger to Open"],
  motion_smoothing: ["Balanced"], gripper_speed_mode: ["Normal"], wrist_roll_speed_mode: ["Normal"],
  natural_wrist_arc: ["Off", "On"],
  joint_movement_clamp: ["Off", "Low", "Medium", "High", "Custom"],
  end_effector_movement_clamp: ["Off", "Low", "Medium", "High", "Custom"],
  control_scheme: ["Standard", "Alternative", "Custom"],
  control_scheme_labels: { Standard: "Standard", Alternative: "Alternative", Custom: "Custom" },
  control_binding_inputs: ["grip", "trigger", "face_primary", "face_secondary", "thumbstick_y", "thumbstick_x"],
  control_binding_input_labels: { grip: "Grip", trigger: "Trigger", face_primary: "A / X", face_secondary: "B / Y", thumbstick_y: "Thumbstick Up / Down", thumbstick_x: "Thumbstick Left / Right" },
  control_binding_actions: ["none", "engage", "gripper_analog", "gripper_open", "gripper_close", "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right"],
  control_action_labels: { none: "None (no action)", engage: "Clutch" },
  control_binding_compatibility: {
    grip: ["none", "engage", "gripper_analog"],
    trigger: ["none", "engage", "gripper_analog"],
    face_primary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    face_secondary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    thumbstick_y: ["none", "gripper_analog", "wrist_roll_analog"],
    thumbstick_x: ["none", "gripper_analog", "wrist_roll_analog"],
  },
  control_scheme_presets: {
    Standard: { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" },
    Alternative: { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" },
  },
};
const STANDARD_BINDINGS = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
const baseSettings = () => ({
  workspace_scale: "1:1 (Normal)", gripper_trigger_mode: "Press Trigger to Open",
  motion_smoothing: "Balanced", gripper_speed_mode: "Normal", wrist_roll_speed_mode: "Normal",
  natural_wrist_arc: "Off", joint_movement_clamp: "Medium", joint_movement_clamp_custom_deg: 10,
  end_effector_movement_clamp: "Medium", end_effector_movement_clamp_custom_cm: 10, teleop_frequency: 30,
  control_scheme: "Standard", control_bindings: { ...STANDARD_BINDINGS },
  effective_control_bindings: { ...STANDARD_BINDINGS },
  control_bindings_valid: true, control_bindings_errors: [],
});
state.serverStatus = "idle";
state.teleopPending = false;
state.capabilities = null;
state.mappingDraftActive = false;
state.revision = 1;
__BODY__
'''


class SharedMarkupTests(unittest.TestCase):
    """Operator items 1, 3 (static half), 8, 12 (stylesheet half)."""

    def test_exactly_one_shared_select_and_no_separate_ids(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertEqual(html.count('id="teleop-movement-clamps"'), 1)
        self.assertIn('<select id="teleop-movement-clamps"', html)
        self.assertIn("Movement Clamps:", html)
        for retired in RETIRED_CLAMP_IDS:
            self.assertNotIn(f'id="{retired}"', html)
        for name in DASHBOARD_FILES:
            source = (DASHBOARD / name).read_text(encoding="utf-8")
            for retired in RETIRED_CLAMP_IDS:
                self.assertNotIn(retired, source, f"{name} still references {retired}")

    def test_no_cycle_buttons_or_bracket_labels_remain(self):
        for name in DASHBOARD_FILES:
            source = (DASHBOARD / name).read_text(encoding="utf-8")
            for retired in RETIRED_CYCLE_IDS:
                self.assertNotIn(retired, source, f"{name} still references {retired}")
        # Neither the clamp select nor the scheme select carries a "[ X ]"
        # bracket label anywhere in the dashboard JS.
        for name in ("app.js", "dashboard_view.js"):
            source = (DASHBOARD / name).read_text(encoding="utf-8")
            self.assertNotIn("[ ${", source, f"{name} still builds a bracket label")

    def test_shared_select_and_custom_rows_markup_and_ranges(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        # The mode control is a native select inside a real <label> (label
        # activation focuses the select; there is no button hitbox to guard).
        # Custom rows stay real <label>s.
        self.assertIn(
            '<label class="clamp-mode-label">Movement Clamps: '
            '<select id="teleop-movement-clamps"',
            html,
        )
        self.assertIn(
            '<label class="wrist-row">Control Scheme: '
            '<select id="teleop-control-scheme"',
            html,
        )
        # Both custom rows keep their long labels and start hidden so the
        # two editors can share the same wrapping lane.
        self.assertRegex(html, r'<label id="teleop-joint-custom-row"[^>]*\bhidden\b[^>]*>Custom Joint Step \(deg max jump\):')
        self.assertRegex(html, r'<label id="teleop-ee-custom-row"[^>]*\bhidden\b[^>]*>Custom End-Effector Step \(mm/tick @ 30 Hz\):')
        self.assertRegex(
            html,
            r'<input id="teleop-joint-custom-deg"[^>]*min="0\.1"[^>]*max="100"[^>]*step="0\.1"',
        )
        self.assertRegex(
            html,
            r'<input id="teleop-end-effector-custom-cm"[^>]*min="1"[^>]*max="1000"[^>]*step="1"',
        )

    def test_canonical_order_comes_from_server_options_with_no_dashboard_enum(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        self.assertIn("function clampOptionsFor(select)", app)
        self.assertIn("state.teleopOptions", app)
        self.assertIn("options.joint_movement_clamp", view)
        self.assertIn("options.end_effector_movement_clamp", view)
        self.assertIn("function onClampSelectChange()", app)
        self.assertIn("function clampFieldModes(select)", app)
        self.assertIn("function renderClampSelect(", view)
        self.assertIn("function syncClampMixedOption(select, display)", view)
        self.assertIn("function sharedClampDisplay(", view)
        for source in (app, view):
            self.assertNotIn('["Off", "Low"', source)

    def test_save_path_writes_both_fields_through_the_unchanged_endpoint(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        save_teleop = app.split("async function saveTeleop()")[1].split("async function ")[0]
        self.assertIn('joint_movement_clamp: values["teleop-movement-clamps"]', save_teleop)
        self.assertIn('end_effector_movement_clamp: values["teleop-movement-clamps"]', save_teleop)
        self.assertIn('values["teleop-movement-clamps-joint"]', save_teleop)
        self.assertIn('values["teleop-movement-clamps-ee"]', save_teleop)
        # The display-only Mixed token never posts: a Mixed (or missing)
        # display falls back to the tracked per-field pair, else Medium.
        self.assertIn('=== "Mixed"', save_teleop)
        self.assertIn('joint_movement_clamp_custom_deg: Number(values["teleop-joint-custom-deg"])', save_teleop)
        self.assertIn('end_effector_movement_clamp_custom_cm: Number(values["teleop-end-effector-custom-cm"]) / 10', save_teleop)
        self.assertEqual(save_teleop.count('"/api/v1/teleop/settings"'), 1)
        # No new backend field or endpoint: the shared control reuses the two
        # existing mode keys and the single existing settings POST.
        self.assertNotIn("shared_clamp", save_teleop)
        self.assertNotIn('"/api/v1/teleop/clamp', app)
        # One change selects through the delegated auto-save: both shared
        # selects route there and join the same transaction as the customs.
        self.assertIn('if (target.id === "teleop-movement-clamps") {', app)
        self.assertIn("onClampSelectChange();", app)
        self.assertIn('if (target.id === "teleop-control-scheme") {', app)
        auto_literal = app.split("const TELEOP_AUTO_IDS", 1)[1].split("];", 1)[0]
        self.assertIn('"teleop-movement-clamps"', auto_literal)
        self.assertIn('"teleop-control-scheme"', auto_literal)
        # The custom clamp inputs join the same auto-save transaction through
        # the shared safety-ids push.
        self.assertIn("TELEOP_AUTO_IDS.push(...SAFETY_CUSTOM_IDS)", app)
        for control_id in (
            '"teleop-joint-custom-deg"',
            '"teleop-end-effector-custom-cm"',
        ):
            self.assertIn(control_id, app)
            self.assertIn(
                control_id, app.split("const SAFETY_CUSTOM_IDS", 1)[1].split("];", 1)[0]
            )
        # The disconnect/unavailable sweep still parks the shared select, the
        # scheme select, and both custom inputs.
        bulk_disable = app.split("state.retryMs = Math.min", 1)[0].rsplit("for (const id of [", 1)[1]
        self.assertIn('"teleop-movement-clamps"', bulk_disable)
        self.assertIn('"teleop-control-scheme"', bulk_disable)
        self.assertIn('"teleop-joint-custom-deg"', bulk_disable)
        self.assertIn('"teleop-end-effector-custom-cm"', bulk_disable)

    def test_clamp_lane_is_full_width_and_wraps(self):
        css = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".clamp-setting { grid-column: 1 / -1; display: flex; flex-wrap: wrap;", css)
        self.assertIn(".clamp-setting > label, .clamp-setting > .clamp-mode-label { min-width: 0; max-width: 100%; flex: 1 1 240px; }", css)
        self.assertIn(".clamp-mode-label { flex: 1 1 100%; }", css)
        self.assertNotIn(".clamp-cycle-button", css)
        self.assertIn(".clamp-custom-row { flex: 1 1 240px; min-width: 0; max-width: 100%;", css)
        self.assertIn(".clamp-custom-row input { width: min(200px, 100%); max-width: 100%; min-width: 0; }", css)
        self.assertIn("@media (max-width: 600px) { .settings-stack { grid-template-columns: 1fr; } }", css)
        self.assertEqual(css.count(".clamp-custom-row {"), 1)
        self.assertIn("width: min(260px, 100%);", css)

    def test_k1_per_field_tracking_and_mixed_never_posted(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        # Per-field saved state is tracked across renders (the select value
        # stays the shared display; payload state is the real pair).
        self.assertIn("dataset.jointMode", view)
        self.assertIn("dataset.eeMode", view)
        self.assertIn("lastClampModes", view)
        self.assertIn("dataset.jointMode", app)
        self.assertIn("dataset.eeMode", app)
        self.assertIn("lastClampModes", app)
        self.assertIn("function clampFieldModes(", app)
        self.assertIn("teleop-movement-clamps-joint", app)
        self.assertIn("teleop-movement-clamps-ee", app)
        # Selecting resolves BOTH tracked fields (Mixed never stored per-field).
        self.assertIn("select.dataset.jointMode = next", app)
        self.assertIn("select.dataset.eeMode = next", app)
        self.assertIn("removeClampMixedOption(select)", app)
        # The payload path guards the display-only Mixed token: a Mixed (or
        # missing) display posts the per-field pair with a Medium fallback.
        save_teleop = app.split("async function saveTeleop()")[1].split("async function ")[0]
        self.assertIn('=== "Mixed"', save_teleop)
        self.assertIn('values["teleop-movement-clamps-joint"]', save_teleop)
        self.assertIn('values["teleop-movement-clamps-ee"]', save_teleop)
        # Rendering still never writes (no fetch in the view render path).
        render_slice = view.split("function renderClampSelect(")[1].split("\nfunction renderTeleop(")[0]
        self.assertNotIn("fetch(", render_slice)

    def test_clamp_rows_never_clip_or_use_fixed_offsets(self):
        css = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        clamp_rules = "\n".join(
            line
            for line in css.splitlines()
            if "clamp" in line.lower()
        )
        self.assertNotIn("overflow: hidden", clamp_rules)
        self.assertNotIn("overflow:hidden", clamp_rules)
        self.assertNotIn("text-overflow", clamp_rules)
        self.assertNotIn("position: absolute", clamp_rules)
        self.assertNotIn("position:absolute", clamp_rules)
        self.assertNotIn("position: fixed", clamp_rules)
        self.assertNotIn("position:fixed", clamp_rules)
        for forbidden in ("margin-left:", "margin-right:", "left:", "top:"):
            self.assertNotIn(forbidden, clamp_rules)


class SharedSelectChangeTests(unittest.TestCase):
    """Operator items 2-7, 9-10 (change half): the real app.js select path."""

    def test_full_order_each_change_posts_the_same_token_to_both_fields(self):
        body = r'''
// Walk every canonical mode through the real select-change path: exactly one
// POST per change, the select value follows, and BOTH backend fields carry
// the same token (no brackets, no Mixed anywhere).
for (const expected of ORDER) {
  const payload = await sendChange("teleop-movement-clamps", expected);
  if (valueOfShared() !== expected) fail(`select value ${valueOfShared()}, expected ${expected}`);
  if (payload?.joint_movement_clamp !== expected) fail(`joint field ${JSON.stringify(payload)}`);
  if (payload?.end_effector_movement_clamp !== expected) fail(`EE field ${JSON.stringify(payload)}`);
}
if (settingPosts().length !== ORDER.length) fail(`walk posted ${settingPosts().length}, expected ${ORDER.length}`);
for (const post of settingPosts()) {
  if (post.body.includes("Mixed")) fail(`Mixed leaked into POST: ${post.body}`);
  if (post.body.includes("[ ")) fail(`bracket label leaked into POST: ${post.body}`);
}
console.log("CLAMP-SELECT PASS shared full order, both fields each change");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-select-")

    def test_payload_key_set_exact_with_custom_conversions(self):
        body = r'''
const payload = await sendChange("teleop-movement-clamps", "Low");
const keys = Object.keys(payload).sort().join(",");
const expected = ["workspace_scale","gripper_trigger_mode","motion_smoothing","gripper_speed_mode","wrist_roll_speed_mode","natural_wrist_arc","joint_movement_clamp","joint_movement_clamp_custom_deg","end_effector_movement_clamp","end_effector_movement_clamp_custom_cm","teleop_frequency","control_scheme","control_bindings"].sort().join(",");
if (keys !== expected) fail(`payload keys changed: ${keys}`);
if (payload?.joint_movement_clamp !== "Low") fail(`joint token wrong: ${JSON.stringify(payload)}`);
if (payload?.end_effector_movement_clamp !== "Low") fail(`EE token wrong: ${JSON.stringify(payload)}`);
if (payload?.joint_movement_clamp_custom_deg !== 10) fail(`deg conversion changed: ${JSON.stringify(payload)}`);
if (payload?.end_effector_movement_clamp_custom_cm !== 10) fail(`mm->cm conversion changed: ${JSON.stringify(payload)}`);
if (Object.keys(payload.control_bindings || {}).sort().join(",") !== "face_primary,face_secondary,grip,thumbstick_x,thumbstick_y,trigger") fail(`bindings keys changed: ${JSON.stringify(payload.control_bindings)}`);
console.log("CLAMP-SELECT PASS payload keys exact, both tokens Low, conversions unchanged");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-keys-")

    def test_custom_reveals_both_rows_while_any_preset_hides_both(self):
        body = r'''
const jointRow = byIdStub("teleop-joint-custom-row");
const eeRow = byIdStub("teleop-ee-custom-row");
for (const expected of ["Low", "Medium", "High"]) {
  await sendChange("teleop-movement-clamps", expected);
  if (valueOfShared() !== expected) fail(`value ${valueOfShared()}, expected ${expected}`);
  if (jointRow.hidden !== true || eeRow.hidden !== true) fail(`${expected} must hide both custom rows`);
}
await sendChange("teleop-movement-clamps", "Custom");
if (valueOfShared() !== "Custom") fail(`value ${valueOfShared()}, expected Custom`);
if (jointRow.hidden !== false || eeRow.hidden !== false) fail("Custom must reveal BOTH custom rows");
await sendChange("teleop-movement-clamps", "Off");
if (valueOfShared() !== "Off") fail(`value ${valueOfShared()}, expected Off`);
if (jointRow.hidden !== true || eeRow.hidden !== true) fail("leaving Custom must hide both custom rows");
console.log("CLAMP-SELECT PASS Custom reveals both rows, presets hide both");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-rows-")

    def test_joint_custom_preserved_across_leave_and_return(self):
        body = r'''
byIdStub("teleop-joint-custom-deg").value = "7.5";
await sendChange("teleop-movement-clamps", "Custom");
if (valueOfShared() !== "Custom") fail("did not reach Custom");
if (byIdStub("teleop-joint-custom-row").hidden !== false) fail("joint Custom row not shown");
await sendChange("teleop-movement-clamps", "Off");
if (valueOfShared() !== "Off") fail("did not leave Custom");
if (byIdStub("teleop-joint-custom-row").hidden !== true) fail("joint Custom row not hidden after leaving Custom");
if (byIdStub("teleop-joint-custom-deg").value !== "7.5") fail("joint custom value destroyed by leaving Custom");
await sendChange("teleop-movement-clamps", "Custom");
if (valueOfShared() !== "Custom") fail("did not return to Custom");
if (byIdStub("teleop-joint-custom-row").hidden !== false) fail("joint Custom row not reshown");
if (byIdStub("teleop-joint-custom-deg").value !== "7.5") fail("joint custom value not restored on return");
for (const post of settingPosts()) {
  if (JSON.parse(post.body).payload?.joint_movement_clamp_custom_deg !== 7.5) fail(`deg passthrough missing: ${post.body}`);
}
console.log("CLAMP-SELECT PASS joint custom preserved across leave-and-return");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-jdeg-")

    def test_ee_custom_preserved_across_leave_and_return(self):
        body = r'''
byIdStub("teleop-end-effector-custom-cm").value = "250";
await sendChange("teleop-movement-clamps", "Custom");
if (valueOfShared() !== "Custom") fail("did not reach Custom");
if (byIdStub("teleop-ee-custom-row").hidden !== false) fail("EE Custom row not shown");
await sendChange("teleop-movement-clamps", "Off");
if (valueOfShared() !== "Off") fail("did not leave Custom");
if (byIdStub("teleop-ee-custom-row").hidden !== true) fail("EE Custom row not hidden after leaving Custom");
if (byIdStub("teleop-end-effector-custom-cm").value !== "250") fail("EE custom value destroyed by leaving Custom");
await sendChange("teleop-movement-clamps", "Custom");
if (valueOfShared() !== "Custom") fail("did not return to Custom");
if (byIdStub("teleop-ee-custom-row").hidden !== false) fail("EE Custom row not reshown");
if (byIdStub("teleop-end-effector-custom-cm").value !== "250") fail("EE custom value not restored on return");
for (const post of settingPosts()) {
  if (JSON.parse(post.body).payload?.end_effector_movement_clamp_custom_cm !== 25) fail(`mm->cm /10 missing: ${post.body}`);
}
console.log("CLAMP-SELECT PASS EE custom preserved across leave-and-return");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-eecm-")

    def test_both_custom_rows_usable_together(self):
        body = r'''
await sendChange("teleop-movement-clamps", "Custom");
if (valueOfShared() !== "Custom") fail("did not reach Custom");
let payload = await sendChange("teleop-joint-custom-deg", "7.5");
if (payload?.joint_movement_clamp_custom_deg !== 7.5) fail(`joint Custom missing: ${JSON.stringify(payload)}`);
if (byIdStub("teleop-joint-custom-deg").value !== "7.5") fail("joint Custom value was not preserved");
payload = await sendChange("teleop-end-effector-custom-cm", "250");
if (payload?.end_effector_movement_clamp_custom_cm !== 25) fail(`EE mm->cm missing: ${JSON.stringify(payload)}`);
if (byIdStub("teleop-end-effector-custom-cm").value !== "250") fail("EE Custom mm value was not preserved");
if (byIdStub("teleop-joint-custom-row").hidden !== false || byIdStub("teleop-ee-custom-row").hidden !== false) fail("both rows must stay visible while Custom");
// A save parks its controls disabled until the next snapshot render
// re-enables them; the offline harness has no poll, so restore the enabled
// state the live render (sharedMode Custom) would produce before asserting
// usability.
for (const node of registry.values()) node.disabled = false;
if (byIdStub("teleop-joint-custom-deg").disabled !== false || byIdStub("teleop-end-effector-custom-cm").disabled !== false) fail("both custom inputs must stay usable while Custom");
console.log("CLAMP-SELECT PASS both custom rows usable together");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-both-")

    def test_change_while_server_running_posts_live_without_restart(self):
        body = r'''
core.state.serverStatus = "running";
core.state.capabilities = { commands: new Set(), reads: new Set(), features: { teleop_live: true } };
for (const el of registry.values()) el.disabled = false;
const payload = await sendChange("teleop-movement-clamps", "Low");
if (payload?.joint_movement_clamp !== "Low") fail(`live joint wrong: ${JSON.stringify(payload)}`);
if (payload?.end_effector_movement_clamp !== "Low") fail(`live EE wrong: ${JSON.stringify(payload)}`);
if (byIdStub("teleop-status").textContent !== "Applying live teleoperation settings...") fail(`live status wrong: ${byIdStub("teleop-status").textContent}`);
console.log("CLAMP-SELECT PASS live update posts without restart");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-live-")

    def test_disabled_select_change_posts_nothing(self):
        body = r'''
const before = settingPosts().length;
const el = byIdStub("teleop-movement-clamps");
el.disabled = true;
el.value = "Low";
el.dispatchEvent({ type: "change", target: el, isTrusted: true });
await sleep(150);
if (settingPosts().length !== before) fail("disabled change must not post");
const payload = await sendChange("teleop-movement-clamps", "Low");
if (payload?.joint_movement_clamp !== "Low" || payload?.end_effector_movement_clamp !== "Low") fail(`re-enabled change wrong: ${JSON.stringify(payload)}`);
console.log("CLAMP-SELECT PASS disabled change posts nothing");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-dis-")

    def test_selecting_canonical_after_mixed_posts_both_fields_equally(self):
        body = r'''
// A legacy split pair is display-only Mixed: selecting any canonical mode
// writes that token to BOTH fields and drops the transient option.
const el = byIdStub("teleop-movement-clamps");
el.append(Object.assign(document.createElement("OPTION"), { value: "Mixed", textContent: "Mixed" }));
el.value = "Mixed";
el.dataset.jointMode = "High";
el.dataset.eeMode = "Medium";
core.state.lastClampModes = { joint: "High", ee: "Medium" };
if (settingPosts().length !== 0) fail("seeding Mixed must not post");
const payload = await sendChange("teleop-movement-clamps", "High");
if (valueOfShared() !== "High") fail(`select value ${valueOfShared()}, expected High`);
if (payload?.joint_movement_clamp !== "High") fail(`joint ${JSON.stringify(payload)}`);
if (payload?.end_effector_movement_clamp !== "High") fail(`EE ${JSON.stringify(payload)}`);
if (el.options.some((option) => String(option.value) === "Mixed")) fail("transient Mixed option was not dropped");
for (const post of settingPosts()) {
  if (post.body.includes("Mixed")) fail(`Mixed leaked into POST: ${post.body}`);
}
console.log("CLAMP-SELECT PASS canonical pick after Mixed posts both fields equally");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-mixed-")

    def test_unrelated_save_preserves_split_pair_without_mixed(self):
        body = r'''
// K1 regression (a): a legacy split (joint High, EE Medium) displays Mixed;
// changing ANY unrelated teleop control must post the CURRENT per-field
// values unchanged (High/Medium) and never the display-only Mixed token.
const el = byIdStub("teleop-movement-clamps");
el.append(Object.assign(document.createElement("OPTION"), { value: "Mixed", textContent: "Mixed" }));
el.value = "Mixed";
el.dataset.jointMode = "High";
el.dataset.eeMode = "Medium";
core.state.lastClampModes = { joint: "High", ee: "Medium" };
if (settingPosts().length !== 0) fail("seeding a split snapshot must not post");
const payload = await sendChange("teleop-workspace-scale", "2:1 (Wide)");
if (payload?.joint_movement_clamp !== "High") fail(`split joint not preserved: ${JSON.stringify(payload)}`);
if (payload?.end_effector_movement_clamp !== "Medium") fail(`split EE not preserved: ${JSON.stringify(payload)}`);
if (valueOfShared() !== "Mixed") fail(`split display changed by unrelated save: ${valueOfShared()}`);
for (const post of settingPosts()) {
  if (post.body.includes("Mixed")) fail(`Mixed leaked into POST: ${post.body}`);
}
console.log("CLAMP-SELECT PASS unrelated save preserves split High/Medium without Mixed");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-split-")

    def test_unrelated_save_after_canonical_pick_stays_put(self):
        body = r'''
// K1 regression (b): picking a canonical mode from Mixed resolves both
// fields; a later unrelated save must keep posting that pair (never Mixed).
const el = byIdStub("teleop-movement-clamps");
el.append(Object.assign(document.createElement("OPTION"), { value: "Mixed", textContent: "Mixed" }));
el.value = "Mixed";
el.dataset.jointMode = "High";
el.dataset.eeMode = "Medium";
core.state.lastClampModes = { joint: "High", ee: "Medium" };
const picked = await sendChange("teleop-movement-clamps", "Medium");
if (valueOfShared() !== "Medium") fail(`pick value ${valueOfShared()}, expected Medium`);
if (picked?.joint_movement_clamp !== "Medium" || picked?.end_effector_movement_clamp !== "Medium") fail(`pick payload wrong: ${JSON.stringify(picked)}`);
const payload = await sendChange("teleop-workspace-scale", "2:1 (Wide)");
if (payload?.joint_movement_clamp !== "Medium") fail(`post-pick joint drifted: ${JSON.stringify(payload)}`);
if (payload?.end_effector_movement_clamp !== "Medium") fail(`post-pick EE drifted: ${JSON.stringify(payload)}`);
for (const post of settingPosts()) {
  if (post.body.includes("Mixed")) fail(`Mixed leaked into POST: ${post.body}`);
}
console.log("CLAMP-SELECT PASS unrelated save after canonical pick stays put");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-pick-")

    def test_missing_per_field_data_never_posts_mixed(self):
        body = r'''
// K1 regression (c): with per-field data absent, an unrelated save still
// never posts Mixed (falls back to a valid token: the last known good
// snapshot pair, else Medium/Medium).
const el = byIdStub("teleop-movement-clamps");
el.append(Object.assign(document.createElement("OPTION"), { value: "Mixed", textContent: "Mixed" }));
el.value = "Mixed";
delete el.dataset.jointMode;
delete el.dataset.eeMode;
core.state.lastClampModes = undefined;
core.state.lastTeleopSettings = undefined;
if (settingPosts().length !== 0) fail("seeding must not post");
const payload = await sendChange("teleop-workspace-scale", "2:1 (Wide)");
for (const field of ["joint_movement_clamp", "end_effector_movement_clamp"]) {
  const token = payload?.[field];
  if (token === "Mixed" || token === "" || token === undefined || token === null) fail(`${field} posted invalid token: ${JSON.stringify(payload)}`);
  if (!ORDER.includes(token)) fail(`${field} posted non-member token ${token}: ${JSON.stringify(payload)}`);
}
for (const post of settingPosts()) {
  if (post.body.includes("Mixed")) fail(`Mixed leaked into POST: ${post.body}`);
}
console.log("CLAMP-SELECT PASS missing per-field data never posts Mixed");
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-nodata-")

    def test_no_posted_payload_contains_mixed_across_matrix(self):
        body = r'''
// K1 harness guard: across the full clamp matrix (canonical picks, Mixed
// displays, split unrelated saves, missing-data saves) no POST body may
// ever contain the display-only Mixed token.
const el = byIdStub("teleop-movement-clamps");
const picked = await sendChange("teleop-movement-clamps", "Low");
if (picked?.joint_movement_clamp === "Mixed" || picked?.end_effector_movement_clamp === "Mixed") fail(`pick posted Mixed: ${JSON.stringify(picked)}`);
el.append(Object.assign(document.createElement("OPTION"), { value: "Mixed", textContent: "Mixed" }));
el.value = "Mixed";
el.dataset.jointMode = "High"; el.dataset.eeMode = "Medium";
core.state.lastClampModes = { joint: "High", ee: "Medium" };
let payload = await sendChange("teleop-workspace-scale", "2:1 (Wide)");
if (payload?.joint_movement_clamp === "Mixed" || payload?.end_effector_movement_clamp === "Mixed") fail(`split save posted Mixed: ${JSON.stringify(payload)}`);
const repicked = await sendChange("teleop-movement-clamps", "Medium");
if (repicked?.joint_movement_clamp === "Mixed" || repicked?.end_effector_movement_clamp === "Mixed") fail(`repick posted Mixed: ${JSON.stringify(repicked)}`);
payload = await sendChange("teleop-motion-smoothing", "Responsive");
if (payload?.joint_movement_clamp === "Mixed" || payload?.end_effector_movement_clamp === "Mixed") fail(`follow-up save posted Mixed: ${JSON.stringify(payload)}`);
for (const post of settingPosts()) {
  if (post.body.includes("Mixed")) fail(`Mixed leaked into POST body: ${post.body}`);
  const parsed = JSON.parse(post.body).payload;
  if (parsed?.joint_movement_clamp === "Mixed" || parsed?.end_effector_movement_clamp === "Mixed") fail(`Mixed token in payload: ${post.body}`);
}
console.log(`CLAMP-SELECT PASS no POST body contains Mixed across matrix posts=${settingPosts().length}`);
'''
        _run_harness(SELECT_PRELUDE.replace("__BODY__", body), "CLAMP-SELECT PASS", "clamp-nomix-")


class SharedSnapshotRenderTests(unittest.TestCase):
    """Operator items 4, 9-12 (render half): the real view render."""

    def test_matched_modes_render_value_and_hide_custom_rows(self):
        body = r'''
renderTeleop(baseSettings(), OPTIONS, 1);
check("medium-value", byId("teleop-movement-clamps").value === "Medium", byId("teleop-movement-clamps").value);
check("medium-options", byId("teleop-movement-clamps").options.map((option) => String(option.value)).join(",") === "Off,Low,Medium,High,Custom", JSON.stringify(byId("teleop-movement-clamps").options.map((option) => option.value)));
check("medium-rows", byId("teleop-joint-custom-row").hidden === true && byId("teleop-ee-custom-row").hidden === true);
check("no-fetch", fetchCalls === 0, `fetchCalls=${fetchCalls}`);
console.log("CLAMP-VIEW PASS matched modes render value with rows hidden");
'''
        _run_harness(VIEW_PRELUDE.replace("__BODY__", body), "CLAMP-VIEW PASS", "clamp-vlabel-")

    def test_mismatched_snapshot_renders_transient_mixed_with_zero_writes(self):
        body = r'''
const settings = baseSettings();
settings.joint_movement_clamp = "High";
settings.end_effector_movement_clamp = "Medium";
renderTeleop(settings, OPTIONS, 1);
check("mixed-value", byId("teleop-movement-clamps").value === "Mixed", byId("teleop-movement-clamps").value);
// The transient display option exists (and only while the pair disagrees).
check("mixed-option", byId("teleop-movement-clamps").options.some((option) => String(option.value) === "Mixed"));
check("mixed-rows", byId("teleop-joint-custom-row").hidden === true && byId("teleop-ee-custom-row").hidden === true);
// K1: the render tracks BOTH real per-field modes while Mixed displays.
check("mixed-joint-tracked", byId("teleop-movement-clamps").dataset.jointMode === "High", byId("teleop-movement-clamps").dataset.jointMode);
check("mixed-ee-tracked", byId("teleop-movement-clamps").dataset.eeMode === "Medium", byId("teleop-movement-clamps").dataset.eeMode);
check("mixed-snapshot-pair", state.lastClampModes && state.lastClampModes.joint === "High" && state.lastClampModes.ee === "Medium", JSON.stringify(state.lastClampModes || null));
// A unified re-render drops the transient option again.
renderTeleop(baseSettings(), OPTIONS, 2);
check("mixed-dropped", !byId("teleop-movement-clamps").options.some((option) => String(option.value) === "Mixed"), JSON.stringify(byId("teleop-movement-clamps").options.map((option) => option.value)));
check("mixed-resolved", byId("teleop-movement-clamps").value === "Medium", byId("teleop-movement-clamps").value);
check("render-never-writes", fetchCalls === 0, `fetchCalls=${fetchCalls}`);
console.log("CLAMP-VIEW PASS mismatched snapshot renders transient Mixed with zero writes");
'''
        _run_harness(VIEW_PRELUDE.replace("__BODY__", body), "CLAMP-VIEW PASS", "clamp-vmixed-")

    def test_missing_modes_default_to_medium_or_the_present_mode(self):
        body = r'''
renderTeleop({ ...baseSettings(), joint_movement_clamp: undefined, end_effector_movement_clamp: undefined }, OPTIONS, 1);
check("both-missing", byId("teleop-movement-clamps").value === "Medium", byId("teleop-movement-clamps").value);
renderTeleop({ ...baseSettings(), joint_movement_clamp: "High", end_effector_movement_clamp: undefined }, OPTIONS, 2);
check("ee-missing", byId("teleop-movement-clamps").value === "High", byId("teleop-movement-clamps").value);
renderTeleop({ ...baseSettings(), joint_movement_clamp: undefined, end_effector_movement_clamp: "Low" }, OPTIONS, 3);
check("joint-missing", byId("teleop-movement-clamps").value === "Low", byId("teleop-movement-clamps").value);
check("no-fetch", fetchCalls === 0, `fetchCalls=${fetchCalls}`);
console.log("CLAMP-VIEW PASS missing modes default to Medium or the present mode");
'''
        _run_harness(VIEW_PRELUDE.replace("__BODY__", body), "CLAMP-VIEW PASS", "clamp-vmiss-")

    def test_both_custom_rows_render_simultaneously_with_values_intact(self):
        body = r'''
const settings = baseSettings();
settings.joint_movement_clamp = "Custom";
settings.joint_movement_clamp_custom_deg = 7.5;
settings.end_effector_movement_clamp = "Custom";
settings.end_effector_movement_clamp_custom_cm = 25;
renderTeleop(settings, OPTIONS, 1);
check("custom-value", byId("teleop-movement-clamps").value === "Custom", byId("teleop-movement-clamps").value);
check("both-rows-visible", byId("teleop-joint-custom-row").hidden === false && byId("teleop-ee-custom-row").hidden === false);
check("joint-value", byId("teleop-joint-custom-deg").value === "7.5", byId("teleop-joint-custom-deg").value);
check("ee-value-mm", byId("teleop-end-effector-custom-cm").value === "250", byId("teleop-end-effector-custom-cm").value);
check("both-usable", byId("teleop-joint-custom-deg").disabled === false && byId("teleop-end-effector-custom-cm").disabled === false);
check("no-fetch", fetchCalls === 0, `fetchCalls=${fetchCalls}`);
console.log("CLAMP-VIEW PASS both Custom rows render with values intact");
'''
        _run_harness(VIEW_PRELUDE.replace("__BODY__", body), "CLAMP-VIEW PASS", "clamp-vboth-")

    def test_pending_running_gating_with_clamp_not_restart_gated(self):
        body = r'''
state.teleopPending = true;
renderTeleop(baseSettings(), OPTIONS, 1);
check("pending-disables", byId("teleop-movement-clamps").disabled === true);
state.teleopPending = false;
state.serverStatus = "running";
state.capabilities = { commands: new Set(), reads: new Set(), features: {} };
renderTeleop(baseSettings(), OPTIONS, 2);
check("running-without-live-disables", byId("teleop-movement-clamps").disabled === true);
state.capabilities = { commands: new Set(), reads: new Set(), features: { teleop_live: true } };
renderTeleop(baseSettings(), OPTIONS, 3);
check("live-enables-clamp", byId("teleop-movement-clamps").disabled === false);
// The clamp is live-applied: unlike the restart-gated frequency input it
// stays enabled while the server runs with teleop_live.
check("frequency-restart-gated", byId("teleop-frequency").disabled === true);
const custom = baseSettings();
custom.joint_movement_clamp = "Custom";
custom.end_effector_movement_clamp = "Custom";
state.serverStatus = "idle";
state.capabilities = null;
renderTeleop(custom, OPTIONS, 4);
check("custom-inputs-enabled", byId("teleop-joint-custom-deg").disabled === false && byId("teleop-end-effector-custom-cm").disabled === false);
renderTeleop(baseSettings(), OPTIONS, 5);
check("preset-disables-customs", byId("teleop-joint-custom-deg").disabled === true && byId("teleop-end-effector-custom-cm").disabled === true);
check("no-fetch", fetchCalls === 0, `fetchCalls=${fetchCalls}`);
console.log("CLAMP-VIEW PASS pending/running gating with clamp not restart-gated");
'''
        _run_harness(VIEW_PRELUDE.replace("__BODY__", body), "CLAMP-VIEW PASS", "clamp-vgate-")

    def test_both_custom_rows_stay_usable_with_long_labels_at_limits(self):
        body = r'''
// No desktop layout engine exists in this repo, so the pixel half of the
// no-overlap contract lives in the stylesheet assertions above; this DOM
// half proves both long-labeled custom rows fill and stay usable together
// at their boundary values in one shared lane.
const settings = baseSettings();
settings.joint_movement_clamp = "Custom";
settings.joint_movement_clamp_custom_deg = 100;
settings.end_effector_movement_clamp = "Custom";
settings.end_effector_movement_clamp_custom_cm = 100;
renderTeleop(settings, OPTIONS, 1);
check("both-rows", byId("teleop-joint-custom-row").hidden === false && byId("teleop-ee-custom-row").hidden === false);
check("joint-limit", byId("teleop-joint-custom-deg").value === "100", byId("teleop-joint-custom-deg").value);
check("ee-limit", byId("teleop-end-effector-custom-cm").value === "1000", byId("teleop-end-effector-custom-cm").value);
check("usable", byId("teleop-joint-custom-deg").disabled === false && byId("teleop-end-effector-custom-cm").disabled === false);
check("no-fetch", fetchCalls === 0, `fetchCalls=${fetchCalls}`);
console.log("CLAMP-VIEW PASS both custom rows usable with long labels at limits");
'''
        _run_harness(VIEW_PRELUDE.replace("__BODY__", body), "CLAMP-VIEW PASS", "clamp-vlim-")


if __name__ == "__main__":
    unittest.main()

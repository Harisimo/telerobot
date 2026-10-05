"""L3a-FINISH operator-list focused tests: clamp select, scheme select, copy, jitter.

Permanent pins for the FINAL UI POLISH operator list. Static assertions pin
the markup/wiring/copy contracts; node harnesses drive the REAL dashboard JS
(``app.js`` select-change paths, ``dashboard_view.js`` snapshot render) with
a minimal DOM, following the ``test_clamp_cycle_buttons.py`` /
``test_b7_control_mapping_dashboard.py`` pattern. No new framework.

Placement: one small focused file (cleaner than extending the two large
suites; no production edits).

  CLAMP (select): exactly one shared Movement Clamps ``<select>``; one
    change writes the same token to BOTH backend fields exactly once;
    clicks post nothing; Mixed displays as a transient selected option and
    is never posted; both custom values survive a Custom -> preset ->
    Custom trip.
  SCHEME (select): exactly one main-page Control Scheme ``<select>``;
    canonical server-list order Standard -> Alternative -> Custom; the
    select shows the applied scheme; each change posts exactly once with
    the next token; tokens unchanged; changing never modifies custom
    bindings (presets carry their canonical bindings, Custom keeps the
    applied bindings verbatim); the editor stays Custom-only and applies
    once; no duplicate selector; disabled/pending/draft guards preserved.
  COPY: the blanket restart line is gone from the teleop section; the
    truthful replacement renders (idle/running); the clamp live hint and the
    frequency restart statement stay truthful.
  JITTER (audit): no jitter test action was added (no new ids/endpoints);
    the existing ``Jitter p95``/``Overruns`` rows remain rendered in
    ``#teleop-performance-list``.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "launcher" / "web_dashboard"

SCRIPT_FILES = ("dashboard_core.js", "dashboard_view.js", "app.js", "edit_guard.js")

CLAMP_ORDER = ["Off", "Low", "Medium", "High", "Custom"]
SCHEME_ORDER = ["Standard", "Alternative", "Custom"]
BINDING_ORDER = ("grip", "trigger", "face_primary", "face_secondary", "thumbstick_y", "thumbstick_x")

# The blanket restart line removed from the teleop section. It must not
# appear anywhere in the dashboard bundle anymore.
BLANKET_RESTART_LINE = "Settings will be used on the next server launch."


def _dashboard_script() -> str:
    return "\n".join(
        (DASHBOARD / name).read_text(encoding="utf-8") for name in SCRIPT_FILES
    )


def _dashboard_sources() -> dict[str, str]:
    return {
        name: (DASHBOARD / name).read_text(encoding="utf-8")
        for name in (*SCRIPT_FILES, "index.html")
    }


def _run_harness(harness: str, pass_marker: str, prefix: str) -> str:
    if shutil.which("node") is None:
        raise unittest.SkipTest("node is not available")
    with tempfile.TemporaryDirectory(prefix=prefix) as raw:
        directory = Path(raw)
        for name in SCRIPT_FILES:
            (directory / name).write_text(
                (DASHBOARD / name).read_text(encoding="utf-8"), encoding="utf-8"
            )
        (directory / "harness.mjs").write_text(harness, encoding="utf-8")
        (directory / "package.json").write_text('{"type": "module"}', encoding="utf-8")
        completed = subprocess.run(
            [shutil.which("node") or "node", "harness.mjs"],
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


class ClampSelectStaticTests(unittest.TestCase):
    def test_exactly_one_clamp_select_inside_a_real_label(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertEqual(html.count('id="teleop-movement-clamps"'), 1)
        # The mode control is a native select inside a real <label> (label
        # activation focuses the select; the old button hitbox is gone).
        # Custom rows stay real <label>s (their clicks focus their own
        # inputs, never the select).
        self.assertIn(
            '<label class="clamp-mode-label">Movement Clamps: '
            '<select id="teleop-movement-clamps"',
            html,
        )
        self.assertNotIn('id="teleop-control-scheme-cycle"', html)
        self.assertIn('<label id="teleop-joint-custom-row"', html)
        self.assertIn('<label id="teleop-ee-custom-row"', html)

    def test_single_change_route_and_no_click_cycle(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        # The shared select stages its save through the delegated teleop
        # change router (one save per selection); there is no click listener
        # on the select and no document-level click delegation.
        self.assertIn('if (target.id === "teleop-movement-clamps") {', app)
        self.assertIn("function onClampSelectChange()", app)
        self.assertNotIn('teleop-movement-clamps").addEventListener("click"', app)
        self.assertNotIn('document.addEventListener("click"', app)
        for line in app.splitlines():
            if "teleop-movement-clamps" in line:
                self.assertNotIn("keydown", line)
                self.assertNotIn("keyup", line)
                self.assertNotIn("keypress", line)


class SchemeSelectStaticTests(unittest.TestCase):
    def test_exactly_one_scheme_select_and_no_cycle_button(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertEqual(html.count('id="teleop-control-scheme"'), 1)
        self.assertIn(
            '<label class="wrist-row">Control Scheme: '
            '<select id="teleop-control-scheme"',
            html,
        )
        # The cycle button is gone: no cycle id remains anywhere.
        self.assertNotIn("teleop-control-scheme-cycle", html)
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("teleop-control-scheme-cycle", app)
        self.assertIn('if (target.id === "teleop-control-scheme") {', app)
        self.assertIn("function onControlSchemeChange()", app)

    def test_scheme_tokens_come_from_the_server_list(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertIn("function controlSchemeOrder()", app)
        order = app.split("function controlSchemeOrder()")[1].split("function ", 1)[0]
        self.assertIn("state.teleopOptions", order)
        # No dashboard-side scheme enum: the canonical order is the
        # server-provided option list, never invented tokens.
        for token in ("Standard", "Alternative", "Custom"):
            self.assertNotIn(f'"{token}"', order)

    def test_scheme_select_joins_the_shared_autosave_transaction(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        # The new guard key rides the existing teleop save: registered for
        # auto-save, read through the applied mapping, and posted with the
        # unchanged payload keys.
        auto_literal = app.split("const TELEOP_AUTO_IDS", 1)[1].split("];", 1)[0]
        self.assertIn('"teleop-control-scheme"', auto_literal)
        read_values = app.split("function readTeleopValues()", 1)[1].split(
            "function readTeleopValuesForApply", 1
        )[0]
        self.assertIn('values["teleop-control-scheme"] = applied.scheme', read_values)
        save_teleop = app.split("async function saveTeleop()")[1].split("async function ")[0]
        self.assertIn('control_scheme: values["teleop-control-scheme"]', save_teleop)


class CopyTruthfulnessStaticTests(unittest.TestCase):
    def test_blanket_restart_line_is_gone_from_the_dashboard(self):
        for name, source in _dashboard_sources().items():
            self.assertNotIn(BLANKET_RESTART_LINE, source, name)

    def test_truthful_replacement_and_live_hints(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        # Idle replacement rendered by renderTeleop (pinned live in the view
        # harness below): immediate apply, frequency restart-gated.
        self.assertIn(
            '"Changes apply immediately unless noted. Control frequency requires a server restart."',
            view,
        )
        # Running replacement pair.
        self.assertIn('"Changes are applied live."', view)
        self.assertIn(
            '"Stop the server before changing teleoperation settings."', view
        )
        # Clamp live hint stays truthful: clamps apply live, frequency needs
        # a restart.
        self.assertIn(
            "Clamp changes apply live; frequency changes require a restart.", html
        )


class JitterAuditStaticTests(unittest.TestCase):
    def test_no_jitter_test_action_was_added(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        # No new jitter control or endpoint: "jitter" appears only for the
        # existing performance metric (the p95 key and its row label).
        self.assertNotIn("jitter", html.lower().replace("teleop-performance-list", ""))
        for line in script.splitlines():
            if "jitter" in line.lower():
                self.assertTrue(
                    "jitter_p95" in line or "Jitter p95" in line,
                    f"unexpected jitter reference: {line.strip()}",
                )
        self.assertNotIn("postCommand", "\n".join(
            line for line in script.splitlines() if "jitter" in line.lower()
        ))
        for name, source in _dashboard_sources().items():
            self.assertNotIn("/api/v1/teleop/jitter", source, name)
            self.assertNotIn("jitter-test", source, name)
            self.assertNotIn("jitter_test", source, name)

    def test_performance_list_and_its_rows_remain(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        self.assertIn('id="teleop-performance-list"', html)
        self.assertIn('["Jitter p95", value("jitter_p95", " ms")]', view)
        self.assertIn('["Overruns",', view)
        self.assertIn("function renderTeleopPerformance(", view)


# Real app.js clamp select path: one change posts once with the same token on
# BOTH backend fields; clicks post nothing; Mixed is display-only.
CLAMP_SELECT_HARNESS = r'''
const ORDER = ["Off", "Low", "Medium", "High", "Custom"];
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
    if (this._select) this._select.options = this._select.options.filter((item) => item !== this);
  }
}
class FakeElement {
  constructor(id, tag = "DIV", type = "") {
    this.id = id; this.tagName = tag; this.type = type;
    this._value = ""; this.checked = false; this.disabled = false; this.hidden = false;
    this.textContent = ""; this.dataset = {}; this.options = []; this.listeners = {};
    this.classList = { toggle() {}, add() {}, remove() {} };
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
  append(...children) { for (const child of children) { if (child && child.tagName === "OPTION") { child._select = this; this.options.push(child); } } }
  remove() {} click() {}
}
function byId(id) { if (!registry.has(id)) registry.set(id, new FakeElement(id)); return registry.get(id); }
globalThis.document = {
  getElementById: byId,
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
    posts.push({ url: String(url), body: JSON.parse(String(options.body ?? "{}")) });
    return { ok: true, status: 200, json: async () => ({}) };
  }
  throw new Error("poll unavailable");
};
function seedSelect(id, value, values) {
  const el = byId(id); el.tagName = "SELECT"; el.type = "select-one";
  el.replaceChildren();
  for (const item of values) el.append(new FakeOption(item, item));
  el.value = value;
}
seedSelect("teleop-workspace-scale", "1:1 (Normal)", ["1:1 (Normal)", "2:1 (Wide)"]);
seedSelect("teleop-gripper-trigger", "Press Trigger to Open", ["Press Trigger to Open"]);
seedSelect("teleop-motion-smoothing", "Balanced", ["Balanced"]);
seedSelect("teleop-gripper-speed", "Normal", ["Normal"]);
seedSelect("teleop-wrist-roll-speed", "Normal", ["Normal"]);
seedSelect("teleop-natural-wrist-arc", "Off", ["Off", "On"]);
seedSelect("teleop-movement-clamps", "High", ORDER);
byId("teleop-joint-custom-row").hidden = true;
{ const el = byId("teleop-joint-custom-deg"); el.tagName = "INPUT"; el.type = "number"; el.value = "10"; }
byId("teleop-ee-custom-row").hidden = true;
{ const el = byId("teleop-end-effector-custom-cm"); el.tagName = "INPUT"; el.type = "number"; el.value = "100"; }
{ const el = byId("teleop-frequency"); el.tagName = "INPUT"; el.type = "number"; el.value = "30"; }
seedSelect("teleop-control-scheme", "Standard", ["Standard", "Alternative", "Custom"]);
for (const input of ["grip", "trigger", "face_primary", "face_secondary", "thumbstick_y", "thumbstick_x"]) seedSelect(`teleop-binding-${input}`, STANDARD_BINDINGS[input], Object.values(STANDARD_BINDINGS));
await import("./app.js");
const core = await import("./dashboard_core.js");
for (let turn = 0; turn < 25; turn += 1) await Promise.resolve();
core.state.serverStatus = "idle";
core.state.revision = 1;
core.state.teleopOptions = {
  joint_movement_clamp: [...ORDER],
  end_effector_movement_clamp: [...ORDER],
  control_scheme: ["Standard", "Alternative", "Custom"],
  control_scheme_presets: { Standard: { ...STANDARD_BINDINGS }, Alternative: { ...STANDARD_BINDINGS } },
};
core.state.appliedMapping = { scheme: "Standard", bindings: { ...STANDARD_BINDINGS } };
core.state.mappingDraftActive = false;
for (const el of registry.values()) el.disabled = false;
const fail = (msg) => { console.log(`L3A-CLAMP FAIL ${msg}`); process.exit(1); };
const drain = async (turns = 50) => { for (let turn = 0; turn < turns; turn += 1) await Promise.resolve(); };
const settingPosts = () => posts.filter((post) => post.url === "/api/v1/teleop/settings");
const valueOf = () => byId("teleop-movement-clamps").value;
async function selectMode(value) {
  // The live dashboard re-enables controls on the confirming snapshot; the
  // offline harness has no poll, so restore the enabled state before each
  // intentional user change.
  for (const node of registry.values()) node.disabled = false;
  const before = settingPosts().length;
  const el = byId("teleop-movement-clamps");
  el.value = value;
  if (el.value !== value) fail(`${value} is not an offered option`);
  el.dispatchEvent({ type: "change", target: el, isTrusted: true });
  await drain();
  const fresh = settingPosts().slice(before);
  if (fresh.length !== 1) fail(`select ${value} posted ${fresh.length}, expected exactly one`);
  return fresh[0].body.payload;
}
// 1: selecting Custom posts once with the same token on BOTH fields and
// reveals both custom rows.
{
  const payload = await selectMode("Custom");
  if (valueOf() !== "Custom") fail(`value ${valueOf()}, expected Custom`);
  if (payload?.joint_movement_clamp !== "Custom" || payload?.end_effector_movement_clamp !== "Custom") {
    fail(`both-field payload wrong: ${JSON.stringify(payload)}`);
  }
  if (settingPosts().length !== 1) fail(`total posts ${settingPosts().length}, expected 1`);
}
// 2: clicks on the select post nothing (changes are the only path).
{
  for (const node of registry.values()) node.disabled = false;
  const before = settingPosts().length;
  const valueBefore = valueOf();
  const el = byId("teleop-movement-clamps");
  el.dispatchEvent({ type: "click", target: el, isTrusted: true });
  await drain();
  if (settingPosts().length !== before) fail("click on the select posted");
  if (valueOf() !== valueBefore) fail(`click moved the value to ${valueOf()}`);
}
if (byId("teleop-joint-custom-row").hidden !== false) fail("joint Custom row not revealed");
if (byId("teleop-ee-custom-row").hidden !== false) fail("EE Custom row not revealed");
// 3: a Mixed display (legacy split) survives with zero writes; an unrelated
// change posts the tracked pair and never Mixed.
{
  const el = byId("teleop-movement-clamps");
  el.append(new FakeOption("Mixed", "Mixed"));
  el.value = "Mixed";
  el.dataset.jointMode = "High";
  el.dataset.eeMode = "Medium";
  core.state.lastClampModes = { joint: "High", ee: "Medium" };
  if (settingPosts().length !== 1) fail("seeding Mixed posted");
  for (const node of registry.values()) node.disabled = false;
  const before = settingPosts().length;
  const other = byId("teleop-motion-smoothing");
  other.value = "Balanced";
  other.dispatchEvent({ type: "change", target: other, isTrusted: true });
  await drain();
  if (settingPosts().length - before !== 1) fail("unrelated change posted nothing");
  const payload = settingPosts().at(-1).body.payload;
  if (payload?.joint_movement_clamp !== "High" || payload?.end_effector_movement_clamp !== "Medium") {
    fail(`split pair not preserved: ${JSON.stringify(payload)}`);
  }
  if (valueOf() !== "Mixed") fail(`split display changed: ${valueOf()}`);
  for (const post of settingPosts()) {
    if (JSON.stringify(post.body?.payload).includes("Mixed")) fail("Mixed leaked into a POST");
  }
}
// 4: both custom values survive a Custom -> preset -> Custom trip together.
{
  byId("teleop-movement-clamps").value = "Custom";
  byId("teleop-joint-custom-deg").value = "7.5";
  byId("teleop-end-effector-custom-cm").value = "250";
  const intoCustom = await selectMode("Custom");
  if (valueOf() !== "Custom") fail(`did not reach Custom: ${valueOf()}`);
  if (intoCustom?.joint_movement_clamp_custom_deg !== 7.5) fail(`deg lost: ${JSON.stringify(intoCustom)}`);
  if (intoCustom?.end_effector_movement_clamp_custom_cm !== 25) fail(`mm->cm lost: ${JSON.stringify(intoCustom)}`);
  await selectMode("Low");
  if (byId("teleop-joint-custom-row").hidden !== true || byId("teleop-ee-custom-row").hidden !== true) {
    fail("preset did not hide both custom rows");
  }
  const backToCustom = await selectMode("Custom");
  if (valueOf() !== "Custom") fail(`did not return to Custom: ${valueOf()}`);
  if (byId("teleop-joint-custom-deg").value !== "7.5") fail("joint custom destroyed by the trip");
  if (byId("teleop-end-effector-custom-cm").value !== "250") fail("EE custom destroyed by the trip");
  if (backToCustom?.joint_movement_clamp_custom_deg !== 7.5) fail(`deg not reposted: ${JSON.stringify(backToCustom)}`);
  if (backToCustom?.end_effector_movement_clamp_custom_cm !== 25) fail(`mm->cm not reposted: ${JSON.stringify(backToCustom)}`);
  for (const post of settingPosts()) {
    if (JSON.stringify(post.body?.payload).includes("Mixed")) fail("Mixed leaked into a POST");
  }
}
console.log(`L3A-CLAMP PASS select=once click=silent mixed=display-only trip=retained posts=${settingPosts().length}`);
'''


# Real app.js scheme select path: canonical order, exactly-once POSTs,
# binding retention, Custom-only editor, guards.
SCHEME_HARNESS = r'''
const BINDING_ORDER = ["grip", "trigger", "face_primary", "face_secondary", "thumbstick_y", "thumbstick_x"];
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
    if (this._select) this._select.options = this._select.options.filter((item) => item !== this);
  }
}
class FakeElement {
  constructor(id, tag = "DIV", type = "") {
    this.id = id; this.tagName = tag; this.type = type;
    this._value = "";
    this.checked = false; this.disabled = false; this.hidden = false;
    this.textContent = ""; this.dataset = {}; this.options = [];
    this.listeners = {}; this.classList = { toggle() {}, add() {}, remove() {} };
    Object.defineProperty(this, "value", {
      get: () => {
        if (this.tagName === "SELECT" && this._value === "" && this.options.length) {
          return String(this.options[0].value);
        }
        return this._value;
      },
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
    this._value = "";
  }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  dispatchEvent(event) {
    for (const fn of documentListeners.get(event.type) ?? []) fn.call(document, event);
    for (const fn of this.listeners[event.type] ?? []) fn.call(this, event);
    return true;
  }
  matches(selector) { return selector.split(",").map((item) => item.trim()).includes(this.tagName.toLowerCase()) || selector.includes(this.tagName.toLowerCase()); }
  setAttribute() {} removeAttribute() {} closest() { return null; }
  replaceChildren(...items) { this.options = []; for (const item of items) this.append(item); }
  append(...items) { for (const item of items) { if (item?.tagName === "OPTION") { item._select = this; this.options.push(item); } } }
  remove() {} click() {}
}
function byId(id) { if (!registry.has(id)) registry.set(id, new FakeElement(id)); return registry.get(id); }
globalThis.document = {
  getElementById: byId,
  addEventListener(type, fn) { (documentListeners.get(type) ?? documentListeners.set(type, []).get(type)).push(fn); },
  createElement: (tag) => (String(tag).toUpperCase() === "OPTION" ? new FakeOption("", "") : new FakeElement("", String(tag).toUpperCase())),
  createTextNode: (value) => ({ textContent: value }),
  querySelector: (selector) => selector === "#control-panel > details.panel" ? teleopPanel : null,
  querySelectorAll: () => [],
  body: new FakeElement("body"), title: "",
};
globalThis.window = {
  addEventListener() {}, confirm: () => true, open: () => null,
  clearTimeout() {}, setTimeout() { return 0; },
};
const STANDARD = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
const ALTERNATIVE = { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
const ALL_ACTIONS = ["none", "engage", "gripper_analog", "gripper_open", "gripper_close", "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right"];
const COMPAT = {
  grip: ["none", "engage", "gripper_analog"],
  trigger: ["none", "engage", "gripper_analog"],
  face_primary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
  face_secondary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
  thumbstick_y: ["none", "gripper_analog", "wrist_roll_analog"],
  thumbstick_x: ["none", "gripper_analog", "wrist_roll_analog"],
};
function seedSelect(id, value, values) {
  const el = byId(id); el.tagName = "SELECT"; el.type = "select-one";
  el.replaceChildren();
  for (const action of values) el.append(new FakeOption(action, action));
  el.value = value;
}
seedSelect("teleop-workspace-scale", "1:1 (Normal)", ["1:1 (Normal)"]);
seedSelect("teleop-gripper-trigger", "Press Trigger to Open", ["Press Trigger to Open"]);
seedSelect("teleop-motion-smoothing", "Balanced", ["Balanced"]);
seedSelect("teleop-gripper-speed", "Normal", ["Normal"]);
seedSelect("teleop-wrist-roll-speed", "Normal", ["Normal"]);
seedSelect("teleop-natural-wrist-arc", "Off", ["Off", "On"]);
seedSelect("teleop-movement-clamps", "High", ["Off", "Low", "Medium", "High", "Custom"]);
byId("teleop-joint-custom-deg").value = "10";
byId("teleop-end-effector-custom-cm").value = "100";
byId("teleop-frequency").value = "30";
seedSelect("teleop-control-scheme", "Standard", ["Standard", "Alternative", "Custom"]);
for (const input of BINDING_ORDER) seedSelect(`teleop-binding-${input}`, STANDARD[input], ALL_ACTIONS);
byId("teleop-controls-main").hidden = false;
byId("teleop-mapping-subpage").hidden = true;
byId("teleop-control-bindings").hidden = true;
byId("teleop-status").textContent = "";
byId("teleop-control-mapping-status").textContent = "";
byId("teleop-mapping-notice").textContent = "";
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET").toUpperCase() === "POST") {
    posts.push({ url: String(url), body: JSON.parse(String(options.body || "{}")) });
    return { ok: true, status: 202, json: async () => ({ status: "accepted" }) };
  }
  throw new Error("poll intentionally offline in this DOM harness");
};
const core = await import("./dashboard_core.js");
await import("./app.js");
const fail = (message) => { console.log(`L3A-SCHEME FAIL ${message}`); process.exit(1); };
const drain = async (turns = 50) => { for (let turn = 0; turn < turns; turn += 1) await Promise.resolve(); };
await drain();
core.state.serverStatus = "idle";
core.state.revision = 1;
core.state.teleopOptions = {
  joint_movement_clamp: ["Off", "Low", "Medium", "High", "Custom"],
  end_effector_movement_clamp: ["Off", "Low", "Medium", "High", "Custom"],
  control_scheme: ["Standard", "Alternative", "Custom"],
  control_scheme_labels: { Standard: "Standard", Alternative: "Alternative", Custom: "Custom" },
  control_binding_actions: [...ALL_ACTIONS],
  control_action_labels: { none: "None (no action)", engage: "Clutch" },
  control_binding_input_labels: { grip: "Grip button", trigger: "Trigger", face_primary: "Face button A (primary)", face_secondary: "Face button B (secondary)", thumbstick_y: "Thumbstick Up / Down", thumbstick_x: "Thumbstick Left / Right" },
  control_binding_compatibility: COMPAT,
  control_analog_actions: ["gripper_analog", "wrist_roll_analog"],
  control_scheme_presets: { Standard: { ...STANDARD }, Alternative: { ...ALTERNATIVE } },
};
core.state.appliedMapping = { scheme: "Standard", bindings: { ...STANDARD } };
core.state.mappingDraftActive = false;
core.state.teleopPending = false;
core.state.pendingMappingDraft = null;
for (const el of registry.values()) el.disabled = false;
byId("teleop-controls-main").hidden = false;
byId("teleop-mapping-subpage").hidden = true;
const settingPosts = () => posts.filter((post) => post.url === "/api/v1/teleop/settings");
async function selectScheme(value) {
  // The live dashboard re-enables controls on the confirming snapshot; the
  // offline harness has no poll, so restore the enabled state before each
  // intentional user change.
  for (const node of registry.values()) node.disabled = false;
  const before = settingPosts().length;
  const el = byId("teleop-control-scheme");
  el.value = value;
  if (el.value !== value) fail(`${value} is not an offered scheme`);
  el.dispatchEvent({ type: "change", target: el, isTrusted: true });
  await drain();
  const fresh = settingPosts().slice(before);
  if (fresh.length !== 1) fail(`scheme select ${value} posted ${fresh.length}, expected exactly one`);
  return fresh[0].body.payload;
}
function adopt(payload) {
  // Emulate the snapshot poll adopting the confirmed send, exactly like
  // renderControlMapping copies settings into state.appliedMapping.
  core.state.appliedMapping = { scheme: payload.control_scheme, bindings: { ...payload.control_bindings } };
  byId("teleop-control-scheme").value = payload.control_scheme;
}
const expectBindings = (payload, expected, where) => {
  const keys = Object.keys(payload?.control_bindings || {}).sort();
  if (JSON.stringify(keys) !== JSON.stringify([...BINDING_ORDER].sort())) fail(`${where} keys wrong: ${JSON.stringify(keys)}`);
  for (const input of BINDING_ORDER) {
    if (payload?.control_bindings?.[input] !== expected[input]) {
      fail(`${where} binding ${input}=${payload?.control_bindings?.[input]}, expected ${expected[input]}`);
    }
  }
};
// 1: Standard -> Alternative posts once with the Alternative preset
// bindings; Alternative -> Custom keeps the applied bindings verbatim.
{
  let payload = await selectScheme("Alternative");
  if (payload?.control_scheme !== "Alternative") fail(`first select scheme ${payload?.control_scheme}, expected Alternative`);
  expectBindings(payload, ALTERNATIVE, "alternative");
  adopt(payload);
  payload = await selectScheme("Custom");
  if (payload?.control_scheme !== "Custom") fail(`second select scheme ${payload?.control_scheme}, expected Custom`);
  expectBindings(payload, ALTERNATIVE, "custom-retains-applied");
  adopt(payload);
}
// 2: Custom -> Standard carries the Standard preset bindings; the select
// shows the picked scheme.
{
  const payload = await selectScheme("Standard");
  if (payload?.control_scheme !== "Standard") fail(`select scheme ${payload?.control_scheme}, expected Standard`);
  expectBindings(payload, STANDARD, "wrap");
  adopt(payload);
  if (byId("teleop-control-scheme").value !== "Standard") {
    fail(`select value ${byId("teleop-control-scheme").value}, expected Standard`);
  }
}
// 3: a distinctive stored Custom map survives preset selections untouched:
// the Custom select carries the applied bindings verbatim, and the
// distinctive values never leak into a preset payload.
{
  const DISTINCT = { grip: "none", trigger: "engage", face_primary: "gripper_open", face_secondary: "none", thumbstick_y: "gripper_analog", thumbstick_x: "none" };
  core.state.appliedMapping = { scheme: "Custom", bindings: { ...DISTINCT } };
  byId("teleop-control-scheme").value = "Custom";
  let payload = await selectScheme("Standard");
  if (payload?.control_scheme !== "Standard") fail(`distinct select scheme ${payload?.control_scheme}`);
  expectBindings(payload, STANDARD, "distinct-standard");
  adopt(payload);
  payload = await selectScheme("Alternative");
  expectBindings(payload, ALTERNATIVE, "distinct-alternative");
  adopt(payload);
  payload = await selectScheme("Custom");
  if (payload?.control_scheme !== "Custom") fail(`distinct custom scheme ${payload?.control_scheme}`);
  expectBindings(payload, ALTERNATIVE, "distinct-custom");
}
// 4: the editor stays Custom-only and a valid draft applies exactly once.
{
  core.state.appliedMapping = { scheme: "Standard", bindings: { ...STANDARD } };
  byId("teleop-control-scheme").value = "Standard";
  const before = settingPosts().length;
  byId("teleop-mapping-open").dispatchEvent({ type: "click", target: byId("teleop-mapping-open"), isTrusted: true });
  await drain();
  if (settingPosts().length !== before) fail("non-Custom open posted");
  if (byId("teleop-mapping-subpage").hidden !== true) fail("non-Custom open showed the sub-page");
  if (core.state.mappingDraftActive !== false) fail("non-Custom open entered draft mode");
  core.state.appliedMapping = { scheme: "Custom", bindings: { ...STANDARD } };
  byId("teleop-mapping-open").dispatchEvent({ type: "click", target: byId("teleop-mapping-open"), isTrusted: true });
  await drain();
  if (core.state.mappingDraftActive !== true) fail("Custom open did not enter draft mode");
  if (settingPosts().length !== before) fail("Custom open posted");
  const applyBefore = settingPosts().length;
  byId("teleop-mapping-apply").dispatchEvent({ type: "click", target: byId("teleop-mapping-apply"), isTrusted: true });
  await drain();
  if (settingPosts().length - applyBefore !== 1) fail(`Apply posted ${settingPosts().length - applyBefore}, expected exactly one`);
  const payload = settingPosts().at(-1).body.payload;
  if (payload?.control_scheme !== "Custom") fail(`Apply scheme ${payload?.control_scheme}`);
  expectBindings(payload, STANDARD, "apply");
  byId("teleop-mapping-back").dispatchEvent({ type: "click", target: byId("teleop-mapping-back"), isTrusted: true });
  await drain();
}
// 5: disabled / in-flight / draft-open guards: the select path posts nothing.
{
  core.state.appliedMapping = { scheme: "Standard", bindings: { ...STANDARD } };
  byId("teleop-control-scheme").value = "Standard";
  core.state.mappingDraftActive = false;
  core.state.teleopPending = false;
  const guardSelect = async (setup, where) => {
    for (const node of registry.values()) node.disabled = false;
    setup();
    const before = settingPosts().length;
    const el = byId("teleop-control-scheme");
    el.value = "Alternative";
    el.dispatchEvent({ type: "change", target: el, isTrusted: true });
    await drain();
    if (settingPosts().length !== before) fail(`${where} posted`);
    for (const node of registry.values()) node.disabled = false;
    core.state.teleopPending = false;
  };
  await guardSelect(() => { byId("teleop-control-scheme").disabled = true; }, "disabled select");
  await guardSelect(() => { core.state.teleopPending = true; }, "in-flight select");
  if (core.state.pendingMappingDraft !== null && core.state.pendingMappingDraft !== undefined) {
    fail("in-flight select stranded a staged draft");
  }
  await guardSelect(() => { core.state.mappingDraftActive = true; }, "draft-open select");
  core.state.mappingDraftActive = false;
}
console.log(`L3A-SCHEME PASS select+retention=once-each tokens=canonical retention=verbatim editor=custom-once guards=held posts=${settingPosts().length}`);
'''


# Real dashboard_view.js render: scheme select/open/summary per scheme, the
# truthful teleop copy (idle + running), Mixed stability, performance rows.
VIEW_HARNESS = r'''
const registry = new Map();
class El {
  constructor(id, tag = "DIV", type = "") { this.id = id; this.tagName = tag; this.type = type; this.value = ""; this.checked = false; this.disabled = false; this.hidden = false; this.textContent = ""; this.dataset = {}; this.options = []; this.classList = { toggle() {} }; }
  setAttribute() {} removeAttribute() {}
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
let fetchCalls = 0;
globalThis.fetch = async () => { fetchCalls += 1; throw new Error("render must not fetch"); };
globalThis.document = {
  getElementById: byId,
  createElement: (tag) => {
    const el = new El("", String(tag).toUpperCase());
    if (el.tagName === "OPTION") el.remove = () => removeOption(el);
    return el;
  },
  querySelectorAll: () => [], querySelector: () => null,
};
globalThis.window = {};
const core = await import("./dashboard_core.js");
const { renderTeleop, renderTeleopPerformance } = await import("./dashboard_view.js");
const fail = (message) => { console.log(`L3A-VIEW FAIL ${message}`); process.exit(1); };
for (const id of ["teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed", "teleop-wrist-roll-speed", "teleop-natural-wrist-arc", "teleop-control-scheme", "teleop-binding-grip", "teleop-binding-trigger", "teleop-binding-face_primary", "teleop-binding-face_secondary", "teleop-binding-thumbstick_y", "teleop-binding-thumbstick_x"]) { const el = byId(id); el.tagName = "SELECT"; el.type = "select-one"; }
{ const el = byId("teleop-movement-clamps"); el.tagName = "SELECT"; el.type = "select-one"; }
for (const id of ["teleop-binding-grip-label", "teleop-binding-trigger-label", "teleop-binding-face_primary-label", "teleop-binding-face_secondary-label", "teleop-binding-thumbstick_y-label", "teleop-binding-thumbstick_x-label"]) byId(id);
for (const id of ["teleop-joint-custom-deg", "teleop-end-effector-custom-cm", "teleop-frequency"]) { const el = byId(id); el.tagName = "INPUT"; el.type = "number"; }
for (const id of ["teleop-joint-custom-row", "teleop-ee-custom-row", "teleop-controls-main", "teleop-mapping-open", "teleop-mapping-subpage", "teleop-mapping-back", "teleop-mapping-apply", "teleop-mapping-notice", "teleop-control-bindings", "teleop-mapping-summary", "teleop-gripper-trigger-row", "teleop-gripper-speed-row", "teleop-wrist-roll-speed-row", "teleop-control-mapping-status", "teleop-status", "teleop-performance-list", "diagnostic-capture-start", "diagnostic-capture-stop", "diagnostic-capture-status"]) byId(id);
const OPTIONS = {
  workspace_scale: ["1:1 (Normal)"], gripper_trigger_mode: ["Press Trigger to Open"], motion_smoothing: ["Balanced"], gripper_speed_mode: ["Normal"], wrist_roll_speed_mode: ["Normal"],
  natural_wrist_arc: ["Off", "On"],
  joint_movement_clamp: ["Off", "Low", "Medium", "High", "Custom"],
  end_effector_movement_clamp: ["Off", "Low", "Medium", "High", "Custom"],
  control_scheme: ["Standard", "Alternative", "Custom"],
  control_scheme_labels: { Standard: "Standard", Alternative: "Alternative", Custom: "Custom" },
  control_binding_inputs: ["grip", "trigger", "face_primary", "face_secondary", "thumbstick_y", "thumbstick_x"],
  control_binding_input_labels: { grip: "Grip button", trigger: "Trigger", face_primary: "Face button A (primary)", face_secondary: "Face button B (secondary)", thumbstick_y: "Thumbstick Up / Down", thumbstick_x: "Thumbstick Left / Right" },
  control_binding_actions: ["none", "engage", "gripper_analog", "gripper_open", "gripper_close", "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right"],
  control_action_labels: { none: "None (no action)", engage: "Clutch", gripper_analog: "Gripper (analog)", gripper_open: "Gripper open (digital)", gripper_close: "Gripper close (digital)", wrist_roll_analog: "Wrist roll (analog)", wrist_roll_left: "Wrist roll left (digital)", wrist_roll_right: "Wrist roll right (digital)" },
  control_binding_compatibility: {
    grip: ["none", "engage", "gripper_analog"],
    trigger: ["none", "engage", "gripper_analog"],
    face_primary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    face_secondary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    thumbstick_y: ["none", "gripper_analog", "wrist_roll_analog"],
    thumbstick_x: ["none", "gripper_analog", "wrist_roll_analog"],
  },
  control_analog_actions: ["gripper_analog", "wrist_roll_analog"],
  control_engage_inputs: ["grip", "trigger", "face_primary", "face_secondary"],
  control_scheme_presets: {
    Standard: { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" },
    Alternative: { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" },
  },
};
const BASE = { workspace_scale: "1:1 (Normal)", gripper_trigger_mode: "Press Trigger to Open", motion_smoothing: "Balanced", gripper_speed_mode: "Normal", wrist_roll_speed_mode: "Normal", natural_wrist_arc: "Off", joint_movement_clamp: "High", joint_movement_clamp_custom_deg: 10, end_effector_movement_clamp: "High", end_effector_movement_clamp_custom_cm: 10, teleop_frequency: 30 };
const STANDARD_BINDINGS = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
core.state.serverStatus = "idle";
core.state.teleopPending = false;
core.state.teleopDirty = false;
core.state.mappingDraftActive = false;
core.state.capabilities = null;
core.state.revision = 1;
// 1: per-scheme select/open/summary. The select value follows the applied
// scheme with the server-provided options; the Custom-only editor entry
// stays disabled until Custom. No bracket labels anywhere.
for (const [scheme, summary] of [
  ["Standard", "Applied: Standard. Control Scheme options: Standard → Alternative → Custom. Select Custom to edit bindings."],
  ["Alternative", "Applied: Alternative. Control Scheme options: Standard → Alternative → Custom. Select Custom to edit bindings."],
  ["Custom", "Applied: Custom. Select Edit Custom Mapping to change bindings."],
]) {
  const bindings = scheme === "Alternative"
    ? { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" }
    : { ...STANDARD_BINDINGS };
  renderTeleop({ ...BASE, control_scheme: scheme, control_bindings: bindings, effective_control_scheme: scheme, effective_control_bindings: bindings, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 1);
  if (byId("teleop-control-scheme").value !== scheme) fail(`${scheme} value: ${byId("teleop-control-scheme").value}`);
  const offered = byId("teleop-control-scheme").options.map((option) => String(option.value)).join(",");
  if (offered !== "Standard,Alternative,Custom") fail(`${scheme} options: ${offered}`);
  if (byId("teleop-mapping-open").disabled !== (scheme !== "Custom")) fail(`${scheme} open gating wrong`);
  if (byId("teleop-mapping-summary").textContent !== summary) fail(`${scheme} summary: ${byId("teleop-mapping-summary").textContent}`);
}
// 2: truthful teleop copy. Idle: immediate apply, frequency restart-gated.
renderTeleop({ ...BASE, control_scheme: "Standard", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 2);
if (byId("teleop-status").textContent !== "Changes apply immediately unless noted. Control frequency requires a server restart.") {
  fail(`idle copy: ${byId("teleop-status").textContent}`);
}
// Running with live support: applied live. Running without it: stopped-gated.
core.state.serverStatus = "running";
core.state.capabilities = { commands: new Set(), reads: new Set(), features: { teleop_live: true } };
renderTeleop({ ...BASE, control_scheme: "Standard", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 3);
if (byId("teleop-status").textContent !== "Changes are applied live.") fail(`live copy: ${byId("teleop-status").textContent}`);
core.state.capabilities = { commands: new Set(), reads: new Set(), features: {} };
renderTeleop({ ...BASE, control_scheme: "Standard", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 4);
if (byId("teleop-status").textContent !== "Stop the server before changing teleoperation settings.") {
  fail(`stopped-gated copy: ${byId("teleop-status").textContent}`);
}
core.state.serverStatus = "idle";
core.state.capabilities = null;
// 3: a mismatched snapshot renders the transient Mixed option and stays
// Mixed across renders with zero writes (display-only, never written back).
{
  const split = { ...BASE, joint_movement_clamp: "High", end_effector_movement_clamp: "Medium" };
  renderTeleop(split, OPTIONS, 5);
  if (byId("teleop-movement-clamps").value !== "Mixed") fail(`mixed value: ${byId("teleop-movement-clamps").value}`);
  if (!byId("teleop-movement-clamps").options.some((option) => String(option.value) === "Mixed")) fail("mixed transient option missing");
  renderTeleop(split, OPTIONS, 6);
  if (byId("teleop-movement-clamps").value !== "Mixed") fail(`mixed value drifted: ${byId("teleop-movement-clamps").value}`);
  if (fetchCalls !== 0) fail(`render wrote: fetchCalls=${fetchCalls}`);
}
// 4: the audited performance rows stay rendered (with values live, with the
// unavailable fallback idle). No jitter test action exists: only these rows.
{
  const rowsOf = () => byId("teleop-performance-list").children.map((row) => [
    row.children[0].textContent, row.children[1].textContent,
  ]);
  renderTeleopPerformance({ session_active: true, teleop_metrics: { target: 30, actual: 29.8, work: 2.1, jitter_p95: 1.5, overruns: 3 }, clamp_events: 0, capture: {} }, "running");
  const live = Object.fromEntries(rowsOf());
  if (live["Jitter p95"] !== "1.5 ms") fail(`live jitter row: ${JSON.stringify(live)}`);
  if (live["Overruns"] !== "3") fail(`live overruns row: ${JSON.stringify(live)}`);
  renderTeleopPerformance({}, "idle");
  const idle = Object.fromEntries(rowsOf());
  if (!("Jitter p95" in idle)) fail("idle jitter row missing");
  if (!("Overruns" in idle)) fail("idle overruns row missing");
  if (fetchCalls !== 0) fail(`performance render wrote: fetchCalls=${fetchCalls}`);
}
console.log("L3A-VIEW PASS scheme+copy+mixed+performance ok");
'''


class ClampSelectNodeTests(unittest.TestCase):
    def test_select_posts_once_while_clicks_stay_silent(self):
        _run_harness(CLAMP_SELECT_HARNESS, "L3A-CLAMP PASS", "l3a-clamp-")


class SchemeSelectNodeTests(unittest.TestCase):
    def test_order_retention_gating_and_guards(self):
        _run_harness(SCHEME_HARNESS, "L3A-SCHEME PASS", "l3a-scheme-")


class OperatorViewNodeTests(unittest.TestCase):
    def test_scheme_copy_mixed_and_performance_render(self):
        _run_harness(VIEW_HARNESS, "L3A-VIEW PASS", "l3a-view-")


if __name__ == "__main__":
    unittest.main()

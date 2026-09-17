"""Phase C coverage for B7 configurable controller mapping (desktop dashboard).

Exercises only ``launcher/web_dashboard/*``: the Controller Mapping section
inside the Teleoperation Controls settings-stack, its snapshot-driven
rendering, and its teleop save wiring. Static-source assertions pin the
structure and the visibility/payload contracts; DOM-seeded node harnesses
drive the real ``app.js`` change path and the real ``dashboard_view.js``
``renderTeleop`` without a browser. Skips the node harnesses when node is
unavailable.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = PROJECT_ROOT / "launcher" / "web_dashboard"
SCRIPT_FILES = ("dashboard_core.js", "dashboard_view.js", "app.js", "edit_guard.js")

# Editor display order mandated by the Phase C deliverable.
BINDING_ORDER = (
    "grip",
    "trigger",
    "face_primary",
    "face_secondary",
    "thumbstick_left",
    "thumbstick_right",
    "thumbstick_up",
    "thumbstick_down",
    "thumbstick_x",
)

BINDING_IDS = [f"teleop-binding-{name}" for name in BINDING_ORDER]


def _dashboard_script() -> str:
    return "\n".join(
        (DASHBOARD / name).read_text(encoding="utf-8") for name in SCRIPT_FILES
    )


def _element_ids(html: str) -> list[str]:
    identifiers: list[str] = []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            identifiers.extend(value for name, value in attrs if name == "id")

    Parser().feed(html)
    return identifiers


class ControllerMappingStructureTests(unittest.TestCase):
    def test_mapping_section_lives_inside_the_teleop_settings_stack(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        stack_start = html.index('<div class="settings-stack">')
        stack_end = html.index("<p class=\"hint\">Joint and end-effector clamp references")
        stack = html[stack_start:stack_end]
        self.assertIn('<h3 class="wrist-section-heading">Controller Mapping</h3>', stack)
        self.assertIn(
            '<label class="wrist-row">Control Scheme: <select id="teleop-control-scheme"',
            stack,
        )
        self.assertIn('<div id="teleop-control-bindings" class="wrist-row" hidden>', stack)
        self.assertIn(
            '<p id="teleop-control-mapping-status" class="status-line wrist-row"',
            stack,
        )
        for binding_id in BINDING_IDS:
            self.assertIn(f'id="{binding_id}"', stack)

    def test_no_new_details_panel_and_control_panel_selector_intact(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        # Teleoperation Controls, Camera Roles, Calibration, System Health.
        self.assertEqual(html.count('<details class="panel">'), 4)
        script = _dashboard_script()
        self.assertIn('document.querySelector("#control-panel > details.panel")', script)

    def test_all_mapping_element_ids_are_unique(self):
        self.assertEqual(
            len(_element_ids((DASHBOARD / "index.html").read_text(encoding="utf-8"))),
            len(set(_element_ids((DASHBOARD / "index.html").read_text(encoding="utf-8")))),
        )

    def test_binding_editor_row_order_matches_the_deliverable(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        found = [binding_id for binding_id in BINDING_IDS if f'id="{binding_id}"' in html]
        self.assertEqual(found, BINDING_IDS)
        positions = [html.index(f'id="{binding_id}"') for binding_id in BINDING_IDS]
        self.assertEqual(positions, sorted(positions))

    def test_gripper_rows_have_toggleable_ids(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="teleop-gripper-trigger-row"', html)
        self.assertIn('id="teleop-gripper-speed-row"', html)
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".control-binding-row", styles)


class ControllerMappingRenderTests(unittest.TestCase):
    def test_scheme_and_bindings_render_from_snapshot_options(self):
        script = _dashboard_script()
        for key in (
            "options.control_scheme",
            "options.control_scheme_labels",
            "options.control_binding_compatibility",
            "options.control_binding_actions",
            "options.control_action_labels",
            "settings.control_scheme",
            "settings.control_bindings",
        ):
            self.assertIn(key, script)
        self.assertIn("function renderControlMapping(settings, options, revision", script)

    def test_dashboard_does_not_hard_code_compatibility_or_validation(self):
        script = _dashboard_script()
        self.assertNotIn("CONTROL_BINDING_COMPATIBILITY", script)
        self.assertNotIn("exactly one input must map to engage", script)
        self.assertNotIn("must be none when thumbstick_left", script)
        self.assertIn("settings.control_bindings_valid", script)
        self.assertIn("settings.control_bindings_errors", script)
        self.assertIn("settings.effective_control_bindings", script)
        # The editor warning follows the desired-draft validity, exposed
        # separately from the applied validity above.
        self.assertIn("settings.draft_control_bindings_valid", script)
        self.assertIn("settings.draft_control_bindings_errors", script)

    def test_editor_and_contextual_visibility_rules_are_snapshot_driven(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        render = view.split("function renderControlMapping")[1].split(
            "function renderTeleop", 1
        )[0]
        # Custom-only editor follows the selected (guard-owned DOM) scheme.
        self.assertIn('editor.hidden = schemeSelect.value !== "Custom"', render)
        # Contextual gripper rows follow the backend-computed effective mapping.
        self.assertIn('effectiveActions.includes("gripper_analog")', render)
        self.assertIn('"gripper_open"', render)
        self.assertIn('"gripper_close"', render)
        self.assertIn("triggerRow.hidden = !hasAnalogGripper", render)
        self.assertIn("speedRow.hidden = !hasAnyGripperMotion", render)

    def test_invalid_draft_fallback_message_rendering(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        self.assertIn(
            "Mapping invalid — Standard fallback is currently effective", view
        )
        self.assertIn("Custom mapping valid.", view)

    def test_mapping_controls_share_the_teleop_guard_transaction(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        self.assertIn('"teleop-control-scheme"', view)
        self.assertIn('values["teleop-control-scheme"] = desired.control_scheme', view)
        for binding_id in BINDING_IDS:
            self.assertIn(f'"{binding_id}"', view)


class ControllerMappingPayloadTests(unittest.TestCase):
    def test_mapping_controls_join_teleop_ids_and_read_logic(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        teleop_ids = app.split("const TELEOP_IDS", 1)[1].split("];", 1)[0]
        self.assertIn('"teleop-control-scheme"', teleop_ids)
        for binding_id in BINDING_IDS:
            self.assertIn(f'"{binding_id}"', teleop_ids)
        read_values = app.split("function readTeleopValues()", 1)[1].split(
            "function teleopChanged()", 1
        )[0]
        self.assertIn('"teleop-control-scheme": readControlValue', read_values)
        self.assertIn("CONTROL_BINDING_IDS", read_values)
        # Hidden rows are read unconditionally: no hidden/disabled gate here.
        self.assertNotIn("hidden", read_values)

    def test_save_payload_appends_mapping_keys_without_reordering(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        save_teleop = app.split("async function saveTeleop()")[1].split(
            "async function ", 1
        )[0]
        self.assertIn('control_scheme: values["teleop-control-scheme"]', save_teleop)
        self.assertIn("control_bindings: Object.fromEntries(CONTROL_BINDING_IDS.map", save_teleop)
        self.assertIn("elements: TELEOP_IDS", save_teleop)
        workspace = save_teleop.index('workspace_scale: values["teleop-workspace-scale"]')
        frequency = save_teleop.index('teleop_frequency: values["teleop-frequency"]')
        scheme = save_teleop.index('control_scheme: values["teleop-control-scheme"]')
        bindings = save_teleop.index("control_bindings: Object.fromEntries")
        self.assertLess(workspace, frequency)
        self.assertLess(frequency, scheme)
        self.assertLess(scheme, bindings)

    def test_scheme_change_syncs_the_editor_through_the_teleop_listener(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertIn("function syncControlMappingVisibility()", app)
        self.assertIn('if (target.id === "teleop-control-scheme") {', app)
        self.assertIn("syncControlMappingVisibility();", app)


APP_WIRING_HARNESS = r'''
const BINDING_ORDER = __BINDING_ORDER__;
const posts = [];
const registry = new Map();
const documentListeners = new Map();
const teleopPanel = { contains: (target) => typeof target?.id === "string" && target.id.startsWith("teleop-") };
class FakeElement {
  constructor(id, tag = "DIV", type = "") {
    this.id = id; this.tagName = tag; this.type = type; this.value = "";
    this.checked = false; this.disabled = false; this.hidden = false;
    this.textContent = ""; this.dataset = {}; this.options = [];
    this.listeners = {}; this.classList = { toggle() {}, add() {}, remove() {} };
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
  append(...items) { for (const item of items) { if (item?.tagName === "OPTION") this.options.push(item); } }
  remove() {} click() {}
}
function byId(id) { if (!registry.has(id)) registry.set(id, new FakeElement(id)); return registry.get(id); }
globalThis.document = {
  getElementById: byId,
  addEventListener(type, fn) { (documentListeners.get(type) ?? documentListeners.set(type, []).get(type)).push(fn); },
  createElement: (tag) => new FakeElement("", String(tag).toUpperCase()),
  createTextNode: (value) => ({ textContent: value }),
  querySelector: (selector) => selector === "#control-panel > details.panel" ? teleopPanel : null,
  querySelectorAll: () => [],
  body: new FakeElement("body"), title: "",
};
globalThis.window = {
  addEventListener() {}, confirm: () => true, open: () => null,
  clearTimeout() {}, setTimeout() { return 0; },
};
const STANDARD = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_x: "wrist_roll_analog", thumbstick_left: "none", thumbstick_right: "none", thumbstick_up: "none", thumbstick_down: "none" };
function seedSelect(id, value) { const el = byId(id); el.tagName = "SELECT"; el.type = "select-one"; el.value = value; }
seedSelect("teleop-workspace-scale", "1:1 (Normal)");
seedSelect("teleop-control-scheme", "Standard");
for (const input of BINDING_ORDER) seedSelect(`teleop-binding-${input}`, STANDARD[input]);
byId("teleop-control-bindings").hidden = true;
byId("teleop-status").textContent = "";
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET").toUpperCase() === "POST") {
    posts.push({ url: String(url), body: JSON.parse(String(options.body || "{}")) });
    return { ok: true, status: 202, json: async () => ({ status: "accepted" }) };
  }
  throw new Error("poll intentionally offline in this DOM harness");
};
const { guard } = await import("./edit_guard.js");
await import("./app.js");
const fail = (message) => { console.log(`MAPPING-POST FAIL ${message}`); process.exit(1); };
const ALL_TELEOP_IDS = ["teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed", "teleop-wrist-pivot-compensation", "teleop-natural-wrist-arc", "teleop-joint-movement-clamp", "teleop-joint-custom-deg", "teleop-end-effector-movement-clamp", "teleop-end-effector-custom-cm", "teleop-frequency", "teleop-control-scheme", ...BINDING_ORDER.map((input) => `teleop-binding-${input}`)];
const domValues = () => Object.fromEntries(ALL_TELEOP_IDS.map((id) => [id, byId(id).value]));
let revision = 0;
const settle = async (label) => {
  for (let turn = 0; turn < 12; turn += 1) await Promise.resolve();
  const result = guard.confirmPendingGroup(domValues(), ++revision);
  if (!result.confirmed) fail(`${label} did not confirm its pending edit`);
  for (const id of ALL_TELEOP_IDS) if (guard.phaseOf(byId(id)) !== "clean") fail(`${id} remained ${guard.phaseOf(byId(id))}`);
  for (const id of ALL_TELEOP_IDS) byId(id).disabled = false;
};
const sendChange = async (id, value) => {
  const before = posts.length;
  const el = byId(id);
  el.value = value;
  el.dispatchEvent({ type: "change", target: el, isTrusted: true });
  for (let turn = 0; turn < 12; turn += 1) await Promise.resolve();
  if (posts.length !== before + 1) fail(`${id}=${value} expected exactly one POST, saw ${posts.length - before}`);
  const post = posts.at(-1);
  if (post.url !== "/api/v1/teleop/settings") fail(`${id} posted to ${post.url}`);
  return post.body.payload;
};
// 1: picking Custom posts the scheme plus the full 9-input bindings object.
{
  const payload = await sendChange("teleop-control-scheme", "Custom");
  if (payload?.control_scheme !== "Custom") fail(`scheme missing/wrong: ${JSON.stringify(payload)}`);
  for (const input of BINDING_ORDER) {
    if (payload?.control_bindings?.[input] !== STANDARD[input]) fail(`binding ${input} missing/wrong: ${JSON.stringify(payload?.control_bindings)}`);
  }
  if (byId("teleop-control-bindings").hidden !== false) fail("editor did not open for Custom");
  await settle("scheme Custom");
}
// 2: editing one binding posts the updated object; the scheme rides along.
{
  const payload = await sendChange("teleop-binding-trigger", "none");
  if (payload?.control_bindings?.trigger !== "none") fail(`trigger edit missing: ${JSON.stringify(payload?.control_bindings)}`);
  if (payload?.control_scheme !== "Custom") fail(`scheme lost on binding edit: ${JSON.stringify(payload)}`);
  await settle("binding trigger=none");
}
// 3: leaving Custom hides the editor but still submits the hidden values.
{
  const payload = await sendChange("teleop-control-scheme", "Standard");
  if (payload?.control_scheme !== "Standard") fail(`scheme missing/wrong: ${JSON.stringify(payload)}`);
  if (payload?.control_bindings?.trigger !== "none") fail(`hidden binding value lost: ${JSON.stringify(payload?.control_bindings)}`);
  if (byId("teleop-control-bindings").hidden !== true) fail("editor did not hide for Standard");
  await settle("scheme Standard");
}
console.log(`MAPPING-POST PASS posts=${posts.length} guard=clean editor=ok hidden-submit=ok`);
'''

VIEW_RENDER_HARNESS = r'''
const registry = new Map();
class El {
  constructor(id, tag = "DIV", type = "") { this.id = id; this.tagName = tag; this.type = type; this.value = ""; this.checked = false; this.disabled = false; this.hidden = false; this.textContent = ""; this.dataset = {}; this.options = []; this.classList = { toggle() {} }; }
  replaceChildren(...children) { this.options = []; this.children = []; for (const child of children) this.append(child); }
  append(...children) { for (const child of children) { (this.children ??= []).push(child); if (child.tagName === "OPTION") this.options.push(child); } }
}
const byId = (id) => { if (!registry.has(id)) registry.set(id, new El(id)); return registry.get(id); };
globalThis.document = { getElementById: byId, createElement: (tag) => new El("", tag.toUpperCase()), querySelectorAll: () => [] };
globalThis.window = {};
const { renderTeleop } = await import("./dashboard_view.js");
const fail = (message) => { console.log(`MAPPING-VIEW FAIL ${message}`); process.exit(1); };
for (const id of ["teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed", "teleop-wrist-pivot-compensation", "teleop-natural-wrist-arc", "teleop-joint-movement-clamp", "teleop-end-effector-movement-clamp", "teleop-control-scheme", "teleop-binding-grip", "teleop-binding-trigger", "teleop-binding-face_primary", "teleop-binding-face_secondary", "teleop-binding-thumbstick_x", "teleop-binding-thumbstick_left", "teleop-binding-thumbstick_right", "teleop-binding-thumbstick_up", "teleop-binding-thumbstick_down"]) { const el = byId(id); el.tagName = "SELECT"; el.type = "select-one"; }
for (const id of ["teleop-joint-custom-deg", "teleop-end-effector-custom-cm", "teleop-frequency"]) { const el = byId(id); el.tagName = "INPUT"; el.type = "number"; }
for (const id of ["teleop-joint-custom-row", "teleop-ee-custom-row", "teleop-wrist-pivot-hint", "teleop-control-bindings", "teleop-gripper-trigger-row", "teleop-gripper-speed-row", "teleop-control-mapping-status", "teleop-status"]) byId(id);
const OPTIONS = {
  workspace_scale: ["1:1 (Normal)"], gripper_trigger_mode: ["Press Trigger to Open"], motion_smoothing: ["Balanced"], gripper_speed_mode: ["Normal"],
  wrist_pivot_compensation: ["Off"], natural_wrist_arc: ["Off"], joint_movement_clamp: ["High"], end_effector_movement_clamp: ["High"],
  control_scheme: ["Standard", "Alternative", "Custom"],
  control_scheme_labels: { Standard: "Standard (grip clutch, analog trigger/roll)", Alternative: "Alternative (grip clutch, face-button gripper)", Custom: "Custom (user-defined bindings)" },
  control_binding_actions: ["none", "engage", "gripper_analog", "gripper_open", "gripper_close", "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right"],
  control_action_labels: { none: "None (no action)", engage: "Engage/disengage teleoperation", gripper_analog: "Gripper (analog)", gripper_open: "Gripper open (digital)", gripper_close: "Gripper close (digital)", wrist_roll_analog: "Wrist roll (analog)", wrist_roll_left: "Wrist roll left (digital)", wrist_roll_right: "Wrist roll right (digital)" },
  control_binding_compatibility: {
    grip: ["none", "engage", "gripper_open", "gripper_close"],
    trigger: ["none", "engage", "gripper_analog"],
    face_primary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    face_secondary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    thumbstick_x: ["none", "wrist_roll_analog"],
    thumbstick_left: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    thumbstick_right: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    thumbstick_up: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    thumbstick_down: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
  },
};
const BASE = { workspace_scale: "1:1 (Normal)", gripper_trigger_mode: "Press Trigger to Open", motion_smoothing: "Balanced", gripper_speed_mode: "Normal", wrist_pivot_compensation: "Off", natural_wrist_arc: "Off", joint_movement_clamp: "High", joint_movement_clamp_custom_deg: 10, end_effector_movement_clamp: "High", end_effector_movement_clamp_custom_cm: 10, teleop_frequency: 30 };
const STANDARD_BINDINGS = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_x: "wrist_roll_analog", thumbstick_left: "none", thumbstick_right: "none", thumbstick_up: "none", thumbstick_down: "none" };
const ALTERNATIVE_BINDINGS = { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_x: "wrist_roll_analog", thumbstick_left: "none", thumbstick_right: "none", thumbstick_up: "none", thumbstick_down: "none" };
// 1: Standard — analog trigger row and speed row visible, editor hidden, no mapping notice.
renderTeleop({ ...BASE, control_scheme: "Standard", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 1);
if (byId("teleop-control-scheme").value !== "Standard") fail("scheme value not applied");
if (byId("teleop-binding-trigger").options.length !== 3) fail(`trigger options not from compatibility: ${byId("teleop-binding-trigger").options.length}`);
if (byId("teleop-binding-trigger").value !== "gripper_analog") fail("trigger binding not applied");
if (byId("teleop-control-bindings").hidden !== true) fail("editor shown for Standard");
if (byId("teleop-gripper-trigger-row").hidden !== false) fail("trigger row hidden for Standard");
if (byId("teleop-gripper-speed-row").hidden !== false) fail("speed row hidden for Standard");
if (byId("teleop-control-mapping-status").textContent !== "") fail("mapping notice shown for Standard");
// 2: Alternative — no analog gripper: trigger row hides, speed row stays.
renderTeleop({ ...BASE, control_scheme: "Alternative", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Alternative", effective_control_bindings: { ...ALTERNATIVE_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 2);
if (byId("teleop-gripper-trigger-row").hidden !== true) fail("trigger row shown for Alternative");
if (byId("teleop-gripper-speed-row").hidden !== false) fail("speed row hidden for Alternative");
if (byId("teleop-control-bindings").hidden !== true) fail("editor shown for Alternative");
// 3: Custom invalid draft — Standard fallback effective, editor open, fallback notice names the error.
renderTeleop({ ...BASE, control_scheme: "Custom", control_bindings: { ...STANDARD_BINDINGS, grip: "none" }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: false, control_bindings_errors: [{ input: "grip", message: "exactly one input must map to engage, found 0" }] }, OPTIONS, 3);
if (byId("teleop-control-bindings").hidden !== false) fail("editor hidden for Custom");
if (byId("teleop-gripper-trigger-row").hidden !== false) fail("trigger row hidden under Standard fallback");
const invalidText = byId("teleop-control-mapping-status").textContent;
if (!invalidText.startsWith("Mapping invalid — Standard fallback is currently effective")) fail(`fallback notice wrong: ${invalidText}`);
if (!invalidText.includes("grip")) fail(`fallback notice lost the error detail: ${invalidText}`);
// 4: Custom valid analog draft — neutral confirmation, both gripper rows visible.
const CUSTOM_ANALOG = { ...STANDARD_BINDINGS, face_primary: "gripper_close" };
renderTeleop({ ...BASE, control_scheme: "Custom", control_bindings: { ...CUSTOM_ANALOG }, effective_control_scheme: "Custom", effective_control_bindings: { ...CUSTOM_ANALOG }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 4);
if (byId("teleop-control-mapping-status").textContent !== "Custom mapping valid.") fail("valid Custom notice wrong");
if (byId("teleop-gripper-trigger-row").hidden !== false) fail("trigger row hidden for analog Custom");
if (byId("teleop-gripper-speed-row").hidden !== false) fail("speed row hidden for analog Custom");
// 5: Custom valid draft with no gripper motion — both contextual rows hide.
const NO_GRIPPER = { grip: "engage", trigger: "none", face_primary: "none", face_secondary: "none", thumbstick_x: "wrist_roll_analog", thumbstick_left: "none", thumbstick_right: "none", thumbstick_up: "none", thumbstick_down: "none" };
renderTeleop({ ...BASE, control_scheme: "Custom", control_bindings: { ...NO_GRIPPER }, effective_control_scheme: "Custom", effective_control_bindings: { ...NO_GRIPPER }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 5);
if (byId("teleop-gripper-trigger-row").hidden !== true) fail("trigger row shown without analog gripper");
if (byId("teleop-gripper-speed-row").hidden !== true) fail("speed row shown without gripper motion");
// 6: Quest-applied Standard with an invalid desired Custom draft — the
// contextual rows follow the APPLIED effective mapping (trigger visible)
// while the editor still warns about the DESIRED draft.
renderTeleop({ ...BASE, control_scheme: "Custom", control_bindings: { ...STANDARD_BINDINGS, grip: "none" }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [], draft_control_bindings_valid: false, draft_control_bindings_errors: [{ input: "grip", message: "exactly one input must map to engage, found 0" }] }, OPTIONS, 6);
if (byId("teleop-gripper-trigger-row").hidden !== false) fail("trigger row hidden under applied Standard");
if (byId("teleop-control-bindings").hidden !== false) fail("editor hidden for Custom draft");
const draftText = byId("teleop-control-mapping-status").textContent;
if (!draftText.startsWith("Mapping invalid — Standard fallback is currently effective")) fail(`draft warning wrong: ${draftText}`);
if (!draftText.includes("grip")) fail(`draft warning lost the error detail: ${draftText}`);
console.log("MAPPING-VIEW PASS standard/alternative/custom-invalid/custom-valid/no-gripper ok");
'''


def _copy_dashboard(destination: Path) -> None:
    for name in SCRIPT_FILES:
        (destination / name).write_text(
            (DASHBOARD / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    (destination / "package.json").write_text('{"type":"module"}', encoding="utf-8")


def _run_harness(harness: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="b7-mapping-") as raw:
        directory = Path(raw)
        _copy_dashboard(directory)
        (directory / "harness.mjs").write_text(harness, encoding="utf-8")
        return subprocess.run(
            [shutil.which("node") or "node", "harness.mjs"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=60,
        )


class ControllerMappingNodeTests(unittest.TestCase):
    def test_mapping_posts_through_the_real_app_wiring(self):
        if shutil.which("node") is None:
            self.skipTest("node is not available")
        import json

        harness = APP_WIRING_HARNESS.replace(
            "__BINDING_ORDER__", json.dumps(list(BINDING_ORDER))
        )
        completed = _run_harness(harness)
        self.assertEqual(
            completed.returncode, 0, completed.stdout + completed.stderr
        )
        self.assertIn("MAPPING-POST PASS", completed.stdout)

    def test_mapping_render_rules_with_the_real_view(self):
        if shutil.which("node") is None:
            self.skipTest("node is not available")
        completed = _run_harness(VIEW_RENDER_HARNESS)
        self.assertEqual(
            completed.returncode, 0, completed.stdout + completed.stderr
        )
        self.assertIn("MAPPING-VIEW PASS", completed.stdout)


if __name__ == "__main__":
    unittest.main()

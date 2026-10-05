"""C1 integration safety net for the desktop dashboard.

These tests deliberately exercise the real dashboard modules and the real
supervisor HTTP/owner composition without starting a physical backend.  Fault
cases mutate temporary copies or an in-memory handler only; production files
are never changed by the tests.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "launcher" / "web_dashboard"
NODE_FILES = ("app.js", "dashboard_core.js", "dashboard_view.js", "edit_guard.js")


def _node() -> str | None:
    return shutil.which("node")


def _copy_dashboard(destination: Path, *, app_source: str | None = None) -> None:
    for name in NODE_FILES:
        source = app_source if name == "app.js" and app_source is not None else (DASHBOARD / name).read_text(encoding="utf-8")
        (destination / name).write_text(source, encoding="utf-8")
    (destination / "package.json").write_text('{"type":"module"}', encoding="utf-8")


def _teleop_controls_from_html() -> list[dict[str, str]]:
    html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
    controls: list[dict[str, str]] = []

    def _append_control(control_id: str, tag: str, control_type: str, visible_label: str) -> None:
        semantics = _TELEOP_SEMANTICS.get(visible_label)
        if semantics is None:
            raise AssertionError(f"Undocumented teleop label in index.html: {visible_label!r}")
        payload_key, requested_value, initial_value = semantics
        controls.append(
            {
                "id": control_id,
                "tag": tag,
                "type": control_type,
                "payload_key": payload_key,
                "requested_value": requested_value,
                "initial_value": initial_value,
            }
        )

    for label_match in re.finditer(r"<label\b[^>]*>(.*?)</label>", html, flags=re.IGNORECASE | re.DOTALL):
        label_body = label_match.group(1)
        # Every teleop control is a select/input inside a real <label> (the
        # shared clamp select and the scheme select included). Custom clamp
        # editors remain real <label> rows; the save path is shared.
        match = re.search(r"<(select|input)\b[^>]*>", label_body, flags=re.IGNORECASE)
        if match is None:
            continue
        tag = match.group(1).lower()
        attributes = dict(re.findall(r'([:\w-]+)\s*=\s*"([^"]*)"', match.group(0)))
        control_id = attributes.get("id", "")
        if not control_id.startswith("teleop-"):
            continue
        if any(item["id"] == control_id for item in controls):
            raise AssertionError(f"Duplicate teleop control discovery: {control_id!r}")
        visible_label = re.sub(r"<[^>]+>", "", label_body)
        visible_label = re.sub(r"\s+", " ", visible_label).strip().rstrip(":")
        _append_control(control_id, tag, attributes.get("type", "select-one" if tag == "select" else "text"), visible_label)
    # Binding rows are div/span rows carrying <select> (never in a <label>),
    # so they stay out of this per-control contract (they submit as the
    # single control_bindings object on the Custom-only editor sub-page).
    # No teleop <button> may hide inside a <label> either: the mapping
    # entry control lives outside the labels.
    for label_match in re.finditer(r"<label\b[^>]*>(.*?)</label>", html, flags=re.IGNORECASE | re.DOTALL):
        for button_match in re.finditer(r"<button\b[^>]*>", label_match.group(1), flags=re.IGNORECASE):
            attributes = dict(re.findall(r'([:\w-]+)\s*=\s*"([^"]*)"', button_match.group(0)))
            if attributes.get("id", "").startswith("teleop-"):
                raise AssertionError(f"Teleop button {attributes.get('id')} is wrapped in a <label>")
    return controls


# This contract is keyed by the visible label, not by DOM IDs.  IDs are
# discovered from index.html above, so renaming an element still exercises the
# real listener lookup instead of silently shrinking coverage.
_TELEOP_SEMANTICS = {
    "Workspace Scale": ("workspace_scale", "2:1 (Large)", "1:1 (Normal)"),
    "Gripper Trigger Mode": ("gripper_trigger_mode", "Release Trigger to Open", "Press Trigger to Open"),
    "Motion Smoothing": ("motion_smoothing", "Light", "Balanced"),
    "Gripper Speed": ("gripper_speed_mode", "Slow", "Normal"),
    "Wrist Roll Speed": ("wrist_roll_speed_mode", "Fast", "Normal"),
    "Natural Wrist Arc": ("natural_wrist_arc", "On", "Off"),
    # One shared Movement Clamps select writes the same token to BOTH backend
    # fields. The per-control contract below can only name one payload key, so
    # this entry carries the joint key with Off -> Low as the exercised
    # change; the M1 harness changes the select (never a click) and asserts
    # BOTH fields equal that token while Mixed never posts.
    "Movement Clamps": ("joint_movement_clamp", "Low", "Off"),
    "Custom Joint Step (deg max jump)": ("joint_movement_clamp_custom_deg", "12.5", "10"),
    # The EE clamp no longer has its own mode control; only its custom editor
    # remains here.
    # The UI deliberately displays mm while preserving the cm payload key.
    "Custom End-Effector Step (mm/tick @ 30 Hz)": ("end_effector_movement_clamp_custom_cm", "75", "100"),
    "Target Robot Control Frequency (Hz)": ("teleop_frequency", "45", "30"),
    # B7 select contract: the single main-page Control Scheme control is a
    # select (Standard->Alternative->Custom per the server list) that posts
    # exactly once per change through the shared auto-save path with
    # control_scheme=next plus the six control_bindings keys. The six Custom
    # binding selects live on the Custom-only editor sub-page and are
    # intentionally NOT labels: they submit as the single control_bindings
    # object, which this per-control payload contract cannot express.
    # See tests/test_b7_control_mapping_dashboard.py. One change from the
    # seeded Standard posts Alternative.
    "Control Scheme": ("control_scheme", "Alternative", "Standard"),
}


M1_HARNESS = r'''
const controls = __CONTROLS__;
const posts = [];
const registry = new Map();
const documentListeners = new Map();
const teleopPanel = { contains: (target) => controls.some((item) => item.id === target?.id) };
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
const CLAMP_ORDER = ["Off", "Low", "Medium", "High", "Custom"];
const SCHEME_ORDER = ["Standard", "Alternative", "Custom"];
for (const item of controls) {
  const el = byId(item.id);
  el.tagName = item.tag.toUpperCase(); el.type = item.type; el.value = item.initial_value;
  // Offer the requested/initial tokens on every select (the shared clamp
  // select offers the canonical clamp order; the scheme select offers the
  // server scheme order; every other row offers its two exercised tokens).
  if (el.tagName === "SELECT") {
    const offered = item.id === "teleop-movement-clamps" ? CLAMP_ORDER
      : item.id === "teleop-control-scheme" ? SCHEME_ORDER
      : [item.initial_value, item.requested_value];
    el.options = offered.map((value) => ({ value }));
  }
}
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET").toUpperCase() === "POST") {
    posts.push({url: String(url), body: JSON.parse(String(options.body || "{}"))});
    return {ok: true, status: 202, json: async () => ({status: "accepted"})};
  }
  throw new Error("poll intentionally offline in this DOM harness");
};
const { guard } = await import("./edit_guard.js");
const core = await import("./dashboard_core.js");
await import("./app.js");
// The shared selects read their canonical orders from the snapshot option
// lists (no dashboard-side enum): seed the server-advertised orders plus
// the preset maps the scheme select stages per change.
core.state.serverStatus = "idle";
// Leave core.state.revision at its initial value: each guard confirmation
// below uses a strictly increasing local revision, which must stay newer
// than the submit revision or the pending edit never confirms.
core.state.teleopOptions = {
  joint_movement_clamp: [...CLAMP_ORDER],
  end_effector_movement_clamp: [...CLAMP_ORDER],
  control_scheme: [...SCHEME_ORDER],
  control_scheme_presets: {
    Standard: { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" },
    Alternative: { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" },
  },
};
core.state.appliedMapping = { scheme: "Standard", bindings: { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" } };
for (const item of controls) byId(item.id).disabled = false;
const fail = (message) => { console.log(`M1 FAIL ${message}`); process.exit(1); };
const valuesById = () => Object.fromEntries(controls.map((item) => [item.id, byId(item.id).type === "number" ? Number(byId(item.id).value) : byId(item.id).value]));
let revision = 0;
// Every discovered control auto-saves through the shared select/input
// change path (the clamp and scheme selects included: one change stages
// exactly one update and posts once). The six Custom binding selects are
// draft-scoped on the editor sub-page and are not discovered here (they
// submit as one control_bindings object).
const autoControls = controls;
const schemeControl = controls.find((item) => item.payload_key === "control_scheme");
if (!schemeControl || schemeControl.tag !== "select") fail("control_scheme select missing from discovered controls");
const clampControl = controls.find((item) => item.payload_key === "joint_movement_clamp");
if (!clampControl || clampControl.tag !== "select") fail("joint_movement_clamp select missing from discovered controls");
for (const item of autoControls) {
  const payloadKey = item.payload_key;
  const requestedValue = item.requested_value;
  const el = byId(item.id); const before = posts.length;
  el.value = requestedValue;
  el.dispatchEvent({type: "change", target: el, isTrusted: true});
  for (let turn = 0; turn < 12; turn += 1) await Promise.resolve();
  if (posts.length !== before + 1) fail(`${item.id} expected exactly one POST, saw ${posts.length - before}`);
  const post = posts.at(-1);
  if (post.url !== "/api/v1/teleop/settings") fail(`${item.id} posted to ${post.url}`);
  const envelope = post.body;
  const expectedValue = item.type === "number"
    ? (payloadKey === "end_effector_movement_clamp_custom_cm" ? Number(requestedValue) / 10 : Number(requestedValue))
    : requestedValue;
  if (envelope.payload?.[payloadKey] !== expectedValue) fail(`${item.id} wrong payload ${JSON.stringify(envelope.payload)}`);
  // The shared clamp select writes the same token to BOTH backend fields;
  // the display-only Mixed token never posts.
  if (payloadKey === "joint_movement_clamp") {
    if (envelope.payload?.end_effector_movement_clamp !== requestedValue) fail(`${item.id} wrong EE payload ${JSON.stringify(envelope.payload)}`);
    if (JSON.stringify(envelope.payload).includes("Mixed")) fail(`${item.id} posted Mixed ${JSON.stringify(envelope.payload)}`);
  }
  // Simulate the authoritative owner snapshot after the admitted command.
  const confirmation = valuesById();
  if (payloadKey === "control_scheme") {
    // The staged scheme save also owns the six binding selects (preset
    // bindings ride the same POST): confirm them against the staged
    // preset so the guard settles the whole group.
    const postedKeys = Object.keys(envelope.payload?.control_bindings || {}).sort();
    const expectedKeys = ["face_primary", "face_secondary", "grip", "thumbstick_x", "thumbstick_y", "trigger"].sort();
    if (JSON.stringify(postedKeys) !== JSON.stringify(expectedKeys)) fail(`${item.id} wrong bindings keys ${JSON.stringify(postedKeys)}`);
    const preset = core.state.teleopOptions.control_scheme_presets[requestedValue];
    for (const input of expectedKeys) confirmation[`teleop-binding-${input}`] = preset[input];
  }
  const result = guard.confirmPendingGroup(confirmation, ++revision);
  if (payloadKey === "control_scheme") {
    // Emulate the snapshot poll adopting the confirmed send, exactly like
    // renderControlMapping copies settings into state.appliedMapping: later
    // plain saves submit the adopted scheme, matching the select DOM.
    // (Re-derived here: the preset above is scoped to the confirmation
    // block, so look it up again from the staged scheme token.)
    const adopted = core.state.teleopOptions.control_scheme_presets[requestedValue];
    core.state.appliedMapping = { scheme: requestedValue, bindings: { ...adopted } };
  }
  if (!result.confirmed) fail(`${item.id} did not confirm its pending edit`);
  for (const other of controls) if (guard.phaseOf(byId(other.id)) !== "clean") fail(`${other.id} remained ${guard.phaseOf(byId(other.id))}`);
  for (const other of controls) byId(other.id).disabled = false;
}
// Natural Wrist Arc round-trips On then Off through the same real app.js
// change path after the per-control loop. Each toggle posts the Arc token
// verbatim and confirms clean; the abandoned wrist-pivot key never appears
// in any payload.
const arc = controls.find((item) => item.payload_key === "natural_wrist_arc");
if (!arc) fail("natural_wrist_arc missing from discovered controls");
for (const token of ["On", "Off"]) {
  const arcEl = byId(arc.id); const before = posts.length;
  arcEl.value = token;
  arcEl.dispatchEvent({type: "change", target: arcEl, isTrusted: true});
  for (let turn = 0; turn < 12; turn += 1) await Promise.resolve();
  if (posts.length !== before + 1) fail(`arc ${token} expected exactly one POST, saw ${posts.length - before}`);
  const post = posts.at(-1);
  if (post.url !== "/api/v1/teleop/settings") fail(`arc ${token} posted to ${post.url}`);
  if (post.body.payload?.natural_wrist_arc !== token) fail(`arc ${token} wrong payload ${JSON.stringify(post.body.payload)}`);
  if ("wrist_pivot_compensation" in (post.body.payload || {})) fail(`arc ${token} payload leaks the abandoned pivot key`);
  const confirmation = valuesById();
  const result = guard.confirmPendingGroup(confirmation, ++revision);
  if (!result.confirmed) fail(`arc ${token} did not confirm its pending edit`);
  for (const other of controls) if (guard.phaseOf(byId(other.id)) !== "clean") fail(`${other.id} remained ${guard.phaseOf(byId(other.id))}`);
  for (const other of controls) byId(other.id).disabled = false;
}
// B7 draft scoping proof, placed after every guard phase check: changing a
// Custom binding select outside an open draft posts nothing; the mapping
// only leaves the dashboard through the scheme select or Apply. (The scheme
// select posts through the change path proven in the loop above; the
// removed editor select must never come back as a silent auto-save.)
{
  const el = byId("teleop-binding-grip"); el.tagName = "SELECT"; const before = posts.length;
  el.value = "none";
  el.dispatchEvent({type: "change", target: el, isTrusted: true});
  for (let turn = 0; turn < 12; turn += 1) await Promise.resolve();
  if (posts.length !== before) fail(`binding draft auto-saved outside the editor (${posts.length - before} POSTs)`);
}
console.log(`M1 PASS discovered=${controls.length} posts=${posts.length} guard=clean arc-round-trip=ok draft-scope=ok`);
'''


class DashboardWiringIntegrationTests(unittest.TestCase):
    def _run_m1(self, directory: Path) -> subprocess.CompletedProcess[str]:
        controls = _teleop_controls_from_html()
        self.assertEqual({item["payload_key"] for item in controls}, {item[0] for item in _TELEOP_SEMANTICS.values()})
        harness = M1_HARNESS.replace("__CONTROLS__", json.dumps(controls))
        (directory / "m1.mjs").write_text(harness, encoding="utf-8")
        return subprocess.run([_node() or "node", "m1.mjs"], cwd=directory, capture_output=True, text=True, timeout=60)

    def test_m1_real_app_wiring_discovers_controls_and_cleans_edit_guard(self):
        if _node() is None:
            self.skipTest("node is not available")
        with tempfile.TemporaryDirectory(prefix="c1-m1-") as raw:
            directory = Path(raw)
            _copy_dashboard(directory)
            completed = self._run_m1(directory)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        # 11 auto-save loop posts (the shared clamp select change counts
        # once for both fields; the scheme select change counts once for
        # scheme plus the six bindings keys) + arc On + arc Off; the
        # draft-scoped binding change posts nothing. (E1 adds the
        # wrist-roll-speed control; the shared clamp select merges two mode
        # controls into one: discovered=11 posts=13.)
        self.assertIn("M1 PASS discovered=11 posts=13 guard=clean", completed.stdout)

    def test_m1_fault_injection_missing_listener_fails(self):
        if _node() is None:
            self.skipTest("node is not available")
        original = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        target_id = next(item["id"] for item in _teleop_controls_from_html() if item["payload_key"] == "joint_movement_clamp")
        # Fault-inject a missing branch in the real event path. The shared
        # clamp select auto-saves through its TELEOP_AUTO_IDS registration
        # in the delegated change gate, so the injected hole detaches that
        # registration and the change posts nothing. This keeps the test
        # tied to the actual production event path rather than to a
        # duplicated listener-shaped string in the source.
        marker = '"teleop-movement-clamps", '
        self.assertIn(marker, original.split("const TELEOP_AUTO_IDS", 1)[1].split("];", 1)[0])
        faulty = original.replace(
            marker,
            "",
            1,
        )
        self.assertNotEqual(original, faulty)
        with tempfile.TemporaryDirectory(prefix="c1-m1-fault-") as raw:
            directory = Path(raw)
            _copy_dashboard(directory, app_source=faulty)
            completed = self._run_m1(directory)
        self.assertNotEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn(f"{target_id} expected exactly one POST", completed.stdout + completed.stderr)

    def test_natural_wrist_arc_wiring_reaches_save_payload(self):
        # Structural lock for the B6.3 Natural Arc toggle: the select must be
        # registered for auto-save, read back from the DOM, and posted
        # through the save path.
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        self.assertIn('"teleop-natural-wrist-arc"', app.split("const TELEOP_AUTO_IDS", 1)[1].split("];", 1)[0])
        self.assertIn(
            '"teleop-natural-wrist-arc": readControlValue(byId("teleop-natural-wrist-arc"))',
            app.split("function readTeleopValues()", 1)[1].split("function teleopChanged()", 1)[0],
        )
        save_teleop = app.split("async function saveTeleop()")[1].split("async function ")[0]
        self.assertIn('natural_wrist_arc: values["teleop-natural-wrist-arc"]', save_teleop)
        self.assertIn('"teleop-natural-wrist-arc"', save_teleop)
        # The abandoned pivot key must not appear anywhere in the save path.
        self.assertNotIn("wrist_pivot_compensation", save_teleop)
        self.assertNotIn("teleop-wrist-pivot", app)
        self.assertIn('"teleop-natural-wrist-arc"', view)
        bulk_disable = app.split("state.retryMs = Math.min", 1)[0].rsplit("for (const id of [", 1)[1]
        self.assertIn('"teleop-natural-wrist-arc"', bulk_disable)


class SupervisorRoundTripIntegrationTests(unittest.TestCase):
    def setUp(self):
        # This fixture supplies its own settings repository and never parses or
        # writes YAML.  Keep the test runnable with the small Windows test
        # interpreter as well as the full WSL runtime, where PyYAML is present.
        if "yaml" not in sys.modules:
            try:
                import yaml  # noqa: F401
            except ModuleNotFoundError:
                yaml_stub = types.ModuleType("yaml")
                yaml_stub.YAMLError = Exception
                yaml_stub.safe_load = lambda _value: None
                sys.modules["yaml"] = yaml_stub
        from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor
        from launcher.launcher_settings import LauncherSettings
        from launcher.supervisor_api import SupervisorAPIServer

        self.tmp = tempfile.TemporaryDirectory(prefix="c1-m2-")
        root = Path(self.tmp.name)
        self.calls: list[tuple] = []

        class Repository:
            def load(_self):
                return LauncherSettings(recording_enabled=False, no_cameras_mode=True)

            def save(_self, settings):
                self.calls.append(("save", settings))

        self.supervisor = HeadlessBrowserSupervisor(
            config_path=root / "config.yaml",
            settings_repository=Repository(),
            launch_server=lambda settings, cancel, payload, assignments: self.calls.append(("launch", settings.teleop_frequency)) or True,
            stop_server=lambda request: self.calls.append(("stop", request.generation)),
        )
        # The composition deliberately resets session-only switches at init;
        # no-camera mode is irrelevant because this test exercises settings.
        self.supervisor._settings = LauncherSettings(recording_enabled=False, no_cameras_mode=True)
        self.supervisor.run_once()
        self.api = SupervisorAPIServer(
            self.supervisor.host.state_store,
            command_token="c1-token",
            command_dispatch=self.supervisor.dispatch_command,
            asset_dir=ROOT / "launcher" / "web_dashboard",
        )
        host, port = self.api.start()
        self.base = f"http://{host}:{port}"

    def tearDown(self):
        self.api.stop()
        self.supervisor.stop()
        self.tmp.cleanup()

    def _snapshot(self) -> dict:
        request = Request(self.base + "/api/v1/snapshot", headers={"X-Telerobot-Supervisor-Token": "c1-token"})
        with urlopen(request, timeout=3) as response:
            return json.loads(response.read())

    def _post(self, payload: dict, *, expected_revision: int | None = None, command_id: str | None = None):
        snapshot = self._snapshot()
        issued = datetime.now(timezone.utc)
        envelope = {
            "command_id": command_id or str(uuid.uuid4()),
            "expected_revision": snapshot["revision"] if expected_revision is None else expected_revision,
            "issued_at": issued.isoformat().replace("+00:00", "Z"),
            "expires_at": (issued + timedelta(seconds=20)).isoformat().replace("+00:00", "Z"),
            "payload": payload,
        }
        request = Request(
            self.base + "/api/v1/teleop/settings",
            data=json.dumps(envelope).encode(), method="POST",
            headers={"Content-Type": "application/json", "X-Telerobot-Supervisor-Token": "c1-token"},
        )
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read()), envelope
        except HTTPError as exc:
            return exc.code, json.loads(exc.read()), envelope

    @staticmethod
    def _valid_payload(**changes) -> dict:
        payload = {
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "wrist_roll_speed_mode": "Normal",
            "teleop_frequency": 50,
            "joint_movement_clamp": "Medium",
            "joint_movement_clamp_custom_deg": 10,
            "end_effector_movement_clamp": "High",
            "end_effector_movement_clamp_custom_cm": 10,
        }
        payload.update(changes)
        return payload

    def test_m2_authenticated_post_owner_cycle_snapshot_and_rejections(self):
        before = self._snapshot()
        status, response, envelope = self._post(self._valid_payload(teleop_frequency=45, joint_movement_clamp="Low"))
        self.assertEqual(status, 202)
        self.assertEqual(response["status"], "accepted")
        self.supervisor.run_once()
        after = self._snapshot()
        self.assertGreater(after["revision"], before["revision"])
        desired = after["settings"]["desired"]
        expected_keys = _dashboard_confirmation_setting_keys()
        self.assertEqual(expected_keys, {item["payload_key"] for item in _teleop_controls_from_html()})
        self.assertTrue(expected_keys <= desired.keys())
        self.assertEqual(desired["teleop_frequency"], 45)
        self.assertEqual(desired["joint_movement_clamp"], "Low")
        teleop_revision = after["settings"]["revisions"]["teleop"]
        self.assertEqual(teleop_revision["status"], "applied")
        self.assertGreaterEqual(teleop_revision["desired_generation"], teleop_revision["applied_generation"])
        self.assertEqual(after["settings"]["applied"]["joint_movement_clamp"], "Low")
        # The abandoned pivot key is advertised nowhere: no dashboard
        # options table carries it and legacy payloads carrying it are
        # accepted without it ever landing in desired/applied state.
        self.assertNotIn("wrist_pivot_compensation", desired["teleop_options"])
        legacy_status, legacy_response, _ = self._post(
            self._valid_payload(wrist_pivot_compensation="On")
        )
        self.assertEqual(legacy_status, 202)
        self.assertEqual(legacy_response["status"], "accepted")
        self.supervisor.run_once()
        legacy_after = self._snapshot()
        self.assertNotIn("wrist_pivot_compensation", legacy_after["settings"]["desired"])
        self.assertNotIn("wrist_pivot_compensation", legacy_after["settings"]["applied"])
        # The Natural Arc token is accepted and persisted.
        on_status, on_response, _ = self._post(
            self._valid_payload(natural_wrist_arc="On")
        )
        self.assertEqual(on_status, 202)
        self.assertEqual(on_response["status"], "accepted")
        self.supervisor.run_once()
        on_after = self._snapshot()
        self.assertEqual(on_after["settings"]["desired"]["natural_wrist_arc"], "On")
        self.assertEqual(on_after["settings"]["applied"]["natural_wrist_arc"], "On")

        stale_status, stale_body, _ = self._post(
            self._valid_payload(teleop_frequency=46),
            expected_revision=before["revision"],
        )
        self.assertEqual(stale_status, 409)
        self.assertEqual(stale_body["error"]["code"], "stale_revision")

        bad_status, bad_body, _ = self._post(self._valid_payload(teleop_frequency=999))
        self.assertEqual(bad_status, 400)
        self.assertEqual(bad_body["error"]["code"], "invalid_payload")

        lifecycle = self.supervisor.backend.lifecycle
        lifecycle.begin()
        identity = lifecycle.attach_process(object(), "fake-session")
        self.assertTrue(lifecycle.mark_ready(identity))
        status, response, running_envelope = self._post(self._valid_payload(teleop_frequency=55))
        self.assertEqual(status, 202)
        self.supervisor.run_once()
        result = self.supervisor.host.command_queue._results[running_envelope["command_id"]]
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["reason_code"], "teleop_frequency_restart_required")

    def test_m2_fault_injection_missing_dashboard_confirmation_key_fails(self):
        snapshot = self._snapshot()
        expected = _dashboard_confirmation_setting_keys()
        broken_snapshot = json.loads(json.dumps(snapshot))
        broken_snapshot["settings"]["desired"].pop("teleop_frequency", None)
        with self.assertRaises(AssertionError):
            self.assertTrue(expected <= broken_snapshot["settings"]["desired"].keys())


def _local_js_imports(source: str) -> list[str]:
    return (
        re.findall(r'\bfrom\s+["\'](\./[^"\']+\.js)["\']', source)
        + re.findall(r'\bimport\s*(?:\(\s*)?["\'](\./[^"\']+\.js)["\']', source)
    )


def _dashboard_confirmation_setting_keys() -> set[str]:
    source = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
    body = source.split("function collectGuardConfirmValues", 1)[1].split("function renderLauncherToggles", 1)[0]
    return set(re.findall(r'values\["teleop-[^"]+"\]\s*=.*?desired\.([A-Za-z0-9_]+)', body))


def _assert_dashboard_graph(base: str, root: Path) -> set[str]:
    def fetch(path: str):
        try:
            with urlopen(base + path, timeout=3) as response:
                body = response.read()
                assert response.status == 200, f"{path}: HTTP {response.status}"
                assert response.headers.get("Cache-Control") == "no-store", f"{path}: missing no-store"
                return body
        except HTTPError as exc:
            raise AssertionError(f"{path}: HTTP {exc.code}") from exc

    html = fetch("/").decode("utf-8")
    script_match = re.search(r'<script[^>]+type=["\']module["\'][^>]+src=["\']([^"\']+)["\']', html)
    assert script_match, "dashboard entry module not found in index.html"
    entry = "/" + script_match.group(1).lstrip("/")
    pending = [entry]
    seen: set[str] = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        source = fetch(path).decode("utf-8")
        for relative in _local_js_imports(source):
            pending.append("/" + relative[2:])
    # Stylesheet is a local dashboard asset referenced by the served page too.
    css_match = re.search(r'<link[^>]+href=["\']([^"\']+\.css)["\']', html)
    if css_match:
        fetch("/" + css_match.group(1).lstrip("/"))
    for path in sorted(seen):
        source_path = root / path.lstrip("/")
        subprocess.run([_node() or "node", "--check", str(source_path)], check=True, capture_output=True, text=True, timeout=30)
    return seen


class AssetGraphIntegrationTests(unittest.TestCase):
    def _api(self, asset_dir: Path):
        from launcher.supervisor_api import SupervisorAPIServer
        from launcher.supervisor_state import SupervisorStateStore

        api = SupervisorAPIServer(
            SupervisorStateStore(instance_id="c1-assets"),
            command_token="c1-token",
            command_dispatch=lambda _action, _envelope: {"status": "accepted"},
            asset_dir=asset_dir,
            authentication_required=False,
        )
        host, port = api.start()
        return api, f"http://{host}:{port}"

    def test_m3_transitive_dashboard_assets_are_reachable_no_store_and_valid_js(self):
        if _node() is None:
            self.skipTest("node is not available")
        api, base = self._api(DASHBOARD)
        try:
            seen = _assert_dashboard_graph(base, DASHBOARD)
        finally:
            api.stop()
        self.assertIn("/app.js", seen)
        self.assertGreaterEqual(len(seen), 1)

    def test_m3_fault_injection_missing_asset_route_fails_graph_check(self):
        if _node() is None:
            self.skipTest("node is not available")
        from launcher.supervisor_api import SupervisorAPIServer
        from launcher.supervisor_state import SupervisorStateStore

        api = SupervisorAPIServer(
            SupervisorStateStore(instance_id="c1-assets-fault"),
            command_token="c1-token", command_dispatch=lambda _a, _e: {"status": "accepted"},
            asset_dir=DASHBOARD, authentication_required=False,
        )
        original_handler_factory = api._handler_type
        def broken_handler_factory():
            parent = original_handler_factory()
            class BrokenHandler(parent):
                def _asset(self, request_path):
                    if request_path == "/edit_guard.js":
                        self._json_error(404, "asset_unavailable", "fault injected")
                        return
                    return super()._asset(request_path)
            return BrokenHandler
        api._handler_type = broken_handler_factory
        host, port = api.start()
        try:
            with self.assertRaises(AssertionError):
                _assert_dashboard_graph(f"http://{host}:{port}", DASHBOARD)
        finally:
            api.stop()


if __name__ == "__main__":
    unittest.main()

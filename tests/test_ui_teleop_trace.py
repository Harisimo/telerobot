"""Desktop Teleop Trace controls on the Debug-only Testing tab.

The desktop Testing tab drives the server-side D1B session trace through the
single supervisor action ``POST /api/v1/teleop/trace {action}`` (start/stop/
save) plus the allowlisted download ``GET /api/v1/teleop/trace/file?name=...``.
State arrives through the top-level snapshot ``trace`` field with the
explicit-session contract
``{available,session:"idle"|"recording"|"stopped",recording,records,
last_path,files}``. Only an explicit session counts: ``idle`` (Start never
pressed) never shows a record count and keeps Save disabled even when
background records or a file are present; ``recording`` is the live session;
``stopped`` is the frozen Save-able session. These tests pin the real UI:

* the Teleop Trace row lives on the Testing tab with its four controls plus
  status/help copy, while ordinary metrics stay under the separate Teleop
  Performance heading (never labeled Teleop Trace);
* Start/Stop/Save each POST exactly once with the right action, Download
  fetches only the advertised file (no POST), and Debug Mode alone never
  starts a trace;
* capability absence fails closed (row hidden) and a missing snapshot field
  renders "Trace unavailable" instead of a guess;
* the headset/WebXR Teleop Trace surface is untouched by the desktop bundle.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "launcher" / "web_dashboard"
WEB_UI = ROOT / "src" / "telerobot" / "web_ui"
SCRIPT_FILES = ("dashboard_core.js", "dashboard_view.js", "app.js", "edit_guard.js")


def _node() -> str | None:
    return shutil.which("node")


def _run_node_harness(harness: str, pass_marker: str, prefix: str) -> None:
    if _node() is None:
        raise unittest.SkipTest("node is not available")
    with tempfile.TemporaryDirectory(prefix=prefix) as raw:
        directory = Path(raw)
        for name in SCRIPT_FILES:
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
            timeout=60,
        )
    assert completed.returncode == 0, (
        f"harness failed:\n{completed.stdout}\n{completed.stderr}"
    )
    assert pass_marker in completed.stdout, (
        f"pass marker missing:\n{completed.stdout}\n{completed.stderr}"
    )


class TeleopTraceMarkupTests(unittest.TestCase):
    def test_trace_controls_live_on_the_testing_tab(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        for element_id in (
            "teleop-trace-row",
            "teleop-trace-start",
            "teleop-trace-stop",
            "teleop-trace-save",
            "teleop-trace-download",
            "teleop-trace-status",
            "teleop-trace-help",
        ):
            self.assertIn(f'id="{element_id}"', html)
        for copy in (
            "Start Trace",
            "Stop Trace",
            "Save Trace to PC",
            "Download Trace",
            "Records detailed server-side teleoperation timing",
        ):
            self.assertIn(copy, html)
        # Four trace buttons, no more: Start/Stop/Save/Download.
        testing = html.split('id="testing-panel"', 1)[1].split("</main>", 1)[0]
        self.assertEqual(testing.count('id="teleop-trace-'), 7)  # row+4 buttons+status+help
        # Sections stay in order: Teleop Trace, then Teleop Performance, then
        # Diagnostic Capture.
        self.assertLess(
            testing.index("<h2>Teleop Trace</h2>"),
            testing.index("<h2>Teleop Performance</h2>"),
        )
        self.assertLess(
            testing.index("<h2>Teleop Performance</h2>"),
            testing.index("<h2>Diagnostic Capture</h2>"),
        )
        self.assertLess(
            testing.index('id="teleop-trace-row"'),
            testing.index('id="teleop-performance-list"'),
        )
        self.assertLess(
            testing.index('id="teleop-performance-list"'),
            testing.index('id="diagnostics-capture-row"'),
        )

    def test_ordinary_metrics_are_not_labeled_teleop_trace(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        testing = html.split('id="testing-panel"', 1)[1].split("</main>", 1)[0]
        performance = testing.split("<h2>Teleop Performance</h2>", 1)[1].split(
            "<h2>Diagnostic Capture</h2>", 1
        )[0]
        self.assertIn('id="teleop-performance-list"', performance)
        self.assertNotIn("Teleop Trace", performance)
        # The only "Teleop Trace" copies on the Testing tab are the section
        # heading itself; the performance and capture sections never borrow it.
        self.assertEqual(testing.count("Teleop Trace"), 1)

    def test_long_trace_paths_wrap_via_stylesheet_without_clipping(self):
        # The renderer keeps the full filename text (pinned by scenario J of
        # the render harness); the visual wrap is the Testing-panel stylesheet
        # contract shared with the capture row, so nothing overflows.
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn(
            "#testing-panel .status-line { overflow-wrap: anywhere; }",
            styles,
        )

    def test_desktop_trace_never_touches_the_headset_capture_endpoint(self):
        script = "\n".join(
            (DASHBOARD / name).read_text(encoding="utf-8") for name in SCRIPT_FILES
        )
        self.assertNotIn("/api/d1b/capture", script)
        self.assertNotIn("teleop_d1b_browser", script)


class HeadsetTraceUntouchedTests(unittest.TestCase):
    """The headset/WebXR Teleop Trace surface stays present and unchanged."""

    def test_headset_panel_trace_controls_remain(self):
        source = (
            WEB_UI / "js" / "components" / "websocket-panel.js"
        ).read_text(encoding="utf-8")
        # The Testing-tab embedded section title carries the panel copy
        # exactly once (Testing is a Debug-gated peer tab; there is no
        # General-page entry button).
        self.assertEqual(source.count("'Teleop Trace'"), 1)
        for label in ("Start Trace", "Stop Trace", "Save Trace to PC", "Download Trace"):
            self.assertEqual(source.count(f"'{label}'"), 1)
        self.assertIn("d1bDiagnosticsEnabled", source)
        self.assertIn("window.__telerobotD1B", source)

    def test_headset_trace_bridge_remains(self):
        source = (
            WEB_UI / "js" / "websocket-manager.js"
        ).read_text(encoding="utf-8")
        for marker in (
            "window.__telerobotD1B",
            "teleop_d1b_browser",
            "/api/d1b/capture",
            "_d1bRecords",
            "16384",
        ):
            self.assertIn(marker, source)
        self.assertGreaterEqual(source.count("__telerobotD1B"), 2)


TRACE_RENDER_HARNESS = r'''
// Real render proof: drive the ACTUAL dashboard_view.js renderTeleopTrace
// (plus dashboard_core.js applyCapabilities) across the capability, server,
// session, and pending matrix. Every scenario asserts the four-button gating
// and the exact status copy; the harness fails on the first mismatch.
const registry = new Map();
class El {
  constructor(id) {
    this.id = id; this.textContent = ""; this.disabled = false; this.hidden = false;
    this.dataset = {}; this._attrs = {}; this._classes = new Set();
    this.classList = {
      toggle: (name, force) => {
        if (force === undefined) { if (this._classes.has(name)) this._classes.delete(name); else this._classes.add(name); }
        else if (force) this._classes.add(name); else this._classes.delete(name);
      },
      add: (name) => this._classes.add(name),
      remove: (name) => this._classes.delete(name),
      contains: (name) => this._classes.has(name),
    };
  }
  replaceChildren() { this.children = []; }
  append() {}
  setAttribute(name, value) { this._attrs[name] = String(value); }
  getAttribute(name) { return this._attrs[name]; }
  closest() { return null; }
}
const byId = (id) => { if (!registry.has(id)) registry.set(id, new El(id)); return registry.get(id); };
globalThis.document = {
  getElementById: byId,
  createElement: (tag) => new El(""),
  querySelector: () => null,
  querySelectorAll: () => [],
};
globalThis.window = {};
const core = await import("./dashboard_core.js");
const view = await import("./dashboard_view.js");
const { state } = core;
const { renderTeleopTrace, traceFileName } = view;
if (typeof renderTeleopTrace !== "function") { console.log("TRACE-UI FAIL renderTeleopTrace not exported"); process.exit(1); }
if (typeof traceFileName !== "function") { console.log("TRACE-UI FAIL traceFileName not exported"); process.exit(1); }
const fail = (message) => { console.log(`TRACE-UI FAIL ${message}`); process.exit(1); };
const check = (name, cond, detail = "") => { if (!cond) fail(`${name} ${detail}`); };
const capable = (on) => core.applyCapabilities({ version: 1, commands: on ? ["server.start", "teleop.trace"] : ["server.start"], reads: [] });
const ui = () => ({
  start: byId("teleop-trace-start"),
  stop: byId("teleop-trace-stop"),
  save: byId("teleop-trace-save"),
  download: byId("teleop-trace-download"),
  status: byId("teleop-trace-status"),
  row: byId("teleop-trace-row"),
});
function render({ trace, serverStatus, pending = false }) {
  state.teleopPending = false;
  state.teleopTracePending = pending;
  state.teleopTraceFile = "";
  renderTeleopTrace(trace, serverStatus);
  return ui();
}
const FILE = "teleop_trace_20260101T120000Z.json";
// A. Idle session with records + a file present: Start/Download enabled,
// Stop AND Save disabled (no explicit session), status names only the file
// (a background count is never shown as the session count).
{
  capable(true);
  const nodes = render({ trace: { session: "idle", recording: false, records: 5, last_path: null, files: [{ name: FILE }] }, serverStatus: "running" });
  check("A-start-enabled", nodes.start.disabled === false);
  check("A-stop-disabled", nodes.stop.disabled === true);
  check("A-save-disabled", nodes.save.disabled === true);
  check("A-download-enabled", nodes.download.disabled === false);
  check("A-status", nodes.status.textContent === `Stopped \u00b7 Last trace: ${FILE}`, nodes.status.textContent);
  check("A-file", state.teleopTraceFile === FILE, state.teleopTraceFile);
}
// B. Recording session: Start disabled, Stop + Save enabled, live count shown.
{
  capable(true);
  const nodes = render({ trace: { session: "recording", recording: true, records: 12, last_path: null, files: [{ name: FILE }] }, serverStatus: "running" });
  check("B-start-disabled", nodes.start.disabled === true);
  check("B-stop-enabled", nodes.stop.disabled === false);
  check("B-save-enabled", nodes.save.disabled === false);
  check("B-status", nodes.status.textContent.startsWith("Recording \u00b7 12 records"), nodes.status.textContent);
}
// C. Snapshot field null: everything disabled, fails closed with no guess.
{
  capable(true);
  const nodes = render({ trace: null, serverStatus: "running" });
  check("C-all-disabled", nodes.start.disabled && nodes.stop.disabled && nodes.save.disabled && nodes.download.disabled);
  check("C-status", nodes.status.textContent === "Trace unavailable", nodes.status.textContent);
  check("C-file", state.teleopTraceFile === "");
}
// D. Snapshot field undefined: same fail-closed copy as null.
{
  capable(true);
  const nodes = render({ trace: undefined, serverStatus: "running" });
  check("D-all-disabled", nodes.start.disabled && nodes.stop.disabled && nodes.save.disabled && nodes.download.disabled);
  check("D-status", nodes.status.textContent === "Trace unavailable", nodes.status.textContent);
}
// E. Debug off (available:false): truthful copy, Download disabled with no file.
{
  capable(true);
  const nodes = render({ trace: { available: false, recording: false, records: 0, last_path: null, files: [] }, serverStatus: "running" });
  check("E-status", nodes.status.textContent === "Trace unavailable \u2014 enable Debug Mode.", nodes.status.textContent);
  check("E-download-disabled", nodes.download.disabled === true);
}
// F. Server stopped: all four disabled, still truthful (no Recording claim for a stopped trace).
{
  capable(true);
  const nodes = render({ trace: { session: "stopped", recording: false, records: 5, last_path: null, files: [{ name: FILE }] }, serverStatus: "idle" });
  check("F-all-disabled", nodes.start.disabled && nodes.stop.disabled && nodes.save.disabled && nodes.download.disabled);
  check("F-no-recording", !/Recording/.test(nodes.status.textContent), nodes.status.textContent);
}
// G. In-flight command: everything gated while pending.
{
  capable(true);
  const nodes = render({ trace: { session: "stopped", recording: false, records: 5, last_path: null, files: [{ name: FILE }] }, serverStatus: "running", pending: true });
  check("G-all-disabled", nodes.start.disabled && nodes.stop.disabled && nodes.save.disabled && nodes.download.disabled);
}
// H. Capability absence hides the row as a unit; presence shows it.
{
  capable(false);
  check("H-absent-hidden", byId("teleop-trace-row").hidden === true);
  capable(true);
  check("H-present-visible", byId("teleop-trace-row").hidden === false);
}
// I. No files listing: last_path basename is the Download artifact.
// (Idle session: Save stays disabled even with a file present.)
{
  capable(true);
  const nodes = render({ trace: { session: "idle", recording: false, records: 3, last_path: "C:/_runtime/teleop_trace_20260202T030405Z.json", files: [] }, serverStatus: "running" });
  check("I-download-enabled", nodes.download.disabled === false);
  check("I-basename", state.teleopTraceFile === "teleop_trace_20260202T030405Z.json", state.teleopTraceFile);
  check("I-status", nodes.status.textContent === "Stopped \u00b7 Last trace: teleop_trace_20260202T030405Z.json", nodes.status.textContent);
  check("I-save-disabled", nodes.save.disabled === true);
}
// J. Long unbroken filename: rendered in full as text (never truncated).
{
  capable(true);
  const longName = `teleop_trace_${"b".repeat(200)}.json`;
  const nodes = render({ trace: { session: "stopped", recording: false, records: 1, last_path: null, files: [{ name: longName }] }, serverStatus: "running" });
  check("J-full-name", nodes.status.textContent.includes(longName), nodes.status.textContent.slice(-60));
  check("J-no-truncation", !nodes.status.textContent.endsWith("..."));
  check("J-download-enabled", nodes.download.disabled === false);
}
// K. Bare idle trace (no session, no counts, no file): exact "Stopped",
// Start enabled, Save disabled, Download disabled.
{
  capable(true);
  const nodes = render({ trace: { session: "idle", recording: false }, serverStatus: "running" });
  check("K-status", nodes.status.textContent === "Stopped", nodes.status.textContent);
  check("K-download-disabled", nodes.download.disabled === true);
  check("K-start-enabled", nodes.start.disabled === false);
  check("K-stop-disabled", nodes.stop.disabled === true);
  check("K-save-disabled", nodes.save.disabled === true);
}
// K2. Legacy snapshot with no session field: treated as idle (Start
// enabled, Save disabled, exact "Stopped" with no count).
{
  capable(true);
  const nodes = render({ trace: { recording: false }, serverStatus: "running" });
  check("K2-status", nodes.status.textContent === "Stopped", nodes.status.textContent);
  check("K2-save-disabled", nodes.save.disabled === true);
  check("K2-start-enabled", nodes.start.disabled === false);
}
// L. Stopped session with a frozen count + file: Start/Save/Download
// enabled, Stop disabled, exact frozen status copy.
{
  capable(true);
  const nodes = render({ trace: { session: "stopped", recording: false, records: 5, last_path: null, files: [{ name: FILE }] }, serverStatus: "running" });
  check("L-start-enabled", nodes.start.disabled === false);
  check("L-stop-disabled", nodes.stop.disabled === true);
  check("L-save-enabled", nodes.save.disabled === false);
  check("L-download-enabled", nodes.download.disabled === false);
  check("L-status", nodes.status.textContent === `Stopped \u00b7 5 records \u00b7 Last trace: ${FILE}`, nodes.status.textContent);
  check("L-file", state.teleopTraceFile === FILE, state.teleopTraceFile);
}
// M. Background recording flag with an idle session never renders as
// Recording: Save stays disabled and no count is shown.
{
  capable(true);
  const nodes = render({ trace: { session: "idle", recording: true, records: 42, last_path: null, files: [{ name: FILE }] }, serverStatus: "running" });
  check("M-no-recording", !/Recording/.test(nodes.status.textContent), nodes.status.textContent);
  check("M-status", nodes.status.textContent === `Stopped \u00b7 Last trace: ${FILE}`, nodes.status.textContent);
  check("M-save-disabled", nodes.save.disabled === true);
  check("M-start-enabled", nodes.start.disabled === false);
  check("M-stop-disabled", nodes.stop.disabled === true);
}
// N. Recording session with zero records: still a live session (Save
// enabled, Start disabled), exact zero-count copy.
{
  capable(true);
  const nodes = render({ trace: { session: "recording", recording: true, records: 0, last_path: null, files: [] }, serverStatus: "running" });
  check("N-start-disabled", nodes.start.disabled === true);
  check("N-stop-enabled", nodes.stop.disabled === false);
  check("N-save-enabled", nodes.save.disabled === false);
  check("N-status", nodes.status.textContent === "Recording \u00b7 0 records", nodes.status.textContent);
}
console.log("TRACE-UI PASS render+gating across 15 scenarios");
'''

TRACE_ACTION_HARNESS = r'''
// Real action proof: load the ACTUAL app.js with a minimal DOM, click the
// Teleop Trace buttons, and verify Start/Stop/Save each POST exactly once to
// the authoritative endpoint with the right action. Download must GET only
// the advertised file (never POST); the Debug Mode toggle must POST no trace
// command (capability only, never a recording).
const posts = [];
const gets = [];
const anchors = [];
const registry = new Map();
const documentListeners = new Map();
const teleopPanel = { contains: (target) => typeof target?.id === "string" && target.id.startsWith("teleop-") };
class FakeElement {
  constructor(id, tag = "DIV", type = "") {
    this.id = id; this.tagName = String(tag || "DIV").toUpperCase(); this.type = type;
    this._value = ""; this.checked = false; this.disabled = false; this.hidden = false;
    this.textContent = ""; this.dataset = {}; this.options = []; this.listeners = {};
    this.href = ""; this.download = "";
    this.classList = { toggle() {}, add() {}, remove() {} };
    Object.defineProperty(this, "value", {
      get: () => this._value,
      set: (next) => { this._value = next === undefined || next === null ? "" : String(next); },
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
  replaceChildren() {} append() {} remove() {}
  click() { if (this.tagName === "A") anchors.push({ href: this.href, download: this.download }); }
}
function byIdStub(id) { if (!registry.has(id)) registry.set(id, new FakeElement(id)); return registry.get(id); }
globalThis.document = {
  getElementById: byIdStub,
  addEventListener(type, fn) { (documentListeners.get(type) ?? documentListeners.set(type, []).get(type)).push(fn); },
  createElement: (tag) => new FakeElement("", tag),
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
  gets.push(String(url));
  throw new Error("poll unavailable");
};
const toggles = ["dummy-mode", "no-cameras-mode", "debug-logs"];
for (const id of toggles) { const el = byIdStub(id); el.tagName = "INPUT"; el.type = "checkbox"; el.checked = false; }
await import("./app.js");
const core = await import("./dashboard_core.js");
core.state.serverStatus = "running";
core.state.revision = 1;
for (const el of registry.values()) el.disabled = false;
const fail = (msg) => { console.log(`TRACE-ACTION FAIL ${msg}`); process.exit(1); };
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const tracePosts = () => posts.filter((post) => post.url === "/api/v1/teleop/trace");
const payloadOf = (post) => JSON.parse(post.body).payload;
async function clickOnce(id, action) {
  const before = tracePosts().length;
  const el = byIdStub(id);
  el.disabled = false;
  el.dispatchEvent({ type: "click", target: el, isTrusted: true });
  await sleep(120);
  const fresh = tracePosts().slice(before);
  if (fresh.length !== 1) fail(`${id} expected exactly 1 trace POST, saw ${fresh.length}`);
  if (payloadOf(fresh[0])?.action !== action) fail(`${id} payload wrong: ${fresh[0].body}`);
  return fresh[0];
}
// Start/Stop/Save each post exactly once with the right action + confirmation copy.
{
  await clickOnce("teleop-trace-start", "start");
  if (byIdStub("teleop-trace-status").textContent !== "Trace start requested.") fail(`start confirmation wrong: ${byIdStub("teleop-trace-status").textContent}`);
  await clickOnce("teleop-trace-stop", "stop");
  if (byIdStub("teleop-trace-status").textContent !== "Trace stop requested.") fail(`stop confirmation wrong: ${byIdStub("teleop-trace-status").textContent}`);
  await clickOnce("teleop-trace-save", "save");
  if (byIdStub("teleop-trace-status").textContent !== "Trace save requested.") fail(`save confirmation wrong: ${byIdStub("teleop-trace-status").textContent}`);
  if (tracePosts().length !== 3) fail(`expected exactly 3 trace POSTs, saw ${tracePosts().length}`);
  const actions = tracePosts().map((post) => payloadOf(post)?.action);
  for (const expected of ["start", "stop", "save"]) {
    if (actions.filter((value) => value === expected).length !== 1) fail(`action ${expected} posted ${actions.filter((value) => value === expected).length}x`);
  }
}
// Download with an advertised file: exactly one anchor, encoded URL, no POST.
{
  const beforePosts = tracePosts().length;
  const beforeAnchors = anchors.length;
  core.state.teleopTraceFile = "teleop_trace_20260101T120000Z.json";
  core.state.serverStatus = "running";
  const el = byIdStub("teleop-trace-download");
  el.disabled = false;
  el.dispatchEvent({ type: "click", target: el, isTrusted: true });
  await sleep(120);
  if (anchors.length !== beforeAnchors + 1) fail(`download expected exactly 1 anchor, saw ${anchors.length - beforeAnchors}`);
  const expected = `/api/v1/teleop/trace/file?name=${encodeURIComponent("teleop_trace_20260101T120000Z.json")}`;
  if (anchors[anchors.length - 1].href !== expected) fail(`download href wrong: ${anchors[anchors.length - 1].href}`);
  if (anchors[anchors.length - 1].download !== "teleop_trace_20260101T120000Z.json") fail(`download attr wrong: ${anchors[anchors.length - 1].download}`);
  if (tracePosts().length !== beforePosts) fail("download posted a trace command");
}
// Download with no file: disabled path does nothing (no anchor, no POST).
{
  const beforePosts = tracePosts().length;
  const beforeAnchors = anchors.length;
  core.state.teleopTraceFile = "";
  core.state.serverStatus = "running";
  const el = byIdStub("teleop-trace-download");
  el.disabled = false;
  el.dispatchEvent({ type: "click", target: el, isTrusted: true });
  await sleep(120);
  if (anchors.length !== beforeAnchors) fail("download without a file created an anchor");
  if (tracePosts().length !== beforePosts) fail("download without a file posted");
}
// Download with a file while the server is stopped: nothing happens.
{
  const beforeAnchors = anchors.length;
  core.state.teleopTraceFile = "teleop_trace_20260101T120000Z.json";
  core.state.serverStatus = "idle";
  const el = byIdStub("teleop-trace-download");
  el.disabled = false;
  el.dispatchEvent({ type: "click", target: el, isTrusted: true });
  await sleep(120);
  if (anchors.length !== beforeAnchors) fail("stopped-server download created an anchor");
  core.state.serverStatus = "running";
}
// Start while the server is stopped posts nothing (action-level guard).
{
  const before = tracePosts().length;
  core.state.serverStatus = "idle";
  const el = byIdStub("teleop-trace-start");
  el.disabled = false;
  el.dispatchEvent({ type: "click", target: el, isTrusted: true });
  await sleep(120);
  if (tracePosts().length !== before) fail("stopped-server start posted a trace command");
  core.state.serverStatus = "running";
}
// Debug Mode alone never starts a trace: flipping the toggle posts no trace
// command even though the toggles save itself runs.
{
  const before = tracePosts().length;
  const toggle = byIdStub("debug-logs");
  toggle.checked = true;
  toggle.dispatchEvent({ type: "change", target: toggle, isTrusted: true });
  await sleep(150);
  if (tracePosts().length !== before) fail("debug toggle posted a trace command");
  toggle.checked = false;
  toggle.dispatchEvent({ type: "change", target: toggle, isTrusted: true });
  await sleep(150);
  if (tracePosts().length !== before) fail("debug off posted a trace command");
}
console.log(`TRACE-ACTION PASS start+stop+save exactly-once, download gated, debug-toggle never traces, tracePosts=${tracePosts().length}`);
'''


class TeleopTraceRenderTests(unittest.TestCase):
    def test_real_render_is_truthful_across_capability_and_session_states(self):
        _run_node_harness(
            TRACE_RENDER_HARNESS,
            "TRACE-UI PASS",
            prefix="ui-trace-render-",
        )


class TeleopTraceActionTests(unittest.TestCase):
    def test_trace_clicks_post_exactly_once_and_download_is_get_only(self):
        _run_node_harness(
            TRACE_ACTION_HARNESS,
            "TRACE-ACTION PASS",
            prefix="ui-trace-action-",
        )


if __name__ == "__main__":
    unittest.main()

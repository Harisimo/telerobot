"""Parts G/H/J-UI: Diagnostic Capture control on the Debug-only Testing tab.

The dashboard drives its manual file capture through the existing
``POST /api/v1/teleop/capture {enabled: bool}`` action and the
``runtime_telemetry.capture`` snapshot state. These tests pin the single
Diagnostic Capture pair living on the Debug-gated Testing tab:

* present in the Testing panel (Teleop Trace + Diagnostic Capture
  sections) with Start/Stop + a capability-vs-session status line (G1/H1);
* wired to the single existing capture action, no duplicate POST path (G2);
* gated on the already-snapshotted ``launcher_toggles.debug_logs``
  capability flag — no new snapshot machinery (G3);
* truthful across reconnect/session reset: no phantom active capture (H2);
* capture artifact E2 fields still serialize (J);
* stale Quest WebXR joint copy uses absolute semantics (G4, pins the
  corrected strings alongside the b4 node suites).

There is exactly one capture control pair: all ``quest-capture-*`` ids are
gone and the merged ``diagnostic-capture-status`` line carries
samples/duration/last-path for every state.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "launcher" / "web_dashboard"
SRC = ROOT / "src"

if str(SRC) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(SRC))

HAS_LEROBOT = importlib.util.find_spec("lerobot") is not None

if HAS_LEROBOT:
    from telerobot.quest_motion_capture import _validate_sample  # noqa: E402


def _node() -> str | None:
    return shutil.which("node")


class DiagnosticCaptureMarkupTests(unittest.TestCase):
    def test_diagnostic_capture_control_lives_on_the_testing_tab(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        for element_id in (
            "testing-tab",
            "testing-panel",
            "teleop-performance-list",
            "diagnostics-capture-row",
            "diagnostic-capture-start",
            "diagnostic-capture-stop",
            "diagnostic-capture-status",
        ):
            self.assertIn(f'id="{element_id}"', html)
        self.assertIn("Start Diagnostic Capture", html)
        self.assertIn("Stop Diagnostic Capture", html)
        # The Testing tab is debug-gated: hidden until Debug Mode is on, and
        # its panel starts hidden with it.
        self.assertRegex(
            html, r'<button[^>]*id="testing-tab"[^>]*\bhidden\b'
        )
        self.assertIn(">Testing<", html)
        self.assertRegex(
            html, r'<section[^>]*id="testing-panel"[^>]*\bhidden\b'
        )
        # Placement: inside the Testing panel — the Teleop Trace section
        # holds the performance list, the Diagnostic Capture section holds
        # the single control pair, in that order.
        testing = html.split('id="testing-panel"', 1)[1].split("</main>", 1)[0]
        for marker in (
            "<h2>Teleop Trace</h2>",
            'id="teleop-performance-list"',
            "<h2>Diagnostic Capture</h2>",
            'id="diagnostics-capture-row"',
            'id="diagnostic-capture-start"',
            'id="diagnostic-capture-stop"',
            'id="diagnostic-capture-status"',
        ):
            self.assertIn(marker, testing)
        self.assertLess(
            testing.index("<h2>Teleop Trace</h2>"),
            testing.index("<h2>Diagnostic Capture</h2>"),
        )
        self.assertLess(
            testing.index('id="teleop-performance-list"'),
            testing.index('id="diagnostics-capture-row"'),
        )
        # The old locations hold no capture/telemetry duplicates: Startup
        # Options keeps only the Debug Mode toggle, and every quest-capture
        # id is gone from the desktop dashboard.
        startup = html.split("<h2>Startup Options</h2>", 1)[1].split(
            "<details", 1
        )[0]
        self.assertNotIn("diagnostics-capture-row", startup)
        self.assertNotIn("diagnostic-capture-", startup)
        self.assertNotIn("quest-capture-", html)
        self.assertNotIn('id="quest-capture-start"', html)
        self.assertNotIn('id="quest-capture-stop"', html)
        self.assertNotIn('id="quest-capture-status"', html)

    def test_status_copy_distinguishes_capability_from_session(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        # Initial (Debug Mode OFF) copy must name the capability gate and must
        # not imply a capture is running.
        match = re.search(
            r'<p id="diagnostic-capture-status"[^>]*>(.*?)</p>',
            html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(match)
        initial = match.group(1)
        self.assertIn("Diagnostics:", initial)
        self.assertIn("Debug Mode", initial)
        self.assertNotIn("Capturing", initial)
        self.assertNotIn("recording", initial)
        # A static hint states Debug Mode alone never records.
        self.assertIn(
            "Debug Mode enables diagnostics capability only", html
        )


class DiagnosticCaptureWiringTests(unittest.TestCase):
    def test_single_shared_capture_post_path(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        # Exactly one POST path for the file capture: the single Diagnostic
        # Capture pair on the Testing tab shares requestQuestCapture; no
        # duplicate command or endpoint, and no quest-capture remnants.
        self.assertEqual(app.count("/api/v1/teleop/capture"), 1)
        for button in (
            "diagnostic-capture-start",
            "diagnostic-capture-stop",
        ):
            self.assertIn(f'byId("{button}")', app)
        for removed in (
            "quest-capture-start",
            "quest-capture-stop",
            "quest-capture-status",
        ):
            self.assertNotIn(removed, app)
        self.assertIn(
            'byId("diagnostic-capture-start").addEventListener("click", () => { void requestQuestCapture(true); });',
            app,
        )
        self.assertIn(
            'byId("diagnostic-capture-stop").addEventListener("click", () => { void requestQuestCapture(false); });',
            app,
        )
        # The shared action drives the single merged status row.
        action = app.split("async function requestQuestCapture", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertIn('byId("diagnostic-capture-status")', action)
        self.assertNotIn("quest-capture-status", action)
        self.assertNotIn("quest-capture", action)

    def test_debug_toggle_never_starts_a_file_capture(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        toggles = app.split("async function saveLauncherToggles", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertIn("/api/v1/launcher/toggles", toggles)
        self.assertNotIn("capture", toggles.lower())
        # requestQuestCapture is reachable only from the two capture buttons.
        references = [
            line
            for line in app.splitlines()
            if "requestQuestCapture" in line
        ]
        self.assertEqual(len(references), 3)  # def + 2 listeners
        for line in references[1:]:
            self.assertTrue(
                "capture-start" in line or "capture-stop" in line,
                f"unexpected requestQuestCapture reference: {line.strip()}",
            )

    def test_capability_gating_uses_existing_snapshot_toggle(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        self.assertIn("function renderDiagnosticCapture", view)
        # Gating source: the pre-existing launcher-toggles snapshot state.
        self.assertIn("state.launcherTogglesLastSnapshot", view)
        render = view.split("function renderDiagnosticCapture", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertIn("debug_logs", render)
        self.assertIn("Diagnostics: disabled", render)
        self.assertIn("Diagnostics: enabled", render)
        self.assertIn("Capture: recording", render)
        self.assertIn("Capture: stopped", render)
        self.assertIn("Last capture:", render)
        # No new snapshot field was added for this: the launcher_toggles
        # projection already carried debug_logs.
        snapshot = (ROOT / "launcher" / "supervisor_snapshot.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('"debug_logs": settings.debug_logs', snapshot)
        # The render helper is exported for the node truthfulness harness,
        # together with the Testing-tab lifecycle helpers.
        export_block = re.search(
            r"export\s*\{([^}]*)\}", view
        )
        self.assertIsNotNone(export_block)
        self.assertIn("renderTeleopPerformance", export_block.group(1))
        self.assertIn("renderDiagnosticCapture", export_block.group(1))
        self.assertIn("renderTestingTabVisibility", export_block.group(1))
        self.assertIn("activateTab", export_block.group(1))
        self.assertIn("function renderTestingTabVisibility(debugOn)", view)
        self.assertIn("function activateTab(tabId, panelId)", view)
        # Unsupported-host capability hides the row as a unit.
        core = (DASHBOARD / "dashboard_core.js").read_text(encoding="utf-8")
        self.assertIn('byId("diagnostics-capture-row")', core)
        self.assertIn('supportsCommand("teleop.capture")', core)


CAPTURE_RENDER_HARNESS = r'''
const registry = new Map();
class El {
  constructor(id) {
    this.id = id; this.textContent = ""; this.disabled = false; this.hidden = false; this.children = [];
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
  append(...children) { for (const child of children) this.children.push(child); }
  setAttribute(name, value) { this._attrs[name] = String(value); }
  getAttribute(name) { return this._attrs[name]; }
}
const byId = (id) => { if (!registry.has(id)) registry.set(id, new El(id)); return registry.get(id); };
globalThis.document = {
  getElementById: byId,
  createElement: (tag) => new El(""),
  querySelectorAll: () => [],
};
globalThis.window = {};
const core = await import("./dashboard_core.js");
const view = await import("./dashboard_view.js");
const { state } = core;
const { renderTeleopPerformance } = view;
if (typeof renderTeleopPerformance !== "function") { console.log("CAPTURE-UI FAIL renderTeleopPerformance not exported"); process.exit(1); }
const fail = (message) => { console.log(`CAPTURE-UI FAIL ${message}`); process.exit(1); };
const check = (name, cond, detail = "") => { if (!cond) fail(`${name} ${detail}`); };
const ui = () => ({
  start: byId("diagnostic-capture-start"),
  stop: byId("diagnostic-capture-stop"),
  status: byId("diagnostic-capture-status"),
  tab: byId("testing-tab"),
  panel: byId("testing-panel"),
});
const perfText = () => byId("teleop-performance-list").children.map(
  (row) => row.children.map((cell) => cell.textContent).join(": ")
).join("\n");
function render({ debugLogs, serverStatus, capture }) {
  state.launcherTogglesLastSnapshot = { debug_logs: debugLogs };
  renderTeleopPerformance({ capture }, serverStatus);
  return ui();
}
// A. Debug Mode ON + capture inactive: UI says inactive, never capturing.
{
  const nodes = render({ debugLogs: true, serverStatus: "running", capture: { status: "stopped", samples: 0, last_path: null } });
  check("A-start-enabled", nodes.start.disabled === false);
  check("A-stop-disabled", nodes.stop.disabled === true);
  check("A-status-stopped", nodes.status.textContent === "Diagnostics: enabled · Capture: stopped", nodes.status.textContent);
  check("A-no-capturing", !/capturing|recording/i.test(nodes.status.textContent), nodes.status.textContent);
  check("A-tab-visible", nodes.tab.hidden === false);
}
// B. Debug Mode OFF + capture inactive: control disabled with truthful hint.
{
  const nodes = render({ debugLogs: false, serverStatus: "running", capture: { status: "stopped", samples: 0, last_path: null } });
  check("B-start-disabled", nodes.start.disabled === true);
  check("B-stop-disabled", nodes.stop.disabled === true);
  check("B-hint", /Diagnostics: disabled/.test(nodes.status.textContent) && /Debug Mode/.test(nodes.status.textContent), nodes.status.textContent);
  check("B-no-capturing", !/capturing|recording/i.test(nodes.status.textContent), nodes.status.textContent);
  check("B-tab-hidden", nodes.tab.hidden === true);
  check("B-panel-hidden", nodes.panel.hidden === true);
}
// C. Start path: capturing telemetry renders the active merged state.
{
  const nodes = render({ debugLogs: true, serverStatus: "running", capture: { status: "capturing", samples: 12, duration_s: 3.2, last_path: null } });
  check("C-start-disabled", nodes.start.disabled === true);
  check("C-stop-enabled", nodes.stop.disabled === false);
  check("C-status-recording", /Diagnostics: enabled · Capture: recording/.test(nodes.status.textContent) && /Samples: 12/.test(nodes.status.textContent) && /Duration: 3\.2 s/.test(nodes.status.textContent), nodes.status.textContent);
}
// D. Stop path: stopped with path shows the saved location merged in.
{
  const nodes = render({ debugLogs: true, serverStatus: "running", capture: { status: "stopped", samples: 41, duration_s: null, last_path: "captures/quest_motion_abc" } });
  check("D-start-enabled", nodes.start.disabled === false);
  check("D-stop-disabled", nodes.stop.disabled === true);
  check("D-status-path", /Capture: stopped/.test(nodes.status.textContent) && /Last capture: .*captures\/quest_motion_abc/.test(nodes.status.textContent), nodes.status.textContent);
}
// E. Reconnect/session reset: fresh stopped telemetry, no phantom active.
{
  const nodes = render({ debugLogs: true, serverStatus: "running", capture: { status: "stopped", samples: 0, last_path: null } });
  check("E-no-phantom", !/capturing|recording/i.test(nodes.status.textContent));
  check("E-start-enabled", nodes.start.disabled === false);
}
// F. Server stopped: everything disabled, still truthful (no recording claim).
{
  const nodes = render({ debugLogs: true, serverStatus: "idle", capture: { status: "stopped", samples: 0, last_path: null } });
  check("F-start-disabled", nodes.start.disabled === true);
  check("F-stop-disabled", nodes.stop.disabled === true);
  check("F-no-recording", !/recording/i.test(nodes.status.textContent), nodes.status.textContent);
}
// G. Long unbroken capture path: rendered in full as text on the merged row
// (never truncated or hidden); the stylesheet provides overflow-wrap for
// the visual wrap, so the renderer must not clip the string itself.
{
  const longPath = `C:\\captures\\quest_motion_${"a".repeat(200)}.json`;
  const nodes = render({ debugLogs: true, serverStatus: "running", capture: { status: "stopped", samples: 41, duration_s: null, last_path: longPath } });
  check("G-status-full-path", nodes.status.textContent.includes(longPath), nodes.status.textContent);
  check("G-no-truncation", !nodes.status.textContent.endsWith("..."));
}
// H. Completed session with a valid sample shows the last valid values
// (Actual/Work/Jitter etc.) + `Last session (completed)` + the `Sample`
// row meaning `Last valid sample ...`. The backend retains the last valid
// sample across a trailing all-unavailable snapshot, so the numbers below
// are that single sample, never whole-session averages.
{
  state.launcherTogglesLastSnapshot = { debug_logs: true };
  renderTeleopPerformance({
    session_active: false,
    last_session: {
      teleop_metrics: {
        target: 30, actual: 29.8, work: 4.2, jitter_p95: 1.1,
        overruns: "2/100", receive_age: 3.0, ik: 0.7, read: 1.0,
        send: 0.4, command_path: 2.5,
      },
      recording_status: "finalized",
      clamp_events: 5,
    },
    last_session_ended_at: 1700000000,
    capture: { status: "stopped", samples: 0, last_path: null },
  }, "running");
  const text = perfText();
  check("H-session-completed", /Last session \(completed\)/.test(text), text);
  check("H-sample-row", /Sample: Last valid sample from completed session/.test(text), text);
  check("H-actual", /Actual: 29\.8 Hz/.test(text), text);
  check("H-work", /Work: 4\.2 ms/.test(text), text);
  check("H-jitter", /Jitter p95: 1\.1 ms/.test(text), text);
}
// I. A session that never had a valid sample stays `unavailable` /
// `No valid sample recorded`: both when no metrics were ever captured
// and when the trailing snapshot is an explicit all-unavailable dict.
{
  state.launcherTogglesLastSnapshot = { debug_logs: true };
  renderTeleopPerformance({
    session_active: false,
    last_session: { teleop_metrics: null, recording_status: "finalized", clamp_events: 0 },
    last_session_ended_at: 1700000000,
    capture: { status: "stopped", samples: 0, last_path: null },
  }, "running");
  const text = perfText();
  check("I-session-completed", /Last session \(completed\)/.test(text), text);
  check("I-no-valid-sample", /Sample: No valid sample recorded/.test(text), text);
  check("I-actual-unavailable", /Actual: unavailable/.test(text), text);
  check("I-work-unavailable", /Work: unavailable/.test(text), text);
  renderTeleopPerformance({
    session_active: false,
    last_session: {
      teleop_metrics: {
        target: null, actual: null, work: null, jitter_p95: null,
        overruns: "unavailable", receive_age: null, ik: null, read: null,
        send: null, command_path: null, control: "0/0",
      },
      recording_status: "finalized",
      clamp_events: 0,
    },
    last_session_ended_at: 1700000000,
    capture: { status: "stopped", samples: 0, last_path: null },
  }, "running");
  const text2 = perfText();
  check("I2-no-valid-sample", /Sample: No valid sample recorded/.test(text2), text2);
  check("I2-actual-unavailable", /Actual: unavailable/.test(text2), text2);
  // I3. A realistic trailing transition echoes the scheduler constant
  // (`target=30`) with every measurement unavailable. The target echo is
  // not a control sample, so the session still reports no valid sample.
  renderTeleopPerformance({
    session_active: false,
    last_session: {
      teleop_metrics: {
        target: 30, actual: null, work: null, jitter_p95: null,
        overruns: "0/0", receive_age: null, ik: null, read: null,
        send: null, command_path: null, control: "0/0",
      },
      recording_status: "finalized",
      clamp_events: 0,
    },
    last_session_ended_at: 1700000000,
    capture: { status: "stopped", samples: 0, last_path: null },
  }, "running");
  const text3 = perfText();
  check("I3-no-valid-sample", /Sample: No valid sample recorded/.test(text3), text3);
  check("I3-actual-unavailable", /Actual: unavailable/.test(text3), text3);
}
console.log("CAPTURE-UI PASS debug-gate+session-truthfulness across 10 scenarios");
'''


class DiagnosticCaptureRenderTests(unittest.TestCase):
    def test_real_render_is_truthful_across_gate_and_session_states(self):
        if _node() is None:
            self.skipTest("node is not available")
        with tempfile.TemporaryDirectory(prefix="gh-capture-ui-") as raw:
            directory = Path(raw)
            for name in ("dashboard_core.js", "dashboard_view.js", "edit_guard.js"):
                (directory / name).write_text(
                    (DASHBOARD / name).read_text(encoding="utf-8"),
                    encoding="utf-8",
                )
            (directory / "harness.mjs").write_text(
                CAPTURE_RENDER_HARNESS, encoding="utf-8"
            )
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
        self.assertEqual(
            completed.returncode,
            0,
            f"harness failed:\n{completed.stdout}\n{completed.stderr}",
        )
        self.assertIn(
            "CAPTURE-UI PASS debug-gate+session-truthfulness",
            completed.stdout,
        )

    def test_telemetry_resets_capture_on_session_boundaries(self):
        from launcher.runtime_telemetry import RuntimeTelemetry

        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        self.assertEqual(telemetry.capture["status"], "stopped")
        telemetry.consume("Quest capture started: captures/quest_motion_x")
        self.assertEqual(telemetry.capture["status"], "capturing")
        telemetry.end_session()
        # A reconnect/restart serves a stopped capture: no phantom active.
        self.assertEqual(telemetry.capture["status"], "stopped")
        self.assertIsNone(telemetry.capture["last_path"])
        telemetry.begin_session(recording_enabled=False)
        self.assertEqual(telemetry.capture["status"], "stopped")


@unittest.skipUnless(HAS_LEROBOT, "E2 capture tests require the LeRobot runtime")
class CaptureArtifactSerializationTests(unittest.TestCase):
    def test_e2_fields_serialize(self):
        import json as json_module

        packet = {
            "enabled": False,
            "pos": [0.0, 0.0, 0.0],
            "rot": [0.0, 0.0, 0.0, 1.0],
            "joystickX": 0.0,
            "trigger": 0.5,
        }
        sample = {
            "schema_version": 1,
            "kind": "result",
            "sample_id": 1,
            "sequence": 1,
            "replay_time_s": 1.0,
            "side": "left",
            "controller_observation": packet,
            "robot_observation": {"joint": 0.0},
            "live_action": {"joint": 0.2},
            "sent_action": {"joint": 0.1},
            "clamped": True,
            "clamped_joints": ["joint"],
            "joint_clamp_delta": {"joint": -0.1},
            "joint_clamp_limit_tick": {"joint": 10.0},
            "configured_fps": 30.0,
            "tick_perf_ns": 123456789,
            "present_pos_reuse": {
                "present_pos_reused": True,
                "reuse_age_ms": 5.0,
                "reuse_fallback_reason": None,
            },
            "timing_s": {},
        }
        self.assertEqual(_validate_sample(sample, 0), sample)
        self.assertEqual(
            json_module.loads(json_module.dumps(sample)), sample
        )


class WebxrStaleCopyTests(unittest.TestCase):
    def test_joint_copy_uses_absolute_semantics(self):
        source = (
            ROOT
            / "src"
            / "telerobot"
            / "web_ui"
            / "js"
            / "components"
            / "websocket-panel.js"
        ).read_text(encoding="utf-8")
        self.assertIn("Custom joint: deg max jump", source)
        self.assertIn("Custom EE: mm/tick @ 30 Hz", source)
        self.assertIn("Low 6.25 · Medium 12.5 · High 25", source)
        self.assertNotIn("Joints: deg/tick", source)
        self.assertNotIn("Custom values @ 30 Hz", source)
        for line in (
            "Custom joint: deg max jump",
            "Custom EE: mm/tick @ 30 Hz",
            "Low 6.25 · Medium 12.5 · High 25",
        ):
            self.assertLessEqual(len(line), 38)


TESTING_TAB_HARNESS = r'''
// Real lifecycle proof: drive the ACTUAL dashboard_view.js Testing-tab
// helpers with a minimal DOM. Debug OFF hides tab+panel; Debug ON reveals
// the tab without navigating; leaving debug while viewing Testing falls
// back to Control Center; Debug ON never moves the user.
const registry = new Map();
class El {
  constructor(id) {
    this.id = id; this.hidden = false; this.textContent = ""; this.disabled = false;
    this._attrs = {}; this._classes = new Set();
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
  setAttribute(name, value) { this._attrs[name] = String(value); }
  getAttribute(name) { return this._attrs[name]; }
}
const byId = (id) => { if (!registry.has(id)) registry.set(id, new El(id)); return registry.get(id); };
globalThis.document = { getElementById: byId, createElement: (tag) => new El(""), querySelectorAll: () => [] };
globalThis.window = {};
const view = await import("./dashboard_view.js");
const { renderTestingTabVisibility, activateTab } = view;
if (typeof renderTestingTabVisibility !== "function") { console.log("TESTING-TAB FAIL renderTestingTabVisibility not exported"); process.exit(1); }
if (typeof activateTab !== "function") { console.log("TESTING-TAB FAIL activateTab not exported"); process.exit(1); }
const fail = (message) => { console.log(`TESTING-TAB FAIL ${message}`); process.exit(1); };
const check = (name, cond, detail = "") => { if (!cond) fail(`${name} ${detail}`); };
// Seed: user sits on Control Center with Debug Mode OFF.
byId("control-tab").classList.add("active");
byId("control-tab").setAttribute("aria-selected", "true");
byId("control-panel").hidden = false;
byId("training-tab").setAttribute("aria-selected", "false");
byId("training-panel").hidden = true;
byId("testing-tab").hidden = true;
byId("testing-tab").setAttribute("aria-selected", "false");
byId("testing-panel").hidden = true;
// 1. Debug OFF → tab + panel hidden.
renderTestingTabVisibility(false);
check("off-tab-hidden", byId("testing-tab").hidden === true);
check("off-panel-hidden", byId("testing-panel").hidden === true);
check("off-stays-on-control", byId("control-tab").classList.contains("active") && byId("control-panel").hidden === false);
// 2. Debug ON → tab visible, panel still hidden until the user navigates.
renderTestingTabVisibility(true);
check("on-tab-visible", byId("testing-tab").hidden === false);
// 3. OFF→ON appears with NO auto-navigation away from Control Center.
check("on-no-autonav", byId("control-tab").classList.contains("active") && byId("control-panel").hidden === false && byId("testing-panel").hidden === true);
// 4. ON→OFF while viewing Testing → Control Center active, Testing hidden.
activateTab("testing-tab", "testing-panel");
check("view-testing", byId("testing-panel").hidden === false && byId("testing-tab").classList.contains("active"));
renderTestingTabVisibility(false);
check("fallback-control-active", byId("control-tab").classList.contains("active") && byId("control-panel").hidden === false);
check("fallback-testing-hidden", byId("testing-tab").hidden === true && byId("testing-panel").hidden === true);
check("fallback-aria", byId("control-tab").getAttribute("aria-selected") === "true" && byId("testing-tab").getAttribute("aria-selected") === "false");
// 5. Debug ON while viewing Testing keeps the user there (never navigates).
renderTestingTabVisibility(true);
activateTab("testing-tab", "testing-panel");
renderTestingTabVisibility(true);
check("on-keeps-testing", byId("testing-panel").hidden === false && byId("testing-tab").classList.contains("active"));
// 6. Debug OFF while on Control Center leaves the current tab untouched.
activateTab("control-tab", "control-panel");
renderTestingTabVisibility(false);
check("off-keeps-control", byId("control-tab").classList.contains("active") && byId("control-panel").hidden === false);
console.log("TESTING-TAB PASS off-hidden+on-visible+no-autonav+fallback+sticky across 6 scenarios");
'''

CAPTURE_ACTION_HARNESS = r'''
// Real action proof: load the ACTUAL app.js with a minimal DOM, click the
// single Diagnostic Capture pair, and verify each click POSTs exactly once
// to the authoritative endpoint. Flipping the Debug Mode toggle must POST
// no capture command (capability only, never a recording).
const posts = [];
const registry = new Map();
const documentListeners = new Map();
const teleopPanel = { contains: (target) => typeof target?.id === "string" && target.id.startsWith("teleop-") };
class FakeElement {
  constructor(id, tag = "DIV", type = "") {
    this.id = id; this.tagName = tag; this.type = type;
    this._value = ""; this.checked = false; this.disabled = false; this.hidden = false;
    this.textContent = ""; this.dataset = {}; this.options = []; this.listeners = {};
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
  replaceChildren() {} append() {} remove() {} click() {}
}
function byIdStub(id) { if (!registry.has(id)) registry.set(id, new FakeElement(id)); return registry.get(id); }
globalThis.document = {
  getElementById: byIdStub,
  addEventListener(type, fn) { (documentListeners.get(type) ?? documentListeners.set(type, []).get(type)).push(fn); },
  createElement: () => new FakeElement(""), createTextNode: (t) => ({ textContent: t }),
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
const toggles = ["dummy-mode", "no-cameras-mode", "debug-logs"];
for (const id of toggles) { const el = byIdStub(id); el.tagName = "INPUT"; el.type = "checkbox"; el.checked = false; }
await import("./app.js");
const core = await import("./dashboard_core.js");
core.state.serverStatus = "running";
core.state.revision = 1;
for (const el of registry.values()) el.disabled = false;
const fail = (msg) => { console.log(`CAPTURE-ACTION FAIL ${msg}`); process.exit(1); };
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const capturePosts = () => posts.filter((post) => post.url === "/api/v1/teleop/capture");
async function clickOnce(id) {
  const before = capturePosts().length;
  const el = byIdStub(id);
  el.dispatchEvent({ type: "click", target: el, isTrusted: true });
  await sleep(120);
  const fresh = posts.slice().filter((post) => post.url === "/api/v1/teleop/capture").slice(before);
  if (fresh.length !== 1) fail(`${id} expected exactly 1 capture POST, saw ${fresh.length}`);
  return JSON.parse(fresh[0].body).payload;
}
// Start posts {enabled:true} exactly once with confirmation copy.
{
  const payload = await clickOnce("diagnostic-capture-start");
  if (payload?.enabled !== true) fail(`start payload wrong: ${JSON.stringify(payload)}`);
  if (byIdStub("diagnostic-capture-status").textContent !== "Motion capture requested.") fail(`start confirmation wrong: ${byIdStub("diagnostic-capture-status").textContent}`);
}
// Stop posts {enabled:false} exactly once with confirmation copy.
{
  const payload = await clickOnce("diagnostic-capture-stop");
  if (payload?.enabled !== false) fail(`stop payload wrong: ${JSON.stringify(payload)}`);
  if (byIdStub("diagnostic-capture-status").textContent !== "Motion capture stop requested.") fail(`stop confirmation wrong: ${byIdStub("diagnostic-capture-status").textContent}`);
}
// Debug Mode alone never starts a capture: flipping the toggle posts no
// capture command even though the toggles save itself runs.
{
  const before = capturePosts().length;
  const toggle = byIdStub("debug-logs");
  toggle.checked = true;
  toggle.dispatchEvent({ type: "change", target: toggle, isTrusted: true });
  await sleep(150);
  if (capturePosts().length !== before) fail("debug toggle posted a capture command");
}
console.log(`CAPTURE-ACTION PASS start+stop exactly-once, debug-toggle never captures, posts=${posts.length}`);
'''

CAPABILITY_HARNESS = r'''
// Real capability proof: drive the ACTUAL dashboard_core.js
// applyCapabilities with and without the teleop.capture command.
const registry = new Map();
class El {
  constructor(id) { this.id = id; this.hidden = false; this.disabled = false; this.textContent = ""; }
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
const fail = (message) => { console.log(`CAPTURE-CAPABILITY FAIL ${message}`); process.exit(1); };
const check = (name, cond, detail = "") => { if (!cond) fail(`${name} ${detail}`); };
const manifest = (commands) => ({ version: 1, commands, reads: [] });
// Capability absent → the capture row hides as a unit, safely.
core.applyCapabilities(manifest(["server.start", "teleop.settings"]));
check("absent-hidden", byId("diagnostics-capture-row").hidden === true);
// Capability present → the row is shown.
core.applyCapabilities(manifest(["server.start", "teleop.settings", "teleop.capture"]));
check("present-visible", byId("diagnostics-capture-row").hidden === false);
console.log("CAPTURE-CAPABILITY PASS absent-hidden+present-visible");
'''


def _run_node_harness(harness: str, pass_marker: str, prefix: str) -> None:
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
            timeout=60,
        )
    assert completed.returncode == 0, (
        f"harness failed:\n{completed.stdout}\n{completed.stderr}"
    )
    assert pass_marker in completed.stdout, (
        f"pass marker missing:\n{completed.stdout}\n{completed.stderr}"
    )


class TestingTabVisibilityTests(unittest.TestCase):
    """Part 14 (Testing tab): debug-gated visibility with no auto-navigation."""

    def test_testing_tab_lifecycle_through_the_real_view_helpers(self):
        _run_node_harness(
            TESTING_TAB_HARNESS,
            "TESTING-TAB PASS",
            prefix="gh-testing-tab-",
        )

    def test_long_capture_paths_wrap_via_stylesheet_without_clipping(self):
        # The renderer keeps the full path text (pinned by scenario G
        # above); the visual wrap is a stylesheet contract on the Testing
        # panel so nothing overflows horizontally.
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn(
            "#testing-panel .status-line { overflow-wrap: anywhere; }",
            styles,
        )


class DiagnosticCaptureActionTests(unittest.TestCase):
    """Part 14 (Diagnostic Capture): exactly-once POSTs, never auto-started."""

    def test_capture_clicks_post_exactly_once_and_debug_never_captures(self):
        _run_node_harness(
            CAPTURE_ACTION_HARNESS,
            "CAPTURE-ACTION PASS",
            prefix="gh-capture-action-",
        )

    def test_capture_row_hides_as_a_unit_without_the_capability(self):
        _run_node_harness(
            CAPABILITY_HARNESS,
            "CAPTURE-CAPABILITY PASS",
            prefix="gh-capture-capability-",
        )

    def test_desktop_dashboard_holds_no_diagnostic_stage_calls(self):
        # The desktop capture path is one POST to /api/v1/teleop/capture and
        # the desktop trace path is one POST to /api/v1/teleop/trace plus the
        # allowlisted trace-file download; headset/diagnostic-stage machinery
        # (d1b, /api/d1b, web_ui, headset trace internals) stays out of the
        # desktop bundle — the headset surface is untouched.
        allowed_trace_markers = (
            "teleopTrace",
            "TeleopTrace",
            "traceFileName",
            "teleop_trace_",
        )
        for name in ("app.js", "dashboard_core.js", "dashboard_view.js", "edit_guard.js"):
            source = (DASHBOARD / name).read_text(encoding="utf-8")
            lowered = source.lower()
            self.assertNotIn("d1b", lowered, name)
            self.assertNotIn("D1B", source, name)
            self.assertNotIn("/api/d1b", source, name)
            self.assertNotIn("__telerobotD1B", source, name)
            self.assertNotIn("web_ui", source, name)
            self.assertNotIn("websocket-manager", source, name)
            self.assertNotIn("websocket-panel", source, name)
            self.assertNotIn("d1bDiagnosticsEnabled", source, name)
            self.assertNotIn("teleop_d1b_browser", source, name)
            self.assertNotIn("teleop_d1b_diagnostics", source, name)
            # Any remaining "trace" mention must belong to the carved-out
            # supervisor trace API surface: the endpoint/command/ids/render
            # helpers/snapshot field/status copy use the standalone "trace"
            # word (or hyphen form), while the camel/snake helpers below
            # cover the joined spellings.
            for index, line in enumerate(source.splitlines()):
                if "trace" not in line.lower():
                    continue
                self.assertTrue(
                    re.search(r"\btrace\b", line, flags=re.IGNORECASE) is not None
                    or any(marker in line for marker in allowed_trace_markers),
                    f"{name}:{index + 1}: unexpected trace mention: {line.strip()[:160]}",
                )
        # The carved-out surface itself is pinned: exactly one trace POST
        # path plus the allowlisted file download, driven by teleop.trace.
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertEqual(app.count('postCommand("/api/v1/teleop/trace"'), 1)
        self.assertEqual(app.count("/api/v1/teleop/trace/file?name="), 1)
        self.assertIn('supportsCommand("teleop.trace")', (DASHBOARD / "dashboard_core.js").read_text(encoding="utf-8"))
        self.assertIn('supportsCommand("teleop.trace")', (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

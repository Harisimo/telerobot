"""Parts G/H/J-UI: Diagnostic Capture control in the General/Startup area.

The dashboard already had Teleop Performance capture buttons driven by the
existing ``POST /api/v1/teleop/capture {enabled: bool}`` action and the
``runtime_telemetry.capture`` snapshot state. These tests pin the manual
General-area control added alongside Debug Mode:

* present in Startup Options with Start/Stop + a capability-vs-session
  status line (G1/H1);
* wired to the single existing capture action, no duplicate POST path (G2);
* gated on the already-snapshotted ``launcher_toggles.debug_logs``
  capability flag — no new snapshot machinery (G3);
* truthful across reconnect/session reset: no phantom active capture (H2);
* capture artifact E2 fields still serialize (J);
* stale Quest WebXR joint copy uses absolute semantics (G4, pins the
  corrected strings alongside the b4 node suites).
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
    def test_general_capture_control_lives_in_startup_options(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        for element_id in (
            "diagnostics-capture-row",
            "diagnostic-capture-start",
            "diagnostic-capture-stop",
            "diagnostic-capture-status",
        ):
            self.assertIn(f'id="{element_id}"', html)
        self.assertIn("Start Diagnostic Capture", html)
        self.assertIn("Stop Diagnostic Capture", html)
        # Placement: inside Startup Options, right after the launcher toggles
        # status and before the camera profile row — where a user looking for
        # diagnostics (Debug Mode) finds it.
        startup = html.split("<h2>Startup Options</h2>", 1)[1].split(
            "<details", 1
        )[0]
        self.assertIn('id="diagnostics-capture-row"', startup)
        self.assertLess(
            startup.index('id="launcher-toggles-status"'),
            startup.index('id="diagnostics-capture-row"'),
        )
        self.assertLess(
            startup.index('id="diagnostics-capture-row"'),
            startup.index('id="camera-resolution"'),
        )
        # The Teleop Performance buttons keep working untouched.
        self.assertIn('id="quest-capture-start"', html)
        self.assertIn('id="quest-capture-stop"', html)
        self.assertIn('id="quest-capture-status"', html)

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
        # Exactly one POST path for the file capture: both button pairs share
        # requestQuestCapture; no duplicate command or endpoint.
        self.assertEqual(app.count("/api/v1/teleop/capture"), 1)
        for button in (
            "quest-capture-start",
            "quest-capture-stop",
            "diagnostic-capture-start",
            "diagnostic-capture-stop",
        ):
            self.assertIn(f'byId("{button}")', app)
        self.assertIn(
            'byId("diagnostic-capture-start").addEventListener("click", () => { void requestQuestCapture(true); });',
            app,
        )
        self.assertIn(
            'byId("diagnostic-capture-stop").addEventListener("click", () => { void requestQuestCapture(false); });',
            app,
        )
        # The shared action drives both status rows from the same text.
        action = app.split("async function requestQuestCapture", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertIn('byId("quest-capture-status")', action)
        self.assertIn('byId("diagnostic-capture-status")', action)

    def test_debug_toggle_never_starts_a_file_capture(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        toggles = app.split("async function saveLauncherToggles", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertIn("/api/v1/launcher/toggles", toggles)
        self.assertNotIn("capture", toggles.lower())
        # requestQuestCapture is reachable only from the four capture buttons.
        references = [
            line
            for line in app.splitlines()
            if "requestQuestCapture" in line
        ]
        self.assertEqual(len(references), 5)  # def + 4 listeners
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
        # The render helper is exported for the node truthfulness harness.
        export_block = re.search(
            r"export\s*\{([^}]*)\}", view
        )
        self.assertIsNotNone(export_block)
        self.assertIn("renderTeleopPerformance", export_block.group(1))
        # Unsupported-host capability hides the row as a unit.
        core = (DASHBOARD / "dashboard_core.js").read_text(encoding="utf-8")
        self.assertIn('byId("diagnostics-capture-row")', core)
        self.assertIn('supportsCommand("teleop.capture")', core)


CAPTURE_RENDER_HARNESS = r'''
const registry = new Map();
class El {
  constructor(id) { this.id = id; this.textContent = ""; this.disabled = false; this.hidden = false; this.children = []; }
  replaceChildren() { this.children = []; }
  append(...children) { for (const child of children) this.children.push(child); }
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
  qstart: byId("quest-capture-start"),
  qstop: byId("quest-capture-stop"),
  qstatus: byId("quest-capture-status"),
});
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
  check("A-quest-stopped", nodes.qstatus.textContent === "Motion capture is stopped.", nodes.qstatus.textContent);
}
// B. Debug Mode OFF + capture inactive: control disabled with truthful hint.
{
  const nodes = render({ debugLogs: false, serverStatus: "running", capture: { status: "stopped", samples: 0, last_path: null } });
  check("B-start-disabled", nodes.start.disabled === true);
  check("B-stop-disabled", nodes.stop.disabled === true);
  check("B-hint", /Diagnostics: disabled/.test(nodes.status.textContent) && /Debug Mode/.test(nodes.status.textContent), nodes.status.textContent);
  check("B-no-capturing", !/capturing|recording/i.test(nodes.status.textContent), nodes.status.textContent);
}
// C. Start path: capturing telemetry renders active state on both rows.
{
  const nodes = render({ debugLogs: true, serverStatus: "running", capture: { status: "capturing", samples: 12, duration_s: 3.2, last_path: null } });
  check("C-start-disabled", nodes.start.disabled === true);
  check("C-stop-enabled", nodes.stop.disabled === false);
  check("C-status-recording", /Diagnostics: enabled · Capture: recording/.test(nodes.status.textContent) && /Samples: 12/.test(nodes.status.textContent), nodes.status.textContent);
  check("C-quest-capturing", /^Capturing/.test(nodes.qstatus.textContent) && /Samples: 12/.test(nodes.qstatus.textContent), nodes.qstatus.textContent);
  check("C-quest-gating", nodes.qstart.disabled === true && nodes.qstop.disabled === false);
}
// D. Stop path: stopped with path shows the saved location on both rows.
{
  const nodes = render({ debugLogs: true, serverStatus: "running", capture: { status: "stopped", samples: 41, duration_s: null, last_path: "captures/quest_motion_abc" } });
  check("D-start-enabled", nodes.start.disabled === false);
  check("D-stop-disabled", nodes.stop.disabled === true);
  check("D-status-path", /Capture: stopped/.test(nodes.status.textContent) && /captures\/quest_motion_abc/.test(nodes.status.textContent), nodes.status.textContent);
  check("D-quest-path", /Last capture: .*captures\/quest_motion_abc/.test(nodes.qstatus.textContent), nodes.qstatus.textContent);
}
// E. Reconnect/session reset: fresh stopped telemetry, no phantom active.
{
  const nodes = render({ debugLogs: true, serverStatus: "running", capture: { status: "stopped", samples: 0, last_path: null } });
  check("E-no-phantom", !/capturing|recording/i.test(nodes.status.textContent) && !/capturing|recording/i.test(nodes.qstatus.textContent));
  check("E-start-enabled", nodes.start.disabled === false);
}
// F. Server stopped: everything disabled, still truthful (no recording claim).
{
  const nodes = render({ debugLogs: true, serverStatus: "idle", capture: { status: "stopped", samples: 0, last_path: null } });
  check("F-start-disabled", nodes.start.disabled === true);
  check("F-stop-disabled", nodes.stop.disabled === true);
  check("F-quest-disabled", nodes.qstart.disabled === true && nodes.qstop.disabled === true);
  check("F-no-recording", !/recording/i.test(nodes.status.textContent), nodes.status.textContent);
}
// G. Long unbroken capture path: rendered in full as text on both rows
// (never truncated or hidden); the stylesheet provides overflow-wrap for
// the visual wrap, so the renderer must not clip the string itself.
{
  const longPath = `C:\\captures\\quest_motion_${"a".repeat(200)}.json`;
  const nodes = render({ debugLogs: true, serverStatus: "running", capture: { status: "stopped", samples: 41, duration_s: null, last_path: longPath } });
  check("G-quest-full-path", nodes.qstatus.textContent.includes(longPath), nodes.qstatus.textContent);
  check("G-status-full-path", nodes.status.textContent.includes(longPath), nodes.status.textContent);
  check("G-no-truncation", !nodes.qstatus.textContent.endsWith("...") && !nodes.status.textContent.endsWith("..."));
}
console.log("CAPTURE-UI PASS debug-gate+session-truthfulness across 7 scenarios");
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


if __name__ == "__main__":
    unittest.main()

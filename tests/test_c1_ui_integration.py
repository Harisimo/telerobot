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
    for label_match in re.finditer(r"<label\b[^>]*>(.*?)</label>", html, flags=re.IGNORECASE | re.DOTALL):
        label_body = label_match.group(1)
        match = re.search(r"<(select|input)\b[^>]*>", label_body, flags=re.IGNORECASE)
        if match is None:
            continue
        tag = match.group(1).lower()
        attributes = dict(re.findall(r'([:\w-]+)\s*=\s*"([^"]*)"', match.group(0)))
        control_id = attributes.get("id", "")
        if not control_id.startswith("teleop-"):
            continue
        visible_label = re.sub(r"<[^>]+>", "", label_body)
        visible_label = re.sub(r"\s+", " ", visible_label).strip().rstrip(":")
        semantics = _TELEOP_SEMANTICS.get(visible_label)
        if semantics is None:
            raise AssertionError(f"Undocumented teleop label in index.html: {visible_label!r}")
        payload_key, requested_value, initial_value = semantics
        controls.append(
            {
                "id": control_id,
                "tag": tag,
                "type": attributes.get("type", "select-one" if tag == "select" else "text"),
                "payload_key": payload_key,
                "requested_value": requested_value,
                "initial_value": initial_value,
            }
        )
    return controls


# This contract is keyed by the visible label, not by DOM IDs.  IDs are
# discovered from index.html above, so renaming an element still exercises the
# real listener lookup instead of silently shrinking coverage.
_TELEOP_SEMANTICS = {
    "Workspace Scale": ("workspace_scale", "2:1 (Large)", "1:1 (Normal)"),
    "Gripper Trigger Mode": ("gripper_trigger_mode", "Release Trigger to Open", "Press Trigger to Open"),
    "Motion Smoothing": ("motion_smoothing", "Light", "Balanced"),
    "Gripper Speed": ("gripper_speed_mode", "Slow", "Normal"),
    "Joint Movement Clamp": ("joint_movement_clamp", "Medium", "Off"),
    "Custom Joint Step (deg/tick @ 30 Hz)": ("joint_movement_clamp_custom_deg", "12.5", "10"),
    "End-Effector Movement Clamp": ("end_effector_movement_clamp", "Low", "High"),
    "Custom End-Effector Step (cm/tick @ 30 Hz)": ("end_effector_movement_clamp_custom_cm", "7.5", "10"),
    "Target Robot Control Frequency (Hz)": ("teleop_frequency", "45", "30"),
}


M1_HARNESS = r'''
const controls = __CONTROLS__;
const posts = [];
const registry = new Map();
const documentListeners = new Map();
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
  querySelector: () => null, querySelectorAll: () => [],
  body: new FakeElement("body"), title: "",
};
globalThis.window = {
  addEventListener() {}, confirm: () => true, open: () => null,
  clearTimeout() {}, setTimeout() { return 0; },
};
for (const item of controls) {
  const el = byId(item.id);
  el.tagName = item.tag.toUpperCase(); el.type = item.type; el.value = item.initial_value;
  if (el.tagName === "SELECT") el.options = [{value: "Off"}, {value: "Low"}, {value: "Medium"}, {value: "High"}, {value: "Custom"}];
}
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET").toUpperCase() === "POST") {
    posts.push({url: String(url), body: JSON.parse(String(options.body || "{}"))});
    return {ok: true, status: 202, json: async () => ({status: "accepted"})};
  }
  throw new Error("poll intentionally offline in this DOM harness");
};
const { guard } = await import("./edit_guard.js");
await import("./app.js");
const fail = (message) => { console.log(`M1 FAIL ${message}`); process.exit(1); };
const valuesById = () => Object.fromEntries(controls.map((item) => [item.id, byId(item.id).type === "number" ? Number(byId(item.id).value) : byId(item.id).value]));
let revision = 0;
for (const item of controls) {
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
  const expectedValue = item.type === "number" ? Number(requestedValue) : requestedValue;
  if (envelope.payload?.[payloadKey] !== expectedValue) fail(`${item.id} wrong payload ${JSON.stringify(envelope.payload)}`);
  // Simulate the authoritative owner snapshot after the admitted command.
  const confirmation = valuesById();
  const result = guard.confirmPendingGroup(confirmation, ++revision);
  if (!result.confirmed) fail(`${item.id} did not confirm its pending edit`);
  for (const other of controls) if (guard.phaseOf(byId(other.id)) !== "clean") fail(`${other.id} remained ${guard.phaseOf(byId(other.id))}`);
  for (const other of controls) byId(other.id).disabled = false;
}
console.log(`M1 PASS discovered=${controls.length} posts=${posts.length} guard=clean`);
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
        self.assertIn("M1 PASS discovered=9 posts=9 guard=clean", completed.stdout)

    def test_m1_fault_injection_missing_listener_fails(self):
        if _node() is None:
            self.skipTest("node is not available")
        original = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        target_id = next(item["id"] for item in _teleop_controls_from_html() if item["payload_key"] == "joint_movement_clamp")
        # Select the actual teleop registration, not an unrelated change-listener
        # loop that happens to mention the same control (for example the
        # disabled-controls setup).  Requiring the handler body to call
        # teleopChanged makes the fault injection target the production save
        # path that M1 exercises.
        listener = re.search(
            rf'for \(const id of \[(?P<ids>[^\]]*"{re.escape(target_id)}"[^\]]*)\]\) '
            rf'byId\(id\)\.addEventListener\("change", \(event\) => \{{(?P<body>.*?)\n\}}\);',
            original,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(listener)
        self.assertIn("teleopChanged(event)", listener.group("body"))
        original_ids = listener.group("ids")
        faulty_ids = re.sub(rf'"{re.escape(target_id)}",?\s*', "", original_ids, count=1)
        faulty = original[:listener.start("ids")] + faulty_ids + original[listener.end("ids"):]
        self.assertNotEqual(original, faulty)
        faulty_listener = re.search(
            rf'for \(const id of \[(?P<ids>[^\]]*)\]\) byId\(id\)\.addEventListener\("change", \(event\) => \{{(?P<body>.*?)\n\}}\);',
            faulty,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(faulty_listener)
        self.assertNotIn(f'"{target_id}"', faulty_listener.group("ids"))
        self.assertIn("teleopChanged(event)", faulty_listener.group("body"))
        with tempfile.TemporaryDirectory(prefix="c1-m1-fault-") as raw:
            directory = Path(raw)
            _copy_dashboard(directory, app_source=faulty)
            completed = self._run_m1(directory)
        self.assertNotEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn(f"{target_id} expected exactly one POST", completed.stdout + completed.stderr)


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
        self.assertEqual(after["settings"]["revisions"], {})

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

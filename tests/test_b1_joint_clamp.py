"""Focused no-hardware regression coverage for Checkpoint B1."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


if str(SRC) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(SRC))

from launcher.launcher_options import (  # noqa: E402
    JOINT_MOVEMENT_CLAMP_OPTIONS,
)
from launcher.launcher_settings import LauncherSettings  # noqa: E402
from launcher.log_filters import NormalModeLogCompactor  # noqa: E402
from launcher.runtime_telemetry import RuntimeTelemetry  # noqa: E402


class SettingsAndPresentationTests(unittest.TestCase):
    def test_default_and_options_are_exact(self):
        self.assertEqual(JOINT_MOVEMENT_CLAMP_OPTIONS, ("Off", "Medium"))
        self.assertEqual(LauncherSettings().joint_movement_clamp, "Off")

    def test_warning_dump_is_statefully_hidden_without_orphans(self):
        compactor = NormalModeLogCompactor()
        lines = [
            "WARNING:root:Relative goal position magnitude had to be clamped to be safe.",
            "{'shoulder_pan': {",
            "    'present_pos': 1.0,",
            "    'goal_pos': 2.0},",
            "}",
            "WARNING:root:unrelated root warning {'keep': True}",
        ]
        displayed = [line for raw in lines for line in compactor.feed(raw)]
        self.assertEqual(displayed, ["WARNING:root:unrelated root warning {'keep': True}"])

    def test_warning_dump_is_preserved_in_debug_mode(self):
        compactor = NormalModeLogCompactor()
        lines = [
            "WARNING:root:Relative goal position magnitude had to be clamped to be safe.",
            "{'shoulder_pan': {'present_pos': 1.0, 'goal_pos': 2.0}}",
        ]
        displayed = [line for raw in lines for line in compactor.feed(raw, debug_enabled=True)]
        self.assertEqual(displayed, lines)

    def test_clamp_count_increments_once_per_header_and_resets_per_session(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        telemetry.consume("WARNING:root:Relative goal position magnitude had to be clamped to be safe.")
        telemetry.consume("{'shoulder_pan': {'present_pos': 1.0, 'goal_pos': 2.0}}")
        self.assertEqual(telemetry.as_dict()["clamp_events"], 1)
        telemetry.consume("WARNING:root:Relative goal position magnitude had to be clamped to be safe.")
        self.assertEqual(telemetry.as_dict()["clamp_events"], 2)
        telemetry.begin_session(recording_enabled=False)
        self.assertEqual(telemetry.as_dict()["clamp_events"], 0)

    def test_runtime_settings_contract_excludes_joint_clamp_and_ui_has_only_two_choices(self):
        runtime_writer = (ROOT / "launcher" / "headless_browser_supervisor.py").read_text(encoding="utf-8")
        self.assertNotIn("joint_movement_clamp", runtime_writer.split("def _write_runtime_settings_file", 1)[1].split("def _reset_session_teleop_settings", 1)[0])
        snapshot = (ROOT / "launcher" / "supervisor_snapshot.py").read_text(encoding="utf-8")
        self.assertIn("JOINT_MOVEMENT_CLAMP_OPTIONS", snapshot)
        html = (ROOT / "launcher" / "web_dashboard" / "index.html").read_text(encoding="utf-8")
        self.assertIn("Joint Movement Clamp", html)
        self.assertIn("Medium limits arm joints to 10°/tick at 30 Hz", html)
        self.assertNotIn("Gripper Clamp", html)
        app = (ROOT / "launcher" / "web_dashboard" / "app.js").read_text(encoding="utf-8")
        view = (ROOT / "launcher" / "web_dashboard" / "dashboard_view.js").read_text(encoding="utf-8")
        self.assertIn("teleop-joint-movement-clamp", app)
        self.assertIn("joint_movement_clamp", app)
        self.assertIn("joint_movement_clamp", view)
        self.assertIn('function serverIsStopped(status) { return ["idle", "failed", "succeeded", "cancelled"].includes(status); }', view)
        self.assertNotIn("joint_movement_clamp", (ROOT / "src" / "telerobot" / "server" / "webxr_server.py").read_text(encoding="utf-8"))

    def test_snapshot_advertises_only_off_and_medium(self):
        from launcher.supervisor_snapshot import project_supervisor_observation

        recording = Mock()
        recording.as_dict.return_value = {}
        observation = project_supervisor_observation(
            lifecycle={"status": "idle"},
            settings=LauncherSettings(),
            recording=recording,
            runtime_telemetry=RuntimeTelemetry(),
            assignment=None,
            supported_commands=(),
            supported_reads=(),
            profile_requires_new_dataset=False,
            validation={"status": "idle"},
            selected_dataset=None,
            dataset_library=(),
            training_snapshot=None,
            trained_runs={},
            system_health=None,
            calibration=None,
            policy_snapshot=None,
            cameras=(),
            last_error=None,
        )
        desired = observation["settings"]["desired"]
        self.assertEqual(desired["joint_movement_clamp"], "Off")
        self.assertEqual(desired["teleop_options"]["joint_movement_clamp"], ["Off", "Medium"])

    def test_clamp_change_is_accepted_stopped_and_rejected_running(self):
        if not available("yaml"):
            self.skipTest("headless supervisor test requires PyYAML")
        from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor

        class Repository:
            def __init__(self):
                self.value = LauncherSettings()

            def load(self):
                return self.value

            def save(self, settings):
                self.value = settings

        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            repository = Repository()
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                settings_repository=repository,
            )
            payload = {
                "workspace_scale": supervisor.settings.workspace_scale,
                "gripper_trigger_mode": supervisor.settings.gripper_trigger_mode,
                "motion_smoothing": supervisor.settings.motion_smoothing,
                "gripper_speed_mode": supervisor.settings.gripper_speed_mode,
                "teleop_frequency": supervisor.settings.teleop_frequency,
                "joint_movement_clamp": "Medium",
            }
            for stopped_status in ("idle", "failed", "succeeded", "cancelled"):
                supervisor.backend.lifecycle.snapshot = lambda status=stopped_status: {
                    "status": status
                }
                payload["joint_movement_clamp"] = "Medium"
                self.assertEqual(
                    supervisor._set_teleop_settings(payload)["status"], "succeeded"
                )
                self.assertEqual(repository.value.joint_movement_clamp, "Medium")

            supervisor.backend.lifecycle.snapshot = lambda: {"status": "running"}
            payload["joint_movement_clamp"] = "Off"
            result = supervisor._set_teleop_settings(payload)
            self.assertEqual(result["reason_code"], "joint_movement_clamp_restart_required")
            self.assertEqual(repository.value.joint_movement_clamp, "Medium")


@unittest.skipUnless(available("yaml"), "B1 persistence tests require PyYAML")
class PersistenceTests(unittest.TestCase):
    def test_windows_config_round_trip_and_legacy_default(self):
        from launcher.launcher_settings_repository import LauncherSettingsRepository

        # The Windows config writer intentionally emits WSL paths only for a
        # real Windows drive path; keep this fixture beneath the project drive
        # so the persistence test exercises that contract honestly.
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            path = Path(directory) / "config.yaml"
            repository = LauncherSettingsRepository(path)
            repository.save(LauncherSettings(joint_movement_clamp="Medium"), detected_port="dummy")
            self.assertEqual(repository.load().joint_movement_clamp, "Medium")
            path.write_text("robot:\n  fps: 30\ncameras: {}\narms:\n  right:\n    port: dummy\n", encoding="utf-8")
            self.assertEqual(repository.load().joint_movement_clamp, "Off")

    def test_linux_state_and_backend_config_round_trip(self):
        from launcher.linux_settings_repository import LinuxLauncherSettingsRepository

        if __import__("os").name != "posix":
            self.skipTest("native Linux settings repository is Linux-only")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = LinuxLauncherSettingsRepository(root / "config.yaml", root / "desired.yaml")
            settings = LauncherSettings(
                joint_movement_clamp="Medium", dummy_mode=True, no_cameras_mode=True
            )
            repository.save(settings)
            self.assertEqual(repository.load().joint_movement_clamp, "Medium")
            output_path = repository.write_backend_config(settings, detected_port="dummy")
            import yaml
            document = yaml.safe_load(Path(output_path).read_text(encoding="utf-8"))
            self.assertEqual(document["robot"]["joint_movement_clamp"], "Medium")

    def test_linux_legacy_state_defaults_missing_clamp_and_rejects_invalid_clamp(self):
        from dataclasses import asdict
        from launcher.linux_settings_repository import LinuxLauncherSettingsRepository
        import yaml

        if __import__("os").name != "posix":
            self.skipTest("native Linux settings repository is Linux-only")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "desired.yaml"
            config = root / "config.yaml"
            repository = LinuxLauncherSettingsRepository(config, state)
            legacy = asdict(LauncherSettings(dummy_mode=True, no_cameras_mode=True))
            legacy.pop("joint_movement_clamp")
            state.write_text(
                yaml.safe_dump({"version": 1, "settings": legacy}, sort_keys=False),
                encoding="utf-8",
            )
            self.assertEqual(repository.load().joint_movement_clamp, "Off")

            legacy["joint_movement_clamp"] = "Unsafe"
            state.write_text(
                yaml.safe_dump({"version": 1, "settings": legacy}, sort_keys=False),
                encoding="utf-8",
            )
            config.write_text(
                "robot:\n  fps: 30\n  joint_movement_clamp: Medium\n"
                "cameras: {}\narms:\n  right:\n    port: dummy\n",
                encoding="utf-8",
            )
            self.assertEqual(repository.load().joint_movement_clamp, "Medium")

    def test_windows_config_writer_persists_medium_and_off_clamp(self):
        from launcher.launcher_settings_repository import LauncherSettingsRepository
        import yaml

        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            for clamp in ("Medium", "Off"):
                path = Path(directory) / f"config-{clamp}.yaml"
                repository = LauncherSettingsRepository(path)
                repository.save(LauncherSettings(joint_movement_clamp=clamp), detected_port="dummy")
                document = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertEqual(document["robot"]["joint_movement_clamp"], clamp)


@unittest.skipUnless(available("lerobot") and available("yaml"), "LeRobot 0.6.1 tests require the installed runtime")
class InstalledLeRobotTests(unittest.TestCase):
    def _config_text(self, *, fps: int, clamp: str, dual: bool = False, use_degrees: bool = True) -> str:
        arms = (
            "  left:\n    type: so100\n    port: dummy\n    use_degrees: %s\n"
            "  right:\n    type: so100\n    port: dummy\n    use_degrees: %s\n"
            % (str(use_degrees).lower(), str(use_degrees).lower())
            if dual
            else "  right:\n    type: so100\n    port: dummy\n    use_degrees: %s\n" % str(use_degrees).lower()
        )
        return f"robot:\n  id: {'duo_robot' if dual else 'single_arm'}\n  fps: {fps}\n  joint_movement_clamp: {clamp}\ncameras: {{}}\narms:\n{arms}"

    def test_off_single_and_dual_pass_none(self):
        from telerobot.config import load_robot

        with tempfile.TemporaryDirectory() as directory:
            single_path = Path(directory) / "single.yaml"
            single_path.write_text(self._config_text(fps=30, clamp="Off"), encoding="utf-8")
            single, _ = load_robot(single_path)
            self.assertIsNone(single.config.max_relative_target)
            dual_path = Path(directory) / "dual.yaml"
            dual_path.write_text(self._config_text(fps=30, clamp="Off", dual=True), encoding="utf-8")
            dual, _ = load_robot(dual_path)
            self.assertIsNone(dual.config.left_arm_config.max_relative_target)
            self.assertIsNone(dual.config.right_arm_config.max_relative_target)

    def test_medium_uses_configured_fps_and_exact_native_dict(self):
        from telerobot.config import load_robot

        expected_names = {
            "shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"
        }
        with tempfile.TemporaryDirectory() as directory:
            for fps, arm_limit in ((30, 10.0), (50, 6.0)):
                path = Path(directory) / f"{fps}.yaml"
                path.write_text(self._config_text(fps=fps, clamp="Medium"), encoding="utf-8")
                robot, cfg = load_robot(path)
                limits = robot.config.max_relative_target
                self.assertEqual(set(limits), expected_names)
                self.assertEqual(limits["gripper"], 100.0)
                for name in expected_names - {"gripper"}:
                    self.assertIs(type(limits[name]), float)
                    self.assertEqual(limits[name], arm_limit)
                self.assertEqual(cfg.fps, fps)

    def test_medium_rejects_non_degree_arm_configs(self):
        from telerobot.config import load_robot

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.yaml"
            path.write_text(self._config_text(fps=30, clamp="Medium", use_degrees=False), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "use_degrees"):
                load_robot(path)

    def test_native_send_action_call_counts_and_gripper_full_range(self):
        from lerobot.robots.so_follower import SOFollower
        from lerobot.robots.so_follower.config_so_follower import SOFollowerRobotConfig
        from lerobot.robots.utils import ensure_safe_goal_position

        class FakeBus:
            is_connected = True

            def __init__(self, present):
                self.present = present
                self.reads = 0
                self.writes = []

            def sync_read(self, register, *, num_retry):
                self.reads += 1
                self.assert_register = register
                return dict(self.present)

            def sync_write(self, register, values):
                self.writes.append((register, dict(values)))

        motors = {name: 0.0 for name in ("shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper")}
        action = {f"{name}.pos": 1.0 for name in motors}
        off_config = SOFollowerRobotConfig(port="dummy", cameras={}, max_relative_target=None)
        off_robot = SOFollower.__new__(SOFollower)
        off_robot.config = off_config
        off_robot.cameras = {}
        off_robot.bus = FakeBus(motors)
        returned = off_robot.send_action(action)
        self.assertEqual(off_robot.bus.reads, 0)
        self.assertEqual(len(off_robot.bus.writes), 1)
        self.assertEqual(returned, action)

        medium_config = SOFollowerRobotConfig(
            port="dummy", cameras={}, max_relative_target={name: (100.0 if name == "gripper" else 10.0) for name in motors}
        )
        medium_robot = SOFollower.__new__(SOFollower)
        medium_robot.config = medium_config
        medium_robot.cameras = {}
        medium_robot.bus = FakeBus(motors)
        medium_action = {f"{name}.pos": (100.0 if name == "gripper" else 20.0) for name in motors}
        with self.assertLogs(level="WARNING") as warning_logs:
            sent = medium_robot.send_action(medium_action)
        self.assertEqual(medium_robot.bus.reads, 1)
        self.assertEqual(len(medium_robot.bus.writes), 1)
        self.assertEqual(sent["gripper.pos"], 100.0)
        self.assertEqual(sent["shoulder_pan.pos"], 10.0)
        self.assertIn(
            "Relative goal position magnitude had to be clamped to be safe.",
            "\n".join(warning_logs.output),
        )

        for present, goal in ((0.0, 100.0), (100.0, 0.0)):
            with self.assertNoLogs(level="WARNING"):
                safe = ensure_safe_goal_position(
                    {"gripper": (goal, present)}, {"gripper": 100.0}
                )
            self.assertEqual(safe, {"gripper": goal})


class DashboardClampWiringTests(unittest.TestCase):
    """Structural proof that a clamp selection reaches the teleop save path."""

    def _read(self, *parts: str) -> str:
        return (ROOT / "launcher" / "web_dashboard" / Path(*parts)).read_text(encoding="utf-8")

    def _ids_in_brackets(self, source: str) -> list:
        import re

        return re.findall(r'"([^"]+)"', source)

    def test_clamp_change_listener_registered_with_teleop_save(self):
        import re

        app = self._read("app.js")
        match = re.search(
            r'for \(const id of \[(.*?)\]\) byId\(id\)\.addEventListener\("change", teleopChanged\)',
            app,
        )
        self.assertIsNotNone(match, "teleopChanged change-listener registration not found")
        listener_ids = self._ids_in_brackets(match.group(1))
        expected = [
            "teleop-workspace-scale",
            "teleop-gripper-trigger",
            "teleop-motion-smoothing",
            "teleop-gripper-speed",
            "teleop-joint-movement-clamp",
            "teleop-frequency",
        ]
        self.assertEqual(listener_ids, expected)
        self.assertEqual(listener_ids.count("teleop-joint-movement-clamp"), 1)
        teleop_ids = re.search(r"const TELEOP_IDS = \[(.*?)\]", app)
        self.assertIsNotNone(teleop_ids, "TELEOP_IDS declaration not found")
        self.assertEqual(set(listener_ids), set(self._ids_in_brackets(teleop_ids.group(1))))

    def test_clamp_value_reaches_teleop_settings_post_payload(self):
        app = self._read("app.js")
        save_teleop = app.split("async function saveTeleop()")[1].split("async function ")[0]
        self.assertIn('joint_movement_clamp: values["teleop-joint-movement-clamp"]', save_teleop)
        self.assertIn("elements: TELEOP_IDS", save_teleop)

    def test_clamp_select_gated_on_stopped_state(self):
        import re

        view = self._read("dashboard_view.js")
        self.assertRegex(
            view,
            re.compile(r'key === "joint_movement_clamp"\s*\?\s*!serverIsStopped\(state\.serverStatus\)'),
        )

    def test_clamp_render_uses_persisted_value(self):
        view = self._read("dashboard_view.js")
        self.assertIn('["teleop-joint-movement-clamp", "joint_movement_clamp"]', view)
        self.assertIn('desired.joint_movement_clamp || "Off"', view)


DASHBOARD_JS_FILES = ("dashboard_core.js", "dashboard_view.js", "edit_guard.js", "app.js")

CLAMP_EVENT_HARNESS = r'''
// Real event-driven proof: load the ACTUAL app.js with a minimal DOM,
// dispatch a genuine `change` event on the clamp select, and verify the
// normal teleop save path POSTs joint_movement_clamp. Snapshot/log polls
// stay offline (fetch rejects GETs); only command POSTs succeed.
const posts = [];
const registry = new Map();
class FakeElement {
  constructor(id) {
    this.id = id; this.listeners = {}; this.dataset = {};
    this.disabled = false; this.hidden = false; this.textContent = "";
    this.value = ""; this.checked = false; this.type = ""; this.tagName = "DIV";
    this.classList = { toggle() {}, add() {}, remove() {} };
  }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  dispatchEvent(event) { for (const fn of this.listeners[event.type] ?? []) fn.call(this, event); return true; }
  setAttribute() {} closest() { return null; } replaceChildren() {} append() {} remove() {} click() {}
}
function byIdStub(id) { if (!registry.has(id)) registry.set(id, new FakeElement(id)); return registry.get(id); }
globalThis.document = {
  getElementById: byIdStub, addEventListener() {},
  createElement: () => new FakeElement(""), createTextNode: (t) => ({ textContent: t }),
  querySelector: () => null, querySelectorAll: () => [],
  body: new FakeElement("body"), title: "",
};
globalThis.window = {
  addEventListener() {}, confirm: () => true, open: () => null,
  clearTimeout: () => {}, setTimeout: () => 0,
};
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET").toUpperCase() === "POST") {
    posts.push({ url: String(url), body: String(options.body ?? "") });
    return { ok: true, status: 200, json: async () => ({}) };
  }
  throw new Error("poll unavailable");
};
function seedTeleop(id, value, type = "select-one") {
  const el = byIdStub(id); el.type = type;
  el.tagName = type === "select-one" ? "SELECT" : "INPUT"; el.value = value;
}
seedTeleop("teleop-workspace-scale", "1:1 (Normal)");
seedTeleop("teleop-gripper-trigger", "Press Trigger to Open");
seedTeleop("teleop-motion-smoothing", "Balanced");
seedTeleop("teleop-gripper-speed", "Normal");
seedTeleop("teleop-joint-movement-clamp", "Off");
byIdStub("teleop-joint-movement-clamp").options = [{ value: "Off" }, { value: "Medium" }];
seedTeleop("teleop-frequency", "30", "number");
await import("./app.js");
posts.length = 0;
const clamp = byIdStub("teleop-joint-movement-clamp");
clamp.value = "Medium";
clamp.dispatchEvent({ type: "change", target: clamp, isTrusted: false });
await new Promise((resolve) => setTimeout(resolve, 300));
const fail = (msg) => { console.log(`CLAMP-EVENT FAIL ${msg}`); process.exit(1); };
if (posts.length !== 1) fail(`expected exactly 1 POST, saw ${posts.length}: ${JSON.stringify(posts.map((p) => p.url))}`);
const [post] = posts;
if (post.url !== "/api/v1/teleop/settings") fail(`unexpected POST target ${post.url}`);
let payload;
try { payload = JSON.parse(post.body).payload; } catch { fail("POST body is not JSON"); }
if (payload?.joint_movement_clamp !== "Medium") fail(`joint_movement_clamp missing/wrong: ${post.body}`);
console.log(`CLAMP-EVENT PASS joint_movement_clamp=${payload.joint_movement_clamp} posts=1`);
console.log(`CLAMP-EVENT PAYLOAD ${post.body}`);
'''


class DashboardClampChangeEventTests(unittest.TestCase):
    """Real change-event proof: clamp select -> teleop save POST (node)."""

    def test_clamp_change_event_triggers_teleop_save_post(self):
        if shutil.which("node") is None:
            self.skipTest("node is not available")
        with tempfile.TemporaryDirectory(prefix="clamp-event-") as tmp:
            tmpdir = Path(tmp)
            for name in DASHBOARD_JS_FILES:
                (tmpdir / name).write_text(
                    (ROOT / "launcher" / "web_dashboard" / name).read_text(encoding="utf-8"),
                    encoding="utf-8",
                )
            (tmpdir / "harness.mjs").write_text(CLAMP_EVENT_HARNESS, encoding="utf-8")
            (tmpdir / "package.json").write_text('{"type": "module"}', encoding="utf-8")
            completed = subprocess.run(
                ["node", "harness.mjs"],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(
            completed.returncode, 0, f"harness failed:\n{completed.stdout}\n{completed.stderr}"
        )
        self.assertIn("CLAMP-EVENT PASS joint_movement_clamp=Medium posts=1", completed.stdout)


if __name__ == "__main__":
    unittest.main()

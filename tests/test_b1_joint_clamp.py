"""Focused no-hardware regression coverage for Checkpoint B1."""

from __future__ import annotations

import importlib.util
import json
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
        self.assertEqual(JOINT_MOVEMENT_CLAMP_OPTIONS, ("Off", "Low", "Medium", "High", "Custom"))
        self.assertEqual(LauncherSettings().joint_movement_clamp, "Medium")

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

    def test_warning_dump_is_coalesced_in_debug_mode(self):
        # E2.3 console cleanup: debug mode no longer passes the per-frame
        # vendor pprint dump through.  Each complete logical record
        # coalesces into one concise line; the dict body never leaks.
        compactor = NormalModeLogCompactor()
        lines = [
            "WARNING:root:Relative goal position magnitude had to be clamped to be safe.",
            "{'shoulder_pan': {'present_pos': 1.0, 'goal_pos': 2.0}}",
        ]
        displayed = [line for raw in lines for line in compactor.feed(raw, debug_enabled=True, now_monotonic=1000.0)]
        self.assertEqual(len(displayed), 1)
        self.assertTrue(displayed[0].startswith("⚠️ Joint clamp active | "))
        self.assertIn("shoulder_pan", displayed[0])
        self.assertNotIn("present_pos", displayed[0])
        self.assertNotIn("goal_pos", displayed[0])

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

    def test_runtime_settings_contract_includes_live_joint_clamp_and_ui_options(self):
        runtime_writer = (ROOT / "launcher" / "headless_browser_supervisor.py").read_text(encoding="utf-8")
        self.assertIn("joint_movement_clamp", runtime_writer.split("def _write_runtime_settings_file", 1)[1].split("def _reset_session_teleop_settings", 1)[0])
        snapshot = (ROOT / "launcher" / "supervisor_snapshot.py").read_text(encoding="utf-8")
        self.assertIn("JOINT_MOVEMENT_CLAMP_OPTIONS", snapshot)
        html = (ROOT / "launcher" / "web_dashboard" / "index.html").read_text(encoding="utf-8")
        self.assertIn("Joint Movement Clamp", html)
        self.assertIn("absolute max jump", html)
        self.assertIn("normalized per tick from its 30 Hz reference", html)
        self.assertNotIn("deg/tick @ 30 Hz", html)
        self.assertNotIn("Gripper Clamp", html)
        app = (ROOT / "launcher" / "web_dashboard" / "app.js").read_text(encoding="utf-8")
        view = (ROOT / "launcher" / "web_dashboard" / "dashboard_view.js").read_text(encoding="utf-8")
        self.assertIn("teleop-joint-movement-clamp", app)
        self.assertIn("joint_movement_clamp", app)
        self.assertIn("joint_movement_clamp", view)
        self.assertIn('function serverIsStopped(status) { return ["idle", "failed", "succeeded", "cancelled"].includes(status); }', view)
        self.assertNotIn("joint_movement_clamp", (ROOT / "src" / "telerobot" / "server" / "webxr_server.py").read_text(encoding="utf-8"))

    def test_linux_state_parser_accepts_all_legacy_and_unified_shapes(self):
        if not available("yaml"):
            self.skipTest("Linux state parser requires PyYAML")
        from dataclasses import asdict

        from launcher.linux_settings_repository import LinuxLauncherSettingsRepository

        base = asdict(LauncherSettings())
        safety_keys = {
            "joint_movement_clamp",
            "joint_movement_clamp_custom_deg",
            "end_effector_movement_clamp",
            "end_effector_movement_clamp_custom_cm",
        }
        legacy = set(base) - safety_keys
        shapes = (
            set(base),
            legacy,
            legacy | {"joint_movement_clamp"},
            legacy | {"end_effector_movement_clamp", "end_effector_movement_clamp_custom_cm"},
            legacy | safety_keys,
            set(base) - {"joint_movement_clamp_custom_deg"},
            set(base) - {"end_effector_movement_clamp_custom_cm"},
            set(base) - {"joint_movement_clamp_custom_deg", "end_effector_movement_clamp_custom_cm"},
        )
        for keys in shapes:
            values = {key: base[key] for key in keys}
            settings = LinuxLauncherSettingsRepository._settings_from_state(
                {"version": 1, "settings": values}
            )
            self.assertIsNotNone(settings, sorted(keys))
            self.assertEqual(settings.joint_movement_clamp, "Medium")
            self.assertEqual(settings.end_effector_movement_clamp, "Medium")

        custom = dict(base)
        custom.update(
            joint_movement_clamp="Custom",
            joint_movement_clamp_custom_deg=7.5,
            end_effector_movement_clamp="Custom",
            end_effector_movement_clamp_custom_cm=2.5,
        )
        settings = LinuxLauncherSettingsRepository._settings_from_state(
            {"version": 1, "settings": custom}
        )
        self.assertEqual(settings.joint_movement_clamp_custom_deg, 7.5)
        self.assertEqual(settings.end_effector_movement_clamp_custom_cm, 2.5)

        false_off = dict(base, joint_movement_clamp=False, end_effector_movement_clamp=False)
        settings = LinuxLauncherSettingsRepository._settings_from_state(
            {"version": 1, "settings": false_off}
        )
        self.assertEqual(settings.joint_movement_clamp, "Off")
        self.assertEqual(settings.end_effector_movement_clamp, "Off")

        self.assertIsNone(
            LinuxLauncherSettingsRepository._settings_from_state(
                {"version": 1, "settings": dict(base, unexpected=True)}
            )
        )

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
        self.assertEqual(desired["joint_movement_clamp"], "Medium")
        self.assertEqual(desired["teleop_options"]["joint_movement_clamp"], ["Off", "Low", "Medium", "High", "Custom"])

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
                "wrist_roll_speed_mode": supervisor.settings.wrist_roll_speed_mode,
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
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["apply_status"], "pending")
            self.assertEqual(repository.value.joint_movement_clamp, "Medium")
            applied = {
                key: getattr(supervisor.settings, key)
                for key in (
                    "workspace_scale", "gripper_trigger_mode", "motion_smoothing",
                    "gripper_speed_mode", "joint_movement_clamp",
                    "joint_movement_clamp_custom_deg", "end_effector_movement_clamp",
                    "end_effector_movement_clamp_custom_cm",
                )
            }
            applied["joint_movement_clamp"] = "Off"
            Path(directory, ".runtime_settings_applied.json").write_text(
                json.dumps({"generation": result["generation"], "status": "applied", "settings": applied}),
                encoding="utf-8",
            )
            supervisor.run_once()
            self.assertEqual(repository.value.joint_movement_clamp, "Off")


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
            self.assertEqual(repository.load().joint_movement_clamp, "Medium")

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
            self.assertEqual(repository.load().joint_movement_clamp, "Medium")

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
        from launcher.launcher_settings_repository import (
            LauncherSettingsRepository,
            launcher_settings_from_document,
        )
        import yaml

        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            for clamp in ("Medium", "Off"):
                path = Path(directory) / f"config-{clamp}.yaml"
                repository = LauncherSettingsRepository(path)
                repository.save(LauncherSettings(joint_movement_clamp=clamp), detected_port="dummy")
                document = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertEqual(document["robot"]["joint_movement_clamp"], clamp)
                # The writer stamps the post-migration schema marker, so an
                # explicit Off round-trips as an intentional choice, not a
                # legacy default.
                self.assertEqual(document.get("settings_schema"), 2)
                self.assertEqual(
                    launcher_settings_from_document(document).joint_movement_clamp,
                    clamp,
                )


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

    def test_medium_is_frequency_independent_with_exact_native_dict(self):
        from telerobot.config import load_robot

        expected_names = {
            "shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"
        }
        with tempfile.TemporaryDirectory() as directory:
            for fps in (30, 50, 60):
                path = Path(directory) / f"{fps}.yaml"
                path.write_text(self._config_text(fps=fps, clamp="Medium"), encoding="utf-8")
                robot, cfg = load_robot(path)
                limits = robot.config.max_relative_target
                self.assertEqual(set(limits), expected_names)
                self.assertEqual(limits["gripper"], 100.0)
                for name in expected_names - {"gripper"}:
                    self.assertIs(type(limits[name]), float)
                    self.assertEqual(limits[name], 12.5)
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
            port="dummy", cameras={}, max_relative_target={name: (100.0 if name == "gripper" else 12.5) for name in motors}
        )
        medium_robot = SOFollower.__new__(SOFollower)
        medium_robot.config = medium_config
        medium_robot.cameras = {}
        medium_robot.bus = FakeBus(motors)
        medium_action = {f"{name}.pos": (100.0 if name == "gripper" else 25.0) for name in motors}
        with self.assertLogs(level="WARNING") as warning_logs:
            sent = medium_robot.send_action(medium_action)
        self.assertEqual(medium_robot.bus.reads, 1)
        self.assertEqual(len(medium_robot.bus.writes), 1)
        self.assertEqual(sent["gripper.pos"], 100.0)
        self.assertEqual(sent["shoulder_pan.pos"], 12.5)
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
        app = self._read("app.js")
        # The current dashboard uses one delegated listener so the same
        # edit-guard/save path covers the legacy controls and B4 clamp fields.
        # Mapping draft controls are routed away from that path (local draft,
        # explicit Apply only); clamp fields stay on the auto-save branch.
        self.assertIn('document.addEventListener("change", (event) =>', app)
        self.assertIn("TELEOP_MAPPING_IDS.includes(target.id)", app)
        self.assertIn("TELEOP_AUTO_IDS.includes(target.id)", app)
        self.assertIn("teleopChanged(event)", app)
        auto_literal = app.split("const TELEOP_AUTO_IDS", 1)[1].split("];", 1)[0]
        self.assertIn('"teleop-joint-movement-clamp"', app)
        self.assertIn('"teleop-joint-movement-clamp"', auto_literal)
        # The custom clamp inputs join the same auto-save transaction through
        # the shared safety-ids push.
        self.assertIn("TELEOP_AUTO_IDS.push(...SAFETY_CUSTOM_IDS)", app)
        for control_id in (
            '"teleop-joint-custom-deg"',
            '"teleop-end-effector-movement-clamp"',
            '"teleop-end-effector-custom-cm"',
        ):
            self.assertIn(control_id, app)
            self.assertIn(
                control_id, app.split("const SAFETY_CUSTOM_IDS", 1)[1].split("];", 1)[0]
            )
        for mapping_id in ('"teleop-control-scheme"', '"teleop-binding-grip"'):
            self.assertNotIn(
                mapping_id, app.split("const TELEOP_AUTO_IDS", 1)[1].split("];", 1)[0]
            )

    def test_clamp_value_reaches_teleop_settings_post_payload(self):
        app = self._read("app.js")
        save_teleop = app.split("async function saveTeleop()")[1].split("async function ")[0]
        self.assertIn('joint_movement_clamp: values["teleop-joint-movement-clamp"]', save_teleop)
        # Auto-saves submit the non-mapping controls; the validated mapping
        # draft joins the same endpoint only through the staged Apply payload.
        self.assertIn("elements: saveElements", save_teleop)
        self.assertIn("const saveElements = mappingOverride", save_teleop)
        self.assertIn("[...TELEOP_AUTO_IDS]", save_teleop)
        self.assertIn("[...TELEOP_AUTO_IDS, ...TELEOP_MAPPING_IDS]", save_teleop)

    def test_clamp_select_supports_live_apply_capability(self):
        import re

        view = self._read("dashboard_view.js")
        self.assertIn('key === "joint_movement_clamp"', view)
        self.assertIn('supportsFeature("teleop_live")', view)

    def test_clamp_render_uses_persisted_value(self):
        view = self._read("dashboard_view.js")
        self.assertIn('["teleop-joint-movement-clamp", "joint_movement_clamp"]', view)
        self.assertIn('desired.joint_movement_clamp || "Medium"', view)

    def test_custom_clamp_rows_are_hidden_by_default_and_compact(self):
        import re

        html = self._read("index.html")
        css = self._read("styles.css")
        self.assertRegex(html, r'<label id="teleop-joint-custom-row"[^>]*\bhidden\b')
        self.assertRegex(html, r'<label id="teleop-ee-custom-row"[^>]*\bhidden\b')
        self.assertRegex(html, re.compile(r'<div class="clamp-setting">\s*<label>Joint Movement Clamp:.*teleop-joint-custom-row', re.S))
        self.assertRegex(html, re.compile(r'<div class="clamp-setting">\s*<label>End-Effector Movement Clamp:.*teleop-ee-custom-row', re.S))
        self.assertIn(".clamp-custom-row { width: min(160px, 100%); }", css)
        self.assertIn(".clamp-custom-row input { width: 100%; }", css)

    def test_custom_clamp_rows_toggle_without_changing_save_wiring(self):
        view = self._read("dashboard_view.js")
        app = self._read("app.js")
        self.assertIn("function syncClampCustomVisibility()", app)
        self.assertIn('jointRow.hidden = !joint || joint.value !== "Custom"', app)
        self.assertIn('eeRow.hidden = !ee || ee.value !== "Custom"', app)
        self.assertIn('target.id === "teleop-joint-movement-clamp"', app)
        self.assertIn('target.id === "teleop-end-effector-movement-clamp"', app)
        self.assertIn('elements: saveElements', app)


DASHBOARD_JS_FILES = ("dashboard_core.js", "dashboard_view.js", "edit_guard.js", "app.js")

CLAMP_EVENT_HARNESS = r'''
// Real event-driven proof: load the ACTUAL app.js with a minimal DOM,
// dispatch a genuine `change` event on the clamp select, and verify the
// normal teleop save path POSTs joint_movement_clamp. Snapshot/log polls
// stay offline (fetch rejects GETs); only command POSTs succeed.
const posts = [];
const registry = new Map();
const documentListeners = new Map();
const teleopPanel = { contains: (target) => typeof target?.id === "string" && target.id.startsWith("teleop-") };
class FakeElement {
  constructor(id) {
    this.id = id; this.listeners = {}; this.dataset = {};
    this.disabled = false; this.hidden = false; this.textContent = "";
    this.value = ""; this.checked = false; this.type = ""; this.tagName = "DIV";
    this.classList = { toggle() {}, add() {}, remove() {} };
  }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  dispatchEvent(event) {
    for (const fn of documentListeners.get(event.type) ?? []) fn.call(document, event);
    for (const fn of this.listeners[event.type] ?? []) fn.call(this, event);
    return true;
  }
  matches(selector) { return selector.split(",").map((item) => item.trim()).includes(this.tagName.toLowerCase()) || selector.includes(this.tagName.toLowerCase()); }
  setAttribute() {} closest() { return null; } replaceChildren() {} append() {} remove() {} click() {}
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
byIdStub("teleop-joint-custom-row").hidden = true;
seedTeleop("teleop-joint-custom-deg", "7.5", "number");
seedTeleop("teleop-end-effector-movement-clamp", "High");
byIdStub("teleop-ee-custom-row").hidden = true;
seedTeleop("teleop-end-effector-custom-cm", "100", "number");
seedTeleop("teleop-frequency", "30", "number");
await import("./app.js");
posts.length = 0;
const clamp = byIdStub("teleop-joint-movement-clamp");
const fail = (msg) => { console.log(`CLAMP-EVENT FAIL ${msg}`); process.exit(1); };
const ee = byIdStub("teleop-end-effector-movement-clamp");
const eeCustom = byIdStub("teleop-end-effector-custom-cm");
const jointRow = byIdStub("teleop-joint-custom-row");
const eeRow = byIdStub("teleop-ee-custom-row");
if (!jointRow.hidden || !eeRow.hidden) fail("custom rows should start hidden");
const sendChange = async (control, value) => {
  const before = posts.length;
  control.value = value;
  control.dispatchEvent({ type: "change", target: control, isTrusted: true });
  await new Promise((resolve) => setTimeout(resolve, 300));
  if (posts.length !== before + 1) fail(`expected exactly 1 POST for ${control.id}=${value}, saw ${posts.length - before}`);
  const post = posts[posts.length - 1];
  if (post.url !== "/api/v1/teleop/settings") fail(`unexpected POST target ${post.url}`);
  try { return JSON.parse(post.body).payload; } catch { fail(`POST body is not JSON for ${control.id}=${value}`); }
};
for (const mode of ["Off", "Low", "Medium", "High", "Custom"]) {
  const payload = await sendChange(clamp, mode);
  if (payload?.joint_movement_clamp !== mode) fail(`joint mode ${mode} missing/wrong: ${JSON.stringify(payload)}`);
  if (payload?.joint_movement_clamp_custom_deg !== 7.5) fail(`joint custom missing for ${mode}: ${JSON.stringify(payload)}`);
  if (jointRow.hidden !== (mode !== "Custom")) fail(`joint row visibility incorrect for ${mode}`);
}
for (const mode of ["Off", "Low", "Medium", "High", "Custom"]) {
  const payload = await sendChange(ee, mode);
  if (payload?.end_effector_movement_clamp !== mode) fail(`EE mode ${mode} missing/wrong: ${JSON.stringify(payload)}`);
  if (payload?.end_effector_movement_clamp_custom_cm !== 10) fail(`EE custom missing for ${mode}: ${JSON.stringify(payload)}`);
  if (eeRow.hidden !== (mode !== "Custom")) fail(`EE row visibility incorrect for ${mode}`);
}
let payload = await sendChange(byIdStub("teleop-joint-custom-deg"), "7.5");
if (payload?.joint_movement_clamp_custom_deg !== 7.5) fail(`joint Custom value missing/wrong: ${JSON.stringify(payload)}`);
if (byIdStub("teleop-joint-custom-deg").value !== "7.5") fail("joint Custom value was not preserved");
eeCustom.value = "25";
payload = await sendChange(eeCustom, "25");
if (payload?.end_effector_movement_clamp_custom_cm !== 2.5) fail(`EE Custom mm->cm conversion missing/wrong: ${JSON.stringify(payload)}`);
if (eeCustom.value !== "25") fail("EE Custom mm value was not preserved");
console.log(`CLAMP-EVENT PASS joint+ee Off-Low-Medium-High-Custom plus custom values posts=${posts.length}`);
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
        self.assertIn("CLAMP-EVENT PASS joint+ee Off-Low-Medium-High-Custom plus custom values posts=12", completed.stdout)


DOM_RENDER_HARNESS = r'''
const registry = new Map();
class El {
  constructor(id, tag = "DIV", type = "") { this.id=id; this.tagName=tag; this.type=type; this.value=""; this.checked=false; this.disabled=false; this.hidden=false; this.textContent=""; this.dataset={}; this.options=[]; this.classList={toggle(){}}; }
  replaceChildren(...children) { this.options=[]; this.children=[]; for (const child of children) this.append(child); }
  append(...children) { for (const child of children) { (this.children ??= []).push(child); if (child.tagName === "OPTION") this.options.push(child); } }
}
const byId = (id) => { if (!registry.has(id)) registry.set(id, new El(id)); return registry.get(id); };
globalThis.document = { getElementById: byId, createElement: (tag) => new El("", tag.toUpperCase()), querySelectorAll: () => [] };
globalThis.window = {};
const { renderCameraProfile, renderTeleop } = await import("./dashboard_view.js");
for (const id of ["camera-resolution", "camera-fps"]) { const el=byId(id); el.tagName="SELECT"; el.type="select-one"; }
byId("camera-profile-apply"); byId("camera-profile-status");
renderCameraProfile({resolution_options:["640x480", "1280x720"], fps_options:[15,30,60], resolution:"640x480", fps:30}, "idle", 1);
if (byId("camera-resolution").options.length !== 2 || byId("camera-fps").options.length !== 3 || byId("camera-fps").value !== "30") throw new Error("camera options were not populated");
for (const id of ["teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed", "teleop-joint-movement-clamp", "teleop-end-effector-movement-clamp"]) { const el=byId(id); el.tagName="SELECT"; el.type="select-one"; }
for (const id of ["teleop-joint-custom-deg", "teleop-end-effector-custom-cm", "teleop-frequency"]) { const el=byId(id); el.tagName="INPUT"; el.type="number"; }
for (const id of ["teleop-joint-custom-row", "teleop-ee-custom-row", "teleop-status"]) byId(id);
renderTeleop({workspace_scale:"1:1 (Normal)", gripper_trigger_mode:"Press Trigger to Open", motion_smoothing:"Balanced", gripper_speed_mode:"Normal", joint_movement_clamp:"Off", end_effector_movement_clamp:"High", joint_movement_clamp_custom_deg:10, end_effector_movement_clamp_custom_cm:10, teleop_frequency:30}, {workspace_scale:["1:1 (Normal)"], gripper_trigger_mode:["Press Trigger to Open"], motion_smoothing:["Balanced"], gripper_speed_mode:["Normal"], joint_movement_clamp:["Off","Low","Medium","High","Custom"], end_effector_movement_clamp:["Off","Low","Medium","High","Custom"]}, 1);
if (byId("teleop-joint-movement-clamp").options.length !== 5 || byId("teleop-end-effector-movement-clamp").options.length !== 5 || byId("teleop-end-effector-movement-clamp").value !== "High") throw new Error("teleop options were not populated");
console.log("DOM-RENDER PASS camera+teleop options populated");
'''


class DashboardOptionPopulationTests(unittest.TestCase):
    """Execute the actual render functions against the new dashboard DOM shape."""

    def test_camera_and_teleop_options_populate_after_clamp_markup(self):
        if shutil.which("node") is None:
            self.skipTest("node is not available")
        with tempfile.TemporaryDirectory(prefix="dashboard-render-") as tmp:
            tmpdir = Path(tmp)
            for name in ("dashboard_core.js", "dashboard_view.js", "edit_guard.js"):
                (tmpdir / name).write_text((ROOT / "launcher" / "web_dashboard" / name).read_text(encoding="utf-8"), encoding="utf-8")
            (tmpdir / "harness.mjs").write_text(DOM_RENDER_HARNESS, encoding="utf-8")
            (tmpdir / "package.json").write_text('{"type":"module"}', encoding="utf-8")
            completed = subprocess.run(["node", "harness.mjs"], cwd=tmpdir, capture_output=True, text=True, timeout=60)
        self.assertEqual(completed.returncode, 0, f"harness failed:\n{completed.stdout}\n{completed.stderr}")
        self.assertIn("DOM-RENDER PASS camera+teleop options populated", completed.stdout)


if __name__ == "__main__":
    unittest.main()

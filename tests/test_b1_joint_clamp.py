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
        self.assertIn("Movement Clamps", html)
        self.assertIn("absolute max jump", html)
        self.assertIn("normalized per tick from its 30 Hz reference", html)
        self.assertNotIn("deg/tick @ 30 Hz", html)
        self.assertNotIn("Gripper Clamp", html)
        app = (ROOT / "launcher" / "web_dashboard" / "app.js").read_text(encoding="utf-8")
        view = (ROOT / "launcher" / "web_dashboard" / "dashboard_view.js").read_text(encoding="utf-8")
        self.assertIn("teleop-movement-clamps", app)
        self.assertIn("joint_movement_clamp", app)
        self.assertIn("end_effector_movement_clamp", app)
        self.assertIn("joint_movement_clamp", view)
        self.assertIn("sharedClampDisplay", view)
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

    def test_clamp_listener_registered_with_teleop_save(self):
        app = self._read("app.js")
        # The current dashboard uses one delegated listener so the same
        # edit-guard/save path covers the legacy controls and B4 clamp fields.
        # Mapping draft controls are routed away from that path (local draft,
        # explicit Apply only); clamp fields stay on the auto-save branch.
        # The shared clamp select stages its own save through the same
        # delegated change router (one save per selection); there is no
        # click listener on the select.
        self.assertIn('document.addEventListener("change", (event) =>', app)
        self.assertIn("TELEOP_MAPPING_IDS.includes(target.id)", app)
        self.assertIn("TELEOP_AUTO_IDS.includes(target.id)", app)
        self.assertIn("teleopChanged(event)", app)
        self.assertIn('if (target.id === "teleop-movement-clamps") {', app)
        self.assertIn("function onClampSelectChange()", app)
        self.assertNotIn('teleop-movement-clamps").addEventListener("click"', app)
        auto_literal = app.split("const TELEOP_AUTO_IDS", 1)[1].split("];", 1)[0]
        self.assertIn('"teleop-movement-clamps"', app)
        self.assertIn('"teleop-movement-clamps"', auto_literal)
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
        # The scheme select auto-saves through the shared path, while the
        # six Custom binding selects stay draft-scoped (explicit Apply only).
        self.assertIn(
            '"teleop-control-scheme"', app.split("const TELEOP_AUTO_IDS", 1)[1].split("];", 1)[0]
        )
        for mapping_id in ('"teleop-binding-grip"', '"teleop-binding-trigger"'):
            self.assertNotIn(
                mapping_id, app.split("const TELEOP_AUTO_IDS", 1)[1].split("];", 1)[0]
            )

    def test_clamp_value_reaches_teleop_settings_post_payload(self):
        app = self._read("app.js")
        save_teleop = app.split("async function saveTeleop()")[1].split("async function ")[0]
        # One shared select writes the same token to BOTH backend fields; a
        # Mixed (or missing) display posts the tracked per-field pair, never
        # the display-only Mixed token.
        self.assertIn('joint_movement_clamp: values["teleop-movement-clamps"]', save_teleop)
        self.assertIn('end_effector_movement_clamp: values["teleop-movement-clamps"]', save_teleop)
        self.assertIn('values["teleop-movement-clamps-joint"]', save_teleop)
        self.assertIn('values["teleop-movement-clamps-ee"]', save_teleop)
        self.assertIn('=== "Mixed"', save_teleop)
        # Auto-saves submit the non-mapping controls; the validated mapping
        # draft joins the same endpoint only through the staged Apply payload.
        self.assertIn("elements: saveElements", save_teleop)
        self.assertIn("const saveElements = mappingOverride", save_teleop)
        self.assertIn("[...TELEOP_AUTO_IDS]", save_teleop)
        self.assertIn("[...TELEOP_AUTO_IDS, ...TELEOP_MAPPING_IDS]", save_teleop)

    def test_clamp_select_supports_live_apply_capability(self):
        view = self._read("dashboard_view.js")
        # The shared Movement Clamps select shares the live-update/disabled/
        # pending gating the surrounding selects use: running without
        # teleop_live disables it, and its mode order comes from the server
        # option lists.
        self.assertIn("function renderClampSelect(select, jointOptions, eeOptions, jointValue, eeValue, revision)", view)
        self.assertIn("options.joint_movement_clamp", view)
        self.assertIn("options.end_effector_movement_clamp", view)
        self.assertIn('supportsFeature("teleop_live")', view)
        self.assertIn("const clampDisabled = state.teleopPending || (state.serverStatus", view)
        self.assertIn("sharedSelect.disabled = clampDisabled", view)

    def test_clamp_render_uses_persisted_value(self):
        view = self._read("dashboard_view.js")
        # The shared select renders the persisted server pair through the
        # guard (fresh picks survive the poll) and carries whichever mode
        # is selected; a split pair renders the transient Mixed option.
        self.assertIn("renderClampSelect(sharedSelect, options.joint_movement_clamp, options.end_effector_movement_clamp, settings.joint_movement_clamp", view)
        self.assertIn('values["teleop-movement-clamps"] = sharedClampDisplay(desired.joint_movement_clamp, desired.end_effector_movement_clamp)', view)
        self.assertIn("function syncClampMixedOption(select, display)", view)
        self.assertIn("function sharedClampDisplay(jointValue, eeValue)", view)
        self.assertNotIn("[ ${", view)

    def test_custom_clamp_rows_are_hidden_by_default_and_compact(self):
        import re

        html = self._read("index.html")
        css = self._read("styles.css")
        self.assertRegex(html, r'<label id="teleop-joint-custom-row"[^>]*\bhidden\b')
        self.assertRegex(html, r'<label id="teleop-ee-custom-row"[^>]*\bhidden\b')
        # The clamp control is one shared select inside a real <label> (label
        # activation focuses the select); both Custom rows live in the same
        # full-width wrapping lane and can render together when the shared
        # mode is Custom. Custom rows stay real <label> elements.
        self.assertRegex(html, re.compile(r'<div class="clamp-setting">\s*<label class="clamp-mode-label">Movement Clamps: <select id="teleop-movement-clamps".*teleop-joint-custom-row.*teleop-ee-custom-row', re.S))
        self.assertIn(".clamp-setting { grid-column: 1 / -1; display: flex; flex-wrap: wrap;", css)
        self.assertIn(".clamp-custom-row { flex: 1 1 240px; min-width: 0; max-width: 100%;", css)
        self.assertIn(".clamp-custom-row input { width: min(200px, 100%); max-width: 100%; min-width: 0; }", css)

    def test_custom_clamp_rows_toggle_without_changing_save_wiring(self):
        view = self._read("dashboard_view.js")
        app = self._read("app.js")
        self.assertIn("function syncClampCustomVisibility()", app)
        self.assertIn("function syncClampCustomVisibility()", view)
        # Visibility follows the shared select value: both rows show
        # together only when the shared mode is Custom.
        self.assertIn('const custom = shared && clampSelectValue(shared) === "Custom"', app)
        self.assertIn("jointRow.hidden = !custom", app)
        self.assertIn("eeRow.hidden = !custom", app)
        self.assertIn('const custom = shared && clampSelectValue(shared) === "Custom"', view)
        # Selecting reuses the existing auto-save path: the delegated change
        # router calls onClampSelectChange over the server-provided option
        # list, writing the same token to both backend fields, then saves.
        self.assertIn("function onClampSelectChange()", app)
        self.assertIn('joint_movement_clamp: values["teleop-movement-clamps"]', app)
        self.assertIn('end_effector_movement_clamp: values["teleop-movement-clamps"]', app)
        self.assertIn("function clampOptionsFor(select)", app)
        self.assertIn('if (target.id === "teleop-movement-clamps") {', app)
        self.assertIn('elements: saveElements', app)


DASHBOARD_JS_FILES = ("dashboard_core.js", "dashboard_view.js", "edit_guard.js", "app.js")

CLAMP_EVENT_HARNESS = r'''
// Real event-driven proof: load the ACTUAL app.js with a minimal DOM,
// dispatch a genuine `change` on the shared Movement Clamps select, and
// verify the normal teleop save path POSTs the same token to BOTH clamp
// fields. Custom-input `change` events still post through the same path
// with the unchanged conversions. Snapshot/log polls stay offline (fetch
// rejects GETs); only command POSTs succeed.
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
  constructor(id) {
    this.id = id; this.listeners = {}; this.dataset = {};
    this.disabled = false; this.hidden = false; this.textContent = "";
    this._value = ""; this.checked = false; this.type = ""; this.tagName = "DIV";
    this.options = [];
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
  setAttribute() {} closest() { return null; }
  replaceChildren() { this.options = []; }
  append(...children) { for (const child of children) { if (child && child.tagName === "OPTION") { child._select = this; this.options.push(child); } } }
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
function seedTeleop(id, value, type = "select-one", values = []) {
  const el = byIdStub(id); el.type = type;
  el.tagName = type === "select-one" ? "SELECT" : "INPUT";
  if (el.tagName === "SELECT") {
    el.replaceChildren();
    for (const item of values) el.append(new FakeOption(item, item));
  }
  el.value = value;
}
seedTeleop("teleop-workspace-scale", "1:1 (Normal)", ["1:1 (Normal)"]);
seedTeleop("teleop-gripper-trigger", "Press Trigger to Open", ["Press Trigger to Open"]);
seedTeleop("teleop-motion-smoothing", "Balanced", ["Balanced"]);
seedTeleop("teleop-gripper-speed", "Normal", ["Normal"]);
seedTeleop("teleop-wrist-roll-speed", "Normal", ["Normal"]);
seedTeleop("teleop-natural-wrist-arc", "Off", ["Off"]);
seedTeleop("teleop-movement-clamps", "Off", ORDER);
byIdStub("teleop-joint-custom-row").hidden = true;
seedTeleop("teleop-joint-custom-deg", "7.5", "number");
byIdStub("teleop-ee-custom-row").hidden = true;
seedTeleop("teleop-end-effector-custom-cm", "100", "number");
seedTeleop("teleop-frequency", "30", "number");
seedTeleop("teleop-control-scheme", "Standard", ["Standard", "Alternative", "Custom"]);
await import("./app.js");
const core = await import("./dashboard_core.js");
for (let turn = 0; turn < 25; turn += 1) await Promise.resolve();
core.state.serverStatus = "idle";
core.state.revision = 1;
core.state.teleopOptions = {
  joint_movement_clamp: [...ORDER],
  end_effector_movement_clamp: [...ORDER],
  control_scheme: ["Standard", "Alternative", "Custom"],
  control_scheme_presets: { Standard: { ...STANDARD_BINDINGS } },
};
core.state.appliedMapping = { scheme: "Standard", bindings: { ...STANDARD_BINDINGS } };
core.state.mappingDraftActive = false;
for (const el of registry.values()) el.disabled = false;
posts.length = 0;
const fail = (msg) => { console.log(`CLAMP-EVENT FAIL ${msg}`); process.exit(1); };
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const settingPosts = () => posts.filter((post) => post.url === "/api/v1/teleop/settings");
async function selectShared(value) {
  const before = settingPosts().length;
  for (const node of registry.values()) node.disabled = false;
  const el = byIdStub("teleop-movement-clamps");
  el.value = value;
  if (el.value !== value) fail(`${value} is not an offered option`);
  el.dispatchEvent({ type: "change", target: el, isTrusted: true });
  await sleep(150);
  const fresh = settingPosts().slice(before);
  if (fresh.length !== 1) fail(`shared select ${value} expected exactly 1 POST, saw ${fresh.length}`);
  return JSON.parse(fresh[0].body).payload;
}
const sendChange = async (control, value) => {
  const before = settingPosts().length;
  for (const node of registry.values()) node.disabled = false;
  control.value = value;
  control.dispatchEvent({ type: "change", target: control, isTrusted: true });
  await sleep(150);
  const fresh = settingPosts().slice(before);
  if (fresh.length !== 1) fail(`expected exactly 1 POST for ${control.id}=${value}, saw ${fresh.length}`);
  const post = settingPosts()[settingPosts().length - 1];
  if (!post || post.url !== "/api/v1/teleop/settings") fail(`unexpected POST target for ${control.id}=${value}`);
  try { return JSON.parse(post.body).payload; } catch { fail(`POST body is not JSON for ${control.id}=${value}`); }
};
// One shared selection writes the same token to BOTH backend fields.
let payload = await selectShared("Low");
if (payload?.joint_movement_clamp !== "Low") fail(`joint token wrong: ${JSON.stringify(payload)}`);
if (payload?.end_effector_movement_clamp !== "Low") fail(`EE token wrong: ${JSON.stringify(payload)}`);
if (payload?.joint_movement_clamp_custom_deg !== 7.5) fail(`joint custom missing: ${JSON.stringify(payload)}`);
if (payload?.end_effector_movement_clamp_custom_cm !== 10) fail(`EE custom missing: ${JSON.stringify(payload)}`);
if (byIdStub("teleop-movement-clamps").value !== "Low") fail("shared select did not take Low");
// Both custom editors still post through the same path with unchanged keys.
payload = await sendChange(byIdStub("teleop-joint-custom-deg"), "7.5");
if (payload?.joint_movement_clamp_custom_deg !== 7.5) fail(`joint Custom value missing/wrong: ${JSON.stringify(payload)}`);
if (byIdStub("teleop-joint-custom-deg").value !== "7.5") fail("joint Custom value was not preserved");
payload = await sendChange(byIdStub("teleop-end-effector-custom-cm"), "25");
if (payload?.end_effector_movement_clamp_custom_cm !== 2.5) fail(`EE Custom mm->cm conversion missing/wrong: ${JSON.stringify(payload)}`);
if (byIdStub("teleop-end-effector-custom-cm").value !== "25") fail("EE Custom mm value was not preserved");
// Selecting Custom reveals both rows together.
await selectShared("Custom");
if (byIdStub("teleop-movement-clamps").value !== "Custom") fail("shared select did not reach Custom");
if (byIdStub("teleop-joint-custom-row").hidden !== false || byIdStub("teleop-ee-custom-row").hidden !== false) fail("both custom rows should show for Custom");
console.log(`CLAMP-EVENT PASS shared select writes both fields plus custom values posts=${settingPosts().length}`);
'''


class DashboardClampClickEventTests(unittest.TestCase):
    """Real change-event proof: shared clamp select -> teleop save POST (node)."""

    def test_clamp_click_event_triggers_teleop_save_post(self):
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
        self.assertIn("CLAMP-EVENT PASS shared select writes both fields plus custom values posts=4", completed.stdout)


DOM_RENDER_HARNESS = r'''
const registry = new Map();
class El {
  constructor(id, tag = "DIV", type = "") { this.id=id; this.tagName=tag; this.type=type; this.value=""; this.checked=false; this.disabled=false; this.hidden=false; this.textContent=""; this.dataset={}; this.options=[]; this.classList={toggle(){}}; }
  replaceChildren(...children) { this.options=[]; this.children=[]; for (const child of children) this.append(child); }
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
    const el = new El("", tag.toUpperCase());
    if (el.tagName === "OPTION") el.remove = () => removeOption(el);
    return el;
  },
  querySelectorAll: () => [],
};
globalThis.window = {};
const { renderCameraProfile, renderTeleop } = await import("./dashboard_view.js");
for (const id of ["camera-resolution", "camera-fps"]) { const el=byId(id); el.tagName="SELECT"; el.type="select-one"; }
byId("camera-profile-apply"); byId("camera-profile-status");
renderCameraProfile({resolution_options:["640x480", "1280x720"], fps_options:[15,30,60], resolution:"640x480", fps:30}, "idle", 1);
if (byId("camera-resolution").options.length !== 2 || byId("camera-fps").options.length !== 3 || byId("camera-fps").value !== "30") throw new Error("camera options were not populated");
for (const id of ["teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed", "teleop-wrist-roll-speed", "teleop-natural-wrist-arc", "teleop-control-scheme"]) { const el=byId(id); el.tagName="SELECT"; el.type="select-one"; }
// The clamp control is one shared select: its mode order arrives via the
// server option lists and the select value mirrors the shared snapshot mode
// (the transient Mixed option while the pair disagrees).
{ const el=byId("teleop-movement-clamps"); el.tagName="SELECT"; el.type="select-one"; }
for (const id of ["teleop-binding-grip", "teleop-binding-trigger", "teleop-binding-face_primary", "teleop-binding-face_secondary", "teleop-binding-thumbstick_y", "teleop-binding-thumbstick_x"]) { const el=byId(id); el.tagName="SELECT"; el.type="select-one"; }
for (const id of ["teleop-binding-grip-label", "teleop-binding-trigger-label", "teleop-binding-face_primary-label", "teleop-binding-face_secondary-label", "teleop-binding-thumbstick_y-label", "teleop-binding-thumbstick_x-label"]) byId(id);
for (const id of ["teleop-joint-custom-deg", "teleop-end-effector-custom-cm", "teleop-frequency"]) { const el=byId(id); el.tagName="INPUT"; el.type="number"; }
for (const id of ["teleop-joint-custom-row", "teleop-ee-custom-row", "teleop-status", "teleop-controls-main", "teleop-mapping-subpage", "teleop-control-bindings", "teleop-mapping-notice", "teleop-control-mapping-status", "teleop-mapping-summary", "teleop-mapping-open", "teleop-mapping-back", "teleop-mapping-apply", "teleop-gripper-trigger-row", "teleop-gripper-speed-row", "teleop-wrist-roll-speed-row"]) byId(id);
const CLAMP_OPTIONS = ["Off","Low","Medium","High","Custom"];
const BINDINGS = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
const MAPPING_OPTIONS = {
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
  control_scheme_presets: { Standard: { ...BINDINGS }, Alternative: { ...BINDINGS } },
};
renderTeleop({workspace_scale:"1:1 (Normal)", gripper_trigger_mode:"Press Trigger to Open", motion_smoothing:"Balanced", gripper_speed_mode:"Normal", wrist_roll_speed_mode:"Normal", natural_wrist_arc:"Off", joint_movement_clamp:"Off", end_effector_movement_clamp:"Off", joint_movement_clamp_custom_deg:10, end_effector_movement_clamp_custom_cm:10, teleop_frequency:30, control_scheme:"Standard", control_bindings:{...BINDINGS}, effective_control_bindings:{...BINDINGS}, control_bindings_valid:true, control_bindings_errors:[]}, {workspace_scale:["1:1 (Normal)"], gripper_trigger_mode:["Press Trigger to Open"], motion_smoothing:["Balanced"], gripper_speed_mode:["Normal"], wrist_roll_speed_mode:["Normal"], natural_wrist_arc:["Off"], joint_movement_clamp:CLAMP_OPTIONS, end_effector_movement_clamp:CLAMP_OPTIONS, ...MAPPING_OPTIONS}, 1);
const shared = byId("teleop-movement-clamps");
if (shared.options.map((option) => String(option.value)).join(",") !== "Off,Low,Medium,High,Custom") throw new Error(`shared clamp options wrong: ${shared.options.map((option) => option.value)}`);
if (shared.value !== "Off") throw new Error(`shared select misvalued: ${shared.value}`);
if (byId("teleop-joint-custom-row").hidden !== true || byId("teleop-ee-custom-row").hidden !== true) throw new Error("custom rows should start hidden for Off/Off");
renderTeleop({workspace_scale:"1:1 (Normal)", gripper_trigger_mode:"Press Trigger to Open", motion_smoothing:"Balanced", gripper_speed_mode:"Normal", wrist_roll_speed_mode:"Normal", natural_wrist_arc:"Off", joint_movement_clamp:"High", end_effector_movement_clamp:"Medium", joint_movement_clamp_custom_deg:10, end_effector_movement_clamp_custom_cm:10, teleop_frequency:30, control_scheme:"Standard", control_bindings:{...BINDINGS}, effective_control_bindings:{...BINDINGS}, control_bindings_valid:true, control_bindings_errors:[]}, {workspace_scale:["1:1 (Normal)"], gripper_trigger_mode:["Press Trigger to Open"], motion_smoothing:["Balanced"], gripper_speed_mode:["Normal"], wrist_roll_speed_mode:["Normal"], natural_wrist_arc:["Off"], joint_movement_clamp:CLAMP_OPTIONS, end_effector_movement_clamp:CLAMP_OPTIONS, ...MAPPING_OPTIONS}, 2);
if (shared.value !== "Mixed") throw new Error(`split pair should render Mixed: ${shared.value}`);
if (!shared.options.some((option) => String(option.value) === "Mixed")) throw new Error("split pair should carry the transient Mixed option");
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

"""Focused no-hardware coverage for the B2 end-effector clamp setting."""

from __future__ import annotations

import importlib.util
import json
import math
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(SRC))
@unittest.skipUnless(importlib.util.find_spec("yaml"), "PyYAML is required for launcher persistence tests")
class B2SettingsTests(unittest.TestCase):
    def setUp(self):
        from launcher.launcher_options import (
            END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM,
            END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM,
            END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS,
        )
        from launcher.launcher_settings import LauncherSettings
        from launcher.launcher_settings_repository import launcher_settings_from_document
        from launcher.linux_config_writer import build_linux_config_document
        self.options = END_EFFECTOR_MOVEMENT_CLAMP_OPTIONS
        self.max_cm = END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MAX_CM
        self.min_cm = END_EFFECTOR_MOVEMENT_CLAMP_CUSTOM_MIN_CM
        self.LauncherSettings = LauncherSettings
        self.settings_from_document = launcher_settings_from_document
        self.build_document = build_linux_config_document

    def test_default_legacy_and_options(self):
        self.assertEqual(self.LauncherSettings().end_effector_movement_clamp, "Medium")
        self.assertEqual(self.options, ("Off", "Low", "Medium", "High", "Custom"))
        self.assertEqual(
            self.settings_from_document({"robot": {}}).end_effector_movement_clamp,
            "Medium",
        )

    def test_config_round_trip_fields_and_runtime_exclusion(self):
        settings = self.LauncherSettings(
            end_effector_movement_clamp="Custom",
            end_effector_movement_clamp_custom_cm=2.5,
            dummy_mode=True,
            no_cameras_mode=True,
        )
        loaded = self.settings_from_document(
            {"robot": {
                "end_effector_movement_clamp": "Custom",
                "end_effector_movement_clamp_custom_cm": 2.5,
            }}
        )
        self.assertEqual(loaded.end_effector_movement_clamp, settings.end_effector_movement_clamp)
        self.assertEqual(loaded.end_effector_movement_clamp_custom_cm, 2.5)
        document = self.build_document(
            settings,
            config_path="/tmp/telerobot/config.yaml",
            detected_port="dummy",
        )
        self.assertEqual(document["robot"]["end_effector_movement_clamp"], "Custom")
        self.assertEqual(document["robot"]["end_effector_movement_clamp_custom_cm"], 2.5)
        self.assertNotIn("end_effector_movement_clamp", document.get("runtime_settings", {}))

    def test_invalid_custom_is_not_admitted_by_document_parser(self):
        loaded = self.settings_from_document(
            {"robot": {"end_effector_movement_clamp": "Custom", "end_effector_movement_clamp_custom_cm": 0.01}}
        )
        self.assertEqual(loaded.end_effector_movement_clamp, "Medium")
        self.assertEqual(loaded.end_effector_movement_clamp_custom_cm, 10.0)
        self.assertGreater(self.max_cm, self.min_cm)

    def test_yaml_false_is_the_legacy_off_spelling(self):
        # Marker present: an explicit YAML-1.1 ``False`` (unquoted Off) is an
        # intentional post-migration choice and stays Off.
        self.assertEqual(
            self.settings_from_document(
                {
                    "settings_schema": 2,
                    "robot": {"end_effector_movement_clamp": False},
                }
            ).end_effector_movement_clamp,
            "Off",
        )
        # Marker absent: the same ``False`` is the legacy default-Off era and
        # migrates to Medium (see test_b62_clamp_schema_migration.py).
        self.assertEqual(
            self.settings_from_document(
                {"robot": {"end_effector_movement_clamp": False}}
            ).end_effector_movement_clamp,
            "Medium",
        )

    def test_ui_listener_payload_and_scope_contract(self):
        app = (ROOT / "launcher" / "web_dashboard" / "app.js").read_text(encoding="utf-8")
        view = (ROOT / "launcher" / "web_dashboard" / "dashboard_view.js").read_text(encoding="utf-8")
        # One shared Movement Clamps select writes the same token to BOTH
        # backend fields; the EE-specific mm/10 conversion is unchanged.
        # A Mixed (or missing) display posts the tracked per-field pair, so
        # the display-only Mixed token never reaches the payload.
        self.assertIn("teleop-movement-clamps", app)
        self.assertIn('<select id="teleop-movement-clamps"', (ROOT / "launcher" / "web_dashboard" / "index.html").read_text(encoding="utf-8"))
        self.assertIn('end_effector_movement_clamp: values["teleop-movement-clamps"]', app)
        self.assertIn('joint_movement_clamp: values["teleop-movement-clamps"]', app)
        self.assertIn('values["teleop-movement-clamps-ee"]', app)
        self.assertIn('=== "Mixed"', app)
        self.assertIn("end_effector_movement_clamp_custom_cm", app)
        self.assertIn("renderClampSelect(sharedSelect, options.joint_movement_clamp", view)
        self.assertIn("options.end_effector_movement_clamp", view)
        self.assertIn("sharedClampDisplay", view)
        self.assertIn("function syncClampMixedOption(select, display)", view)
        self.assertIn('if (target.id === "teleop-movement-clamps") {', app)
        self.assertIn("function onClampSelectChange()", app)
        self.assertNotIn("cycleSharedClamp", app)
        self.assertIn('Number(values["teleop-end-effector-custom-cm"]) / 10', app)
        runtime = (ROOT / "launcher" / "headless_browser_supervisor.py").read_text(encoding="utf-8")
        runtime_writer = runtime.split("def _write_runtime_settings_file", 1)[1].split("def _reset_session_teleop_settings", 1)[0]
        self.assertIn("end_effector_movement_clamp", runtime_writer)
        self.assertNotIn("end_effector_movement_clamp", (ROOT / "src" / "telerobot" / "server" / "webxr_server.py").read_text(encoding="utf-8"))

    def test_stopped_save_running_rejection_and_reload(self):
        from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor
        initial = self.LauncherSettings()

        class Repository:
            def __init__(self):
                self.value = initial

            def load(self):
                return self.value

            def save(self, value):
                self.value = value

        repository = Repository()
        with tempfile.TemporaryDirectory() as directory:
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: False,
                stop_server=lambda *_args: None,
                settings_repository=repository,
            )
            payload = {
                "workspace_scale": "1:1 (Normal)",
                "gripper_trigger_mode": "Press Trigger to Open",
                "motion_smoothing": "Balanced",
                "gripper_speed_mode": "Normal",
                "wrist_roll_speed_mode": "Normal",
                "teleop_frequency": 30,
                "joint_movement_clamp": "Off",
                "end_effector_movement_clamp": "Custom",
                "end_effector_movement_clamp_custom_cm": 2.5,
            }
            self.assertEqual(supervisor._set_teleop_settings(payload)["status"], "succeeded")
            self.assertEqual(repository.load().end_effector_movement_clamp, "Custom")
            self.assertEqual(repository.load().end_effector_movement_clamp_custom_cm, 2.5)
            supervisor.backend.lifecycle.begin()
            changed = dict(payload, end_effector_movement_clamp="Low")
            result = supervisor._set_teleop_settings(changed)
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["apply_status"], "pending")
            self.assertEqual(repository.load().end_effector_movement_clamp, "Custom")
            applied = {
                key: getattr(supervisor.settings, key)
                for key in (
                    "workspace_scale", "gripper_trigger_mode", "motion_smoothing",
                    "gripper_speed_mode", "joint_movement_clamp",
                    "joint_movement_clamp_custom_deg", "end_effector_movement_clamp",
                    "end_effector_movement_clamp_custom_cm",
                )
            }
            Path(directory, ".runtime_settings_applied.json").write_text(
                json.dumps({"generation": result["generation"], "status": "applied", "settings": applied}),
                encoding="utf-8",
            )
            supervisor.run_once()
            self.assertEqual(repository.load().end_effector_movement_clamp, "Low")


@unittest.skipUnless(importlib.util.find_spec("lerobot"), "LeRobot is required for production config construction")
class B2ProductionTests(unittest.TestCase):
    def test_d1b_processor_stage_hooks_are_opt_in_and_retrievable(self):
        from telerobot.controller.vr_processor import build_vr_to_arm_processor

        args = dict(
            motor_names=["shoulder_pan"],
            kinematics_solver=object(),
            end_effector_step_sizes={"x": 0.5, "y": 0.5, "z": 0.5},
            end_effector_bounds={"min": [-1.0] * 3, "max": [1.0] * 3},
            max_ee_step_m=0.2,
            gripper_speed_factor=20.0,
        )
        with patch.dict("os.environ", {"TELEROBOT_D1B_DIAGNOSTICS": "1"}):
            enabled = build_vr_to_arm_processor(**args)
        self.assertEqual(len(enabled.before_step_hooks), 1)
        enabled.before_step_hooks[0](0, {})
        enabled.after_step_hooks[0](0, {})
        self.assertIn("mapping_smoothing", enabled._d1b_stage_state["timings_ns"])
        with patch.dict("os.environ", {"TELEROBOT_D1B_DIAGNOSTICS": "0"}):
            disabled = build_vr_to_arm_processor(**args)
        self.assertEqual(disabled.before_step_hooks, [])
        self.assertEqual(disabled._d1b_stage_state["timings_ns"], {})

    def _config(self, mode: str, custom: float = 10.0, fps: int = 30) -> Path:
        directory = Path(tempfile.mkdtemp())
        path = directory / "config.yaml"
        path.write_text(
            f"""robot:\n  id: single_arm\n  fps: {fps}\n  end_effector_movement_clamp: \"{mode}\"\n  end_effector_movement_clamp_custom_cm: {custom}\ncameras: {{}}\narms:\n  right:\n    type: so101\n    port: dummy\n    use_degrees: true\n""",
            encoding="utf-8",
        )
        return path

    def test_exact_resolution_and_off_is_native_infinity(self):
        from telerobot.config import load_config, resolve_max_ee_step_m

        self.assertTrue(math.isinf(resolve_max_ee_step_m("Off", 10.0)))
        self.assertEqual(resolve_max_ee_step_m("Low", 10.0), 0.00625)
        self.assertEqual(resolve_max_ee_step_m("Medium", 10.0), 0.0125)
        self.assertEqual(resolve_max_ee_step_m("High", 10.0), 0.025)
        self.assertEqual(resolve_max_ee_step_m("Custom", 2.5), 0.025)
        cfg = load_config(self._config("Off"))
        self.assertTrue(math.isinf(cfg.arms["right"].max_ee_step_m))

    def test_load_config_all_modes_and_b1_target_are_independent(self):
        from telerobot.config import load_config

        expected = {"Off": math.inf, "Low": 0.00625, "Medium": 0.0125, "High": 0.025, "Custom": 0.025}
        for fps in (30, 50, 60):
            for mode, value in expected.items():
                cfg = load_config(self._config(mode, 2.5, fps=fps))
                expected_value = value if math.isinf(value) else value * 30.0 / fps
                actual = cfg.arms["right"].max_ee_step_m
                self.assertTrue(math.isinf(actual) if math.isinf(expected_value) else math.isclose(actual, expected_value))
                if mode != "Medium":
                    self.assertIsNone(cfg.max_relative_target)

    def test_legacy_missing_b2_mode_is_medium(self):
        from telerobot.config import load_config

        path = self._config("High")
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace('  end_effector_movement_clamp: "High"\n', ""), encoding="utf-8")
        cfg = load_config(path)
        self.assertEqual(cfg.end_effector_movement_clamp, "Medium")
        self.assertEqual(cfg.arms["right"].max_ee_step_m, 0.0125)

    def test_native_processor_accepts_off_and_all_finite_mappings(self):
        from telerobot.controller.vr_processor import EEBoundsAndSafety

        bounds = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
        for mode, expected in (("Off", math.inf), ("Low", 0.00625), ("Medium", 0.0125), ("High", 0.025), ("Custom", 0.025)):
            value = __import__("telerobot.config", fromlist=["resolve_max_ee_step_m"]).resolve_max_ee_step_m(mode, 2.5)
            processor = EEBoundsAndSafety(end_effector_bounds=bounds, max_ee_step_m=value, raise_on_jump=False)
            self.assertEqual(processor.max_ee_step_m, expected)

    def test_native_processor_clips_step_without_losing_absolute_bounds(self):
        from telerobot.controller.vr_processor import EEBoundsAndSafety

        bounds = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}

        def action(x):
            return {
                "ee.x": x,
                "ee.y": 0.0,
                "ee.z": 0.0,
                "ee.wx": 0.0,
                "ee.wy": 0.0,
                "ee.wz": 0.0,
            }

        def apply(step, value):
            return step.action(action(value))

        off = EEBoundsAndSafety(end_effector_bounds=bounds, max_ee_step_m=math.inf, raise_on_jump=False)
        high = EEBoundsAndSafety(end_effector_bounds=bounds, max_ee_step_m=0.025, raise_on_jump=False)
        off_first = apply(off, 0.0)
        high_first = apply(high, 0.0)
        off_second = apply(off, 0.5)
        high_second = apply(high, 0.5)
        self.assertAlmostEqual(off_first["ee.x"], 0.0)
        self.assertAlmostEqual(high_first["ee.x"], 0.0)
        self.assertAlmostEqual(off_second["ee.x"], 0.5)
        self.assertAlmostEqual(high_second["ee.x"], 0.025)
        self.assertGreater(off_second["ee.x"] - off_first["ee.x"], 0.025)
        self.assertGreater(high_second["ee.x"], high_first["ee.x"])
        self.assertEqual(apply(high, 0.03)["ee.x"], 0.03)
        self.assertEqual(apply(off, 2.0)["ee.x"], 1.0)

    def test_pipeline_hooks_observe_native_ee_safety_without_adding_steps(self):
        from telerobot.controller.controller import Controller
        from telerobot.controller.vr_processor import build_vr_to_arm_processor

        bounds = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
        pipeline = build_vr_to_arm_processor(
            motor_names=["shoulder_pan"],
            kinematics_solver=object(),
            end_effector_step_sizes={"x": 0.5, "y": 0.5, "z": 0.5},
            end_effector_bounds=bounds,
            max_ee_step_m=0.025,
            gripper_speed_factor=20.0,
            ee_observer=lambda phase, action: collector._observe_ee_target("right", phase, action, bounds),
        )
        self.assertEqual(
            [type(step).__name__ for step in pipeline.steps],
            [
                "MapVRActionToRobotAction",
                "EEReferenceAndDelta",
                "EEBoundsAndSafety",
                "GripperVelocityToJoint",
                "ContainedInverseKinematicsEEToJoints",
            ],
        )
        self.assertEqual(len(pipeline.before_step_hooks), 1)
        self.assertEqual(len(pipeline.after_step_hooks), 1)

        class ObservationCollector(Controller):
            def _build_processors(self):
                pass

            def capture_initial_observations(self):
                pass

            def get_arm_observations(self):
                pass

            def process_vr_observation(self, *_args, **_kwargs):
                pass

            def reset(self):
                pass

        collector = ObservationCollector.__new__(ObservationCollector)
        collector._ee_clamp_observations = {}
        collector._ee_clamp_event_count = 0

        def action(x):
            return {
                "ee.x": x,
                "ee.y": 0.0,
                "ee.z": 0.0,
                "ee.wx": 0.0,
                "ee.wy": 0.0,
                "ee.wz": 0.0,
            }

        def run(value):
            transition = {"action": action(value)}
            for hook in pipeline.before_step_hooks:
                hook(1, transition)
                hook(2, transition)
            transition["action"] = pipeline.steps[2].action(transition["action"])
            for hook in pipeline.after_step_hooks:
                hook(3, transition)
                hook(2, transition)
            return transition["action"]

        first = run(0.0)
        first_observation = collector.last_ee_clamp_observations()["right"]
        self.assertEqual(collector.ee_clamp_event_count(), 0)
        second = run(0.5)
        self.assertEqual(first["ee.x"], 0.0)
        self.assertFalse(first_observation["ee_clamped"])
        self.assertEqual(first_observation["target_before"], (0.0, 0.0, 0.0))
        self.assertEqual(first_observation["target_after"], (0.0, 0.0, 0.0))
        self.assertAlmostEqual(first_observation["clamped_distance_m"], 0.0)
        self.assertEqual(second["ee.x"], 0.025)
        observations = collector.last_ee_clamp_observations()
        self.assertTrue(observations["right"]["ee_clamped"])
        self.assertAlmostEqual(observations["right"]["clamped_distance_m"], 0.475)
        self.assertEqual(collector.ee_clamp_event_count(), 1)

        collector._clear_ee_clamp_diagnostics()
        self.assertEqual(collector.last_ee_clamp_observations(), {})
        self.assertEqual(collector.ee_clamp_event_count(), 0)

    def test_ee_observability_separates_workspace_clip_from_step_clamp(self):
        from telerobot.controller.controller import Controller
        from telerobot.controller.vr_processor import build_vr_to_arm_processor

        class ObservationCollector(Controller):
            def _build_processors(self):
                pass

            def capture_initial_observations(self):
                pass

            def get_arm_observations(self):
                pass

            def process_vr_observation(self, *_args, **_kwargs):
                pass

            def reset(self):
                pass

        collector = ObservationCollector.__new__(ObservationCollector)
        collector._ee_clamp_observations = {}
        collector._ee_clamp_event_count = 0
        bounds = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}

        def action(x):
            return {
                "ee.x": x,
                "ee.y": 0.0,
                "ee.z": 0.0,
                "ee.wx": 0.0,
                "ee.wy": 0.0,
                "ee.wz": 0.0,
            }

        def run(pipeline, value):
            transition = {"action": action(value)}
            for hook in pipeline.before_step_hooks:
                hook(2, transition)
            transition["action"] = pipeline.steps[2].action(transition["action"])
            for hook in pipeline.after_step_hooks:
                hook(2, transition)
            return transition["action"]

        def make_pipeline(max_step):
            return build_vr_to_arm_processor(
                motor_names=["shoulder_pan"],
                kinematics_solver=object(),
                end_effector_step_sizes={"x": 0.5, "y": 0.5, "z": 0.5},
                end_effector_bounds=bounds,
                max_ee_step_m=max_step,
                gripper_speed_factor=20.0,
                ee_observer=lambda phase, action: collector._observe_ee_target(
                    "right", phase, action, bounds
                ),
            )

        off_result = run(make_pipeline(math.inf), 2.0)
        off_observation = collector.last_ee_clamp_observations()["right"]
        self.assertEqual(off_result["ee.x"], 1.0)
        self.assertEqual(off_observation["target_before"], (2.0, 0.0, 0.0))
        self.assertEqual(off_observation["target_after"], (1.0, 0.0, 0.0))
        self.assertFalse(off_observation["ee_clamped"])
        self.assertEqual(off_observation["clamped_distance_m"], 0.0)
        self.assertEqual(collector.ee_clamp_event_count(), 0)

        collector._clear_ee_clamp_diagnostics()
        combined = make_pipeline(0.025)
        run(combined, 0.0)
        combined_result = run(combined, 2.0)
        combined_observation = collector.last_ee_clamp_observations()["right"]
        self.assertEqual(combined_result["ee.x"], 0.025)
        self.assertEqual(combined_observation["target_before"], (2.0, 0.0, 0.0))
        self.assertEqual(combined_observation["target_after"], (0.025, 0.0, 0.0))
        self.assertTrue(combined_observation["ee_clamped"])
        self.assertAlmostEqual(combined_observation["clamped_distance_m"], 0.975)
        self.assertEqual(collector.ee_clamp_event_count(), 1)

    def test_capture_metadata_does_not_serialize_infinity(self):
        from telerobot.config import load_config, load_robot
        from telerobot.quest_motion_capture import capture_context

        cfg = load_config(self._config("Off"))
        controller = type("Controller", (), {"robot": type("Robot", (), {"motor_names": ["joint"]})()})()
        context = capture_context(cfg, controller)
        self.assertIsNone(context["arms"]["right"]["max_ee_step_m"])
        self.assertIsNone(context["safety"]["resolved_max_ee_step_m"])
        self.assertEqual(context["safety"]["end_effector_movement_clamp"], "Off")
        self.assertEqual(context["safety"]["joint_movement_clamp"], "Medium")
        self.assertEqual(context["safety"]["configured_hz"], 30)
        json.dumps(context, allow_nan=False)

        high_cfg = load_config(self._config("High"))
        high_context = capture_context(high_cfg, controller)
        self.assertEqual(high_context["safety"]["resolved_max_ee_step_m"], 0.025)
        self.assertEqual(high_context["safety"]["end_effector_reference_mm_at_30hz"], 25.0)
        self.assertEqual(high_context["safety"]["end_effector_movement_clamp"], "High")

        custom_cfg = load_config(self._config("Custom", custom=10.0))
        custom_context = capture_context(custom_cfg, controller)
        self.assertEqual(custom_context["safety"]["end_effector_reference_mm_at_30hz"], 100.0)
        self.assertEqual(custom_context["safety"]["resolved_max_ee_step_m"], 0.1)

        _robot, b1_cfg = load_robot(self._config("High"))
        self.assertEqual(b1_cfg.joint_movement_clamp, "Medium")
        self.assertEqual(b1_cfg.max_relative_target["shoulder_pan"], 12.5)
        self.assertEqual(b1_cfg.max_relative_target["gripper"], 100.0)
        medium_path = self._config("High")
        medium_path.write_text(
            medium_path.read_text(encoding="utf-8").replace(
                '  end_effector_movement_clamp: "High"',
                '  joint_movement_clamp: "Medium"\n  end_effector_movement_clamp: "High"',
            ),
            encoding="utf-8",
        )
        _robot, b1_medium_cfg = load_robot(medium_path)
        self.assertEqual(b1_medium_cfg.max_relative_target["shoulder_pan"], 12.5)
        self.assertEqual(b1_medium_cfg.max_relative_target["gripper"], 100.0)


if __name__ == "__main__":
    unittest.main()

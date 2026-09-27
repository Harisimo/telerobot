"""No-hardware coverage for B4 live clamp parameter application."""

from types import SimpleNamespace
import json
import math
from pathlib import Path
import tempfile
import unittest

from lerobot.robots.so_follower.robot_kinematic_processor import EEBoundsAndSafety

from telerobot.controller.controller import Controller
from telerobot.controller.vr_processor import MapVRActionToRobotAction
from tests.support import skip_unless_modules
from launcher.runtime_telemetry import RuntimeTelemetry
from telerobot.server.websocket_server import WebSocketServer
from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor


class _ProbeController(Controller):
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


def _probe(*, dual=False):
    arms = {
        "left": SimpleNamespace(max_ee_step_m=0.2),
        "right": SimpleNamespace(max_ee_step_m=0.2),
    } if dual else {"right": SimpleNamespace(max_ee_step_m=0.2)}
    cfg = SimpleNamespace(
        fps=30,
        joint_movement_clamp="Off",
        joint_movement_clamp_custom_deg=10.0,
        end_effector_movement_clamp="High",
        end_effector_movement_clamp_custom_cm=10.0,
        resolved_max_ee_step_m=0.2,
        max_relative_target=None,
        arms=arms,
    )
    if dual:
        robot = SimpleNamespace(
            left_arm=SimpleNamespace(config=SimpleNamespace(max_relative_target=None)),
            right_arm=SimpleNamespace(config=SimpleNamespace(max_relative_target=None)),
        )
        controller = _ProbeController.__new__(_ProbeController)
        controller.robot, controller.cfg = robot, cfg
        controller.processors = {
            side: SimpleNamespace(
                steps=[EEBoundsAndSafety({"min": [-1, -1, -1], "max": [1, 1, 1]}, 0.2, False)]
            )
            for side in arms
        }
    else:
        robot = SimpleNamespace(config=SimpleNamespace(max_relative_target=None))
        controller = _ProbeController.__new__(_ProbeController)
        controller.robot, controller.cfg = robot, cfg
        controller.processor = SimpleNamespace(
            steps=[EEBoundsAndSafety({"min": [-1, -1, -1], "max": [1, 1, 1]}, 0.2, False)]
        )
    controller._ee_clamp_observations = {}
    controller._ee_clamp_event_count = 0
    return controller


class LiveClampTests(unittest.TestCase):
    def test_runtime_transaction_restores_mapping_and_drops_stale_owner_packet(self):
        controller = _probe()
        step = MapVRActionToRobotAction.__new__(MapVRActionToRobotAction)
        step.position_scale = 1.0
        step.rotation_scale = 1.0
        step.gripper_trigger_mode = "Press Trigger to Open"
        step.motion_smoothing = "Balanced"
        step.gripper_speed_scale = 1.0
        controller.processor.steps.append(step)
        controller._runtime_position_scale = 1.0
        controller._runtime_rotation_scale = 1.0
        controller._runtime_gripper_trigger_mode = "Press Trigger to Open"
        controller._runtime_motion_smoothing = "Balanced"
        controller._runtime_gripper_speed_scale = 1.0
        snapshot = controller.runtime_settings_snapshot()
        controller._runtime_position_scale = 0.5
        controller._runtime_gripper_trigger_mode = "Press Trigger to Close"
        step.position_scale = 0.5
        controller.restore_runtime_settings(snapshot)
        self.assertEqual(controller._runtime_position_scale, 1.0)
        self.assertEqual(controller._runtime_gripper_trigger_mode, "Press Trigger to Open")
        self.assertEqual(step.position_scale, 1.0)

        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        server.last_runtime_settings = {"workspace_scale": "2:1 (Delicate)"}
        server._runtime_settings_previous[owner] = {"workspace_scale": "1:1 (Normal)"}
        with server._observation_lock:
            server._clear_controller_input_locked(require_rearm=True, notify_loss=False)
        self.assertIsNone(server.last_runtime_settings)

    def test_same_cycle_actual_joint_and_ee_events_emit_combined_pattern(self):
        controller = _probe()
        controller.cfg.joint_movement_clamp = "High"
        from unittest.mock import Mock
        controller._haptic_event_sink = Mock()
        controller._last_haptic_event_at = {}
        controller._begin_haptic_cycle()
        bounds = {"min": [-1, -1, -1], "max": [1, 1, 1]}
        controller._observe_ee_target("right", "before", {"ee.x": 0, "ee.y": 0, "ee.z": 0}, bounds)
        controller._observe_ee_target("right", "after", {"ee.x": 0.2, "ee.y": 0, "ee.z": 0}, bounds)
        controller._publish_joint_clamp_feedback(
            {"shoulder_pan.pos": 20.0}, {"shoulder_pan.pos": 10.0}, hand="right"
        )
        controller._flush_haptic_cycle()
        event = controller._haptic_event_sink.call_args.args[0]
        self.assertEqual(event["pattern"], "combined")

    def test_joint_and_ee_update_is_atomic_and_preserves_processor_state(self):
        controller = _probe()
        step = controller.processor.steps[0]
        step._last_pos = __import__("numpy").array([0.1, 0.2, 0.3])
        self.assertTrue(
            controller.update_runtime_clamps(
                joint_movement_clamp="Medium",
                joint_movement_clamp_custom_deg=7.5,
                end_effector_movement_clamp="Low",
                end_effector_movement_clamp_custom_cm=3.0,
            )
        )
        self.assertEqual(controller.cfg.joint_movement_clamp, "Medium")
        self.assertEqual(controller.cfg.end_effector_movement_clamp, "Low")
        self.assertEqual(controller.robot.config.max_relative_target["shoulder_pan"], 12.5)
        self.assertAlmostEqual(step.max_ee_step_m, 0.00625)
        self.assertTrue((step._last_pos == [0.1, 0.2, 0.3]).all())

    def test_invalid_joint_candidate_does_not_partially_mutate_ee_or_joint(self):
        controller = _probe()
        with self.assertRaises(ValueError):
            controller.update_runtime_clamps(
                joint_movement_clamp="Custom",
                joint_movement_clamp_custom_deg=0.0,
                end_effector_movement_clamp="Low",
                end_effector_movement_clamp_custom_cm=3.0,
            )
        self.assertEqual(controller.cfg.joint_movement_clamp, "Off")
        self.assertEqual(controller.cfg.end_effector_movement_clamp, "High")
        self.assertIsNone(controller.robot.config.max_relative_target)
        self.assertAlmostEqual(controller.processor.steps[0].max_ee_step_m, 0.2)

    def test_bi_updates_each_child_arm_and_each_existing_ee_step(self):
        controller = _probe(dual=True)
        self.assertTrue(
            controller.update_runtime_clamps(
                joint_movement_clamp="High", end_effector_movement_clamp="Off"
            )
        )
        for side in ("left", "right"):
            target = getattr(controller.robot, f"{side}_arm").config.max_relative_target
            self.assertIsInstance(target, dict)
            self.assertEqual(target["wrist_roll"], 25.0)
            self.assertTrue(math.isinf(controller.processors[side].steps[0].max_ee_step_m))

    def test_identical_update_is_noop(self):
        controller = _probe()
        step = controller.processor.steps[0]
        self.assertFalse(controller.update_runtime_clamps())
        self.assertIs(step, controller.processor.steps[0])

    def test_enabling_joint_clamp_rejects_radian_arm_before_mutation(self):
        controller = _probe()
        controller.cfg.arms["right"].use_degrees = False
        with self.assertRaises(ValueError):
            controller.update_runtime_clamps(joint_movement_clamp="Low")
        self.assertEqual(controller.cfg.joint_movement_clamp, "Off")
        self.assertIsNone(controller.robot.config.max_relative_target)


class LastSessionTelemetryTests(unittest.TestCase):
    def test_end_session_retains_last_session_without_serving_live_samples(self):
        telemetry = RuntimeTelemetry()
        telemetry.begin_session(recording_enabled=False)
        telemetry.consume("Loop 3 | visual changes: wrist 30 FPS")
        telemetry.end_session()
        current = telemetry.as_dict()
        self.assertFalse(current["session_active"])
        self.assertIsNone(current["loop_count"])
        self.assertEqual(current["last_session"]["loop_count"], 3)
        self.assertEqual(current["last_session"]["session_active"], True)


class DesktopApplyResultTests(unittest.TestCase):
    def test_desktop_vr_conflict_skips_only_vr_apply(self):
        source = Path(__file__).resolve().parents[1].joinpath(
            "src", "telerobot", "cli.py"
        ).read_text(encoding="utf-8")
        conflict = source.split("channel_conflict = False", 1)[1].split(
            "# Capture commands are one-shot files", 1
        )[0]
        self.assertIn("and not channel_conflict", conflict)
        self.assertNotIn("continue", conflict)

    def test_vr_conflict_does_not_consume_packet_and_retries_after_resolution(self):
        source = Path(__file__).resolve().parents[1].joinpath(
            "src", "telerobot", "cli.py"
        ).read_text(encoding="utf-8")
        conflict = source.split("if channel_conflict:", 1)[1].split(
            "# A rejected packet", 1
        )[0]
        self.assertNotIn("last_vr_runtime_settings = vr_runtime_tuple", conflict)
        apply_gate = source.split("# A rejected packet", 1)[1].split(
            "workspace_scale =", 1
        )[0]
        self.assertIn("vr_owner is not last_vr_runtime_owner", apply_gate)
        self.assertIn("blocked_vr_runtime_marker", conflict)

    def test_same_value_new_owner_is_not_suppressed(self):
        source = Path(__file__).resolve().parents[1].joinpath(
            "src", "telerobot", "cli.py"
        ).read_text(encoding="utf-8")
        initialization = source.split("last_vr_runtime_settings = None", 1)[1].split(
            "robot_io_failures", 1
        )[0]
        self.assertIn("last_vr_runtime_owner = None", initialization)
        self.assertIn(
            "or vr_owner is not last_vr_runtime_owner",
            source.split("vr_runtime_tuple = (", 1)[1].split(
                "workspace_scale =", 1
            )[0],
        )

    @staticmethod
    def _payload():
        return {
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Close",
            "motion_smoothing": "Smooth",
            "gripper_speed_mode": "Slow",
            "wrist_roll_speed_mode": "Slow",
            "joint_movement_clamp": "High",
            "joint_movement_clamp_custom_deg": 8.0,
            "end_effector_movement_clamp": "Low",
            "end_effector_movement_clamp_custom_cm": 3.0,
            "teleop_frequency": 30,
        }

    def test_desktop_live_update_waits_for_explicit_cli_result(self):
        with tempfile.TemporaryDirectory() as directory:
            class Repository:
                def __init__(self):
                    from launcher.launcher_settings import LauncherSettings
                    self.value = LauncherSettings()
                def load(self): return self.value
                def save(self, value): self.value = value
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                settings_repository=Repository(),
            )
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(object(), "test")
            supervisor.backend.lifecycle.mark_ready(identity)
            payload = self._payload()
            result = supervisor._set_teleop_settings(payload)
            self.assertEqual(result["apply_status"], "pending")
            self.assertEqual(
                supervisor._build_observation()["settings"]["revisions"]["teleop"]["status"],
                "pending",
            )
            result_path = Path(directory) / ".runtime_settings_applied.json"
            result_path.write_text(json.dumps({
                "generation": result["generation"],
                "status": "applied",
                "settings": payload | {"teleop_frequency": 30},
            }), encoding="utf-8")
            supervisor.run_once()
            snapshot = supervisor._build_observation()["settings"]
            self.assertEqual(snapshot["revisions"]["teleop"]["status"], "applied")
            self.assertEqual(snapshot["applied"]["joint_movement_clamp"], "High")

    def test_desktop_live_update_rejection_restores_previous_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            class Repository:
                def __init__(self):
                    from launcher.launcher_settings import LauncherSettings
                    self.value = LauncherSettings()
                def load(self): return self.value
                def save(self, value): self.value = value
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                settings_repository=Repository(),
            )
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(object(), "test")
            supervisor.backend.lifecycle.mark_ready(identity)
            result = supervisor._set_teleop_settings(self._payload())
            Path(directory, ".runtime_settings_applied.json").write_text(json.dumps({
                "generation": result["generation"],
                "status": "rejected",
                "error": "ValueError: use_degrees",
                "settings": {},
            }), encoding="utf-8")
            supervisor.run_once()
            settings = supervisor._build_observation()["settings"]
            self.assertEqual(settings["revisions"]["teleop"]["status"], "rejected")
            self.assertEqual(settings["applied"]["joint_movement_clamp"], "Medium")

    def test_vr_result_cannot_ack_or_strand_desktop_transaction(self):
        with tempfile.TemporaryDirectory() as directory:
            class Repository:
                def __init__(self):
                    from launcher.launcher_settings import LauncherSettings
                    self.value = LauncherSettings()
                def load(self): return self.value
                def save(self, value): self.value = value
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
                settings_repository=Repository(),
            )
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(object(), "test")
            supervisor.backend.lifecycle.mark_ready(identity)
            pending = supervisor._set_teleop_settings(self._payload())
            Path(directory, ".runtime_settings_applied.json").write_text(json.dumps({
                "generation": pending["generation"] + 1,
                "source": "vr",
                "status": "applied",
                "settings": self._payload(),
            }), encoding="utf-8")
            supervisor.run_once()
            state = supervisor._build_observation()["settings"]
            self.assertIsNone(supervisor._runtime_settings_pending)
            self.assertEqual(state["revisions"]["teleop"]["status"], "rejected")
class RuntimeSettingsTransportTests(unittest.TestCase):
    def test_external_apply_broadcast_revision_uses_authoritative_clamps(self):
        server = WebSocketServer(use_ssl=False)
        server.set_runtime_settings_defaults({
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Close",
            "motion_smoothing": "Smooth",
            "gripper_speed_mode": "Slow",
            "joint_movement_clamp": "High",
            "end_effector_movement_clamp": "Low",
        })
        server.publish_runtime_settings_state(increment_revision=True)
        self.assertEqual(server.runtime_settings_revision, 1)
        self.assertEqual(server.runtime_settings_defaults["workspace_scale"], "2:1 (Delicate)")
        self.assertEqual(server.runtime_settings_defaults["gripper_speed_mode"], "Slow")
        self.assertEqual(server.runtime_settings_defaults["joint_movement_clamp"], "High")

    def test_owner_scoped_runtime_packet_carries_both_clamps(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        accepted = server._accept_runtime_settings(
            {
                "type": "runtime_settings",
                "workspace_scale": "1:1 (Normal)",
                "gripper_trigger_mode": "Press Trigger to Open",
                "motion_smoothing": "Balanced",
                "gripper_speed_mode": "Normal",
                "joint_movement_clamp": "Low",
                "joint_movement_clamp_custom_deg": 8.0,
                "end_effector_movement_clamp": "Custom",
                "end_effector_movement_clamp_custom_cm": 3.0,
            },
            owner,
        )
        self.assertTrue(accepted)
        self.assertEqual(server.last_runtime_settings["joint_movement_clamp"], "Low")
        self.assertEqual(server.last_runtime_settings["end_effector_movement_clamp_custom_cm"], 3.0)

    def test_authoritative_clamps_survive_owner_handoff_without_old_session_fields(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        new_owner = object()
        server.set_runtime_settings_defaults({
            "joint_movement_clamp": "Off",
            "end_effector_movement_clamp": "Off",
        })
        self.assertTrue(server._accept_runtime_settings({
            "type": "runtime_settings",
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "joint_movement_clamp": "High",
            "joint_movement_clamp_custom_deg": 8.0,
            "end_effector_movement_clamp": "Low",
            "end_effector_movement_clamp_custom_cm": 3.0,
        }, owner))
        server._observation_owner = owner
        server._clear_controller_input_locked(require_rearm=True, notify_loss=False)
        self.assertIsNone(server.last_runtime_settings)
        # A packet from an unclaimed socket is only a preference. It must not
        # replace authoritative durable state before that socket claims input.
        self.assertEqual(server.runtime_settings_defaults["joint_movement_clamp"], "Off")
        self.assertEqual(server.runtime_settings_defaults["end_effector_movement_clamp"], "Off")
        self.assertTrue(server._accept_runtime_settings({
            "type": "runtime_settings",
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
        }, new_owner))
        self.assertNotIn("joint_movement_clamp", server._pending_runtime_settings[new_owner])

    def test_only_claimant_promotion_can_make_pending_clamps_authoritative(self):
        server = WebSocketServer(use_ssl=False)
        first = object()
        second = object()
        server.set_runtime_settings_defaults({
            "joint_movement_clamp": "Off",
            "end_effector_movement_clamp": "High",
        })
        base = {
            "type": "runtime_settings",
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
        }
        self.assertTrue(server._accept_runtime_settings({
            **base, "joint_movement_clamp": "Low",
            "joint_movement_clamp_custom_deg": 8.0,
            "end_effector_movement_clamp": "Medium",
            "end_effector_movement_clamp_custom_cm": 3.0,
        }, first))
        self.assertTrue(server._accept_runtime_settings({
            **base, "joint_movement_clamp": "High",
            "joint_movement_clamp_custom_deg": 9.0,
            "end_effector_movement_clamp": "Low",
            "end_effector_movement_clamp_custom_cm": 4.0,
        }, second))
        self.assertEqual(server.runtime_settings_defaults["joint_movement_clamp"], "Off")
        server._release_controller_input(first)
        self.assertNotIn(first, server._pending_runtime_settings)
        self.assertEqual(server.runtime_settings_defaults["end_effector_movement_clamp"], "High")
        # Claiming the surviving socket promotes only its packet; apply ACK is
        # the point at which it becomes authoritative.
        frame = {
            "sequence": 0,
            "action": "none",
            "left": {"pos": [0, 0, 0], "rot": [0, 0, 0, 1], "joystickX": 0, "trigger": 0.5, "enabled": False},
            "right": {"pos": [0, 0, 0], "rot": [0, 0, 0, 1], "joystickX": 0, "trigger": 0.5, "enabled": False},
        }
        self.assertTrue(server._store_controller_observation(frame, second))
        self.assertEqual(server.last_runtime_settings["joint_movement_clamp"], "High")
        self.assertEqual(server.runtime_settings_defaults["joint_movement_clamp"], "Off")
        self.assertTrue(server.acknowledge_runtime_settings(second, applied=True))
        self.assertEqual(server.runtime_settings_defaults["joint_movement_clamp"], "High")

    def test_combined_pattern_survives_haptic_transport_sanitization(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        server.publish_haptic_event({"event": "clamp", "pattern": "combined", "hand": "right"})
        self.assertEqual(server._drain_haptic_events(owner)[0]["pattern"], "combined")

    def test_failed_apply_ack_rolls_back_and_does_not_advance_revision(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        server.last_runtime_settings = {
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "joint_movement_clamp": "Off",
        }
        candidate = {
            "type": "runtime_settings",
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "joint_movement_clamp": "High",
            "joint_movement_clamp_custom_deg": 8.0,
            "end_effector_movement_clamp": "Low",
            "end_effector_movement_clamp_custom_cm": 3.0,
        }
        self.assertTrue(server._accept_runtime_settings(candidate, owner))
        self.assertEqual(server.last_runtime_settings["joint_movement_clamp"], "High")
        self.assertTrue(server.acknowledge_runtime_settings(
            owner, applied=False, reason="ValueError: use_degrees"
        ))
        self.assertEqual(server.last_runtime_settings["joint_movement_clamp"], "Off")
        self.assertEqual(server.runtime_settings_revision, 0)


class DuplicateSuppressionAckTests(unittest.TestCase):
    """Fix 1: every accepted owner packet must be acknowledged exactly once.

    The server arms the one-in-flight guard (``_runtime_settings_previous``)
    on EVERY accepted owner packet; only ``acknowledge_runtime_settings`` or
    an ownership release pops it. The CLI VR branch suppresses duplicate
    packets (same 8-field tuple from the same owner) to avoid robot/file
    churn — but a suppressed accepted packet that is never acknowledged
    latches the guard, so the next distinct packet is rejected at R6 until
    disconnect. These tests drive the real ``WebSocketServer`` transport pair
    (the direct-drive seam used by ``RuntimeSettingsTransportTests``; the CLI
    loop itself cannot run without hardware) plus a source pin proving the
    CLI suppression branch performs the acknowledgement.
    """

    _TUPLE_FIELDS = (
        "workspace_scale",
        "gripper_trigger_mode",
        "motion_smoothing",
        "gripper_speed_mode",
        "joint_movement_clamp",
        "joint_movement_clamp_custom_deg",
        "end_effector_movement_clamp",
        "end_effector_movement_clamp_custom_cm",
    )

    @staticmethod
    def _packet(**overrides):
        base = {
            "type": "runtime_settings",
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "joint_movement_clamp": "Custom",
            "joint_movement_clamp_custom_deg": 12.0,
            "end_effector_movement_clamp": "High",
            "end_effector_movement_clamp_custom_cm": 10.0,
        }
        base.update(overrides)
        return base

    @classmethod
    def _cli_tuple(cls, packet):
        # Same 8-field duplicate-suppression tuple as cli.py's VR branch.
        return tuple(packet.get(key) for key in cls._TUPLE_FIELDS)

    def _claimed_server(self, owner):
        server = WebSocketServer(use_ssl=False)
        server._observation_owner = owner
        server.set_runtime_settings_defaults({
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "joint_movement_clamp": "Off",
            "end_effector_movement_clamp": "High",
        })
        return server

    def test_custom_apply_then_ordinary_change_then_custom_apply_same_owner_session(
        self,
    ):
        owner = object()
        server = self._claimed_server(owner)
        last_tuple, last_owner = None, None

        custom = self._packet()
        self.assertTrue(server._accept_runtime_settings(custom, owner))
        last_tuple, last_owner = self._cli_tuple(custom), owner
        self.assertTrue(server.acknowledge_runtime_settings(
            owner, applied=True, expected_settings=dict(custom)
        ))
        self.assertNotIn(owner, server._runtime_settings_previous)
        self.assertEqual(server.runtime_settings_revision, 1)
        self.assertEqual(
            server.runtime_settings_defaults["joint_movement_clamp"], "Custom"
        )
        self.assertEqual(
            server.last_runtime_settings["joint_movement_clamp_custom_deg"], 12.0
        )

        ordinary = self._packet(motion_smoothing="Smooth")
        self.assertNotEqual(self._cli_tuple(ordinary), last_tuple)
        self.assertTrue(server._accept_runtime_settings(ordinary, owner))
        last_tuple = self._cli_tuple(ordinary)
        self.assertTrue(server.acknowledge_runtime_settings(
            owner, applied=True, expected_settings=dict(ordinary)
        ))
        self.assertNotIn(owner, server._runtime_settings_previous)
        self.assertEqual(server.runtime_settings_revision, 2)
        self.assertEqual(server.last_runtime_settings["motion_smoothing"], "Smooth")

        custom_again = self._packet(joint_movement_clamp_custom_deg=15.0)
        self.assertNotEqual(self._cli_tuple(custom_again), last_tuple)
        self.assertTrue(server._accept_runtime_settings(custom_again, owner))
        self.assertTrue(server.acknowledge_runtime_settings(
            owner, applied=True, expected_settings=dict(custom_again)
        ))
        self.assertNotIn(owner, server._runtime_settings_previous)
        self.assertEqual(server.runtime_settings_revision, 3)
        self.assertEqual(
            server.last_runtime_settings["joint_movement_clamp_custom_deg"], 15.0
        )
        self.assertIs(server._observation_owner, owner)

    def test_duplicate_accepted_packet_is_acknowledged_and_does_not_latch_guard(
        self,
    ):
        owner = object()
        server = self._claimed_server(owner)
        packet = self._packet()
        last_tuple, last_owner = self._cli_tuple(packet), None

        # First sighting: the CLI processes and acknowledges (applied=True,
        # reason None, expected = the duplicate's authoritative dict).
        self.assertTrue(server._accept_runtime_settings(dict(packet), owner))
        last_owner = owner
        revision_before = server.runtime_settings_revision
        self.assertTrue(server.acknowledge_runtime_settings(
            owner, applied=True, expected_settings=dict(packet), reason=None
        ))
        self.assertNotIn(owner, server._runtime_settings_previous)
        self.assertEqual(server.runtime_settings_revision, revision_before + 1)

        # The SAME packet accepted again re-arms the guard; the CLI sees a
        # duplicate (same tuple, same owner) and must still acknowledge it.
        # The acknowledgement is truthful — the duplicate IS the applied
        # state — and performs no ownership or rearm change.
        self.assertTrue(server._accept_runtime_settings(dict(packet), owner))
        self.assertIn(owner, server._runtime_settings_previous)
        self.assertEqual(
            (self._cli_tuple(packet), owner), (last_tuple, last_owner)
        )
        revision_before_dup = server.runtime_settings_revision
        self.assertTrue(server.acknowledge_runtime_settings(
            owner, applied=True, expected_settings=dict(packet), reason=None
        ))
        self.assertNotIn(owner, server._runtime_settings_previous)
        self.assertEqual(server.runtime_settings_revision, revision_before_dup + 1)
        self.assertIs(server._observation_owner, owner)

        # With the guard popped, the NEXT distinct packet is accepted —
        # pre-fix (suppressed duplicate never acked) this accept fails at R6
        # and the guard stays latched until disconnect.
        distinct = self._packet(motion_smoothing="Smooth")
        self.assertTrue(server._accept_runtime_settings(distinct, owner))
        self.assertTrue(server.acknowledge_runtime_settings(
            owner, applied=True, expected_settings=dict(distinct)
        ))
        self.assertNotIn(owner, server._runtime_settings_previous)

        # Mechanism witness: skipping the duplicate ack latches the guard.
        witness = self._claimed_server(object())
        witness_owner = witness._observation_owner
        self.assertTrue(witness._accept_runtime_settings(dict(packet), witness_owner))
        self.assertTrue(witness.acknowledge_runtime_settings(
            witness_owner, applied=True, expected_settings=dict(packet)
        ))
        self.assertTrue(witness._accept_runtime_settings(dict(packet), witness_owner))
        self.assertIn(witness_owner, witness._runtime_settings_previous)
        self.assertFalse(witness._accept_runtime_settings(distinct, witness_owner))
        self.assertIn(witness_owner, witness._runtime_settings_previous)

        # And the CLI source must contain the fix: the
        # duplicate-suppression path acknowledges the accepted packet.
        source = Path(__file__).resolve().parents[1].joinpath(
            "src", "telerobot", "cli.py"
        ).read_text(encoding="utf-8")
        branch = source.split(
            "# A rejected packet is intentionally not recorded", 1
        )[1].split("# Capture commands are one-shot files", 1)[0]
        duplicate_path = branch.split("elif not channel_conflict:", 1)
        self.assertEqual(
            len(duplicate_path), 2,
            "cli.py duplicate-suppression path must acknowledge the accepted packet",
        )
        self.assertIn("acknowledge_runtime_settings", duplicate_path[1])
        self.assertIn("applied=True", duplicate_path[1])
        self.assertIn("expected_settings=vr_runtime_settings", duplicate_path[1])

    def test_stale_owner_request_rejected_and_recovers_after_release(self):
        owner = object()
        intruder = object()
        server = self._claimed_server(owner)
        stale = self._packet()

        # R1: a non-owner socket's packet is rejected; the handler answers
        # with the immediate rejected-ack shape (accepted False,
        # reason "runtime_settings_rejected") without staging anything.
        self.assertFalse(server._accept_runtime_settings(stale, intruder))
        self.assertNotIn(intruder, server._runtime_settings_previous)
        self.assertNotIn(intruder, server._pending_runtime_settings)

        # After the owner releases, the socket can stage/claim and is
        # accepted again: first as staged preferences, then promoted on
        # claim and finalized with a truthful applied ack.
        server._release_controller_input(owner)
        self.assertIsNone(server._observation_owner)
        self.assertTrue(server._accept_runtime_settings(dict(stale), intruder))
        frame = {
            "sequence": 0,
            "action": "none",
            "left": {"pos": [0, 0, 0], "rot": [0, 0, 0, 1], "joystickX": 0, "trigger": 0.5, "enabled": False},
            "right": {"pos": [0, 0, 0], "rot": [0, 0, 0, 1], "joystickX": 0, "trigger": 0.5, "enabled": False},
        }
        self.assertTrue(server._store_controller_observation(frame, intruder))
        self.assertIs(server._observation_owner, intruder)
        self.assertEqual(
            server.last_runtime_settings["joint_movement_clamp"], "Custom"
        )
        self.assertTrue(server.acknowledge_runtime_settings(
            intruder, applied=True, expected_settings=dict(stale)
        ))
        self.assertNotIn(intruder, server._runtime_settings_previous)
        self.assertEqual(
            server.runtime_settings_defaults["joint_movement_clamp"], "Custom"
        )


class FreshJointDefaultTests(unittest.TestCase):
    """Fresh machines default the joint clamp to Medium (EE already Medium).

    No persisted clamp anywhere: ``load_config`` falls back to Medium/Medium
    and the CLI seeding shape (``cli.py`` ``set_runtime_settings_defaults``)
    carries Medium/Medium to the server. An explicitly persisted clamp still
    overrides the default.
    """

    @staticmethod
    def _config_text(extra_robot_lines=""):
        return (
            "robot:\n  id: single_arm\n  fps: 30\n"
            f"{extra_robot_lines}"
            "cameras: {}\narms:\n  right:\n    type: so100\n    port: dummy\n    use_degrees: true\n"
        )

    def _load(self, text):
        from telerobot.config import load_config

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(text, encoding="utf-8")
            return load_config(path)

    def _seed_defaults(self, cfg):
        # Same eight-field seeding shape as cli.py's
        # ``set_runtime_settings_defaults`` call site.
        return {
            "workspace_scale": cfg.teleop.workspace_scale,
            "gripper_trigger_mode": cfg.teleop.gripper_trigger_mode,
            "motion_smoothing": cfg.teleop.motion_smoothing,
            "gripper_speed_mode": cfg.teleop.gripper_speed_mode,
            "joint_movement_clamp": cfg.joint_movement_clamp,
            "joint_movement_clamp_custom_deg": cfg.joint_movement_clamp_custom_deg,
            "end_effector_movement_clamp": cfg.end_effector_movement_clamp,
            "end_effector_movement_clamp_custom_cm": cfg.end_effector_movement_clamp_custom_cm,
        }

    def test_fresh_config_defaults_to_medium_medium_and_seeds_it(self):
        cfg = self._load(self._config_text())
        self.assertEqual(cfg.joint_movement_clamp, "Medium")
        self.assertEqual(cfg.end_effector_movement_clamp, "Medium")
        seeded = self._seed_defaults(cfg)
        self.assertEqual(seeded["joint_movement_clamp"], "Medium")
        self.assertEqual(seeded["end_effector_movement_clamp"], "Medium")
        server = WebSocketServer(use_ssl=False)
        server.set_runtime_settings_defaults(seeded)
        self.assertEqual(server.runtime_settings_defaults["joint_movement_clamp"], "Medium")
        self.assertEqual(server.runtime_settings_defaults["end_effector_movement_clamp"], "Medium")

    def test_persisted_clamp_still_overrides_the_default(self):
        cfg = self._load(self._config_text('  joint_movement_clamp: "Medium"\n'))
        self.assertEqual(cfg.joint_movement_clamp, "Medium")
        self.assertEqual(self._seed_defaults(cfg)["joint_movement_clamp"], "Medium")


class AutoReturnDefaultTests(unittest.TestCase):
    """The published ``auto_return`` is On unless explicitly disabled.

    The code default is ``reset_after_recording=True`` everywhere, but the
    CLI derivation previously evaluated ``bool(cfg.dataset and ...)`` which
    is False whenever no dataset is configured. With no dataset the
    published state is now True (the default); an explicit persisted
    ``reset_after_recording: false`` still publishes False.
    """

    @staticmethod
    def _derive(cfg):
        # Same derivation as cli.py's ``_publish_dataset_state``.
        return bool(cfg.dataset.reset_after_recording) if cfg.dataset is not None else True

    def test_no_dataset_publishes_auto_return_true(self):
        from types import SimpleNamespace as _NS

        self.assertTrue(self._derive(_NS(dataset=None)))
        source = Path(__file__).resolve().parents[1].joinpath(
            "src", "telerobot", "cli.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "auto_return=bool(cfg.dataset.reset_after_recording) if cfg.dataset is not None else True",
            source,
        )

    def test_explicit_reset_after_recording_still_rules(self):
        from types import SimpleNamespace as _NS

        self.assertFalse(self._derive(_NS(dataset=_NS(reset_after_recording=False))))
        self.assertTrue(self._derive(_NS(dataset=_NS(reset_after_recording=True))))


@skip_unless_modules("aiortc", "av", "aiohttp", "aiohttp_cors", "cv2", "numpy", purpose="optional WebXR delivery header tests")
class WebXRDeliveryHeadersTests(unittest.TestCase):
    """Index and /js/ responses force revalidation so headsets ship fresh bundles."""

    def test_index_response_carries_no_cache(self):
        import asyncio

        from telerobot.server.webxr_server import WebXRServer

        server = WebXRServer(host="127.0.0.1", port=0)
        response = asyncio.run(server.index(object()))
        self.assertEqual(response.headers["Cache-Control"], "no-cache")

    def test_js_middleware_marks_bundles_no_cache_only(self):
        import asyncio

        from telerobot.server.webxr_server import _no_cache_bundles_middleware

        class _Response:
            def __init__(self):
                self.headers = {}

        class _Request:
            def __init__(self, path):
                self.path = path

        async def _handler(_request):
            return _Response()

        js = asyncio.run(
            _no_cache_bundles_middleware(_Request("/js/components/websocket-panel.js"), _handler)
        )
        self.assertEqual(js.headers["Cache-Control"], "no-cache")
        other = asyncio.run(_no_cache_bundles_middleware(_Request("/health"), _handler))
        self.assertNotIn("Cache-Control", other.headers)


if __name__ == "__main__":
    unittest.main()

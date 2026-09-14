"""Focused no-hardware coverage for B3 actual clamp-feedback haptics."""

from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest
from pathlib import Path

from telerobot.controller.controller import Controller
from telerobot.server.websocket_server import WebSocketServer


ROOT = Path(__file__).resolve().parents[1]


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


def _controller(*, joint_mode="Medium", ee_step=0.20, ee_mode=None):
    controller = _ProbeController.__new__(_ProbeController)
    controller.cfg = SimpleNamespace(
        joint_movement_clamp=joint_mode,
        end_effector_movement_clamp=ee_mode,
        arms={"right": SimpleNamespace(max_ee_step_m=ee_step)},
    )
    controller._haptic_event_sink = Mock()
    controller._last_haptic_event_at = {}
    controller._ee_clamp_observations = {}
    controller._ee_clamp_event_count = 0
    return controller


class ClampFeedbackTests(unittest.TestCase):
    def test_joint_pulse_requires_actual_requested_vs_sent_difference(self):
        controller = _controller()
        controller._publish_joint_clamp_feedback(
            {"shoulder_pan.pos": 20.0}, {"shoulder_pan.pos": 10.0}
        )
        controller._haptic_event_sink.assert_called_once()
        self.assertEqual(
            controller._haptic_event_sink.call_args.args[0]["event"], "joint_clamp"
        )
        self.assertEqual(
            controller._haptic_event_sink.call_args.args[0]["hand"], None
        )

    def test_single_controller_reports_send_boundary_without_extra_robot_io(self):
        from telerobot.controller.controller import SingleController

        robot = Mock()
        robot.get_observation.return_value = {"shoulder_pan.pos": 0.0}
        robot.send_action.return_value = {"shoulder_pan.pos": 10.0}
        controller = SingleController.__new__(SingleController)
        controller.robot = robot
        controller.cfg = SimpleNamespace(
            joint_movement_clamp="Medium", arms={"right": SimpleNamespace(max_ee_step_m=0.2)}
        )
        controller.arm_name = "right"
        controller.processor = Mock(return_value={"shoulder_pan.pos": 20.0})
        controller._last_teleop_timing_ns = None
        controller._last_haptic_event_at = {}
        controller._haptic_event_sink = Mock()
        packet = {
            "enabled": False,
            "pos": [0.0, 0.0, 0.0],
            "rot": [0.0, 0.0, 0.0, 1.0],
            "joystickX": 0.0,
            "trigger": 0.5,
        }
        controller.process_vr_observation({"right": packet})
        robot.get_observation.assert_called_once_with()
        robot.send_action.assert_called_once_with({"shoulder_pan.pos": 20.0})
        controller._haptic_event_sink.assert_called_once()

    def test_joint_no_pulse_for_equal_or_unavailable_send_result(self):
        controller = _controller()
        controller._publish_joint_clamp_feedback(
            {"shoulder_pan.pos": 20.0}, {"shoulder_pan.pos": 20.0}
        )
        controller._publish_joint_clamp_feedback({"shoulder_pan.pos": 20.0}, None)
        controller._haptic_event_sink.assert_not_called()

    def test_joint_off_has_no_feedback_even_if_boundary_return_differs(self):
        controller = _controller(joint_mode="Off")
        controller._publish_joint_clamp_feedback(
            {"shoulder_pan.pos": 20.0}, {"shoulder_pan.pos": 10.0}
        )
        controller._haptic_event_sink.assert_not_called()

    def test_joint_feedback_is_rate_limited(self):
        controller = _controller()
        with patch(
            "telerobot.controller.controller.time.monotonic",
            side_effect=(1.0, 1.01, 1.26),
        ):
            for _ in range(3):
                controller._publish_joint_clamp_feedback(
                    {"shoulder_pan.pos": 20.0}, {"shoulder_pan.pos": 10.0}
                )
        self.assertEqual(controller._haptic_event_sink.call_count, 2)

    def test_legacy_bi_return_is_aligned_before_joint_comparison(self):
        from telerobot.controller.controller import BiController

        controller = _controller()
        requested = {"right_shoulder_pan.pos": 20.0}
        aligned = BiController._align_legacy_sent_action(
            "right", requested, {"shoulder_pan.pos": 10.0}
        )
        self.assertEqual(aligned, {"right_shoulder_pan.pos": 10.0})
        controller._publish_joint_clamp_feedback(requested, aligned)
        controller._haptic_event_sink.assert_called_once()

    def test_legacy_bi_process_pulses_only_affected_hand(self):
        from telerobot.controller.controller import BiController

        left_arm = Mock()
        right_arm = Mock()
        left_arm.get_observation.return_value = {"left_joint": 0.0}
        right_arm.get_observation.return_value = {"right_joint": 0.0}
        left_arm.send_action.return_value = {"left_joint": 2.0}
        right_arm.send_action.return_value = {"right_joint": 0.5}
        controller = BiController.__new__(BiController)
        controller.robot = SimpleNamespace(left_arm=left_arm, right_arm=right_arm)
        controller.cfg = SimpleNamespace(
            joint_movement_clamp="Medium",
            arms={
                "left": SimpleNamespace(max_ee_step_m=0.2),
                "right": SimpleNamespace(max_ee_step_m=0.2),
            },
        )
        controller.processors = {
            "left": Mock(return_value={"left_joint": 2.0}),
            "right": Mock(return_value={"right_joint": 1.0}),
        }
        controller._haptic_event_sink = Mock()
        controller._last_haptic_event_at = {}
        packet = {
            "enabled": False,
            "pos": [0.0, 0.0, 0.0],
            "rot": [0.0, 0.0, 0.0, 1.0],
            "joystickX": 0.0,
            "trigger": 0.5,
        }
        controller.process_vr_observation({"left": packet, "right": packet})
        self.assertEqual(controller._haptic_event_sink.call_count, 1)
        self.assertEqual(
            controller._haptic_event_sink.call_args.args[0]["hand"], "right"
        )

    def test_unified_bi_process_splits_requested_sent_comparison_by_hand(self):
        from telerobot.controller.controller import BiController

        robot = Mock()
        robot.get_observation.return_value = {
            "left_joint": 0.0,
            "right_joint": 0.0,
        }
        robot.send_action.return_value = {
            "left_joint": 2.0,
            "right_joint": 1.0,
        }
        controller = BiController.__new__(BiController)
        controller.robot = robot
        controller.cfg = SimpleNamespace(
            joint_movement_clamp="Medium",
            arms={
                "left": SimpleNamespace(max_ee_step_m=0.2),
                "right": SimpleNamespace(max_ee_step_m=0.2),
            },
        )
        controller.processors = {
            "left": Mock(return_value={"left_joint": 3.0}),
            "right": Mock(return_value={"right_joint": 1.0}),
        }
        controller._haptic_event_sink = Mock()
        controller._last_haptic_event_at = {}
        packet = {
            "enabled": False,
            "pos": [0.0, 0.0, 0.0],
            "rot": [0.0, 0.0, 0.0, 1.0],
            "joystickX": 0.0,
            "trigger": 0.5,
        }
        controller.process_vr_observation({"left": packet, "right": packet})
        self.assertEqual(controller._haptic_event_sink.call_count, 1)
        self.assertEqual(
            controller._haptic_event_sink.call_args.args[0]["hand"], "left"
        )

    def test_ee_step_event_uses_existing_before_after_observation(self):
        controller = _controller()
        bounds = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
        before = {"ee.x": 0.0, "ee.y": 0.0, "ee.z": 0.0}
        after = {"ee.x": 0.2, "ee.y": 0.0, "ee.z": 0.0}
        controller._observe_ee_target("right", "before", before, bounds)
        controller._observe_ee_target("right", "after", after, bounds)
        event = controller._haptic_event_sink.call_args.args[0]
        self.assertEqual(event["event"], "ee_clamp")
        self.assertEqual(event["kind"], "step")

    def test_workspace_only_clip_does_not_emit_ee_step_pulse(self):
        controller = _controller()
        bounds = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
        controller._observe_ee_target(
            "right", "before", {"ee.x": 2.0, "ee.y": 0.0, "ee.z": 0.0}, bounds
        )
        controller._observe_ee_target(
            "right", "after", {"ee.x": 1.0, "ee.y": 0.0, "ee.z": 0.0}, bounds
        )
        controller._haptic_event_sink.assert_not_called()

    def test_ee_off_has_no_step_feedback(self):
        controller = _controller(ee_step=float("inf"), ee_mode="Off")
        bounds = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
        controller._observe_ee_target(
            "right", "before", {"ee.x": 0.0, "ee.y": 0.0, "ee.z": 0.0}, bounds
        )
        controller._observe_ee_target(
            "right", "after", {"ee.x": 0.2, "ee.y": 0.0, "ee.z": 0.0}, bounds
        )
        controller._haptic_event_sink.assert_not_called()

    def test_ee_off_mode_has_no_feedback_even_with_finite_resolved_limit(self):
        controller = _controller(ee_step=0.20, ee_mode="Off")
        bounds = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
        controller._observe_ee_target(
            "right", "before", {"ee.x": 0.0, "ee.y": 0.0, "ee.z": 0.0}, bounds
        )
        controller._observe_ee_target(
            "right", "after", {"ee.x": 0.2, "ee.y": 0.0, "ee.z": 0.0}, bounds
        )
        controller._haptic_event_sink.assert_not_called()

    def test_sink_failure_is_a_no_op(self):
        controller = _controller()
        controller._haptic_event_sink.side_effect = RuntimeError("unsupported")
        controller._publish_joint_clamp_feedback(
            {"shoulder_pan.pos": 20.0}, {"shoulder_pan.pos": 10.0}
        )


class HapticTransportTests(unittest.TestCase):
    def test_haptic_events_are_bounded_sanitized_and_owner_scoped(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        server.publish_haptic_event(
            {
                "event": "ee_clamp",
                "kind": "step",
                "hand": "right",
                "intensity": 3.0,
                "depth_m": 99.0,
                "joints": ["x"] * 20,
            }
        )
        self.assertEqual(server._drain_haptic_events(object()), [])
        events = server._drain_haptic_events(owner)
        self.assertEqual(events[0]["event"], "ee_clamp")
        self.assertNotIn("pattern", events[0])
        self.assertEqual(events[0]["intensity"], 1.0)
        self.assertEqual(events[0]["depth_m"], 10.0)
        self.assertEqual(len(events[0]["joints"]), 12)

    def test_clear_controller_input_drops_stale_haptics(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        server.publish_haptic_event({"event": "joint_clamp"})
        server._clear_controller_input_locked(require_rearm=True, notify_loss=False)
        server._observation_owner = owner
        self.assertEqual(server._drain_haptic_events(owner), [])

    def test_claimant_change_drops_events_tokenized_for_previous_owner(self):
        server = WebSocketServer(use_ssl=False)
        old_owner = object()
        new_owner = object()
        server._observation_owner = old_owner
        server.publish_haptic_event({"event": "joint_clamp"})
        server._observation_owner = new_owner
        self.assertEqual(server._drain_haptic_events(new_owner), [])
        server.publish_haptic_event({"event": "joint_clamp"})
        self.assertEqual(len(server._drain_haptic_events(new_owner)), 1)


class WebXRHapticAssetTests(unittest.TestCase):
    def test_webxr_haptic_asset_has_fail_safe_clamp_paths(self):
        index = (ROOT / "src" / "telerobot" / "web_ui" / "index.html").read_text(
            encoding="utf-8"
        )
        haptics = (ROOT / "src" / "telerobot" / "web_ui" / "js" / "haptics.js").read_text(
            encoding="utf-8"
        )
        manager = (ROOT / "src" / "telerobot" / "web_ui" / "js" / "websocket-manager.js").read_text(
            encoding="utf-8"
        )
        axes = (ROOT / "src" / "telerobot" / "web_ui" / "js" / "components" / "controller-axes.js").read_text(
            encoding="utf-8"
        )
        self.assertIn('src="js/haptics.js?v=8"', index)
        self.assertIn("hapticActuators", haptics)
        self.assertIn("catch(function() {})", haptics)
        self.assertIn("MIN_INTERVAL_MS = 250", haptics)
        self.assertIn("pulsePattern(hand, intensity, [[28, 'clamp'], [22, 'clamp-ee-second']])", haptics)
        for event in ("ee_clamp", "joint_clamp"):
            self.assertIn("'" + event + "'", haptics)
        self.assertIn("haptic_event", manager)
        self.assertIn("registerController", axes)
        self.assertIn("unregisterController", axes)
        self.assertNotIn("clutchEngaged", axes)
        self.assertNotIn("clutchReleased", axes)


if __name__ == "__main__":
    unittest.main()

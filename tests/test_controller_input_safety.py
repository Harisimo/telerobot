import sys
import json
import unittest
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

websocket_server = import_module("telerobot.server.websocket_server")
WebSocketServer = websocket_server.WebSocketServer
CONTROLLER_INPUT_TIMEOUT_SECONDS = websocket_server.CONTROLLER_INPUT_TIMEOUT_SECONDS
try:
    vr_processor = import_module("telerobot.controller.vr_processor")
    MapVRActionToRobotAction = vr_processor.MapVRActionToRobotAction
except ModuleNotFoundError:
    vr_processor = None
    MapVRActionToRobotAction = None
try:
    controller_module = import_module("telerobot.controller.controller")
    Controller = controller_module.Controller
    SingleController = controller_module.SingleController
    BiController = controller_module.BiController
except ModuleNotFoundError:
    controller_module = None
    Controller = None
    SingleController = None
    BiController = None


class FakeClock:
    def __init__(self, value=10.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


_next_test_sequence = 0


def controller_frame(*, enabled=False, joystick_x=0.0, trigger=0.5, sequence=None, action="none"):
    global _next_test_sequence
    if sequence is None:
        sequence = _next_test_sequence
        _next_test_sequence += 1
    packet = {
        "pos": [0.0, 0.0, 0.0],
        "rot": [0.0, 0.0, 0.0, 1.0],
        "joystickX": joystick_x,
        "trigger": trigger,
        "enabled": enabled,
    }
    frame = {"action": action, "left": dict(packet), "right": dict(packet)}
    frame["sequence"] = sequence
    return frame


class ControllerInputSafetyTests(unittest.TestCase):
    def make_server(self, clock=None):
        return WebSocketServer(use_ssl=False, monotonic_clock=clock or FakeClock())

    def test_first_controller_claims_owner_and_fresh_frame_is_returned(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        frame = controller_frame(enabled=True)

        self.assertTrue(server._store_controller_observation(frame, owner))
        self.assertIs(server.get_fresh_observation(), frame)
        self.assertIs(server._observation_owner, owner)

    def test_monotonic_receive_time_controls_bounded_expiration(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        frame = controller_frame(enabled=True)

        server._store_controller_observation(frame, owner)
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS - 0.001)
        self.assertIs(server.get_fresh_observation(), frame)
        clock.advance(0.002)
        self.assertIsNone(server.get_fresh_observation())
        self.assertIsNone(server.last_observation)
        self.assertIsNone(server._observation_owner)

    def test_expiration_emits_one_loss_transition(self):
        clock = FakeClock()
        server = self.make_server(clock)
        server._store_controller_observation(controller_frame(enabled=True), object())
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)

        self.assertIsNone(server.get_fresh_observation())
        self.assertTrue(server.consume_input_loss_transition())
        self.assertFalse(server.consume_input_loss_transition())
        self.assertFalse(server.consume_input_loss_transition())

    def test_intentional_reset_suppresses_timeout_until_post_reset_frame(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        frame = controller_frame(enabled=True)
        server._store_controller_observation(frame, owner)

        server.begin_reset_suppression()
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        self.assertIsNone(server.get_fresh_observation())
        self.assertFalse(server.consume_input_loss_transition())

        server.end_reset_suppression()
        # A queued frame arriving during the grace period resumes ownership
        # without manufacturing a disconnect transition.
        clock.advance(0.001)
        resumed = controller_frame(enabled=False, sequence=frame["sequence"] + 1)
        self.assertTrue(server._store_controller_observation(resumed, owner))
        self.assertFalse(server.consume_input_loss_transition())

    def test_reset_grace_expires_into_a_real_timeout(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        server._store_controller_observation(controller_frame(enabled=True), owner)

        server.begin_reset_suppression()
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        server.get_fresh_observation()
        server.end_reset_suppression()
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS + 0.001)

        self.assertIsNone(server.get_fresh_observation())
        self.assertTrue(server.consume_input_loss_transition())

    def test_owner_disconnect_clears_input_but_non_owner_disconnect_does_not(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        other = object()
        frame = controller_frame(enabled=True)
        server._store_controller_observation(frame, owner)

        self.assertFalse(server._release_controller_input(other))
        self.assertIs(server.get_fresh_observation(), frame)
        self.assertTrue(server._release_controller_input(owner))
        self.assertIsNone(server.get_fresh_observation())
        self.assertTrue(server.consume_input_loss_transition())

    def test_intentional_disconnect_releases_without_loss_transition(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        server._store_controller_observation(controller_frame(enabled=True), owner)

        self.assertTrue(server._release_controller_input(owner, intentional=True))
        self.assertIsNone(server.get_fresh_observation())
        self.assertFalse(server.consume_input_loss_transition())
        # The disconnecting socket cannot re-claim ownership while its close
        # handshake is in flight.
        self.assertFalse(server._store_controller_observation(
            controller_frame(enabled=False), owner
        ))

    def test_non_owner_intentional_disconnect_cannot_change_owner_or_loss_state(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        other = object()
        frame = controller_frame(enabled=True)
        server._store_controller_observation(frame, owner)

        self.assertFalse(server._release_controller_input(other, intentional=True))
        self.assertIs(server._observation_owner, owner)
        self.assertIs(server.get_fresh_observation(), frame)
        self.assertFalse(server.consume_input_loss_transition())

        # A pending timeout transition also belongs to the active owner
        # lifecycle; a different socket must not consume or clear it.
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        self.assertIsNone(server.get_fresh_observation())
        self.assertFalse(server._release_controller_input(other, intentional=True))
        self.assertTrue(server.consume_input_loss_transition())
        self.assertNotIn(other, server._intentional_disconnects)

    def test_other_connection_cannot_replace_fresh_owner(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        other = object()
        owner_frame = controller_frame(enabled=True)

        self.assertTrue(server._store_controller_observation(owner_frame, owner))
        self.assertFalse(server._store_controller_observation(controller_frame(enabled=True), other))
        self.assertIs(server.get_fresh_observation(), owner_frame)
        self.assertIs(server._observation_owner, owner)

    def test_protocol_messages_never_claim_teleop_ownership(self):
        server = self.make_server(FakeClock())
        websocket = object()
        messages = (
            {"type": "runtime_settings", "workspace_scale": "1:1 (Normal)"},
            {"type": "execute_reset"},
            {"type": "get_dataset_pose_preview"},
            {"type": "policy_action"},
            {"type": "get_observation"},
            {"type": "send_action"},
        )

        for message in messages:
            self.assertFalse(server._store_controller_observation(message, websocket))
        self.assertIsNone(server._observation_owner)
        self.assertIsNone(server.last_observation)

    def test_active_frame_is_rejected_until_a_neutral_frame_rearms(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        server._store_controller_observation(controller_frame(enabled=True), owner)
        server._release_controller_input(owner)
        server.consume_input_loss_transition()

        reconnect = object()
        self.assertFalse(server._store_controller_observation(controller_frame(enabled=True), reconnect))
        self.assertIsNone(server.get_fresh_observation())
        neutral = controller_frame(enabled=False, joystick_x=0.0)
        self.assertTrue(server._store_controller_observation(neutral, reconnect))
        self.assertIs(server.get_fresh_observation(), neutral)
        active = controller_frame(enabled=True)
        self.assertTrue(server._store_controller_observation(active, reconnect))
        self.assertIs(server.get_fresh_observation(), active)

    def test_thumbstick_outside_deadzone_cannot_rearm(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        server._store_controller_observation(controller_frame(enabled=True), owner)
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        server.get_fresh_observation()
        server.consume_input_loss_transition()

        self.assertFalse(
            server._store_controller_observation(
                controller_frame(enabled=False, joystick_x=0.15), object()
            )
        )

    def test_trigger_must_be_neutral_before_rearm(self):
        server = self.make_server(FakeClock())
        owner = object()
        server._store_controller_observation(controller_frame(enabled=True), owner)
        server._release_controller_input(owner)
        server.consume_input_loss_transition()

        self.assertFalse(server._store_controller_observation(
            controller_frame(enabled=False, trigger=0.0), object()
        ))
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=False, trigger=0.5), object()
        ))

    def test_missing_trigger_cannot_claim_or_rearm_input(self):
        server = self.make_server(FakeClock())
        owner = object()
        packet = controller_frame(enabled=False, sequence=0)
        del packet["left"]["trigger"]
        del packet["right"]["trigger"]
        self.assertFalse(server._store_controller_observation(packet, owner))
        self.assertIsNone(server._observation_owner)

        server._teleop_rearm_required = True
        self.assertFalse(server._store_controller_observation(packet, owner))
        self.assertTrue(server._teleop_rearm_required)

    def test_out_of_range_trigger_is_rejected_before_ownership(self):
        server = self.make_server(FakeClock())
        owner = object()
        packet = controller_frame(enabled=False, sequence=0, trigger=2.0)
        self.assertFalse(server._store_controller_observation(packet, owner))
        self.assertIsNone(server._observation_owner)

    def test_malformed_pose_is_rejected_before_ownership(self):
        server = self.make_server(FakeClock())
        owner = object()
        packet = controller_frame(enabled=False, sequence=0)
        packet["left"]["rot"] = [0.0, 0.0, 0.0, float("nan")]
        self.assertFalse(server._store_controller_observation(packet, owner))
        self.assertIsNone(server._observation_owner)

    def test_zero_quaternion_is_rejected_before_ownership_or_rearm(self):
        server = self.make_server(FakeClock())
        owner = object()
        packet = controller_frame(enabled=False, sequence=0)
        packet["left"]["rot"] = [0.0, 0.0, 0.0, 0.0]
        self.assertFalse(server._store_controller_observation(packet, owner))
        self.assertIsNone(server._observation_owner)
        server._teleop_rearm_required = True
        self.assertFalse(server._store_controller_observation(packet, owner))
        self.assertTrue(server._teleop_rearm_required)

    def test_missing_or_out_of_range_joystick_is_rejected(self):
        server = self.make_server(FakeClock())
        owner = object()
        missing = controller_frame(enabled=False, sequence=0)
        del missing["left"]["joystickX"]
        self.assertFalse(server._store_controller_observation(missing, owner))
        out_of_range = controller_frame(enabled=False, sequence=0, joystick_x=2.0)
        self.assertFalse(server._store_controller_observation(out_of_range, owner))
        self.assertIsNone(server._observation_owner)

    def test_policy_session_cannot_be_reclaimed_by_webxr_socket(self):
        server = self.make_server(FakeClock())
        server._active_policy_session = {"owner": object()}
        self.assertFalse(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=0), object()
            )
        )
        self.assertIsNone(server._observation_owner)

    def test_controller_sequence_rejects_duplicates_and_out_of_order(self):
        server = self.make_server(FakeClock())
        owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=4), owner
        ))
        self.assertFalse(server._store_controller_observation(
            controller_frame(enabled=True, sequence=4), owner
        ))
        self.assertFalse(server._store_controller_observation(
            controller_frame(enabled=True, sequence=3), owner
        ))
        self.assertIs(server._observation_owner, owner)

    def test_controller_sequence_is_mandatory_and_typed(self):
        server = self.make_server(FakeClock())
        owner = object()
        packet = controller_frame(enabled=True)
        packet.pop("sequence")
        self.assertFalse(server._store_controller_observation(packet, owner))
        for invalid in (True, -1, 1.0, "1", None):
            malformed = controller_frame(enabled=True)
            malformed["sequence"] = invalid
            self.assertFalse(server._store_controller_observation(malformed, owner))

    def test_controller_sequence_namespace_resets_on_disconnect(self):
        server = self.make_server(FakeClock())
        owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=9), owner
        ))
        server._release_controller_input(owner, intentional=True)
        replacement = object()
        self.assertFalse(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), replacement
        ))
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=False, sequence=0), replacement
        ))

    def test_timed_out_owner_sequence_is_cleaned_on_final_close(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=9), owner
        ))
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        self.assertIsNone(server.get_fresh_observation())
        # Timeout clears ownership but deliberately keeps the watermark while
        # the socket remains live and must rearm.
        self.assertEqual(server._controller_sequences.get(owner), 9)
        self.assertFalse(server._release_controller_input(owner))
        self.assertNotIn(owner, server._controller_sequences)

    def test_non_owner_cannot_change_runtime_settings(self):
        server = self.make_server(FakeClock())
        owner, other = object(), object()
        server._store_controller_observation(controller_frame(enabled=True), owner)
        settings = {
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
        }
        self.assertFalse(server._accept_runtime_settings(settings, other))
        self.assertIsNone(server.last_runtime_settings)
        self.assertTrue(server._accept_runtime_settings(settings, owner))
        self.assertEqual(server.last_runtime_settings["workspace_scale"], "2:1 (Delicate)")

    def test_pre_owner_settings_are_staged_per_socket_until_claim(self):
        server = self.make_server(FakeClock())
        first, second = object(), object()
        first_settings = {
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
        }
        second_settings = dict(first_settings, workspace_scale="1:1 (Normal)")
        self.assertTrue(server._accept_runtime_settings(first_settings, first))
        self.assertTrue(server._accept_runtime_settings(second_settings, second))
        self.assertIsNone(server.last_runtime_settings)

        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=False, sequence=0), first
        ))
        self.assertEqual(server.last_runtime_settings["workspace_scale"], "2:1 (Delicate)")
        self.assertFalse(server._accept_runtime_settings(second_settings, second))

    def test_pending_settings_are_discarded_when_socket_closes(self):
        server = self.make_server(FakeClock())
        socket = object()
        settings = {
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
        }
        self.assertTrue(server._accept_runtime_settings(settings, socket))
        self.assertFalse(server._release_controller_input(socket, intentional=True))
        self.assertNotIn(socket, server._pending_runtime_settings)

    def test_removed_surgery_scale_is_rejected(self):
        server = self.make_server(FakeClock())
        settings = {
            "workspace_scale": "5:1 (Surgery)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
        }

        self.assertFalse(server._accept_runtime_settings(settings, object()))
        self.assertIsNone(server.last_runtime_settings)

    def test_checkpoint3_source_contracts_are_present(self):
        processor_source = (
            PROJECT_ROOT / "src" / "telerobot" / "controller" / "vr_processor.py"
        ).read_text(encoding="utf-8")
        cli_source = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
            encoding="utf-8"
        )
        config_source = (PROJECT_ROOT / "src" / "telerobot" / "config.py").read_text(
            encoding="utf-8"
        )
        server_source = (
            PROJECT_ROOT / "src" / "telerobot" / "server" / "websocket_server.py"
        ).read_text(encoding="utf-8")
        panel_source = (
            PROJECT_ROOT / "src" / "telerobot" / "web_ui" / "js" / "components"
            / "websocket-panel.js"
        ).read_text(encoding="utf-8")
        self.assertIn("raise_on_jump=False", processor_source)
        self.assertNotIn('mode.startswith("5:1")', cli_source)
        self.assertNotIn('"5:1"', config_source)
        self.assertNotIn('"5:1 (Surgery)"', server_source)
        self.assertIn("_pending_latch", processor_source)
        self.assertNotIn("5:1 (Surgery)", panel_source)


@unittest.skipUnless(Controller is not None, "LeRobot controller runtime unavailable")
class ControllerPacketValidationTests(unittest.TestCase):
    @staticmethod
    def packet(*, enabled=False, pos=(0.0, 0.0, 0.0), rot=(0.0, 0.0, 0.0, 1.0), joystick_x=0.0, trigger=0.5):
        return {
            "enabled": enabled,
            "pos": list(pos),
            "rot": list(rot),
            "joystickX": joystick_x,
            "trigger": trigger,
        }

    @staticmethod
    def single_controller():
        controller = object.__new__(SingleController)
        controller.arm_name = "right"
        controller.has_initial_position = True
        controller.robot = Mock()
        controller.robot.get_observation.return_value = {"joint": 0.0}
        controller.processor = Mock(return_value={"joint": 0.0})
        return controller

    @staticmethod
    def bi_controller():
        controller = object.__new__(BiController)
        controller.has_initial_position = True
        controller.robot = Mock()
        controller.robot.get_observation.return_value = {
            "left_joint": 0.0,
            "right_joint": 0.0,
        }
        controller.processors = {
            "left": Mock(return_value={"left_joint": 0.0}),
            "right": Mock(return_value={"right_joint": 0.0}),
        }
        return controller

    def test_single_rejects_none_missing_side_and_malformed_packets(self):
        controller = self.single_controller()
        malformed = (
            {"right": self.packet(pos=(0.0, 0.0))},
            {"right": self.packet(rot=(0.0, 0.0, 0.0, float("nan")))},
            {"right": self.packet(rot=(0.0, 0.0, 0.0, 0.0))},
            {"right": self.packet(rot=(1e-8, 0.0, 0.0, 0.0))},
            {"right": self.packet(pos=(0.0, 0.0, 0.0), joystick_x=True)},
            {"right": self.packet(pos=(10**1000, 0.0, 0.0))},
        )

        with patch.object(controller, "release_teleop_input") as release:
            self.assertIsNone(controller.process_vr_observation(None))
            self.assertIsNone(controller.process_vr_observation({"left": self.packet()}))
            for observation in malformed:
                with self.subTest(observation=observation):
                    self.assertIsNone(controller.process_vr_observation(observation))

        self.assertEqual(release.call_count, 2 + len(malformed))
        controller.processor.assert_not_called()
        controller.robot.send_action.assert_not_called()

    def test_single_rearms_after_invalid_packet_with_neutral_then_active(self):
        controller = self.single_controller()
        with patch.object(controller, "release_teleop_input") as release:
            self.assertIsNone(controller.process_vr_observation(None))
            neutral = controller.process_vr_observation(
                {"right": self.packet(enabled=False)}
            )
            active = controller.process_vr_observation(
                {"right": self.packet(enabled=True, pos=(0.1, 0.0, 0.0))}
            )

        self.assertIsNotNone(neutral)
        self.assertIsNotNone(active)
        release.assert_called_once_with()
        self.assertEqual(controller.processor.call_count, 2)
        self.assertEqual(controller.robot.send_action.call_count, 2)
        self.assertFalse(controller.has_initial_position)

    def test_bi_rejects_missing_side_before_sending_and_rearms(self):
        controller = self.bi_controller()
        with patch.object(controller, "release_teleop_input") as release:
            self.assertIsNone(
                controller.process_vr_observation({"right": self.packet()})
            )
            neutral = {
                "right": self.packet(enabled=False),
                "left": self.packet(enabled=False),
            }
            active = {
                "right": self.packet(enabled=True),
                "left": self.packet(enabled=True),
            }
            self.assertIsNotNone(controller.process_vr_observation(neutral))
            self.assertIsNotNone(controller.process_vr_observation(active))

        release.assert_called_once_with()
        self.assertEqual(controller.robot.send_action.call_count, 2)
        self.assertEqual(controller.processors["right"].call_count, 2)
        self.assertEqual(controller.processors["left"].call_count, 2)

    def test_legacy_bi_rejects_invalid_side_before_either_arm_sends(self):
        controller = self.bi_controller()
        controller.robot = SimpleNamespace(
            left_arm=Mock(), right_arm=Mock()
        )
        controller.robot.left_arm.get_observation.return_value = {"left_joint": 0.0}
        controller.robot.right_arm.get_observation.return_value = {"right_joint": 0.0}
        invalid_left = {"right": self.packet(), "left": None}

        with patch.object(controller, "release_teleop_input") as release:
            self.assertIsNone(controller.process_vr_observation(invalid_left))
            self.assertEqual(controller.processors["right"].call_count, 0)
            self.assertEqual(controller.processors["left"].call_count, 0)
            self.assertFalse(controller.robot.left_arm.send_action.called)
            self.assertFalse(controller.robot.right_arm.send_action.called)

        release.assert_called_once_with()
        self.assertFalse(controller.robot.left_arm.send_action.called)
        self.assertFalse(controller.robot.right_arm.send_action.called)


@unittest.skipUnless(MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable")
class MapperInputSafetyTests(unittest.TestCase):
    @staticmethod
    def action(*, enabled, pos=(0.0, 0.0, 0.0), joystick_x=0.0):
        return {
            "enabled": enabled,
            "pos": list(pos),
            "rot": [0.0, 0.0, 0.0, 1.0],
            "joystickX": joystick_x,
            "trigger": 0.5,
        }

    def test_reset_clears_pose_smoothing_and_wrist_roll_state(self):
        mapper = MapVRActionToRobotAction()
        mapper._enabled_prev = True
        mapper._pos_reference = (1.0, 2.0, 3.0)
        mapper._quat_reference = (0.0, 0.0, 0.0, 1.0)
        mapper._wrist_roll_offset = 0.75
        mapper._last_roll_time = 20.0
        mapper.action(self.action(enabled=True, joystick_x=0.8))

        mapper.reset_input_state()

        self.assertFalse(mapper._enabled_prev)
        self.assertIsNone(mapper._pos_reference)
        self.assertIsNone(mapper._quat_reference)
        self.assertEqual(mapper._wrist_roll_offset, 0.0)
        self.assertIsNone(mapper._last_roll_time)
        self.assertEqual(len(mapper._motion_smoother.filters), 6)

    def test_first_enabled_frame_after_reset_relatches_without_pose_jump(self):
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper.action(self.action(enabled=True, pos=(0.1, 0.2, 0.3)))
        moved = mapper.action(self.action(enabled=True, pos=(0.3, 0.4, 0.5)))
        self.assertNotEqual(
            (moved["target_x"], moved["target_y"], moved["target_z"]),
            (0.0, 0.0, 0.0),
        )

        mapper.reset_input_state()
        relatched = mapper.action(self.action(enabled=True, pos=(3.0, 4.0, 5.0)))

        self.assertEqual(
            (relatched["target_x"], relatched["target_y"], relatched["target_z"]),
            (0.0, 0.0, 0.0),
        )

    def test_reset_prevents_old_thumbstick_roll_from_accumulating(self):
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        with patch.object(vr_processor.time, "time", side_effect=(10.0, 10.1, 20.0)):
            mapper.action(self.action(enabled=True, joystick_x=1.0))
            mapper.action(self.action(enabled=True, joystick_x=1.0))
            mapper.reset_input_state()
            after_reset = mapper.action(self.action(enabled=True, joystick_x=0.0))

        self.assertEqual(after_reset["target_wz"], 0.0)


class _ControllerStateSocket:
    """Minimal async-iteration socket driving on_observation_received."""

    def __init__(self, messages, *, fail_send=False):
        self._messages = iter(messages)
        self.responses = []
        self.send_attempts = 0
        self.fail_send = fail_send
        self.remote_address = ("127.0.0.1", 12345)
        self.close_calls = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._messages)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    async def send(self, message):
        self.send_attempts += 1
        if self.fail_send:
            raise RuntimeError("closing socket refused send")
        self.responses.append(json.loads(message))

    async def close(self, **kwargs):
        self.close_calls.append(kwargs)


class ControllerStateSignalTests(unittest.IsolatedAsyncioTestCase):
    """Authoritative ownership signal: grant/revoke emits controller_state."""

    def make_server(self, clock=None):
        return WebSocketServer(use_ssl=False, monotonic_clock=clock or FakeClock())

    def controller_states(self, socket):
        return [
            message for message in socket.responses
            if isinstance(message, dict) and message.get("type") == "controller_state"
        ]

    async def test_ownership_grant_sends_owner_true_once_on_transition(self):
        server = self.make_server()
        first = controller_frame(enabled=False, sequence=101)
        second = controller_frame(enabled=False, sequence=102)
        socket = _ControllerStateSocket([json.dumps(first), json.dumps(second)])
        await server.on_observation_received(socket)
        grants = [m for m in self.controller_states(socket) if m.get("owner") is True]
        self.assertEqual(len(grants), 1,
                         "only the ownership TRANSITION sends owner:true")
        self.assertIs(server._observation_owner, None,
                      "socket close at end of stream releases ownership")

    async def test_disconnect_marker_releases_with_owner_false(self):
        server = self.make_server()
        frame = controller_frame(enabled=False, sequence=201)
        socket = _ControllerStateSocket([
            json.dumps(frame),
            json.dumps({"type": "disconnect"}),
        ])
        await server.on_observation_received(socket)
        states = self.controller_states(socket)
        self.assertIn({"type": "controller_state", "owner": True}, states)
        self.assertIn({"type": "controller_state", "owner": False}, states)
        self.assertLess(states.index({"type": "controller_state", "owner": True}),
                        states.index({"type": "controller_state", "owner": False}))

    async def test_release_send_failure_is_best_effort(self):
        server = self.make_server()
        frame = controller_frame(enabled=False, sequence=301)
        socket = _ControllerStateSocket([json.dumps(frame)], fail_send=True)
        await server.on_observation_received(socket)
        self.assertGreaterEqual(socket.send_attempts, 1,
                                "the grant signal was attempted even though it raised")
        self.assertIsNone(server._observation_owner)


if __name__ == "__main__":
    unittest.main()

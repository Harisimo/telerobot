"""B5: stale action pulses must never execute across a continuity-loss rearm.

Server-authoritative state machine (see src/telerobot/server/websocket_server.py):
- any path that sets require_rearm=True arms stale-action suppression;
- while armed, every STORED owned frame has its action forced to 'none'
  (copied at store time; teleop payload otherwise unchanged);
- suppression clears only when a stored owned frame carries action
  none/absent; afterwards only a genuinely NEW pulse can fire.

Stdlib only; mirrors tests/test_controller_input_safety.py harness
(WebSocketServer(use_ssl=False, monotonic_clock=FakeClock())).
"""
import contextlib
import io
import logging
import sys
import unittest
from importlib import import_module
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

websocket_server = import_module("telerobot.server.websocket_server")
WebSocketServer = websocket_server.WebSocketServer
CONTROLLER_INPUT_TIMEOUT_SECONDS = (
    websocket_server.CONTROLLER_INPUT_TIMEOUT_SECONDS
)
JOINT_ORDER = websocket_server.JOINT_ORDER
create_reset_signature = websocket_server.create_reset_signature

RESET_INDUCING_ACTIONS = {
    "reset",
    "stop_episode",
    "start_episode",
    "discard_episode",
    "save_dataset",
}


class FakeClock:
    def __init__(self, value=10.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def controller_frame(
    *, enabled=False, joystick_x=0.0, trigger=0.5, sequence=0, action="none"
):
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


def loss_then_rearm_server(clock=None):
    """Build a server that suffered continuity loss while a pulse was live."""
    clock = clock or FakeClock()
    server = WebSocketServer(use_ssl=False, monotonic_clock=clock)
    owner = object()
    assert server._store_controller_observation(
        controller_frame(enabled=True, sequence=0, action="reset"), owner
    )
    clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
    assert server.get_fresh_observation() is None
    server.consume_input_loss_transition()
    return server, clock


class B5RearmActionSafetyTests(unittest.TestCase):
    def make_server(self, clock=None):
        return WebSocketServer(use_ssl=False, monotonic_clock=clock or FakeClock())

    def test_baseline_fresh_session_reset_passes_through(self):
        server = self.make_server()
        owner = object()
        frame = controller_frame(enabled=True, sequence=0, action="reset")
        self.assertTrue(server._store_controller_observation(frame, owner))
        fresh = server.get_fresh_observation()
        self.assertIsNotNone(fresh)
        self.assertEqual(fresh.get("action"), "reset")
        self.assertFalse(server._stale_action_suppressed)

    def test_loss_while_pulse_active_arms_suppression(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        server._store_controller_observation(
            controller_frame(enabled=True, sequence=0, action="reset"), owner
        )
        self.assertFalse(server._stale_action_suppressed)
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        self.assertIsNone(server.get_fresh_observation())
        self.assertTrue(server._teleop_rearm_required)
        self.assertTrue(server._stale_action_suppressed)
        self.assertTrue(server.consume_input_loss_transition())
        self.assertFalse(server.consume_input_loss_transition())

    def test_rearm_neutral_with_stale_reset_is_stripped(self):
        server, _clock = loss_then_rearm_server()
        self.assertTrue(server._stale_action_suppressed)
        reconnect = object()
        stale = controller_frame(enabled=False, sequence=0, action="reset")
        stale_copy = dict(stale)
        self.assertTrue(server._store_controller_observation(stale, reconnect))
        # The caller's dict must not be mutated in place.
        self.assertEqual(stale, stale_copy)
        fresh = server.get_fresh_observation()
        self.assertIsNotNone(fresh)
        self.assertEqual(fresh.get("action"), "none")
        # No reset-inducing action ever reaches the consumer on this frame.
        self.assertNotIn(fresh.get("action"), RESET_INDUCING_ACTIONS)
        # Suppression stays armed: the stripped frame does not clear it.
        self.assertTrue(server._stale_action_suppressed)
        self.assertEqual(server._stale_actions_suppressed_count, 1)

    def test_post_rearm_stale_pulses_keep_being_stripped(self):
        server, _clock = loss_then_rearm_server()
        reconnect = object()
        server._store_controller_observation(
            controller_frame(enabled=False, sequence=0, action="reset"), reconnect
        )
        for seq in (1, 2, 3):
            self.assertTrue(
                server._store_controller_observation(
                    controller_frame(enabled=False, sequence=seq, action="reset"),
                    reconnect,
                )
            )
            fresh = server.get_fresh_observation()
            self.assertIsNotNone(fresh)
            self.assertEqual(fresh.get("action"), "none")
            # Each consumer read sees the same stored frame; advance the
            # consumed marker so the next stored frame is returned fresh.
        self.assertTrue(server._stale_action_suppressed)
        self.assertEqual(server._stale_actions_suppressed_count, 4)

    def test_action_free_frame_clears_then_new_reset_passes_once(self):
        server, _clock = loss_then_rearm_server()
        reconnect = object()
        server._store_controller_observation(
            controller_frame(enabled=False, sequence=0, action="reset"), reconnect
        )
        server.get_fresh_observation()
        # An action-free owned frame clears suppression...
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=1, action="none"), reconnect
            )
        )
        clear_frame = server.get_fresh_observation()
        self.assertEqual(clear_frame.get("action"), "none")
        self.assertFalse(server._stale_action_suppressed)
        # ...and an absent action key clears it too (covered below on a
        # second epoch), while a genuinely NEW pulse then passes intact.
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=2, action="reset"), reconnect
            )
        )
        fresh = server.get_fresh_observation()
        self.assertEqual(fresh.get("action"), "reset")
        # One stored frame per pulse: duplicate/stale sequences still rejected.
        self.assertFalse(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=2, action="reset"), reconnect
            )
        )
        self.assertFalse(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=1, action="reset"), reconnect
            )
        )

    def test_absent_action_key_clears_suppression(self):
        server, _clock = loss_then_rearm_server()
        reconnect = object()
        server._store_controller_observation(
            controller_frame(enabled=False, sequence=0, action="reset"), reconnect
        )
        server.get_fresh_observation()
        no_action = controller_frame(enabled=False, sequence=1, action="none")
        del no_action["action"]
        self.assertTrue(server._store_controller_observation(no_action, reconnect))
        self.assertFalse(server._stale_action_suppressed)
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=2, action="reset"), reconnect
            )
        )
        self.assertEqual(server.get_fresh_observation().get("action"), "reset")

    def test_enabled_teleop_frame_resumes_with_action_none(self):
        server, _clock = loss_then_rearm_server()
        reconnect = object()
        server._store_controller_observation(
            controller_frame(enabled=False, sequence=0, action="reset"), reconnect
        )
        server.get_fresh_observation()
        teleop = controller_frame(enabled=True, sequence=1, action="none")
        self.assertTrue(server._store_controller_observation(teleop, reconnect))
        fresh = server.get_fresh_observation()
        self.assertIsNotNone(fresh)
        self.assertEqual(fresh.get("action"), "none")
        self.assertTrue(fresh["left"]["enabled"])
        self.assertTrue(fresh["right"]["enabled"])
        # The action-free teleop frame cleared suppression for later pulses.
        self.assertFalse(server._stale_action_suppressed)

    def test_dataset_actions_stripped_on_rearm_neutral(self):
        for action in (
            "stop_episode",
            "start_episode",
            "discard_episode",
            "save_dataset",
        ):
            with self.subTest(action=action):
                server, _clock = loss_then_rearm_server()
                reconnect = object()
                self.assertTrue(
                    server._store_controller_observation(
                        controller_frame(enabled=False, sequence=0, action=action),
                        reconnect,
                    )
                )
                fresh = server.get_fresh_observation()
                self.assertIsNotNone(fresh)
                self.assertEqual(fresh.get("action"), "none")
                self.assertNotIn(fresh.get("action"), RESET_INDUCING_ACTIONS)

    def test_ownership_change_rearm_strips_stale_reset(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner_a = object()
        server._store_controller_observation(
            controller_frame(enabled=True, sequence=0, action="none"), owner_a
        )
        self.assertTrue(server._release_controller_input(owner_a))
        self.assertTrue(server._stale_action_suppressed)
        owner_b = object()
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=0, action="reset"), owner_b
            )
        )
        fresh = server.get_fresh_observation()
        self.assertEqual(fresh.get("action"), "none")
        self.assertIs(server._observation_owner, owner_b)

    def test_intentional_disconnect_rearm_strips_without_loss(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner_a = object()
        server._store_controller_observation(
            controller_frame(enabled=True, sequence=0, action="reset"), owner_a
        )
        self.assertTrue(server._release_controller_input(owner_a, intentional=True))
        self.assertFalse(server.consume_input_loss_transition())
        self.assertTrue(server._stale_action_suppressed)
        owner_b = object()
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=0, action="reset"), owner_b
            )
        )
        self.assertEqual(server.get_fresh_observation().get("action"), "none")
        self.assertFalse(server.consume_input_loss_transition())

    def test_ar_session_loss_server_half_strips_rearm_pulse(self):
        # Server half of an AR session loss/re-entry: the closing socket is
        # released intentionally (type 'disconnect' marker path), the fresh
        # socket rearms with a neutral handshake that may still carry the
        # pre-loss pulse.
        clock = FakeClock()
        server = self.make_server(clock)
        ar_socket = object()
        server._store_controller_observation(
            controller_frame(enabled=True, sequence=5, action="reset"), ar_socket
        )
        self.assertTrue(server._release_controller_input(ar_socket, intentional=True))
        reentry = object()
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=0, action="stop_episode"),
                reentry,
            )
        )
        fresh = server.get_fresh_observation()
        self.assertEqual(fresh.get("action"), "none")
        self.assertNotIn(fresh.get("action"), RESET_INDUCING_ACTIONS)

    def test_observability_lines_for_loss_rearm_suppression(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        server._store_controller_observation(
            controller_frame(enabled=True, sequence=7, action="reset"), owner
        )
        buf = io.StringIO()
        # Successful re-arm/action-clear diagnostics are opt-in DEBUG logs;
        # lifecycle loss remains a normal stdout warning.
        with contextlib.redirect_stdout(buf), self.assertLogs(
            "telerobot.cli", level=logging.DEBUG
        ) as debug_logs:
            clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
            self.assertIsNone(server.get_fresh_observation())
            reconnect = object()
            self.assertTrue(
                server._store_controller_observation(
                    controller_frame(enabled=False, sequence=0, action="reset"),
                    reconnect,
                )
            )
            server.get_fresh_observation()
            self.assertTrue(
                server._store_controller_observation(
                    controller_frame(enabled=False, sequence=1, action="none"),
                    reconnect,
                )
            )
            server.get_fresh_observation()
        normal_out = buf.getvalue()
        self.assertNotIn("rearm.gate decision=neutral_accepted", normal_out)
        self.assertNotIn("rearm.gate decision=action_clear", normal_out)
        self.assertIn("rearm.gate decision=stale_action_suppressed", normal_out)
        out = normal_out + "\n".join(debug_logs.output)
        self.assertIn("input_loss.transition", out)
        self.assertIn("cause=fresh_frame_timeout", out)
        self.assertIn("last_sequence=7", out)
        self.assertIn("rearm.gate decision=neutral_accepted", out)
        self.assertIn("rearm.gate decision=stale_action_suppressed", out)
        self.assertIn("action=reset", out)
        self.assertIn("rearm.gate decision=action_clear", out)
        self.assertIn("fresh_actions_enabled=true", out)

    def test_non_neutral_rejection_logged_once_per_generation(self):
        server, _clock = loss_then_rearm_server()
        generation = server._controller_rearm_generation
        intruder = object()
        with self.assertLogs("telerobot.cli", level=logging.DEBUG) as debug_logs:
            for seq in (0, 1, 2):
                self.assertFalse(
                    server._store_controller_observation(
                        controller_frame(enabled=True, sequence=seq, action="none"),
                        intruder,
                    )
                )
        out = "\n".join(debug_logs.output)
        self.assertEqual(
            out.count("rearm.gate decision=rejected_non_neutral"), 1
        )
        self.assertIn(f"generation={generation}", out)

    def test_calibration_suspension_requires_current_owner(self):
        server = self.make_server()
        owner = object()
        intruder = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), owner
        ))
        rejected = server._set_calibration_suspension(intruder, True)
        self.assertFalse(rejected["accepted"])
        self.assertIs(server._observation_owner, owner)
        self.assertNotIn(intruder, server._calibration_suspension_sockets)

    def test_calibration_timeout_is_quiet_but_still_rearms(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), owner
        ))
        self.assertTrue(server._set_calibration_suspension(owner, True)["accepted"])
        # The one explicit neutral release frame is safe and reclaims the
        # owner under the ordinary B5 re-arm gate.
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=False, sequence=1), owner
        ))
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        self.assertIsNone(server.get_fresh_observation())
        self.assertFalse(server.consume_input_loss_transition())
        self.assertTrue(server._teleop_rearm_required)
        self.assertTrue(server._stale_action_suppressed)

    def test_unexpected_release_during_suspension_is_still_a_loss(self):
        server = self.make_server()
        owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), owner
        ))
        self.assertTrue(server._set_calibration_suspension(owner, True)["accepted"])
        self.assertFalse(server._release_controller_input(owner, intentional=False))
        self.assertTrue(server.consume_input_loss_transition())

    def test_timeout_race_is_quiet_only_for_validated_suspension_owner(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        intruder = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), owner
        ))
        # A stale/non-owner lifecycle message cannot mark the owner as
        # intentionally suspended.
        self.assertFalse(server._set_calibration_suspension(intruder, True)["accepted"])
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        self.assertIsNone(server.get_fresh_observation())
        self.assertTrue(server.consume_input_loss_transition())

    def test_suspended_old_owner_cannot_authorize_after_new_rearm_owner(self):
        server = self.make_server()
        old_owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), old_owner
        ))
        self.assertTrue(server._set_calibration_suspension(old_owner, True)["accepted"])
        new_owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=False, sequence=0), new_owner
        ))
        self.assertIs(server._observation_owner, new_owner)
        self.assertFalse(server._calibration_owner_allowed(old_owner))
        self.assertFalse(server._solve_wrist_pivot_request({"hand": "right"}, old_owner)["valid"])
        self.assertFalse(server._save_wrist_pivot_request({"hand": "right"}, old_owner)["valid"])
        self.assertFalse(server._clear_wrist_pivot_request({"hand": "right"}, old_owner)["valid"])

    def test_runtime_settings_requires_current_owner(self):
        server = self.make_server()
        owner = object()
        intruder = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), owner
        ))
        packet = {
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
        }
        self.assertFalse(server._accept_runtime_settings(dict(packet), intruder))
        self.assertIs(server._observation_owner, owner)
        self.assertTrue(server._accept_runtime_settings(dict(packet), owner))

    def test_input_timeout_is_quiet_but_still_rearms(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), owner
        ))
        # The one explicit neutral release frame is safe and reclaims the
        # owner under the ordinary B5 re-arm gate.
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=False, sequence=1), owner
        ))
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        self.assertIsNone(server.get_fresh_observation())
        self.assertTrue(server.consume_input_loss_transition())
        self.assertTrue(server._teleop_rearm_required)
        self.assertTrue(server._stale_action_suppressed)

    def test_unexpected_release_is_still_a_loss(self):
        server = self.make_server()
        owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), owner
        ))
        self.assertTrue(server._release_controller_input(owner, intentional=False))
        self.assertTrue(server.consume_input_loss_transition())
        self.assertTrue(server._teleop_rearm_required)

    def test_stale_non_owner_frame_after_timeout_is_a_loss(self):
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        intruder = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), owner
        ))
        # A stale/non-owner frame cannot take over the live owner.
        self.assertFalse(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), intruder
        ))
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        self.assertIsNone(server.get_fresh_observation())
        self.assertTrue(server.consume_input_loss_transition())

    def test_old_owner_cannot_authorize_after_new_rearm_owner(self):
        clock = FakeClock()
        server = self.make_server(clock)
        old_owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=True, sequence=0), old_owner
        ))
        # The old owner times out; a fresh client re-arms with a neutral
        # frame and becomes the live owner.
        clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS)
        new_owner = object()
        self.assertTrue(server._store_controller_observation(
            controller_frame(enabled=False, sequence=0), new_owner
        ))
        self.assertIs(server._observation_owner, new_owner)
        # The previous owner can no longer alter live runtime settings.
        packet = {
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
        }
        self.assertFalse(server._accept_runtime_settings(dict(packet), old_owner))
        self.assertTrue(server._accept_runtime_settings(dict(packet), new_owner))

    def test_d6_repeated_connect_disconnect_cycles_rearm_each_time(self):
        # D6: suppression re-arms on every connect/disconnect cycle and the
        # rearm generation is monotonic; a stale pulse on every rearm is
        # stripped until the final action-free clear.
        clock = FakeClock()
        server = self.make_server(clock)
        owner = object()
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=True, sequence=0, action="none"), owner
            )
        )
        generations = []
        for _ in range(3):
            generation_before = server._controller_rearm_generation
            self.assertTrue(server._release_controller_input(owner))
            self.assertTrue(server._stale_action_suppressed)
            self.assertGreater(
                server._controller_rearm_generation, generation_before
            )
            generations.append(server._controller_rearm_generation)
            owner = object()
            self.assertTrue(
                server._store_controller_observation(
                    controller_frame(enabled=False, sequence=0, action="reset"),
                    owner,
                )
            )
            fresh = server.get_fresh_observation()
            self.assertIsNotNone(fresh)
            self.assertEqual(fresh.get("action"), "none")
            self.assertNotIn(fresh.get("action"), RESET_INDUCING_ACTIONS)
            # The stripped rearm frame must not clear the gate.
            self.assertTrue(server._stale_action_suppressed)
        self.assertEqual(generations, sorted(generations))
        self.assertEqual(len(set(generations)), 3)
        self.assertEqual(server._stale_actions_suppressed_count, 3)
        # Final action-free frame clears suppression for good.
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=1, action="none"), owner
            )
        )
        self.assertEqual(server.get_fresh_observation().get("action"), "none")
        self.assertFalse(server._stale_action_suppressed)

    def test_d12_ownership_granted_then_immediately_lost_again(self):
        # D12: grant -> release -> re-grant by another socket. The old
        # owner's action stays stripped until an action-free frame arrives.
        clock = FakeClock()
        server = self.make_server(clock)
        owner_a = object()
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=True, sequence=0, action="none"), owner_a
            )
        )
        self.assertTrue(server._release_controller_input(owner_a))
        self.assertTrue(server._stale_action_suppressed)
        owner_b = object()
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=0, action="reset"), owner_b
            )
        )
        fresh = server.get_fresh_observation()
        self.assertEqual(fresh.get("action"), "none")
        self.assertIs(server._observation_owner, owner_b)
        self.assertTrue(server._stale_action_suppressed)
        # The displaced socket can no longer store frames.
        self.assertFalse(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=0, action="none"), owner_a
            )
        )
        # A repeated stale pulse from the new owner is still stripped.
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=1, action="reset"), owner_b
            )
        )
        self.assertEqual(server.get_fresh_observation().get("action"), "none")
        self.assertTrue(server._stale_action_suppressed)
        # Only an action-free frame re-enables fresh pulses.
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=2, action="none"), owner_b
            )
        )
        self.assertFalse(server._stale_action_suppressed)
        self.assertTrue(
            server._store_controller_observation(
                controller_frame(enabled=False, sequence=3, action="reset"), owner_b
            )
        )
        self.assertEqual(server.get_fresh_observation().get("action"), "reset")

    def test_server_execute_reset_emits_requested_before_callback(self):
        # Condition 1: the signed server path emits
        # reset.requested trigger=server_execute_reset after all gate checks
        # pass and before the reset callback fires. Routine success is a
        # DEBUG-only emission (normal INFO logs and stdout stay quiet);
        # reset BEHAVIOR (reset_completed + callback side effect + ordering)
        # is asserted directly. Direct _execute_reset_request call with a
        # minimal valid signed payload (same fixture style as
        # tests/test_websocket_action_safety.py).
        action_secret = "a" * 64
        current = [0.0] * 6
        target = [1.0] * 6

        class OrderRobot:
            def get_observation(self):
                return dict(zip(JOINT_ORDER, current))

        server = WebSocketServer(
            use_ssl=False, robot=OrderRobot(), action_secret=action_secret
        )

        events = []

        class OrderHandler(logging.Handler):
            def emit(self, record):
                try:
                    message = record.getMessage()
                except Exception:
                    message = ""
                events.append(("log", record.levelno, message))

        def reset_callback():
            events.append(("callback",))
            print("reset.callback side_effect", flush=True)

        server.configure_reset(
            reset_callback, lambda: dict(zip(JOINT_ORDER, target))
        )
        server._clock = lambda: 1000.0
        request_id = "a" * 32
        request = {
            "type": "execute_reset",
            "request_id": request_id,
            "issued_at": 1000.0,
            "prepared_state": list(current),
            "target_state": list(target),
        }
        request["signature"] = create_reset_signature(
            action_secret, request_id, 1000.0, list(current), list(target)
        )
        reset_logger = websocket_server.get_logger()
        handler = OrderHandler()
        previous_level = reset_logger.level
        reset_logger.addHandler(handler)
        reset_logger.setLevel(logging.DEBUG)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                response = server._execute_reset_request(request)
            out = buf.getvalue()
        finally:
            reset_logger.removeHandler(handler)
            reset_logger.setLevel(previous_level)
        self.assertEqual(response.get("type"), "reset_completed")
        # Reset behavior happened: the callback side effect fired.
        self.assertIn(("callback",), events)
        self.assertIn("reset.callback side_effect", out)
        # The routine emission exists exactly once, at DEBUG, before callback.
        requested = [
            entry
            for entry in events
            if entry[0] == "log"
            and "reset.requested trigger=server_execute_reset" in entry[2]
        ]
        self.assertEqual(len(requested), 1)
        _, levelno, message = requested[0]
        self.assertEqual(levelno, logging.DEBUG)
        self.assertIn(
            "reset.requested trigger=server_execute_reset "
            f"request_id={request_id} recording=False",
            message,
        )
        self.assertLess(
            events.index(requested[0]),
            events.index(("callback",)),
        )
        # Routine success is never INFO-visible nor stdout-visible.
        noisy = [
            entry
            for entry in events
            if entry[0] == "log"
            and entry[1] >= logging.INFO
            and "reset.requested" in entry[2]
        ]
        self.assertEqual(noisy, [])
        self.assertNotIn("reset.requested", out)


if __name__ == "__main__":
    unittest.main()

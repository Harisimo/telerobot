import json
import sys
import threading
import unittest
from importlib import import_module
from unittest import mock
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

websocket_server = import_module("telerobot.server.websocket_server")
WebSocketServer = websocket_server.WebSocketServer
JOINT_ORDER = websocket_server.JOINT_ORDER
POLICY_SESSION_TIMEOUT_SECONDS = websocket_server.POLICY_SESSION_TIMEOUT_SECONDS
create_reset_signature = websocket_server.create_reset_signature
create_dataset_pose_signature = websocket_server.create_dataset_pose_signature
create_policy_signature = websocket_server.create_policy_signature

ACTION_SECRET = "a" * 64










def signed_reset_request(
    request_id="7" * 32,
    issued_at=1000.0,
    prepared_state=None,
    target_state=None,
):
    prepared_state = [0.0] * 6 if prepared_state is None else prepared_state
    target_state = [1.0] * 6 if target_state is None else target_state
    request = {
        "type": "execute_reset",
        "request_id": request_id,
        "issued_at": issued_at,
        "prepared_state": prepared_state,
        "target_state": target_state,
    }
    request["signature"] = create_reset_signature(
        ACTION_SECRET,
        request_id,
        issued_at,
        prepared_state,
        target_state,
    )
    return request


def signed_dataset_pose_request(
    request_id="8" * 32,
    issued_at=1000.0,
    prepared_state=None,
    target_state=None,
    dataset_digest="b" * 64,
):
    prepared_state = [0.0] * 6 if prepared_state is None else prepared_state
    target_state = [1.0] * 6 if target_state is None else target_state
    request = {
        "type": "execute_dataset_pose",
        "request_id": request_id,
        "issued_at": issued_at,
        "prepared_state": prepared_state,
        "target_state": target_state,
        "dataset_digest": dataset_digest,
    }
    request["signature"] = create_dataset_pose_signature(
        ACTION_SECRET,
        request_id,
        issued_at,
        prepared_state,
        target_state,
        dataset_digest,
    )
    return request


def signed_policy_message(payload):
    return {
        **payload,
        "signature": create_policy_signature(ACTION_SECRET, payload),
    }


class FakeRobot:
    def __init__(self, observation=None, send_error=False):
        self.actions = []
        self.observation_reads = 0
        self.observation = observation or {"gripper.pos": 1.25}
        self.send_error = send_error

    def send_action(self, action):
        self.actions.append(action)
        if self.send_error:
            raise RuntimeError("simulated unknown motor result")

    def get_observation(self):
        self.observation_reads += 1
        return self.observation


class FakeWebSocket:
    def __init__(self, messages):
        self._messages = iter(messages)
        self.responses = []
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
        self.responses.append(json.loads(message))

    async def close(self, **kwargs):
        self.close_calls.append(kwargs)


class FakeClock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class RecvWebSocket:
    def __init__(self):
        self.remote_address = ("127.0.0.1", 12345)
        self.responses = []

    async def recv(self):
        raise AssertionError("expired policy session should not wait for another message")

    async def send(self, message):
        self.responses.append(json.loads(message))


class WebSocketActionSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_policy_rejection_prompts_monotonic_neutral_rearm(self):
        """A live WebXR client can rearm after policy stop without seq reset."""
        server = WebSocketServer(use_ssl=False, action_secret=ACTION_SECRET)
        policy_socket = object()
        browser_socket = object()
        server._active_policy_session = {"owner": policy_socket}
        server._teleop_rearm_required = True
        server._controller_rearm_generation = 1

        first = {
            "sequence": 0,
            "left": {
                "enabled": False, "pos": [0, 0, 0], "rot": [0, 0, 0, 1],
                "joystickX": 0.0, "trigger": 0.5,
            },
            "right": {
                "enabled": False, "pos": [0, 0, 0], "rot": [0, 0, 0, 1],
                "joystickX": 0.0, "trigger": 0.5,
            },
        }
        second = json.loads(json.dumps(first))
        second["sequence"] = 1
        # Policy owns the motor arbitration; even a neutral-looking WebXR
        # frame cannot reclaim teleop while policy is active.
        self.assertFalse(server._store_controller_observation(first, browser_socket))
        self.assertTrue(server._controller_rearm_notice_needed(browser_socket))

        # Model the policy stop and the browser's response to the one-shot
        # notice. The browser preserves its current sequence namespace.
        with server._robot_action_lock:
            server._active_policy_session = None
            with server._observation_lock:
                server._clear_controller_input_locked(
                    require_rearm=True, notify_loss=False
                )
        self.assertTrue(server._store_controller_observation(second, browser_socket))
        self.assertIs(server._observation_owner, browser_socket)
        self.assertEqual(server.last_observation["sequence"], 1)

    async def test_disconnect_closes_server_releases_policy_and_joins_thread(self):
        server = WebSocketServer(use_ssl=False, action_secret=ACTION_SECRET)
        websocket = object()
        server._active_policy_session = {
            "session_id": "a" * 32,
            "owner": websocket,
            "next_sequence": 0,
            "started_at": 0.0,
            "last_activity": 0.0,
        }

        stopped = threading.Event()

        class FakeServer:
            def __init__(self):
                self.close_calls = 0

            def close(self):
                self.close_calls += 1
                stopped.set()

        class FakeLoop:
            def is_running(self):
                return True

            def call_soon_threadsafe(self, callback):
                callback()

        fake_server = FakeServer()
        fake_loop = FakeLoop()
        thread = threading.Thread(target=stopped.wait)
        thread.start()
        server._server = fake_server
        server._loop = fake_loop
        server._thread = thread
        server.connected = True

        with mock.patch("builtins.print"):
            await server.disconnect(timeout=1)

        self.assertEqual(fake_server.close_calls, 1)
        self.assertFalse(server.is_policy_active())
        self.assertFalse(server.connected)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(server._thread)

    async def test_connect_reports_background_startup_failure_instead_of_waiting_forever(self):
        server = WebSocketServer(use_ssl=False)

        def fail_startup():
            server._startup_error = RuntimeError("bind failed")
            server._ready_event.set()

        server._run_server_thread = fail_startup

        with mock.patch("builtins.print"), self.assertRaisesRegex(
            RuntimeError, "failed to start"
        ):
            server.connect()

    async def test_policy_session_dispatches_native_action_and_stops(self):
        action = {
            key: float(index + 1) for index, key in enumerate(JOINT_ORDER)
        }
        start = signed_policy_message(
            {
                "type": "start_policy",
                "session_id": "a" * 32,
                "issued_at": 1000.0,
            }
        )
        command = signed_policy_message(
            {
                "type": "policy_action",
                "session_id": "a" * 32,
                "sequence": 0,
                "action": action,
            }
        )
        stop = signed_policy_message(
            {
                "type": "stop_policy",
                "session_id": "a" * 32,
                "sequence": 1,
            }
        )
        robot = FakeRobot(dict(zip(JOINT_ORDER, [0.0] * 6)))
        websocket = FakeWebSocket(
            [json.dumps(start), json.dumps(command), json.dumps(stop)]
        )
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [action])
        self.assertEqual(
            [response["type"] for response in websocket.responses],
            ["policy_started", "policy_action_sent", "policy_stopped"],
        )
        self.assertFalse(server.is_policy_active())

    async def test_policy_requires_signature_and_is_blocked_while_recording(self):
        unsigned = {
            "type": "start_policy",
            "session_id": "b" * 32,
            "issued_at": 1000.0,
            "signature": "invalid",
        }
        recording = signed_policy_message(
            {
                "type": "start_policy",
                "session_id": "c" * 32,
                "issued_at": 1000.0,
            }
        )
        robot = FakeRobot(dict(zip(JOINT_ORDER, [0.0] * 6)))
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0
        server.set_dataset_state(configured=True, recording=True, finalized=False)
        websocket = FakeWebSocket([json.dumps(unsigned), json.dumps(recording)])

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(
            websocket.responses[0]["code"], "policy_start_unauthorized"
        )
        self.assertEqual(
            websocket.responses[1]["code"], "policy_blocked_while_recording"
        )

    async def test_policy_sequence_or_shape_failure_stops_without_dispatch(self):
        start = signed_policy_message(
            {
                "type": "start_policy",
                "session_id": "d" * 32,
                "issued_at": 1000.0,
            }
        )
        invalid = signed_policy_message(
            {
                "type": "policy_action",
                "session_id": "d" * 32,
                "sequence": 1,
                "action": {"gripper.pos": 1.0},
            }
        )
        robot = FakeRobot(dict(zip(JOINT_ORDER, [0.0] * 6)))
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0
        websocket = FakeWebSocket([json.dumps(start), json.dumps(invalid)])

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(websocket.responses[1]["code"], "invalid_policy_action")
        self.assertFalse(server.is_policy_active())

    async def test_policy_inactivity_timeout_releases_ownership_and_rejects_late_action(self):
        clock = FakeClock(10.0)
        robot = FakeRobot(dict(zip(JOINT_ORDER, [0.0] * 6)))
        websocket = object()
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET,
            monotonic_clock=clock,
        )
        server._clock = lambda: 1000.0
        start = signed_policy_message(
            {"type": "start_policy", "session_id": "e" * 32, "issued_at": 1000.0}
        )
        self.assertEqual(server._start_policy_session(start, websocket)["type"], "policy_started")
        clock.advance(POLICY_SESSION_TIMEOUT_SECONDS)
        action = signed_policy_message(
            {
                "type": "policy_action", "session_id": "e" * 32,
                "sequence": 0,
                "action": dict(zip(JOINT_ORDER, [1.0] * 6)),
            }
        )
        response = server._execute_policy_action(action, websocket)
        self.assertEqual(response["code"], "policy_session_timeout")
        self.assertFalse(server.is_policy_active())
        self.assertEqual(robot.actions, [])

    async def test_recording_transition_stops_policy_without_a_motor_command(self):
        clock = FakeClock(10.0)
        robot = FakeRobot(dict(zip(JOINT_ORDER, [0.0] * 6)))
        websocket = object()
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET,
            monotonic_clock=clock,
        )
        server._clock = lambda: 1000.0
        start = signed_policy_message(
            {"type": "start_policy", "session_id": "f" * 32, "issued_at": 1000.0}
        )
        self.assertEqual(server._start_policy_session(start, websocket)["type"], "policy_started")
        server.set_dataset_state(configured=True, recording=True, finalized=False)
        self.assertFalse(server.is_policy_active())
        self.assertEqual(robot.actions, [])

    async def test_connected_silent_policy_socket_is_expired_by_receive_timeout(self):
        clock = FakeClock(10.0 + POLICY_SESSION_TIMEOUT_SECONDS)
        websocket = RecvWebSocket()
        server = WebSocketServer(use_ssl=False, monotonic_clock=clock)
        server._active_policy_session = {
            "session_id": "1" * 32, "owner": websocket, "next_sequence": 0,
            "started_at": 10.0, "last_activity": 10.0,
        }
        messages = [message async for message in server._policy_messages(websocket)]
        self.assertEqual(messages, [])
        self.assertEqual(websocket.responses[0]["code"], "policy_session_timeout")
        self.assertFalse(server.is_policy_active())

    async def test_dataset_pose_is_signed_single_use_and_verified(self):
        prepared = [0.0] * 6
        target = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
        robot = FakeRobot(dict(zip(JOINT_ORDER, prepared)))
        callback_targets = []

        def move_callback(action):
            callback_targets.append(action)
            robot.observation = action

        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server.configure_dataset_pose(move_callback)
        server._clock = lambda: 1000.0
        request = signed_dataset_pose_request(
            prepared_state=prepared, target_state=target
        )
        websocket = FakeWebSocket([json.dumps(request), json.dumps(request)])

        await server.on_observation_received(websocket)

        self.assertEqual(len(callback_targets), 1)
        self.assertEqual(set(callback_targets[0]), set(JOINT_ORDER))
        self.assertEqual(websocket.responses[0]["type"], "dataset_pose_completed")
        self.assertEqual(websocket.responses[1]["code"], "dataset_pose_request_replayed")

    async def test_dataset_pose_tampering_and_recording_are_blocked(self):
        prepared = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, prepared)))
        callbacks = []
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server.configure_dataset_pose(lambda target: callbacks.append(target))
        server._clock = lambda: 1000.0
        tampered = signed_dataset_pose_request(prepared_state=prepared)
        tampered["target_state"][0] = 10.0
        server.set_dataset_state(configured=True, recording=True, finalized=False)
        recording = signed_dataset_pose_request(
            request_id="9" * 32, prepared_state=prepared
        )
        websocket = FakeWebSocket([json.dumps(tampered), json.dumps(recording)])

        await server.on_observation_received(websocket)

        self.assertEqual(callbacks, [])
        self.assertEqual(
            websocket.responses[0]["code"], "dataset_pose_authorization_failed"
        )
        self.assertEqual(
            websocket.responses[1]["code"], "dataset_pose_blocked_while_recording"
        )

    async def test_dataset_state_reports_authoritative_backend_values(self):
        server = WebSocketServer(use_ssl=False)
        server.set_dataset_state(
            configured=True,
            recording=True,
            finalized=False,
        )
        websocket = FakeWebSocket(
            [json.dumps({"type": "get_dataset_state"})]
        )

        await server.on_observation_received(websocket)

        self.assertEqual(
            websocket.responses,
            [
                {
                    "type": "dataset_state",
                    "configured": True,
                    "recording": True,
                    "finalized": False,
                }
            ],
        )

    async def test_full_arm_action_is_rejected_without_robot_call(self):
        robot = FakeRobot()
        websocket = FakeWebSocket(
            [
                json.dumps(
                    {
                        "type": "send_action",
                        "action": {
                            "shoulder_pan.pos": 100.0,
                            "shoulder_lift.pos": 100.0,
                            "elbow_flex.pos": 100.0,
                            "wrist_flex.pos": 100.0,
                            "wrist_roll.pos": 100.0,
                            "gripper.pos": 100.0,
                        },
                    }
                )
            ]
        )

        server = WebSocketServer(use_ssl=False, robot=robot)
        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(len(websocket.responses), 1)
        self.assertEqual(websocket.responses[0]["type"], "error")
        self.assertEqual(
            websocket.responses[0]["code"], "action_execution_disabled"
        )

    async def test_repeated_and_malformed_actions_are_all_rejected(self):
        robot = FakeRobot()
        websocket = FakeWebSocket(
            [
                json.dumps({"type": "send_action", "action": {"gripper.pos": 2.0}}),
                json.dumps({"type": "send_action", "action": "not-a-dictionary"}),
                json.dumps({"type": "send_action"}),
            ]
        )

        server = WebSocketServer(use_ssl=False, robot=robot)
        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(len(websocket.responses), 3)
        self.assertTrue(
            all(
                response.get("code") == "action_execution_disabled"
                for response in websocket.responses
            )
        )

    async def test_observation_requests_remain_read_only_and_available(self):
        robot = FakeRobot()
        websocket = FakeWebSocket([json.dumps({"type": "get_observation"})])

        server = WebSocketServer(use_ssl=False, robot=robot)
        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(robot.observation_reads, 1)
        self.assertEqual(websocket.responses[0]["type"], "observation")
        self.assertEqual(websocket.responses[0]["data"]["gripper.pos"], 1.25)
        self.assertEqual(websocket.responses[0]["data"]["cameras"], {})







    async def test_short_action_secret_is_rejected_at_startup(self):
        with self.assertRaisesRegex(ValueError, "at least 32 bytes"):
            WebSocketServer(use_ssl=False, action_secret="too-short")













    async def test_reset_preview_is_read_only_and_uses_captured_start_pose(self):
        current = [0.0] * 6
        target = [1.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, current)))
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server.configure_reset(lambda: None, lambda: dict(zip(JOINT_ORDER, target)))
        websocket = FakeWebSocket([json.dumps({"type": "get_reset_preview"})])

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(websocket.responses[0]["type"], "reset_preview")
        self.assertEqual(websocket.responses[0]["current_state"], current)
        self.assertEqual(websocket.responses[0]["target_state"], target)

    async def test_signed_reset_runs_existing_callback_once_and_cannot_replay(self):
        current = [0.0] * 6
        target = [1.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, current)))
        calls = []

        def reset_callback():
            calls.append(True)
            robot.observation = dict(zip(JOINT_ORDER, target))

        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server.configure_reset(
            reset_callback, lambda: dict(zip(JOINT_ORDER, target))
        )
        server._clock = lambda: 1000.0
        request = signed_reset_request(
            prepared_state=current, target_state=target
        )
        websocket = FakeWebSocket([json.dumps(request), json.dumps(request)])

        await server.on_observation_received(websocket)

        self.assertEqual(len(calls), 1)
        self.assertEqual(websocket.responses[0]["type"], "reset_completed")
        self.assertEqual(websocket.responses[0]["after_state"], target)
        self.assertEqual(websocket.responses[1]["code"], "reset_request_replayed")

    async def test_reset_is_blocked_during_recording_and_on_tampering(self):
        current = [0.0] * 6
        target = [1.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, current)))
        calls = []
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server.configure_reset(
            lambda: calls.append(True), lambda: dict(zip(JOINT_ORDER, target))
        )
        server._clock = lambda: 1000.0
        recording_request = signed_reset_request(
            request_id="8" * 32,
            prepared_state=current,
            target_state=target,
        )
        server.set_dataset_state(configured=True, recording=True, finalized=False)
        recording_socket = FakeWebSocket([json.dumps(recording_request)])
        await server.on_observation_received(recording_socket)

        server.set_dataset_state(configured=True, recording=False, finalized=False)
        tampered = signed_reset_request(
            request_id="9" * 32,
            prepared_state=current,
            target_state=target,
        )
        tampered["target_state"][0] = 2.0
        tampered_socket = FakeWebSocket([json.dumps(tampered)])
        await server.on_observation_received(tampered_socket)

        self.assertEqual(calls, [])
        self.assertEqual(
            recording_socket.responses[0]["code"], "reset_blocked_while_recording"
        )
        self.assertEqual(
            tampered_socket.responses[0]["code"], "reset_authorization_failed"
        )




if __name__ == "__main__":
    unittest.main()

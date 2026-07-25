import json
import sys
import unittest
from importlib import import_module
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

websocket_server = import_module("telerobot.server.websocket_server")
WebSocketServer = websocket_server.WebSocketServer
JOINT_ORDER = websocket_server.JOINT_ORDER
create_gripper_signature = websocket_server.create_gripper_signature
create_supervised_step_signature = websocket_server.create_supervised_step_signature
create_reset_signature = websocket_server.create_reset_signature
create_dataset_pose_signature = websocket_server.create_dataset_pose_signature
create_policy_signature = websocket_server.create_policy_signature

ACTION_SECRET = "a" * 64


def signed_gripper_request(
    request_id="1" * 32,
    issued_at=1000.0,
    gripper_target=5.0,
    prepared_state=None,
):
    if prepared_state is None:
        prepared_state = [0.0] * 6
    request = {
        "type": "send_gripper_action",
        "request_id": request_id,
        "issued_at": issued_at,
        "gripper_target": gripper_target,
        "prepared_state": prepared_state,
    }
    request["signature"] = create_gripper_signature(
        ACTION_SECRET,
        request_id,
        issued_at,
        gripper_target,
        prepared_state,
    )
    return request


def gripper_completion(request):
    return {
        "type": "complete_gripper_action",
        "request_id": request["request_id"],
        "signature": request["signature"],
    }


def signed_supervised_step_request(
    request_id="2" * 32,
    issued_at=1000.0,
    prepared_state=None,
    target_action=None,
):
    if prepared_state is None:
        prepared_state = [0.0] * 6
    if target_action is None:
        target_action = {
            key: prepared_state[index] + (0.5 if index < 5 else 1.0)
            for index, key in enumerate(JOINT_ORDER)
        }
    request = {
        "type": "send_supervised_step",
        "request_id": request_id,
        "issued_at": issued_at,
        "target_action": target_action,
        "prepared_state": prepared_state,
    }
    request["signature"] = create_supervised_step_signature(
        ACTION_SECRET,
        request_id,
        issued_at,
        target_action,
        prepared_state,
    )
    return request


def supervised_step_completion(request):
    return {
        "type": "complete_supervised_step",
        "request_id": request["request_id"],
        "signature": request["signature"],
    }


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


class WebSocketActionSafetyTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_signed_gripper_request_uses_fresh_arm_holds_once(self):
        prepared_state = [10.0, 20.0, 30.0, 40.0, 50.0, 1.0]
        fresh_state = [10.2, 19.8, 30.1, 40.0, 49.9, 1.1]
        robot = FakeRobot(dict(zip(JOINT_ORDER, fresh_state)))
        request = signed_gripper_request(
            prepared_state=prepared_state,
            gripper_target=6.0,
        )
        websocket = FakeWebSocket([json.dumps(request)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(len(robot.actions), 1)
        self.assertEqual(set(robot.actions[0]), set(JOINT_ORDER))
        for index, key in enumerate(JOINT_ORDER[:5]):
            self.assertEqual(robot.actions[0][key], fresh_state[index])
        self.assertEqual(robot.actions[0]["gripper.pos"], 6.0)
        self.assertEqual(websocket.responses[0]["type"], "gripper_action_sent")
        self.assertEqual(websocket.responses[0]["motor_commands_sent"], 1)

    async def test_signed_gripper_request_cannot_be_replayed(self):
        state = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        request = signed_gripper_request(prepared_state=state)
        websocket = FakeWebSocket([json.dumps(request), json.dumps(request)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(len(robot.actions), 1)
        self.assertEqual(websocket.responses[1]["code"], "gripper_request_replayed")
        self.assertEqual(websocket.responses[1]["motor_commands_sent"], 0)

    async def test_gripper_interlock_releases_only_with_verified_after_state(self):
        state = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        request = signed_gripper_request(prepared_state=state)
        websocket = FakeWebSocket(
            [json.dumps(request), json.dumps(gripper_completion(request))]
        )
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(len(robot.actions), 1)
        self.assertEqual(websocket.responses[1]["type"], "gripper_action_completed")
        self.assertEqual(websocket.responses[1]["after_state"], state)
        self.assertFalse(server.is_gripper_interlock_active())

    async def test_wrong_completion_does_not_release_gripper_interlock(self):
        state = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        request = signed_gripper_request(prepared_state=state)
        completion = gripper_completion(request)
        completion["signature"] = "0" * 64
        websocket = FakeWebSocket([json.dumps(request), json.dumps(completion)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(
            websocket.responses[1]["code"], "gripper_interlock_mismatch"
        )
        self.assertTrue(server.is_gripper_interlock_active())

    async def test_active_interlock_blocks_a_second_gripper_request_until_expiry(self):
        state = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        first = signed_gripper_request(request_id="1" * 32, prepared_state=state)
        second = signed_gripper_request(request_id="2" * 32, prepared_state=state)
        websocket = FakeWebSocket([json.dumps(first), json.dumps(second)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        now = [1000.0]
        server._clock = lambda: now[0]

        await server.on_observation_received(websocket)

        self.assertEqual(len(robot.actions), 1)
        self.assertEqual(websocket.responses[1]["code"], "gripper_interlock_active")
        now[0] = 1030.01
        self.assertFalse(server.is_gripper_interlock_active())

    async def test_gripper_protocol_is_disabled_without_secret(self):
        state = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        websocket = FakeWebSocket(
            [json.dumps(signed_gripper_request(prepared_state=state))]
        )
        server = WebSocketServer(use_ssl=False, robot=robot)

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(
            websocket.responses[0]["code"], "gripper_protocol_disabled"
        )

    async def test_short_action_secret_is_rejected_at_startup(self):
        with self.assertRaisesRegex(ValueError, "at least 32 bytes"):
            WebSocketServer(use_ssl=False, action_secret="too-short")

    async def test_invalid_signature_is_rejected(self):
        state = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        request = signed_gripper_request(prepared_state=state)
        request["gripper_target"] = 9.0
        websocket = FakeWebSocket([json.dumps(request)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(
            websocket.responses[0]["code"], "gripper_authorization_failed"
        )

    async def test_stale_prepared_state_is_rejected(self):
        prepared_state = [0.0] * 6
        fresh_state = [1.01, 0.0, 0.0, 0.0, 0.0, 0.0]
        robot = FakeRobot(dict(zip(JOINT_ORDER, fresh_state)))
        websocket = FakeWebSocket(
            [json.dumps(signed_gripper_request(prepared_state=prepared_state))]
        )
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(websocket.responses[0]["code"], "prepared_state_stale")

    async def test_backend_gripper_delta_limit_cannot_be_overridden(self):
        state = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        websocket = FakeWebSocket(
            [
                json.dumps(
                    signed_gripper_request(
                        prepared_state=state,
                        gripper_target=10.01,
                    )
                )
            ]
        )
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(websocket.responses[0]["code"], "gripper_delta_exceeded")

    async def test_expired_gripper_request_is_rejected(self):
        state = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        websocket = FakeWebSocket(
            [json.dumps(signed_gripper_request(prepared_state=state))]
        )
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1030.01

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(websocket.responses[0]["code"], "gripper_request_expired")

    async def test_unexpected_gripper_request_fields_are_rejected(self):
        state = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        request = signed_gripper_request(prepared_state=state)
        request["action"] = {"shoulder_pan.pos": 100.0}
        websocket = FakeWebSocket([json.dumps(request)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(websocket.responses[0]["code"], "invalid_gripper_request")

    async def test_unknown_motor_result_is_consumed_and_cannot_be_retried(self):
        state = [0.0] * 6
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)), send_error=True)
        request = signed_gripper_request(prepared_state=state)
        websocket = FakeWebSocket([json.dumps(request), json.dumps(request)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(len(robot.actions), 1)
        self.assertEqual(websocket.responses[0]["code"], "gripper_result_unknown")
        self.assertEqual(websocket.responses[0]["motor_commands_sent"], "unknown")
        self.assertEqual(websocket.responses[1]["code"], "gripper_request_replayed")

    async def test_signed_supervised_step_sends_exact_target_once(self):
        state = [10.0, 20.0, 30.0, 40.0, 50.0, 5.0]
        target = {
            key: state[index] + (0.75 if index < 5 else 1.5)
            for index, key in enumerate(JOINT_ORDER)
        }
        request = signed_supervised_step_request(
            prepared_state=state, target_action=target
        )
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        websocket = FakeWebSocket([json.dumps(request)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [target])
        self.assertEqual(websocket.responses[0]["type"], "supervised_step_sent")
        self.assertTrue(server.is_gripper_interlock_active())

    async def test_supervised_step_is_signed_single_use_and_completed(self):
        state = [0.0] * 6
        request = signed_supervised_step_request(prepared_state=state)
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        websocket = FakeWebSocket(
            [
                json.dumps(request),
                json.dumps(request),
                json.dumps(supervised_step_completion(request)),
            ]
        )
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        now = [999.5]

        def advancing_clock():
            now[0] += 0.5
            return now[0]

        server._clock = advancing_clock

        await server.on_observation_received(websocket)

        self.assertEqual(len(robot.actions), 1)
        self.assertEqual(
            websocket.responses[1]["code"], "supervised_step_request_replayed"
        )
        self.assertEqual(websocket.responses[2]["type"], "supervised_step_completed")
        self.assertFalse(server.is_gripper_interlock_active())

    async def test_supervised_step_early_completion_keeps_motor_interlock(self):
        state = [0.0] * 6
        request = signed_supervised_step_request(prepared_state=state)
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        websocket = FakeWebSocket(
            [json.dumps(request), json.dumps(supervised_step_completion(request))]
        )
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(
            websocket.responses[1]["code"], "supervised_step_verification_too_early"
        )
        self.assertTrue(server.is_gripper_interlock_active())

    async def test_supervised_step_stale_state_and_expiry_are_rejected(self):
        state = [0.0] * 6
        stale_request = signed_supervised_step_request(
            request_id="5" * 32, prepared_state=state
        )
        stale_robot = FakeRobot(
            dict(zip(JOINT_ORDER, [1.01, 0.0, 0.0, 0.0, 0.0, 0.0]))
        )
        stale_socket = FakeWebSocket([json.dumps(stale_request)])
        stale_server = WebSocketServer(
            use_ssl=False, robot=stale_robot, action_secret=ACTION_SECRET
        )
        stale_server._clock = lambda: 1000.0
        await stale_server.on_observation_received(stale_socket)

        expired_request = signed_supervised_step_request(
            request_id="6" * 32, prepared_state=state
        )
        expired_robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        expired_socket = FakeWebSocket([json.dumps(expired_request)])
        expired_server = WebSocketServer(
            use_ssl=False, robot=expired_robot, action_secret=ACTION_SECRET
        )
        expired_server._clock = lambda: 1030.01
        await expired_server.on_observation_received(expired_socket)

        self.assertEqual(stale_robot.actions, [])
        self.assertEqual(stale_socket.responses[0]["code"], "prepared_state_stale")
        self.assertEqual(expired_robot.actions, [])
        self.assertEqual(
            expired_socket.responses[0]["code"], "supervised_step_request_expired"
        )

    async def test_supervised_step_after_state_limit_is_backend_enforced(self):
        state = [0.0] * 6
        request = signed_supervised_step_request(prepared_state=state)

        class UnsafeAfterRobot(FakeRobot):
            def send_action(self, action):
                super().send_action(action)
                self.observation = dict(zip(JOINT_ORDER, [2.0, 0, 0, 0, 0, 0]))

        robot = UnsafeAfterRobot(dict(zip(JOINT_ORDER, state)))
        websocket = FakeWebSocket(
            [json.dumps(request), json.dumps(supervised_step_completion(request))]
        )
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        now = [999.5]

        def advancing_clock():
            now[0] += 0.5
            return now[0]

        server._clock = advancing_clock

        await server.on_observation_received(websocket)

        self.assertEqual(len(robot.actions), 1)
        self.assertEqual(
            websocket.responses[1]["code"], "after_state_movement_exceeded"
        )
        self.assertTrue(server.is_gripper_interlock_active())

    async def test_supervised_step_interlock_blocks_gripper_command(self):
        state = [0.0] * 6
        step = signed_supervised_step_request(prepared_state=state)
        gripper = signed_gripper_request(prepared_state=state)
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        websocket = FakeWebSocket([json.dumps(step), json.dumps(gripper)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(len(robot.actions), 1)
        self.assertEqual(websocket.responses[1]["code"], "gripper_interlock_active")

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

    async def test_supervised_step_tampering_and_large_delta_are_rejected(self):
        state = [0.0] * 6
        tampered = signed_supervised_step_request(
            request_id="3" * 32, prepared_state=state
        )
        tampered["target_action"][JOINT_ORDER[0]] = 0.75
        too_large_target = {key: 0.0 for key in JOINT_ORDER}
        too_large_target[JOINT_ORDER[1]] = 1.01
        too_large = signed_supervised_step_request(
            request_id="4" * 32,
            prepared_state=state,
            target_action=too_large_target,
        )
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)))
        websocket = FakeWebSocket([json.dumps(tampered), json.dumps(too_large)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(robot.actions, [])
        self.assertEqual(
            websocket.responses[0]["code"], "supervised_step_authorization_failed"
        )
        self.assertEqual(
            websocket.responses[1]["code"], "supervised_step_delta_exceeded"
        )

    async def test_supervised_step_unknown_result_cannot_be_replayed(self):
        state = [0.0] * 6
        request = signed_supervised_step_request(prepared_state=state)
        robot = FakeRobot(dict(zip(JOINT_ORDER, state)), send_error=True)
        websocket = FakeWebSocket([json.dumps(request), json.dumps(request)])
        server = WebSocketServer(
            use_ssl=False, robot=robot, action_secret=ACTION_SECRET
        )
        server._clock = lambda: 1000.0

        await server.on_observation_received(websocket)

        self.assertEqual(len(robot.actions), 1)
        self.assertEqual(
            websocket.responses[0]["code"], "supervised_step_result_unknown"
        )
        self.assertEqual(
            websocket.responses[1]["code"], "supervised_step_request_replayed"
        )


if __name__ == "__main__":
    unittest.main()

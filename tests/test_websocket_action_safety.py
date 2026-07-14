import json
import sys
import unittest
from importlib import import_module
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

WebSocketServer = import_module("telerobot.server.websocket_server").WebSocketServer


class FakeRobot:
    def __init__(self):
        self.actions = []
        self.observation_reads = 0

    def send_action(self, action):
        self.actions.append(action)

    def get_observation(self):
        self.observation_reads += 1
        return {"gripper.pos": 1.25}


class FakeWebSocket:
    def __init__(self, messages):
        self._messages = iter(messages)
        self.responses = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._messages)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    async def send(self, message):
        self.responses.append(json.loads(message))


class WebSocketActionSafetyTests(unittest.IsolatedAsyncioTestCase):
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


if __name__ == "__main__":
    unittest.main()

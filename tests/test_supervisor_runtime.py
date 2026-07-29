import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from supervisor_runtime import (  # noqa: E402
    LauncherStateBridge,
    SupervisorCommandQueue,
)
from supervisor_state import SupervisorStateStore  # noqa: E402


class SupervisorRuntimeTests(unittest.TestCase):
    def test_queue_checks_instance_and_processes_a_command_once(self):
        commands = SupervisorCommandQueue("boot", capacity=1)
        bad = commands.submit(
            {
                "command_id": "x",
                "type": "server.start",
                "supervisor_instance_id": "old",
            }
        )
        self.assertEqual(bad["reason_code"], "stale_supervisor_instance")
        command = {
            "command_id": "x",
            "type": "server.start",
            "supervisor_instance_id": "boot",
        }
        self.assertEqual(commands.submit(command)["status"], "accepted")
        self.assertEqual(commands.take(), command)
        result = commands.complete("x", {"status": "succeeded"})
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(commands.submit(command)["status"], "already_applied")
        with self.assertRaises(ValueError):
            commands.complete("x", {"status": "succeeded"})

    def test_bridge_maps_observation_and_fails_invalid_status_closed(self):
        store = SupervisorStateStore(instance_id="boot")
        bridge = LauncherStateBridge(store)
        bridge.publish(
            {
                "server": {"status": "running", "ready": True},
                "robot": {"status": "nonsense"},
                "training": {"status": "nonsense"},
                "cameras": [{"role": "front"}],
                "log_cursor": 4,
            }
        )
        snapshot = store.snapshot()
        self.assertEqual(snapshot["server"]["status"], "running")
        self.assertEqual(snapshot["robot"]["status"], "unknown")
        self.assertEqual(snapshot["training"]["status"], "unknown")
        self.assertEqual(snapshot["cameras"], [{"role": "front"}])
        self.assertEqual(snapshot["logs"]["cursor"], 4)


if __name__ == "__main__":
    unittest.main()

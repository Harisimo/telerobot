import json
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from supervisor_runtime import (  # noqa: E402
    LauncherStateBridge,
    RuntimeInstanceLock,
    RuntimeLockHeld,
    SupervisorCommandQueue,
)
from supervisor_state import SupervisorStateStore  # noqa: E402


class SupervisorRuntimeTests(unittest.TestCase):
    def test_runtime_lock_is_atomic_and_metadata_is_removed_on_release(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime_dir = Path(temporary)
            first = RuntimeInstanceLock(runtime_dir, "one")
            self.assertEqual(first.acquire({"port": 3210})["port"], 3210)
            with self.assertRaises(RuntimeLockHeld):
                RuntimeInstanceLock(runtime_dir, "two").acquire()
            first.write_metadata({"port": 3211})
            metadata = json.loads((runtime_dir / "supervisor.json").read_text())
            self.assertEqual(metadata["port"], 3211)
            first.release()
            self.assertFalse((runtime_dir / "supervisor.lock").exists())
            self.assertFalse((runtime_dir / "supervisor.json").exists())
            RuntimeInstanceLock(runtime_dir, "two").acquire()

    def test_queue_checks_staleness_and_processes_a_command_once(self):
        revision = [3]
        commands = SupervisorCommandQueue("boot", lambda: revision[0], capacity=1)
        bad = commands.submit(
            {
                "command_id": "x",
                "type": "server.start",
                "supervisor_instance_id": "old",
                "expected_revision": 3,
            }
        )
        self.assertEqual(bad["reason_code"], "stale_supervisor_instance")
        command = {
            "command_id": "x",
            "type": "server.start",
            "supervisor_instance_id": "boot",
            "expected_revision": 3,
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

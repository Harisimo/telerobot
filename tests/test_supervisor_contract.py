import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "launcher"))

from supervisor_contract import (  # noqa: E402
    ACTION_ENDPOINTS, ALL_COMMANDS, HEADLESS_CORE_COMMANDS,
    PART_2_COMMANDS, PART_3_COMMANDS, PART_4_COMMANDS, normalized_command,
)


class SupervisorContractTests(unittest.TestCase):
    def test_every_api_action_has_exactly_one_migration_owner(self):
        phases = (HEADLESS_CORE_COMMANDS, PART_2_COMMANDS, PART_3_COMMANDS, PART_4_COMMANDS)
        self.assertEqual(ALL_COMMANDS, frozenset().union(*phases))
        for index, phase in enumerate(phases):
            for other in phases[index + 1:]:
                self.assertTrue(phase.isdisjoint(other))

    def test_endpoint_and_internal_server_names_are_stable(self):
        self.assertEqual(ACTION_ENDPOINTS["/api/v1/server/start"], "start")
        self.assertEqual(normalized_command("start"), "server.start")
        self.assertEqual(normalized_command("camera.scan"), "camera.scan")
        self.assertEqual(len(ACTION_ENDPOINTS), len(set(ACTION_ENDPOINTS.values())))

    def test_core_headless_surface_is_deliberately_small(self):
        self.assertIn("server.start", HEADLESS_CORE_COMMANDS)
        self.assertIn("recording.config", HEADLESS_CORE_COMMANDS)
        self.assertNotIn("training.start", HEADLESS_CORE_COMMANDS)
        self.assertNotIn("launcher.restart", HEADLESS_CORE_COMMANDS)


if __name__ == "__main__":
    unittest.main()

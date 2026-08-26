import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.support import module_available, skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if module_available("yaml"):
    from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor  # noqa: E402


class _Training:
    def __init__(self):
        self.configured = None

    def configure(self, payload):
        self.configured = dict(payload)
        return SimpleNamespace(accepted=True, reason_code=None)

    def snapshot(self):
        return SimpleNamespace(
            policy_type="ACT (Recommended)", batch_size="8",
            preset="Quick Test: 200 steps", resume=False,
            output_name="run", as_dict=lambda: {
                "training": {"status": "idle"},
                "checkpoint": {"status": "idle"},
            },
        )

    def trained_run_choices(self, _path): return {}
    def shutdown(self): pass


class _Calibration:
    def __init__(self):
        self.state = SimpleNamespace(as_dict=lambda: {"status": "idle"})
        self.imported = None

    def import_document(self, filename, content): self.imported = (filename, content)
    def delete(self): pass


class _Health:
    def __init__(self): self.status = {}; self.refreshed = 0
    def refresh(self): self.refreshed += 1; self.status = {"WSL": "Ready"}


@skip_unless_modules("yaml", purpose="headless supervisor settings tests")
class HeadlessAdvancedCommandTests(unittest.TestCase):
    def test_services_are_advertised_and_commands_delegate(self):
        with tempfile.TemporaryDirectory() as directory:
            training, calibration, health = _Training(), _Calibration(), _Health()
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True, stop_server=lambda _request: None,
                training=training, calibration=calibration, health=health,
            )
            self.assertIn("training.start", supervisor.supported_commands)
            self.assertIn("calibration.import", supervisor.supported_commands)
            self.assertIn("health.refresh", supervisor.supported_commands)
            result = supervisor._execute_command({
                "type": "training.config",
                "payload": {"policy": "ACT (Recommended)", "batch_size": "8", "preset": "Quick Test: 200 steps", "resume": False, "output_name": "run"},
            })
            self.assertEqual(result["status"], "succeeded")
            supervisor._execute_command({"type": "health.refresh", "payload": {}})
            self.assertEqual(health.refreshed, 1)
            supervisor._execute_command({
                "type": "calibration.import",
                "payload": {"filename": "arm.json", "content": {"x": 1}},
            })
            self.assertEqual(calibration.imported[0], "arm.json")
            observation = supervisor._build_observation()
            self.assertEqual(observation["settings"]["desired"]["system_health"]["WSL"], "Ready")

    def test_maintenance_mutation_is_blocked_during_server_transition(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True, stop_server=lambda _request: None,
                calibration=_Calibration(), health=_Health(),
            )
            supervisor.backend.lifecycle.begin()
            result = supervisor._execute_command({
                "type": "calibration.delete", "payload": {"confirmed": True}
            })
            self.assertEqual(result["reason_code"], "server_must_be_stopped")


if __name__ == "__main__":
    unittest.main()

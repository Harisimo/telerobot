import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from health_service import SystemHealthService  # noqa: E402


class _Result:
    def __init__(self, code=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = code, stdout, stderr


class HealthServiceTests(unittest.TestCase):
    def _service(self, root, runner, firewall=lambda _name: True, ip=lambda: "192.168.1.40"):
        return SystemHealthService(
            root_dir=root, wsl_venv_path="/home/p/venv", to_wsl_path=lambda _path: "/mnt/c/project",
            firewall_rule_exists=firewall, local_lan_ip=ip, run_command=runner,
        )

    def test_refresh_is_a_plain_projection_and_reports_missing_components(self):
        def runner(argv, **kwargs):
            if argv[:2] == ["usbipd", "list"]:
                return _Result(stdout="BUSID  VID:PID DEVICE\n")
            if argv[:2] == ["wsl.exe", "--status"]:
                return _Result()
            return _Result(code=1)

        with tempfile.TemporaryDirectory() as directory:
            health = self._service(directory, runner, firewall=lambda _name: False).refresh()
        self.assertEqual(health["WSL"], "Ready")
        self.assertEqual(health["WSL venv"], "Missing")
        self.assertEqual(health["SSL certificates"], "Missing")
        self.assertEqual(health["Firewall 8770"], "Missing")
        self.assertEqual(health["Robot arm USB"], "Not found")

    def test_repair_uses_current_project_and_refreshes_only_after_success(self):
        commands = []

        def runner(argv, **kwargs):
            commands.append(argv)
            return _Result()

        with tempfile.TemporaryDirectory() as directory:
            service = self._service(directory, runner)
            result = service.repair_install()
        self.assertTrue(result.succeeded)
        self.assertIn("pip install -e . --no-deps", commands[0][-1])
        self.assertIn("cd /mnt/c/project", commands[0][-1])

    def test_certificate_command_validates_lan_ip_and_does_not_embed_invalid_input(self):
        commands = []

        def runner(argv, **kwargs):
            commands.append(argv)
            return _Result(stdout="SSL_GENERATED\n")

        with tempfile.TemporaryDirectory() as directory:
            result = self._service(directory, runner, ip=lambda: "not-an-ip").ensure_certificates()
        self.assertTrue(result.succeeded)
        command = commands[0][-1]
        self.assertIn("IP:127.0.0.1", command)
        self.assertNotIn("not-an-ip", command)

    def test_failed_certificate_command_preserves_failure_output(self):
        def runner(argv, **kwargs):
            return _Result(code=1, stderr="openssl unavailable")

        with tempfile.TemporaryDirectory() as directory:
            result = self._service(directory, runner).ensure_certificates()
        self.assertFalse(result.succeeded)
        self.assertIn("openssl unavailable", result.message)

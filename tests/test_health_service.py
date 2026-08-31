import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.health_service import SystemHealthService  # noqa: E402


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

    def test_robot_arm_requires_connected_valid_busid_and_exact_vidpid(self):
        outputs = [
            "Connected:\nBUSID  VID:PID DEVICE STATE\n1-4 1a86:55d3 USB-Enhanced-SERIAL CH343 Shared\nPersisted:\nGUID  USB-Enhanced-SERIAL CH343 (COM7)",
            "Connected:\nBUSID  VID:PID DEVICE STATE\nPersisted:\nGUID  1a86:55d3 USB-Enhanced-SERIAL CH343",
            "Connected:\nBUSID  VID:PID DEVICE STATE\nnot-a-busid 1a86:55d3 USB-Enhanced-SERIAL\n1-4 1a86:55d30 malformed",
        ]
        for output, expected in zip(outputs, ("Found", "Not found", "Not found")):
            def runner(argv, **kwargs):
                if argv[:2] == ["usbipd", "list"]:
                    return _Result(stdout=output)
                return _Result(code=1)
            with tempfile.TemporaryDirectory() as directory:
                health = self._service(directory, runner).refresh()
            self.assertEqual(health["Robot arm USB"], expected)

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
        self.assertIn("Last maintenance", service.status)
        self.assertIn("Setup_TeLeRobot.bat", service.status["Last maintenance"])

    def test_existing_certificate_must_match_and_cover_current_lan_ip(self):
        def runner(argv, **kwargs):
            if "openssl x509" in str(argv[-1]):
                return _Result(code=1)
            return _Result()

        with tempfile.TemporaryDirectory() as directory:
            cert_dir = Path(directory) / "ssl_cert"
            cert_dir.mkdir()
            (cert_dir / "server.crt").write_text("certificate", encoding="utf-8")
            (cert_dir / "server.key").write_text("key", encoding="utf-8")
            with patch("launcher.health_service.ssl.SSLContext.load_cert_chain"):
                health = self._service(directory, runner).refresh()
        self.assertEqual(health["SSL certificates"], "Needs rebuild")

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
            service = self._service(directory, runner)
            result = service.ensure_certificates()
        self.assertFalse(result.succeeded)
        self.assertIn("openssl unavailable", result.message)
        self.assertEqual(service.status["Last maintenance"], result.message)

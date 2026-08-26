import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.linux_health_service import LinuxSystemHealthService  # noqa: E402
from launcher.linux_host_probe import LinuxDeviceInventory  # noqa: E402
from tests.support import assert_private_file


class _Result:
    def __init__(self, code=0, stdout="", stderr=""):
        self.returncode = code
        self.stdout = stdout
        self.stderr = stderr


class LinuxHealthServiceTests(unittest.TestCase):
    def _service(self, root, runner, modules=lambda _name: True):
        return LinuxSystemHealthService(
            root_dir=root,
            python_executable=Path(root) / ".venv" / "bin" / "python",
            calibration_root=Path(root) / "calibration",
            inventory_provider=lambda: LinuxDeviceInventory(serial=(), cameras=()),
            local_lan_ip=lambda: "192.168.1.40",
            run_command=runner,
            module_available=modules,
        )

    def test_refresh_contains_only_native_linux_components(self):
        with tempfile.TemporaryDirectory() as directory:
            health = self._service(
                directory, lambda _argv, **_kwargs: _Result(code=1)
            ).refresh()

        self.assertIn("Linux runtime packages", health)
        self.assertIn("Robot serial devices", health)
        self.assertNotIn("WSL", health)
        self.assertNotIn("usbipd", health)

    def test_repair_runs_current_native_python_without_a_shell(self):
        commands = []

        def runner(argv, **_kwargs):
            commands.append(argv)
            return _Result()

        with tempfile.TemporaryDirectory() as directory:
            service = self._service(directory, runner)
            result = service.repair_install()

        self.assertTrue(result.succeeded)
        self.assertEqual(commands[0][1:5], ["-m", "pip", "install", "--no-deps"])
        self.assertNotIn("bash", commands[0])

    def test_certificate_rebuild_uses_validated_lan_ip_and_owner_only_key(self):
        commands = []

        def runner(argv, **_kwargs):
            commands.append(argv)
            if argv[:2] == ["openssl", "req"]:
                Path(argv[argv.index("-keyout") + 1]).write_text("key", encoding="utf-8")
                Path(argv[argv.index("-out") + 1]).write_text("cert", encoding="utf-8")
            return _Result()

        with tempfile.TemporaryDirectory() as directory, patch(
            "launcher.linux_health_service.ssl.SSLContext.load_cert_chain"
        ):
            service = self._service(directory, runner)
            result = service.ensure_certificates()
            key_path = Path(directory) / "ssl_cert" / "server.key"
            assert_private_file(self, key_path)

        self.assertTrue(result.succeeded)
        request = next(argv for argv in commands if argv[:2] == ["openssl", "req"])
        self.assertIn("subjectAltName=DNS:localhost,IP:127.0.0.1,IP:192.168.1.40", request)


if __name__ == "__main__":
    unittest.main()

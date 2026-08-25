import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class LinuxSetupScriptTests(unittest.TestCase):
    def test_friendly_wrapper_defaults_to_explicit_install_mode(self):
        script = (PROJECT_ROOT / "Setup_TeLeRobot_Linux.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn('if [ "$#" -eq 0 ]', script)
        self.assertIn("set -- --install", script)
        self.assertIn('exec "$project_dir/install/setup_linux.sh" "$@"', script)

    def test_setup_generates_and_checks_a_lan_usable_certificate(self):
        script = (PROJECT_ROOT / "install" / "setup_linux.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn('openssl x509 -in "$certificate_dir/server.crt"', script)
        self.assertIn('-checkip "$lan_ip"', script)
        self.assertIn("IP:127.0.0.1,IP:$lan_ip", script)
        self.assertIn('chmod 600 "$certificate_dir/server.key"', script)
        self.assertIn("MISSING: valid local HTTPS certificate.", script)


if __name__ == "__main__":
    unittest.main()

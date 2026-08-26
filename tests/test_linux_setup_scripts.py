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
        self.assertIn("WSL_INTEROP", script)
        self.assertIn("cannot run inside WSL", script)

    def test_setup_generates_and_checks_a_lan_usable_certificate(self):
        script = (PROJECT_ROOT / "install" / "setup_linux.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn('openssl x509 -in "$certificate_dir/server.crt"', script)
        self.assertIn('-checkip "$lan_ip"', script)
        self.assertIn("IP:127.0.0.1,IP:$lan_ip", script)
        self.assertIn('chmod 600 "$certificate_dir/server.key"', script)
        self.assertIn("MISSING: valid local HTTPS certificate.", script)

    def test_setup_tracks_only_packages_and_groups_it_adds(self):
        script = (PROJECT_ROOT / "install" / "setup_linux.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn("apt_packages_owned.txt", script)
        self.assertIn("groups_owned.txt", script)
        self.assertIn("record_owned_item", script)
        self.assertIn('sudo usermod -aG "$group" "$current_user"', script)
        self.assertIn("--profile", script)
        self.assertIn("nvidia-smi", script)
        self.assertIn("platform.txt", script)
        self.assertIn("native_linux", script)
        self.assertIn('resolved_profile=nvidia', script)
        self.assertIn('resolved_profile=cpu', script)
        self.assertIn("libglib2.0-0t64", script)
        self.assertIn('if [ -n "$missing_packages" ]', script)
        self.assertIn('sudo apt-get install -y $missing_packages', script)
        self.assertIn(
            "All declared Ubuntu system packages are already installed.", script
        )

    def test_linux_uninstaller_preserves_source_and_has_separate_data_choices(self):
        script = (PROJECT_ROOT / "install" / "uninstall_linux.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn("Program files were preserved", script)
        self.assertIn("Permanently delete project datasets", script)
        self.assertIn("Permanently delete training checkpoints", script)
        self.assertIn("Permanently delete robot calibration", script)
        self.assertIn("apt_packages_owned.txt", script)
        self.assertIn("groups_owned.txt", script)
        self.assertIn("refusing unexpected removal path", script)
        self.assertIn("belongs to another platform", script)
        self.assertIn("WSL_INTEROP", script)
        self.assertNotIn('rm -rf -- "$project_dir"', script)


if __name__ == "__main__":
    unittest.main()

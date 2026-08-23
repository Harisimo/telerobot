import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class WindowsLauncherBatchTests(unittest.TestCase):
    def test_launchers_verify_a_real_python_runtime(self):
        text = (ROOT / "Run_UI.bat").read_text(encoding="utf-8")
        self.assertIn('py -3 -c "import sys"', text)
        self.assertIn('python -c "import sys"', text)
        self.assertNotIn("where pyw", text)
        self.assertNotIn("where pythonw", text)
        self.assertIn("Setup_TeLeRobot.bat", text)
        self.assertIn("windows_preflight.py", text)
        self.assertIn("if errorlevel 1", text)
        self.assertIn(
            "-m launcher.headless_windows_main",
            (ROOT / "Run_UI.bat").read_text(encoding="utf-8"),
        )
        self.assertNotIn(
            "--browser-only", (ROOT / "Run_UI.bat").read_text(encoding="utf-8")
        )

    def test_setup_preserves_runtime_verifying_templates(self):
        setup = (ROOT / "install" / "setup_windows.ps1").read_text(
            encoding="utf-8-sig"
        )
        self.assertIn("launcher_templates\\Run_UI.bat", setup)
        self.assertNotIn("launcher_templates\\Run_Desktop_UI.bat", setup)
        template = ROOT / "install" / "launcher_templates" / "Run_UI.bat"
        self.assertEqual(
            (ROOT / "Run_UI.bat").read_text(encoding="utf-8"),
            template.read_text(encoding="utf-8"),
        )
        self.assertIn(
            'py -3 -c "import sys"', template.read_text(encoding="utf-8")
        )
        self.assertIn(
            "-m launcher.headless_windows_main",
            (ROOT / "install" / "launcher_templates" / "Run_UI.bat").read_text(
                encoding="utf-8"
            ),
        )
        self.assertNotIn("@echo off", setup)
        self.assertIn("setup_last_error.log", setup)
        self.assertIn("setup is safe to rerun", setup)
        self.assertFalse((ROOT / "Run_Desktop_UI.bat").exists())
        self.assertFalse((ROOT / "Run_Headless_UI_Experimental.bat").exists())

    def test_uninstaller_stops_this_runtime_and_preserves_shared_python_by_default(self):
        uninstall = (ROOT / "install" / "uninstall_windows.ps1").read_text(
            encoding="utf-8-sig"
        )
        self.assertIn("Stop-TeLeRobotWindowsSupervisor", uninstall)
        self.assertIn("launcher\\.headless_windows_main", uninstall)
        self.assertIn("pkill -f '[t]elerobot\\.cli'", uninstall)
        self.assertIn("The safe default is to keep them", uninstall)
        self.assertIn("pip uninstall -r", uninstall)
        self.assertNotIn("pip uninstall customtkinter pyyaml -y", uninstall)
        sharing_cleanup = uninstall.split("function Clean-ProjectFolderForSharing", 1)[1].split("function Remove-FileIfExists", 1)[0]
        self.assertNotIn('"config.yaml"', sharing_cleanup)


if __name__ == "__main__":
    unittest.main()

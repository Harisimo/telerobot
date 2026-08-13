import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class WindowsLauncherBatchTests(unittest.TestCase):
    def test_launchers_verify_a_real_python_runtime(self):
        for name in (
            "Run_UI.bat",
            "Run_Desktop_UI.bat",
            "Run_Headless_UI_Experimental.bat",
        ):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn('py -3 -c "import sys"', text, name)
            self.assertIn('python -c "import sys"', text, name)
            self.assertNotIn("where pyw", text, name)
            self.assertNotIn("where pythonw", text, name)
            self.assertIn("Setup_TeLeRobot.bat", text, name)
        self.assertIn(
            "headless_windows_main.py",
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
        self.assertIn("launcher_templates\\Run_Desktop_UI.bat", setup)
        for name in ("Run_UI.bat", "Run_Desktop_UI.bat"):
            template = ROOT / "install" / "launcher_templates" / name
            self.assertIn(
                'py -3 -c "import sys"', template.read_text(encoding="utf-8")
            )
        self.assertIn(
            "headless_windows_main.py",
            (ROOT / "install" / "launcher_templates" / "Run_UI.bat").read_text(
                encoding="utf-8"
            ),
        )


if __name__ == "__main__":
    unittest.main()

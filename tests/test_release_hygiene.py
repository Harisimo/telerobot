import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "audit_release_hygiene", ROOT / "scripts" / "audit_release_hygiene.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class ReleaseHygieneTests(unittest.TestCase):
    def test_repository_has_no_tracked_hygiene_findings(self):
        files = MODULE.tracked_files(ROOT)
        self.assertEqual(MODULE.audit_files(ROOT, files), ())

    def test_future_release_excludes_development_and_generated_content(self):
        files = (
            ".agents/AGENTS.md",
            ".gitignore",
            "ROADMAP.md",
            "tests/test_example.py",
            "datasets/private/video.mp4",
            "Run_UI.bat",
            "Run_UI.vbs",
            "launcher/headless_windows_main.py",
            "src/telerobot/cli.py",
        )
        self.assertEqual(
            MODULE.windows_release_files(files),
            (
                "launcher/headless_windows_main.py",
                "Run_UI.bat",
                "Run_UI.vbs",
                "src/telerobot/cli.py",
            ),
        )

    def test_audit_detects_personal_paths_email_and_generated_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "bad.py").write_text(
                "owner='person@example.com'\npath='/home/alice/project'\n",
                encoding="utf-8",
            )
            findings = MODULE.audit_files(root, ("bad.py", "runtime_settings.yaml"))
        reasons = {finding.reason for finding in findings}
        self.assertIn("personal email address is present", reasons)
        self.assertIn("machine-specific WSL user path is present", reasons)
        self.assertIn("generated or machine-local file is tracked", reasons)


if __name__ == "__main__":
    unittest.main()

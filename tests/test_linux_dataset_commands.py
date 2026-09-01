import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.linux_dataset_commands import (  # noqa: E402
    build_linux_dataset_validation_command,
)


class LinuxDatasetCommandTests(unittest.TestCase):
    def test_quick_and_deep_commands_are_native_argv(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dataset = root / "datasets" / "recorded" / "demo"
            python = root / ".venv" / "bin" / "python"

            quick = build_linux_dataset_validation_command(
                root, python, "quick", dataset
            )
            deep = build_linux_dataset_validation_command(
                root, python, "deep", dataset
            )

            self.assertEqual(quick[0], str(python))
            self.assertEqual(quick[1], str(root / "scripts" / "audit_dataset_motion.py"))
            self.assertEqual(deep[1], str(root / "scripts" / "validate_dataset.py"))
            self.assertEqual(quick[2:], [str(dataset), "--json"])
            self.assertNotIn("wsl.exe", quick)

    def test_fusion_validation_can_use_fast_structure_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dataset = root / "datasets" / "recorded" / "fused"
            command = build_linux_dataset_validation_command(
                root, root / ".venv" / "bin" / "python", "deep", dataset,
                structure_only=True,
            )
            self.assertEqual(command[-1], "--structure-only")

    def test_unknown_mode_fails_before_process_launch(self):
        with self.assertRaisesRegex(ValueError, "unsupported validation mode"):
            build_linux_dataset_validation_command(
                PROJECT_ROOT, sys.executable, "repair", PROJECT_ROOT
            )


if __name__ == "__main__":
    unittest.main()

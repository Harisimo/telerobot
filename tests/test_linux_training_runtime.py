import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.linux_training_runtime import (  # noqa: E402
    build_linux_policy_environment_command,
    build_linux_resume_inspector_command,
    build_linux_training_command,
    native_linux_path,
)


class LinuxTrainingRuntimeTests(unittest.TestCase):
    def test_training_command_is_direct_argv_without_shell_or_wsl(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            train_bin = root / ".venv" / "bin" / "lerobot-train"
            command = build_linux_training_command(
                str(root), str(train_bin), ["--steps=200", "--batch_size=8"],
                str(root / "logs"), str(root / "logs" / "run.log"),
            )

            self.assertEqual(
                command,
                [str(train_bin), "--steps=200", "--batch_size=8"],
            )
            self.assertNotIn("bash", command)
            self.assertNotIn("wsl", command)

    def test_resume_inspection_uses_native_python_and_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            python = root / ".venv" / "bin" / "python"
            checkpoint = root / "checkpoints" / "000200"
            command = build_linux_resume_inspector_command(
                root, python, checkpoint, prepare=True
            )

            self.assertEqual(command[0], str(python))
            self.assertEqual(
                command[1], str(root / "scripts" / "prepare_training_resume.py")
            )
            self.assertEqual(command[2:], ["--checkpoint", str(checkpoint), "--prepare"])

    def test_policy_environment_check_is_a_native_no_download_command(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            python = root / ".venv" / "bin" / "python"
            self.assertEqual(
                build_linux_policy_environment_command(root, python, "pi0"),
                [str(python), str(root / "scripts" / "check_policy_environment.py"), "--policy", "pi0"],
            )

    def test_empty_native_path_stays_empty_and_unknown_arguments_fail_closed(self):
        self.assertEqual(native_linux_path(""), "")
        with self.assertRaisesRegex(ValueError, "non-empty"):
            build_linux_training_command("/project", "/venv/bin/train", [""], "/log", "/log/x")
        with self.assertRaisesRegex(ValueError, "Python executable"):
            build_linux_resume_inspector_command("/project", "", "/checkpoint")


if __name__ == "__main__":
    unittest.main()

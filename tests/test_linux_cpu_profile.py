import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "install"))

from linux_cpu_profile import (  # noqa: E402
    CPU_FRAMEWORK_PINS,
    LINUX_ONLY_PINS,
    LinuxCpuProfileError,
    build_linux_cpu_requirements,
    main,
    validate_linux_cpu_requirements,
)


class LinuxCpuProfileTests(unittest.TestCase):
    def test_real_lock_builds_exact_profile_without_gpu_packages(self):
        source = PROJECT_ROOT / "install" / "requirements-wsl-lock.txt"
        requirements = build_linux_cpu_requirements(
            source.read_text(encoding="utf-8").splitlines()
        )

        self.assertIn("lerobot==0.6.1", requirements)
        self.assertIn("qrcode==8.2", requirements)
        self.assertFalse(any(line.startswith("nvidia-") for line in requirements))
        self.assertFalse(any(line.startswith("cuda-") for line in requirements))
        self.assertFalse(any(line.startswith("triton==") for line in requirements))
        for package in CPU_FRAMEWORK_PINS:
            self.assertFalse(any(line.startswith(package + "==") for line in requirements))

    def test_source_framework_versions_must_match_cpu_profile(self):
        with self.assertRaisesRegex(LinuxCpuProfileError, "torch==2.10.0"):
            build_linux_cpu_requirements(["torch==2.9.0", "torchvision==0.25.0"])

    def test_malformed_and_duplicate_pins_fail_closed(self):
        with self.assertRaisesRegex(LinuxCpuProfileError, "exact package pin"):
            build_linux_cpu_requirements(["torch>=2", "torchvision==0.25.0"])
        with self.assertRaisesRegex(LinuxCpuProfileError, "duplicate"):
            build_linux_cpu_requirements(
                ["torch==2.10.0", "torchvision==0.25.0", "PyYAML==1", "pyyaml==1"]
            )

    def test_validator_rejects_gpu_or_embedded_framework_wheels(self):
        required = [f"{name}=={version}" for name, version in LINUX_ONLY_PINS.items()]
        with self.assertRaisesRegex(LinuxCpuProfileError, "GPU packages"):
            validate_linux_cpu_requirements(required + ["nvidia-cuda-runtime-cu12==1"])
        with self.assertRaisesRegex(LinuxCpuProfileError, "CPU framework wheels"):
            validate_linux_cpu_requirements(required + ["torch==2.10.0"])

    def test_cli_writes_a_pip_compatible_generated_lock(self):
        source = PROJECT_ROOT / "install" / "requirements-wsl-lock.txt"
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "linux.txt"
            self.assertEqual(
                main(["--source", str(source), "--output", str(output), "--check"]),
                0,
            )
            body = output.read_text(encoding="utf-8")
            self.assertIn("# Generated from", body)
            self.assertIn("lerobot==0.6.1\n", body)
            self.assertIn("qrcode==8.2\n", body)


if __name__ == "__main__":
    unittest.main()

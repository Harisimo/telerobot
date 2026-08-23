"""Build and validate TeLeRobot's deterministic CPU-only Linux package set.

The proven WSL environment remains the source of exact application package
versions.  This module removes the CUDA-enabled PyTorch stack and adds the one
native-dashboard dependency that is installed on Windows rather than in WSL.
It never installs packages; ``setup_linux.sh`` owns that explicit operation.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Iterable


CPU_INDEX_URL = "https://download.pytorch.org/whl/cpu"
CPU_FRAMEWORK_PINS = {
    "torch": "2.10.0",
    "torchvision": "0.25.0",
}
LINUX_ONLY_PINS = {"qrcode": "8.2"}
EXCLUDED_PACKAGES = frozenset({"cuda-bindings", "cuda-pathfinder", "triton"})
_PIN = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;]+)$")
_CANONICAL_SEPARATOR = re.compile(r"[-_.]+")


class LinuxCpuProfileError(ValueError):
    """Raised when the committed source lock cannot produce a safe profile."""


def canonical_package_name(name: str) -> str:
    return _CANONICAL_SEPARATOR.sub("-", name).lower()


def _pins(lines: Iterable[str]) -> list[tuple[str, str, str]]:
    parsed = []
    seen = set()
    for line_number, raw_line in enumerate(lines, 1):
        # The legacy PowerShell-generated lock carries a UTF-8 BOM.
        line = raw_line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        match = _PIN.fullmatch(line)
        if match is None:
            raise LinuxCpuProfileError(
                f"line {line_number} is not an exact package pin: {line!r}"
            )
        name, version = match.groups()
        canonical = canonical_package_name(name)
        if canonical in seen:
            raise LinuxCpuProfileError(f"duplicate package pin: {canonical}")
        seen.add(canonical)
        parsed.append((canonical, name, version))
    return parsed


def build_linux_cpu_requirements(lines: Iterable[str]) -> tuple[str, ...]:
    """Return exact non-framework pins with all CUDA packages removed."""
    parsed = _pins(lines)
    versions = {canonical: version for canonical, _name, version in parsed}
    for package, expected in CPU_FRAMEWORK_PINS.items():
        actual = versions.get(package)
        if actual != expected:
            raise LinuxCpuProfileError(
                f"source lock must pin {package}=={expected}; found {actual or 'nothing'}"
            )

    output = []
    for canonical, name, version in parsed:
        if canonical in CPU_FRAMEWORK_PINS:
            continue
        if canonical in EXCLUDED_PACKAGES or canonical.startswith("nvidia-"):
            continue
        output.append(f"{name}=={version}")
    output.extend(f"{name}=={version}" for name, version in LINUX_ONLY_PINS.items())
    validate_linux_cpu_requirements(output)
    return tuple(output)


def validate_linux_cpu_requirements(lines: Iterable[str]) -> None:
    parsed = _pins(lines)
    names = {canonical for canonical, _name, _version in parsed}
    unsafe = sorted(
        name
        for name in names
        if name in EXCLUDED_PACKAGES or name.startswith("nvidia-")
    )
    if unsafe:
        raise LinuxCpuProfileError(
            "CPU profile contains GPU packages: " + ", ".join(unsafe)
        )
    framework = sorted(names.intersection(CPU_FRAMEWORK_PINS))
    if framework:
        raise LinuxCpuProfileError(
            "CPU framework wheels must be installed from the CPU index: "
            + ", ".join(framework)
        )
    missing = sorted(set(LINUX_ONLY_PINS).difference(names))
    if missing:
        raise LinuxCpuProfileError(
            "CPU profile is missing Linux dashboard packages: " + ", ".join(missing)
        )


def _render(requirements: Iterable[str]) -> str:
    header = (
        "# Generated from requirements-wsl-lock.txt by linux_cpu_profile.py.\n"
        "# PyTorch CPU wheels are installed separately from the official CPU index.\n"
    )
    return header + "\n".join(requirements) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    requirements = build_linux_cpu_requirements(
        args.source.read_text(encoding="utf-8").splitlines()
    )
    if args.output is not None:
        args.output.write_text(_render(requirements), encoding="utf-8")
    if args.check or args.output is None:
        excluded_count = len(_pins(args.source.read_text(encoding="utf-8").splitlines())) - len(requirements) + len(LINUX_ONLY_PINS)
        print(
            f"Linux CPU profile valid: {len(requirements)} exact packages; "
            f"{excluded_count} GPU/framework packages replaced."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

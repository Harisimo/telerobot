"""Audit tracked files and define the future clean Windows release payload."""

from __future__ import annotations

import argparse
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable


DEVELOPMENT_ONLY_PREFIXES = (".agents/", "tests/")
DEVELOPMENT_ONLY_FILES = frozenset({".gitignore", "ROADMAP.md", "poetry.lock"})
GENERATED_PARTS = frozenset(
    {
        ".git",
        ".pytest_cache",
        "__pycache__",
        ".runtime",
        "_runtime",
        "checkpoints",
        "datasets",
        "dist-windows",
        "release",
        "ssl_cert",
    }
)
GENERATED_NAMES = frozenset({"config.yaml", "runtime_settings.yaml"})
GENERATED_SUFFIXES = frozenset({".key", ".log", ".mp4", ".pyc", ".zip"})
TEXT_SUFFIXES = frozenset(
    {
        ".bat", ".css", ".html", ".ini", ".js", ".json", ".md",
        ".ps1", ".py", ".toml", ".txt", ".yaml", ".yml",
        ".vbs",
    }
)

_EMAIL = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
_WINDOWS_USER = re.compile(r"[A-Z]:[\\/]Users[\\/]([^\\/\s<>:\"|?*]+)", re.I)
_WSL_USER = re.compile(r"/home/([A-Za-z0-9._-]+)")
_GENERIC_USERS = frozenset({"...", "p", "test", "ubuntu", "user"})


@dataclass(frozen=True)
class Finding:
    path: str
    reason: str


def tracked_files(root: Path) -> tuple[str, ...]:
    completed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return tuple(
        item.decode("utf-8", errors="surrogateescape")
        for item in completed.stdout.split(b"\0")
        if item
    )


def is_generated_path(relative_path: str) -> bool:
    path = PurePosixPath(relative_path)
    return (
        bool(GENERATED_PARTS.intersection(path.parts))
        or path.name in GENERATED_NAMES
        or path.suffix.lower() in GENERATED_SUFFIXES
    )


def windows_release_files(files: Iterable[str]) -> tuple[str, ...]:
    """Return tracked files suitable for the later end-user Windows package."""
    selected = []
    for name in files:
        normalized = name.replace("\\", "/")
        if normalized in DEVELOPMENT_ONLY_FILES:
            continue
        if normalized.startswith(DEVELOPMENT_ONLY_PREFIXES):
            continue
        if is_generated_path(normalized):
            continue
        selected.append(normalized)
    return tuple(sorted(selected, key=str.casefold))


def audit_files(root: Path, files: Iterable[str]) -> tuple[Finding, ...]:
    findings: list[Finding] = []
    for name in files:
        normalized = name.replace("\\", "/")
        if is_generated_path(normalized):
            findings.append(Finding(normalized, "generated or machine-local file is tracked"))
            continue
        path = root / Path(normalized)
        if path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "BEGIN " + "PRIVATE KEY" in text:
            findings.append(Finding(normalized, "private-key material is present"))
        if normalized.startswith("tests/"):
            continue
        if _EMAIL.search(text):
            findings.append(Finding(normalized, "personal email address is present"))
        for match in _WINDOWS_USER.finditer(text):
            if match.group(1).casefold() not in _GENERIC_USERS:
                findings.append(Finding(normalized, "machine-specific Windows user path is present"))
                break
        for match in _WSL_USER.finditer(text):
            if match.group(1).casefold() not in _GENERIC_USERS:
                findings.append(Finding(normalized, "machine-specific WSL user path is present"))
                break
    return tuple(findings)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--list-release-files", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    files = tracked_files(root)
    findings = audit_files(root, files)
    if findings:
        for finding in findings:
            print(f"{finding.path}: {finding.reason}")
        return 1
    release_files = windows_release_files(files)
    if args.list_release_files:
        print("\n".join(release_files))
    else:
        print(
            f"Release hygiene passed: {len(files)} source candidates, "
            f"{len(release_files)} distributable files."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

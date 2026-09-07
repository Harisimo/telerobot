"""Fast, stdlib-only startup checks for the Windows dashboard launcher."""

from __future__ import annotations

import importlib.util
import ssl
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .dashboard_assets import dashboard_asset_relative_paths, validate_dashboard_asset_manifest


@dataclass(frozen=True)
class PreflightResult:
    failures: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.failures


def check_windows_runtime(
    root: str | Path,
    *,
    module_available: Callable[[str], bool] | None = None,
) -> PreflightResult:
    """Check only resources required to open the management dashboard."""
    root = Path(root).resolve()
    finder = module_available or (lambda name: importlib.util.find_spec(name) is not None)
    failures: list[str] = []
    if sys.version_info < (3, 10):
        failures.append("Windows Python 3.10 or newer is required")
    for module, package in (("yaml", "PyYAML"),):
        try:
            available = finder(module)
        except (ImportError, ModuleNotFoundError, ValueError):
            available = False
        if not available:
            failures.append(f"Windows package {package} is missing")
    # Never silently borrow a runtime from a neighboring checkout.  The
    # desktop launcher is often copied as a worktree, and `_runtime` may be a
    # junction left behind by that copy.  Running that environment can load a
    # different package tree/assets than the launcher the user started.
    runtime_env = root / "_runtime" / "windows-venv"
    if runtime_env.exists():
        try:
            resolved_runtime = runtime_env.resolve()
            resolved_root = root.resolve()
            if resolved_runtime != resolved_root and resolved_root not in resolved_runtime.parents:
                failures.append(
                    "Windows runtime environment resolves outside the active project root: "
                    f"{resolved_runtime}"
                )
        except OSError:
            failures.append("Windows runtime environment path cannot be resolved safely")
    for relative in ("launcher/headless_windows_main.py", *dashboard_asset_relative_paths()):
        if not (root / relative).is_file():
            failures.append(f"Program file is missing: {relative}")
    try:
        validate_dashboard_asset_manifest(root)
    except (OSError, UnicodeError, ValueError) as exc:
        failures.append(f"Dashboard asset manifest is invalid: {exc}")
    certificate = root / "ssl_cert" / "server.crt"
    private_key = root / "ssl_cert" / "server.key"
    if not certificate.is_file() or not private_key.is_file():
        failures.append("Local HTTPS certificates are missing")
    else:
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certificate, private_key)
        except (OSError, ssl.SSLError, ValueError):
            failures.append("Local HTTPS certificate and private key do not match")
    return PreflightResult(tuple(failures))


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    result = check_windows_runtime(root)
    if result.ready:
        print("[OK] TeLeRobot Windows runtime is ready.")
        return 0
    print("TeLeRobot cannot start because its local installation needs repair:")
    for failure in result.failures:
        print(f"  - {failure}")
    print("Run Setup_TeLeRobot.bat, then try Run_UI.bat again.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

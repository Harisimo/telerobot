"""Authoritative manifest for the local desktop dashboard assets.

The dashboard is served as a small set of same-origin files rather than a
bundled application.  Keep the complete entry page and transitive module
graph here so serving, provenance, and startup preflight cannot drift apart.
"""

from __future__ import annotations

import re
from pathlib import Path

# The stylesheet and entry page are included because they are local page
# assets; closure validation below follows the entry module's real imports.
DASHBOARD_ENTRY_MODULE = "app.js"
DASHBOARD_ASSET_MANIFEST = (
    "index.html",
    DASHBOARD_ENTRY_MODULE,
    "dashboard_core.js",
    "dashboard_view.js",
    "edit_guard.js",
    "styles.css",
)

# The root URL is an alias for index.html; all other dashboard URLs use the
# asset filename directly.  Consumers should use this derived mapping rather
# than maintaining a second route or filename allowlist.
DASHBOARD_ASSET_ROUTES = {
    "/": "index.html",
    **{f"/{name}": name for name in DASHBOARD_ASSET_MANIFEST},
}

_LOCAL_JS_IMPORT = re.compile(
    r"\b(?:from\s+|import\s*(?:\(\s*)?)[\"'](\./[^\"']+\.js)[\"']"
)


def dashboard_asset_relative_paths() -> tuple[str, ...]:
    """Return manifest paths relative to the repository root for preflight."""

    return tuple(f"launcher/web_dashboard/{name}" for name in DASHBOARD_ASSET_MANIFEST)


def validate_dashboard_asset_manifest(root: str | Path) -> None:
    """Fail if the manifest or the entry module's local import graph is incomplete."""

    validate_dashboard_asset_directory(Path(root).resolve() / "launcher" / "web_dashboard")


def validate_dashboard_asset_directory(directory: str | Path) -> None:
    """Validate a dashboard asset directory against the shared manifest."""

    dashboard_dir = Path(directory).resolve()
    manifest_names = set(DASHBOARD_ASSET_MANIFEST)
    for name in DASHBOARD_ASSET_MANIFEST:
        path = dashboard_dir / name
        if path.parent != dashboard_dir or not path.is_file():
            raise ValueError(f"Dashboard asset is missing: launcher/web_dashboard/{name}")

    pending = [DASHBOARD_ENTRY_MODULE]
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        source = (dashboard_dir / name).read_text(encoding="utf-8")
        for relative in _LOCAL_JS_IMPORT.findall(source):
            imported = relative[2:]
            if imported not in manifest_names:
                raise ValueError(
                    "Dashboard module is not in the asset manifest: "
                    f"launcher/web_dashboard/{imported}"
                )
            pending.append(imported)

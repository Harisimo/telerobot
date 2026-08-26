"""Small test-only helpers for platform and optional-runtime boundaries."""

from __future__ import annotations

import importlib.util
import os
import stat
import unittest
from pathlib import Path


TELEROBOT_RUNTIME_MODULES = (
    "yaml",
    "cv2",
    "numpy",
    "lerobot",
    "torch",
    "aiortc",
    "av",
    "aiohttp",
    "aiohttp_cors",
    "websockets",
)


def module_available(module_name: str) -> bool:
    """Return whether an importable module is present without importing it."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        # Some dependency tests install a deliberate module stub with no
        # import spec. Treat that state as unavailable for guarded suites.
        return False


def skip_unless_modules(*module_names: str, purpose: str = "optional runtime"):
    """Skip only the test scope that genuinely needs unavailable modules."""
    missing = tuple(name for name in module_names if not module_available(name))
    if missing:
        reason = f"{purpose} requires unavailable module(s): {', '.join(missing)}"
    else:
        reason = ""
    return unittest.skipUnless(not missing, reason)


def assert_private_file(testcase: unittest.TestCase, path: Path) -> None:
    """Check the strongest private-file property Python exposes on this OS.

    POSIX exposes owner/group/other mode bits, so the exact 0600 contract is
    asserted there. Windows Python maps ``chmod`` to the read-only attribute;
    owner-only ACL state is not represented by ``st_mode`` and is governed by
    the NTFS ACL inherited by the runtime directory. The Windows assertion
    therefore verifies that the handoff file is readable and writable rather
    than applying a Unix-only numeric expectation.
    """
    mode = stat.S_IMODE(path.stat().st_mode)
    if os.name == "nt":
        testcase.assertTrue(mode & stat.S_IREAD)
        testcase.assertTrue(mode & stat.S_IWRITE)
    else:
        testcase.assertEqual(mode, 0o600)

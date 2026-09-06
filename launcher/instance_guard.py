"""Windows process-lifetime guard for the TeLeRobot launcher.

A named mutex is preferable to a lock file here: Windows releases the mutex
automatically if the launcher crashes, so a stale file can never block the
next safe launch.
"""

from __future__ import annotations

import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol


MUTEX_NAME = r"Local\TeLeRobotLauncher"
ERROR_ALREADY_EXISTS = 183


def project_mutex_name(project_root: str | Path) -> str:
    """Return a stable Windows mutex name unique to one checkout."""
    canonical = str(Path(project_root).resolve()).casefold().encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()[:24]
    return rf"Local\TeLeRobotLauncher-{digest}"


class _Kernel32(Protocol):
    def CreateMutexW(self, security_attributes, initial_owner, name): ...

    def CloseHandle(self, handle): ...


@dataclass
class LauncherInstanceGuard:
    """Own a mutex handle until the launcher exits or intentionally restarts."""

    _kernel32: _Kernel32 | None = None
    _handle: object | None = None

    @property
    def acquired(self) -> bool:
        return self._handle is not None or self._kernel32 is None

    def close(self) -> None:
        """Release the mutex once.  Closing twice is deliberately harmless."""
        if self._kernel32 is not None and self._handle is not None:
            handle, self._handle = self._handle, None
            self._kernel32.CloseHandle(handle)


def _load_kernel32():
    """Return kernel32 with pointer-safe signatures configured."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def acquire_launcher_instance(
    *,
    platform: str | None = None,
    kernel32: _Kernel32 | None = None,
    get_last_error: Callable[[], int] | None = None,
    mutex_name: str = MUTEX_NAME,
) -> LauncherInstanceGuard | None:
    """Acquire the Windows launcher mutex, or return ``None`` if it is held.

    Non-Windows callers receive a no-op guard.  Dependency injection keeps
    this behavior fully testable from WSL without calling Windows APIs.
    """
    if (sys.platform if platform is None else platform) != "win32":
        return LauncherInstanceGuard()

    if kernel32 is None:
        kernel32 = _load_kernel32()
    if get_last_error is None:
        import ctypes

        get_last_error = ctypes.get_last_error

    handle = kernel32.CreateMutexW(None, False, mutex_name)
    last_error = int(get_last_error())
    if not handle:
        raise OSError(last_error, "Could not create TeLeRobot launcher mutex")
    if last_error == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return LauncherInstanceGuard(kernel32, handle)

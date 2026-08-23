"""Shared dashboard-client presence tracking for headless launchers."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable


class DashboardPresenceMonitor:
    """Expire only after at least one dashboard client has been observed."""

    def __init__(
        self,
        timeout: float = 60.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if float(timeout) <= 0:
            raise ValueError("timeout must be positive")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.timeout = float(timeout)
        self.clock = clock
        self._lock = threading.RLock()
        self._last_seen: float | None = None

    def mark_seen(self) -> None:
        with self._lock:
            self._last_seen = float(self.clock())

    def expired(self) -> bool:
        with self._lock:
            return self._last_seen is not None and (
                float(self.clock()) - self._last_seen >= self.timeout
            )

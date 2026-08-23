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
        initial_timeout: float | None = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if float(timeout) <= 0:
            raise ValueError("timeout must be positive")
        if initial_timeout is not None and float(initial_timeout) <= 0:
            raise ValueError("initial_timeout must be positive or None")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.timeout = float(timeout)
        self.initial_timeout = (
            None if initial_timeout is None else float(initial_timeout)
        )
        self.clock = clock
        self._lock = threading.RLock()
        self._started_at = float(self.clock())
        self._last_seen: float | None = None

    def mark_seen(self) -> None:
        with self._lock:
            self._last_seen = float(self.clock())

    def expired(self) -> bool:
        with self._lock:
            now = float(self.clock())
            if self._last_seen is not None:
                return now - self._last_seen >= self.timeout
            return self.initial_timeout is not None and (
                now - self._started_at >= self.initial_timeout
            )

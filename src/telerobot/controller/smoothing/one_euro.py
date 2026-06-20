"""Small dependency-free One Euro filter implementation.

This adaptive low-pass filter smooths slow jitter while reducing delay during
faster intentional motion.
"""

from __future__ import annotations

import math
import time


class LowPassFilter:
    def __init__(self):
        self.initialized = False
        self.prev_filtered = 0.0

    def reset(self):
        self.initialized = False
        self.prev_filtered = 0.0

    def filter(self, value: float, alpha: float) -> float:
        value = float(value)

        if not self.initialized:
            self.initialized = True
            self.prev_filtered = value
            return value

        filtered = alpha * value + (1.0 - alpha) * self.prev_filtered
        self.prev_filtered = filtered
        return filtered


class OneEuroFilter:
    def __init__(
        self,
        min_cutoff: float = 1.0,
        beta: float = 0.0,
        d_cutoff: float = 1.0,
    ):
        self.min_cutoff = float(min_cutoff)
        self.beta = float(beta)
        self.d_cutoff = float(d_cutoff)

        self.x_filter = LowPassFilter()
        self.dx_filter = LowPassFilter()
        self.last_time = None

    def reset(self):
        self.x_filter.reset()
        self.dx_filter.reset()
        self.last_time = None

    @staticmethod
    def _alpha(dt: float, cutoff: float) -> float:
        dt = max(float(dt), 1e-6)
        cutoff = max(float(cutoff), 1e-6)
        tau = 1.0 / (2.0 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / dt)

    def filter(self, value: float, timestamp: float | None = None) -> float:
        now = time.time() if timestamp is None else float(timestamp)

        if self.last_time is None:
            self.last_time = now
            return self.x_filter.filter(float(value), 1.0)

        dt = max(now - self.last_time, 1e-6)
        self.last_time = now

        previous = self.x_filter.prev_filtered if self.x_filter.initialized else float(value)
        derivative = (float(value) - previous) / dt

        edx = self.dx_filter.filter(
            derivative,
            self._alpha(dt, self.d_cutoff),
        )

        cutoff = self.min_cutoff + self.beta * abs(edx)

        return self.x_filter.filter(
            float(value),
            self._alpha(dt, cutoff),
        )

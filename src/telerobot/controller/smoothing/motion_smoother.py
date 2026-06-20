"""Motion smoother for VR teleoperation target deltas."""

from __future__ import annotations

from .one_euro import OneEuroFilter
from .presets import DEFAULT_PRESET, get_preset, normalize_preset_name


class MotionSmoother:
    """Smooth target_x/y/z and target_wx/wy/wz without touching buttons/gripper."""

    TARGET_COUNT = 6

    def __init__(self, preset: str = DEFAULT_PRESET):
        self.preset_name = normalize_preset_name(preset)
        self.filters = []
        self.reset()

    def reset(self):
        preset = get_preset(self.preset_name)
        self.filters = [
            OneEuroFilter(
                min_cutoff=preset["min_cutoff"],
                beta=preset["beta"],
                d_cutoff=preset["d_cutoff"],
            )
            for _ in range(self.TARGET_COUNT)
        ]

    def set_preset(self, preset: str | None) -> bool:
        normalized = normalize_preset_name(preset)
        if normalized == self.preset_name:
            return False

        self.preset_name = normalized
        self.reset()
        return True

    @staticmethod
    def _apply_deadzone(value: float, threshold: float) -> float:
        value = float(value)
        threshold = max(float(threshold), 0.0)
        return 0.0 if abs(value) < threshold else value

    def smooth_targets(
        self,
        enabled: bool,
        targets: tuple[float, float, float, float, float, float],
        now: float | None = None,
        preset: str | None = None,
    ) -> tuple[float, float, float, float, float, float]:
        if preset is not None:
            self.set_preset(preset)

        preset_cfg = get_preset(self.preset_name)

        if not preset_cfg["enabled"]:
            return tuple(float(v) for v in targets)

        if not enabled:
            self.reset()
            return tuple(float(v) for v in targets)

        prepared = [
            self._apply_deadzone(targets[0], preset_cfg["position_deadzone"]),
            self._apply_deadzone(targets[1], preset_cfg["position_deadzone"]),
            self._apply_deadzone(targets[2], preset_cfg["position_deadzone"]),
            self._apply_deadzone(targets[3], preset_cfg["rotation_deadzone"]),
            self._apply_deadzone(targets[4], preset_cfg["rotation_deadzone"]),
            self._apply_deadzone(targets[5], preset_cfg["rotation_deadzone"]),
        ]

        return tuple(
            filt.filter(value, timestamp=now)
            for filt, value in zip(self.filters, prepared)
        )

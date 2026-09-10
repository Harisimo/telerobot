"""Plain, read-only session telemetry derived from existing backend logs."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any


# Anchored to the idle line prefix so a durable ``⏱ Recording loop`` line can
# never match.  ``visual changes:`` is the truthful current label; ``camera:``
# is kept so logs from older backends still parse.
_LOOP_RE = re.compile(
    r"^(?:⏱\s*)?Loop\s+(\d+)\s*\|.*?\b(?:visual changes|camera):\s*([^|]+)",
    re.IGNORECASE,
)
# Per-camera rate suffixes use ``FPS``; ``Hz`` remains accepted for older logs.
_FPS_RE = re.compile(
    r"([a-z][a-z0-9_ -]*?)\s+(\d+(?:\.\d+)?)\s*(?:fps|Hz)\b",
    re.IGNORECASE,
)
# Episode-end cadence line: only the ``FPS sampled`` dataset-sampling rate is
# captured.  The visually distinct rate is content-dependent and was wrongly
# stored here before.
_SAMPLED_HZ_RE = re.compile(
    r"([a-z][a-z0-9_ -]*?)\s+(\d+(?:\.\d+)?)\s*(?:FPS|Hz)\s+sampled\b",
    re.IGNORECASE,
)
# Legacy episode-end lines (from older backends) reported only the visual
# change rate as ``distinct FPS``; they remain parseable as a fallback.
_DISTINCT_FPS_RE = re.compile(
    r"([a-z][a-z0-9_ -]*?)\s+(\d+(?:\.\d+)?)\s+distinct\s+FPS\b",
    re.IGNORECASE,
)
_SAVED_RE = re.compile(r"\bEpisode\s+(\d+)\s+saved\s*\((\d+)\s+total frames\)", re.IGNORECASE)
_TOTAL_RE = re.compile(r"\bTotal episodes recorded:\s*(\d+)\b", re.IGNORECASE)
_TELEOP_METRICS_RE = re.compile(r"^⏱\s*Teleop metrics\s*\|\s*(.*)$")
_CAPTURE_START_RE = re.compile(r"^Quest capture started:\s*(.+)$")
_CAPTURE_STOP_RE = re.compile(
    r"^Quest capture stopped:\s*samples=(\d+)\s+path=(.+)$"
)


def _camera_rates(pattern: re.Pattern[str], value: str) -> dict[str, float]:
    rates: dict[str, float] = {}
    for name, fps in pattern.findall(value):
        role = name.strip().replace(" ", "_").lower()
        if role.endswith("_reader"):
            role = role[:-7]
        rates[role] = float(fps)
    return rates


@dataclass
class RuntimeTelemetry:
    """Truthful dashboard projection; it never controls robot or camera timing."""

    control_target_hz: int = 30
    clamp_events: int = 0
    session_active: bool = False
    loop_count: int | None = None
    camera_distinct_fps: dict[str, float] = field(default_factory=dict)
    recording_status: str = "disabled"
    episode_index: int | None = None
    saved_episodes: int = 0
    total_frames: int | None = None
    last_saved_camera_fps: dict[str, float] = field(default_factory=dict)
    teleop_metrics: dict[str, Any] | None = None
    # Retained after stop so the dashboard can inspect the completed session
    # without presenting its samples as live current-session state.
    last_session: dict[str, Any] | None = None
    last_session_ended_at: float | None = None
    capture: dict[str, Any] = field(
        default_factory=lambda: {"status": "stopped", "samples": 0, "last_path": None}
    )

    def begin_session(self, *, recording_enabled: bool) -> None:
        self.session_active = True
        self.loop_count = None
        self.clamp_events = 0
        self.camera_distinct_fps.clear()
        self.recording_status = "configured" if recording_enabled else "disabled"
        self.episode_index = None
        self.saved_episodes = 0
        self.total_frames = None
        self.last_saved_camera_fps.clear()
        self.teleop_metrics = None
        self.capture = {"status": "stopped", "samples": 0, "last_path": None}

    def end_session(self, *, failed: bool = False) -> None:
        if failed or self.recording_status == "recording":
            self.recording_status = "failed"
        self.last_session = self._current_dict()
        self.last_session_ended_at = time.time()
        self.session_active = False
        # An idle snapshot must not keep serving the previous session's last
        # loop/camera samples as if they were current.
        self.loop_count = None
        self.camera_distinct_fps.clear()
        self.teleop_metrics = None
        self.capture = {"status": "stopped", "samples": 0, "last_path": None}

    def _current_dict(self) -> dict[str, Any]:
        return {
            "control_target_hz": self.control_target_hz,
            "clamp_events": self.clamp_events,
            "control_cadence_kind": "fixed_scheduler_target",
            "session_active": self.session_active,
            "loop_count": self.loop_count,
            "camera_distinct_fps": dict(self.camera_distinct_fps),
            "recording_status": self.recording_status,
            "episode_index": self.episode_index,
            "saved_episodes": self.saved_episodes,
            "total_frames": self.total_frames,
            "last_saved_camera_fps": dict(self.last_saved_camera_fps),
            "teleop_metrics": dict(self.teleop_metrics) if self.teleop_metrics else None,
            "capture": dict(self.capture),
        }

    def consume(self, line: str) -> None:
        """Consume one existing user log line without changing its presentation."""
        text = str(line).strip()
        if "Relative goal position magnitude had to be clamped to be safe." in text:
            self.clamp_events += 1
        metrics_match = _TELEOP_METRICS_RE.match(text)
        if metrics_match:
            metrics: dict[str, Any] = {}
            for segment in metrics_match.group(1).split("|"):
                if "=" not in segment:
                    continue
                key, raw = (item.strip() for item in segment.split("=", 1))
                if raw == "unavailable":
                    metrics[key] = None
                else:
                    numeric = raw.removesuffix("Hz").removesuffix("ms").removesuffix("s")
                    try:
                        value = float(numeric)
                    except ValueError:
                        metrics[key] = raw
                    else:
                        metrics[key] = int(value) if value.is_integer() else value
            self.teleop_metrics = metrics
            if metrics.get("capture_active") == 1:
                duration = metrics.get("capture_duration")
                self.capture = {
                    "status": "capturing",
                    "samples": int(metrics.get("capture_samples", 0)),
                    "duration_s": float(duration) if isinstance(duration, (int, float)) else None,
                    "last_path": self.capture.get("last_path"),
                }
        capture_start = _CAPTURE_START_RE.match(text)
        if capture_start:
            self.capture = {
                "status": "capturing",
                "samples": 0,
                "duration_s": None,
                "last_path": capture_start.group(1).strip(),
            }
        capture_stop = _CAPTURE_STOP_RE.match(text)
        if capture_stop:
            self.capture = {
                "status": "stopped",
                "samples": int(capture_stop.group(1)),
                "duration_s": None,
                "last_path": capture_stop.group(2).strip(),
            }
        loop = _LOOP_RE.search(text)
        if loop:
            self.loop_count = int(loop.group(1))
            rates = _camera_rates(_FPS_RE, loop.group(2))
            if rates:
                self.camera_distinct_fps = rates

        if "Recording episode..." in text:
            self.recording_status = "recording"

        saved = _SAVED_RE.search(text)
        if saved:
            self.episode_index = int(saved.group(1))
            self.total_frames = int(saved.group(2))
            self.saved_episodes = max(self.saved_episodes, self.episode_index)
            self.recording_status = "finalized"

        if "Episode discarded. Previously saved episodes are unchanged." in text:
            self.recording_status = "configured"

        if "Dataset record error:" in text:
            self.recording_status = "failed"

        if text.startswith("Camera cadence:"):
            rates = _camera_rates(_SAMPLED_HZ_RE, text)
            if not rates:
                # Legacy backend lines (pre-truthful labels) reported only
                # the visual-change rate.  They still populate the field, but
                # a legacy value can never override the sampled rate on a
                # current-format line.
                rates = _camera_rates(_DISTINCT_FPS_RE, text)
            if rates:
                self.last_saved_camera_fps = rates

        total = _TOTAL_RE.search(text)
        if total:
            self.saved_episodes = int(total.group(1))

    def as_dict(self) -> dict[str, Any]:
        current = self._current_dict()
        current["last_session"] = dict(self.last_session) if self.last_session else None
        current["last_session_ended_at"] = self.last_session_ended_at
        return current

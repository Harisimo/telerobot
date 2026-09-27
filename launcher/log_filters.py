"""Log filtering and narrowly scoped normal-mode compaction rules."""

import ast
import re
import time


ROBOT_NO_RESPONSE_MESSAGE = (
    "Robot arm did not respond. Make sure its power supply is switched on "
    "and connected, then start the server again."
)

# Always hidden regardless of Debug Mode toggle.
# These are high-volume HTTP/access-log lines that are never useful in the
# launcher terminal.
ALWAYS_HIDDEN_KEYWORDS = [
    "Incoming request",
    "Response: 200",
    "aiohttp.access",
    "GET /",
]

CLAMP_WARNING_HEADER = "Relative goal position magnitude had to be clamped to be safe."

# E2.3 console cleanup: joint-clamp coalescing cadence for debug mode.
# Normal mode keeps dropping the vendor dump entirely; debug mode coalesces
# each complete multi-line vendor record into one concise line on streak
# start, then at most one summary per window while the streak stays active.
JOINT_CLAMP_SUMMARY_INTERVAL_S = 5.0
JOINT_CLAMP_ACTIVE_PREFIX = "⚠️ Joint clamp active"
JOINT_CLAMP_SETTLED_PREFIX = "⚠️ Joint clamp settled"
# E2.3A console cleanup: vendor EE-clamp coalescing cadence (debug mode).
# The vendor emits ONE single-line WARNING per frame while the EE target is
# rate-limited (``EE jump <n>m > <limit>m; rate-limited to the per-frame
# step ...``).  Debug mode coalesces those records with the same streak
# machinery as the joint clamp: one concise line on streak start, then at
# most one summary per window.  Normal mode drops the record entirely.
# The settled quiet gap reuses the same interval constant.
EE_CLAMP_ACTIVE_PREFIX = "⚠️ EE clamp active"
EE_CLAMP_SETTLED_PREFIX = "⚠️ EE clamp settled"
_EE_JUMP_RE = re.compile(
    r"EE jump\s+([0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)m\s*>\s*"
    r"([0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)m\s*;\s*"
    r"rate-limited to the per-frame step"
)
# Cap the joint list so a pathological dict repr can never widen the line.
_JOINT_CLAMP_MAX_JOINTS_SHOWN = 6
# Top-level ``'name': {`` keys of the vendor pprint dict body.  Used only
# when ``ast.literal_eval`` cannot parse the buffered payload.
_JOINT_CLAMP_KEY_RE = re.compile(r"'([^']+)'\s*:\s*\{")


# The backend emits this line frequently while teleoperation is running.  It
# contains the current camera estimate and loop cadence, so it is a status
# display rather than historical output.  Keep the recognizer deliberately
# narrow: ordinary log lines mentioning FPS must remain in the log history.
# The ``robot:`` suffix is the current idle form; the prior ``actual:`` and
# ``loop fps:`` labels remain accepted so older backends still coalesce.
# ``⏱ Recording loop`` lines deliberately do
# NOT match: recording-period timing is durable history and must be retained.
_LIVE_TELEMETRY_LINE = re.compile(
    r"^(?:(?:⏱\s*)?Loop\s+\d+\s*\|.*\b(?:loop\s+fps:|actual:|robot:)\s*|⏳\s*Training\b)",
    re.IGNORECASE,
)


def is_live_telemetry_line(clean_text):
    """Return whether *clean_text* is a replaceable live status line."""
    return bool(_LIVE_TELEMETRY_LINE.match(clean_text))


NORMAL_MODE_HIDDEN_KEYWORDS = [
    # The dashboard already renders startup progress. Keep the activity log
    # to durable milestones and actionable failures.
    "⏳ ",
    "⚠️ Windows camera connections changed; confirming saved roles.",
    "Camera roles need confirmation. Capturing Windows camera previews before server launch.",
    "Checking saved Windows camera roles before preview capture.",
    "Saved camera roles match the available Windows camera indexes.",
    "Saved camera roles match the scanned cameras. Resuming server launch.",
    "Camera roles saved.",
    ">> Scanning Windows for USB Devices",
    ">> Setting up Robot Arm",
    # Routine handoff/recording implementation details.
    "Released Camera BUSID",
    "Releasing selected cameras from WSL",
    "Streaming video encoding active",
    "Web dashboard:",
    "Remote dashboard executing:",
    "Remote dashboard queued:",
    "Headless supervisor event failed:",
    "Map:",
    "[camera-bridge]",
    "[camera-identities]",

    # Detailed USB/camera startup noise.
    "✨ Arm BUSID",
    "✨ Successfully attached Arm BUSID",
    "✨ Auto-detected Arm Port:",
    "✨ Camera BUSID",
    "✨ Successfully attached Camera BUSID",
    "attach attempt",
    "Pausing for 5 seconds",
    "Unlocking Camera Permissions",
    "OpenCV-validated camera devices detected",
    "(MJPG 640x480@30)",
    "(MJPG 640x480@60)",
    "Integrated Camera:",
    "→ index",

    # Bridge camera per-device startup/ready details.
    "Starting bridge for",
    "Bridge ready for",
    "Preparing selected cameras for Windows-native capture",
    "Camera ready for '",
    "Connecting camera '",
    "Retrying camera '",
    "after native preview handoff",
    "USB controller bandwidth",
    "URL cameras will be opened by TeLeRobot",
    "Camera configured: OpenCV-validated MJPG",
    "Windows MediaCapture",
    "CAP_MSMF",
    "CAP_DSHOW",

    # Runtime settings updates.
    "⚙️ Runtime controls updated:",
    "⚙️ VR runtime controls updated:",
    "⚙️ Runtime settings sent:",

    # The supervisor ingests this machine-readable live state before normal
    # presentation filtering, so the desktop performance panel remains live.
    # It is intentionally visible when Technical/Debug Mode is enabled.
    "⏱ Teleop metrics |",

    # Admin/UAC setup details.
    "Administrator permission is needed",
    "A Windows UAC prompt may appear",

    # Reset details.
    "Soft resetting robot to initial position",
    "Soft reset skipped",
    "Soft reset complete",
    "Soft reset stopped",

    # WebRTC connection details.
    "✅ WebRTC camera connected:",

    # Camera decoder noise from MJPG streams.
    "Corrupt JPEG data",
    "premature end of data segment",
    "found marker",
    "extraneous bytes before marker",

    # Server/network internals.
    # The concise WebXR-ready milestone is the normal-mode presentation. Keep
    # the protocol/address breakdown available in Technical/Debug Mode logs.
    "🔒 HTTPS WebXR server started",
    "🎥 HTTP WebXR server started",
    "🌐 Access address:",
    "✅ SSL enabled with",
    "✅ SSL enabled for WebSocket server",
    "🚀 Starting websocket server thread",
    "🌐 WebSocket server listening on",
    "✅ WebSocket server is ready",
    "WebRTC Camera Server started",
    "server listening on",
    "Returning WebRTC answer",
    "Connection state for",
    "ICE gathering state",
    "aioice.ice",
    "Check CandidatePair",

    # The native camera service is an implementation detail; camera readiness
    # and genuine startup failures remain visible in normal mode.
    "✅ Windows Native Camera Service Active: cameras remain on Windows.",

    # Encoder noise from video streams.
    "[libvpx @",
    "[libx264 @",
    "Auto-inserting h264_mp4toannexb bitstream filter",
    "Starting second pass: moving the moov atom",
]


def should_hide_log_line(clean_text, debug_enabled=False):
    """Return True if a terminal line should be hidden."""
    if any(spam in clean_text for spam in ALWAYS_HIDDEN_KEYWORDS):
        return True

    if not debug_enabled and any(spam in clean_text for spam in NORMAL_MODE_HIDDEN_KEYWORDS):
        return True

    return False


def _parse_joint_clamp_payload(payload_lines):
    """Parse a buffered vendor clamp dict body without ever raising.

    Returns ``(joints, max_correction)`` where ``joints`` is a sorted tuple
    of joint names and ``max_correction`` is the largest
    ``|original goal_pos - safe goal_pos|`` correction, or ``None`` when it
    cannot be determined cheaply.  A suppressed record must never leak a
    partial dict, so callers emit only these summaries.
    """
    try:
        text = "\n".join(payload_lines)
        parsed = ast.literal_eval(text)
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        parsed = None
    except Exception:
        parsed = None
    if isinstance(parsed, dict) and parsed:
        joints = sorted(str(key) for key in parsed)
        best = None
        try:
            for entry in parsed.values():
                if not isinstance(entry, dict):
                    continue
                original = entry.get("original goal_pos")
                safe = entry.get("safe goal_pos")
                if isinstance(original, bool) or isinstance(safe, bool):
                    continue
                if isinstance(original, (int, float)) and isinstance(safe, (int, float)):
                    correction = abs(float(original) - float(safe))
                    best = correction if best is None else max(best, correction)
        except Exception:
            best = None
        return tuple(joints), best
    try:
        keys = _JOINT_CLAMP_KEY_RE.findall("\n".join(payload_lines))
        seen = sorted(set(keys))
        return tuple(seen), None
    except Exception:
        return (), None


def _format_joint_names(joints):
    names = [str(name) for name in (joints or [])]
    if not names:
        return "unknown"
    if len(names) > _JOINT_CLAMP_MAX_JOINTS_SHOWN:
        shown = ",".join(names[:_JOINT_CLAMP_MAX_JOINTS_SHOWN])
        return f"{shown},+{len(names) - _JOINT_CLAMP_MAX_JOINTS_SHOWN} more"
    return ",".join(names)


def _parse_ee_jump_line(clean_text):
    """Parse a vendor EE rate-limit record without ever raising.

    Returns ``(n_m, limit_m)`` in metres, or ``None`` when *clean_text*
    is not the exact single-line vendor record.  The match is a tolerant
    ``search`` anchored to the recognizable signature
    ``EE jump <num>m > <num>m; rate-limited to the per-frame step`` so
    logger prefixes (``WARNING:...:``) and the trailing parenthetical do
    not affect recognition.  Any other line from the same vendor logger
    returns ``None`` and must pass through unchanged.
    """
    try:
        match = _EE_JUMP_RE.search(clean_text or "")
        if not match:
            return None
        n_m = float(match.group(1))
        limit_m = float(match.group(2))
        return n_m, limit_m
    except Exception:
        return None


def _format_ee_mm(metres):
    """Format a metre value as compact millimetres (``%g`` style)."""
    try:
        return f"{float(metres) * 1000.0:g}"
    except Exception:
        return "unknown"


def _format_ee_clamp_line(streak, *, first):
    try:
        limit_mm = streak.get("limit_mm")
        if limit_mm is None:
            limit_text = "unknown"
        else:
            limit_text = f"{float(limit_mm):g}mm/tick"
    except Exception:
        limit_text = "unknown"
    try:
        requested_mm = streak.get("window_max_mm")
        if requested_mm is None:
            requested_mm = streak.get("max_requested_mm")
        if requested_mm is None:
            requested_text = "unknown"
        else:
            requested_text = f"{float(requested_mm):g}mm"
    except Exception:
        requested_text = "unknown"
    if first:
        return (
            f"{EE_CLAMP_ACTIVE_PREFIX} | events=1 | "
            f"limit={limit_text} | max_requested={requested_text}"
        )
    window = streak.get("window", 0)
    return (
        f"{EE_CLAMP_ACTIVE_PREFIX} | "
        f"events={window}/{JOINT_CLAMP_SUMMARY_INTERVAL_S:.0f}s | "
        f"limit={limit_text} | max_requested={requested_text}"
    )


def _format_joint_clamp_line(kind, streak, *, first):
    joints_text = _format_joint_names(streak.get("joints") or [])
    max_correction = streak.get("max_correction")
    if max_correction is not None:
        correction_text = f" | max_correction={max_correction:.2f}"
    else:
        correction_text = ""
    if kind == "joint":
        prefix = JOINT_CLAMP_ACTIVE_PREFIX
    else:
        prefix = JOINT_CLAMP_ACTIVE_PREFIX
    if first:
        return f"{prefix} | joints={joints_text} | events=1{correction_text}"
    window = streak.get("window", 0)
    return (
        f"{prefix} | joints={joints_text} | "
        f"events={window}/{JOINT_CLAMP_SUMMARY_INTERVAL_S:.0f}s{correction_text}"
    )


class NormalModeLogCompactor:
    """Buffer tracebacks until they can be safely classified at process exit."""

    def __init__(self, *, now_monotonic=None):
        self._now_monotonic = now_monotonic or time.monotonic
        self.reset()

    def reset(self):
        self._traceback_lines = None
        self._clamp_warning_lines = None
        # E2.3/E2.3A debug-mode clamp streak state, keyed by record kind
        # ("joint" for the multi-line vendor dict dump, "ee" for the
        # single-line vendor EE rate-limit record).  Normal mode never
        # consults it.
        self._joint_clamp_streaks = {}

    def feed(self, clean_text, *, debug_enabled=False, now_monotonic=None):
        """Return displayable lines; normal-mode tracebacks wait for ``flush``."""
        now = now_monotonic if now_monotonic is not None else self._now_monotonic()
        ee_parsed = _parse_ee_jump_line(clean_text)
        if ee_parsed is not None:
            # The vendor EE rate-limit record is a single physical line
            # (console soft-wrap is not a second record).  Never emit it
            # raw while coalescing; any non-matching line from the same
            # vendor logger falls through to the normal paths below.
            if not debug_enabled:
                return []
            joint_settled = self._take_joint_clamp_settled("joint", now)
            return joint_settled + self._emit_ee_clamp_event(
                ee_parsed[0], ee_parsed[1], now
            )
        if debug_enabled:
            if self._clamp_warning_lines is not None:
                self._clamp_warning_lines.append(clean_text)
                if len(self._clamp_warning_lines) == 2 and not clean_text.lstrip().startswith("{"):
                    # Orphan: the buffered header was not a vendor clamp
                    # dump.  Pass both lines through raw so nothing is
                    # swallowed and no partial dict can leak on its own.
                    header = self._clamp_warning_lines[0]
                    self._clamp_warning_lines = None
                    settled = self._take_joint_clamp_settled("joint", now)
                    ee_settled = self._take_ee_clamp_settled(now)
                    return settled + ee_settled + [header, clean_text]
                if self._clamp_warning_complete():
                    payload = (self._clamp_warning_lines or [])[1:]
                    self._clamp_warning_lines = None
                    ee_settled = self._take_ee_clamp_settled(now)
                    return ee_settled + self._emit_joint_clamp_event("joint", payload, now)
                return []
            if clean_text.endswith(CLAMP_WARNING_HEADER):
                self._clamp_warning_lines = [clean_text]
                return []
            settled = self._take_joint_clamp_settled("joint", now)
            ee_settled = self._take_ee_clamp_settled(now)
            buffered = self._take_buffer()
            return settled + ee_settled + buffered + [clean_text]

        if self._clamp_warning_lines is not None:
            self._clamp_warning_lines.append(clean_text)
            # Native pprint always starts its continuation with the opening
            # dict brace.  Do not let an unrelated warning containing braces
            # become indistinguishable from that continuation.
            if len(self._clamp_warning_lines) == 2 and not clean_text.lstrip().startswith("{"):
                self._clamp_warning_lines = None
                return [clean_text]
            if self._clamp_warning_complete():
                self._clamp_warning_lines = None
            return []
        if clean_text.endswith(CLAMP_WARNING_HEADER):
            self._clamp_warning_lines = [clean_text]
            return []

        if self._traceback_lines is not None:
            self._traceback_lines.append(clean_text)
            return []
        if clean_text.startswith("Traceback (most recent call last):"):
            self._traceback_lines = [clean_text]
            return []
        return [clean_text]

    def flush(self, *, debug_enabled=False):
        """Return ``(lines, compacted_robot_failure)`` for buffered output."""
        buffered = self._take_buffer()
        # A truncated native clamp dump must never leak an orphan pprint line.
        self._clamp_warning_lines = None
        if not buffered:
            return [], False
        if not debug_enabled and self._is_all_expected_feetech_motors_missing(buffered):
            return [ROBOT_NO_RESPONSE_MESSAGE], True
        return buffered, False

    def _take_clamp_buffer(self):
        buffered = self._clamp_warning_lines or []
        self._clamp_warning_lines = None
        return buffered

    def _clamp_warning_complete(self):
        lines = self._clamp_warning_lines or []
        if len(lines) == 1:
            return False
        payload = lines[1:]
        depth = sum(line.count("{") - line.count("}") for line in payload)
        return depth <= 0

    def _emit_joint_clamp_event(self, kind, payload_lines, now):
        """Coalesce one complete vendor clamp record (debug mode only).

        The pprint dict body is never emitted.  Streak start produces one
        concise line; while active, at most one summary per
        ``JOINT_CLAMP_SUMMARY_INTERVAL_S`` window.  Never raises: a fragile
        payload falls back to counts with joint names unknown.
        """
        try:
            joints, max_correction = _parse_joint_clamp_payload(payload_lines)
        except Exception:
            joints, max_correction = (), None
        try:
            streak = self._joint_clamp_streaks.get(kind)
            if streak is None:
                streak = {
                    "active": False,
                    "total": 0,
                    "window": 0,
                    "joints": [],
                    "max_correction": None,
                    "last_emit_at": None,
                    "last_event_at": None,
                }
                self._joint_clamp_streaks[kind] = streak
            for name in joints:
                if name not in streak["joints"]:
                    streak["joints"].append(name)
            if max_correction is not None:
                previous = streak["max_correction"]
                streak["max_correction"] = (
                    max_correction if previous is None else max(previous, max_correction)
                )
            streak["total"] += 1
            streak["window"] += 1
            streak["last_event_at"] = now
            if not streak["active"]:
                streak["active"] = True
                streak["last_emit_at"] = now
                line = _format_joint_clamp_line(kind, streak, first=True)
                streak["window"] = 0
                return [line]
            last_emit = streak["last_emit_at"]
            if last_emit is None or (now - last_emit) >= JOINT_CLAMP_SUMMARY_INTERVAL_S:
                streak["last_emit_at"] = now
                line = _format_joint_clamp_line(kind, streak, first=False)
                streak["window"] = 0
                return [line]
            return []
        except Exception:
            return []

    def _emit_ee_clamp_event(self, n_m, limit_m, now):
        """Coalesce one vendor EE rate-limit record (debug mode only).

        Shares the ``JOINT_CLAMP_SUMMARY_INTERVAL_S`` window and the
        injectable ``now_monotonic`` clock with the joint-clamp streak:
        streak start produces one concise line; while active, at most one
        summary per window.  The raw vendor line is never emitted.  Never
        raises.
        """
        try:
            try:
                requested_mm = float(n_m) * 1000.0
            except Exception:
                requested_mm = None
            try:
                limit_mm = float(limit_m) * 1000.0
            except Exception:
                limit_mm = None
            streak = self._joint_clamp_streaks.get("ee")
            if streak is None:
                streak = {
                    "active": False,
                    "total": 0,
                    "window": 0,
                    "limit_mm": None,
                    "max_requested_mm": None,
                    "window_max_mm": None,
                    "last_emit_at": None,
                    "last_event_at": None,
                }
                self._joint_clamp_streaks["ee"] = streak
            if limit_mm is not None:
                streak["limit_mm"] = limit_mm
            if requested_mm is not None:
                previous = streak["max_requested_mm"]
                streak["max_requested_mm"] = (
                    requested_mm if previous is None else max(previous, requested_mm)
                )
                window_previous = streak["window_max_mm"]
                streak["window_max_mm"] = (
                    requested_mm
                    if window_previous is None
                    else max(window_previous, requested_mm)
                )
            streak["total"] += 1
            streak["window"] += 1
            streak["last_event_at"] = now
            if not streak["active"]:
                streak["active"] = True
                streak["last_emit_at"] = now
                line = _format_ee_clamp_line(streak, first=True)
                streak["window"] = 0
                streak["window_max_mm"] = None
                return [line]
            last_emit = streak["last_emit_at"]
            if last_emit is None or (now - last_emit) >= JOINT_CLAMP_SUMMARY_INTERVAL_S:
                streak["last_emit_at"] = now
                line = _format_ee_clamp_line(streak, first=False)
                streak["window"] = 0
                streak["window_max_mm"] = None
                return [line]
            return []
        except Exception:
            return []

    def _take_ee_clamp_settled(self, now):
        """Emit one EE streak-end summary once the streak has gone quiet."""
        try:
            streak = self._joint_clamp_streaks.get("ee")
            if not streak or not streak.get("active"):
                return []
            last_event = streak.get("last_event_at")
            if last_event is None or (now - last_event) < JOINT_CLAMP_SUMMARY_INTERVAL_S:
                return []
            total = streak.get("total", 0)
            max_requested = streak.get("max_requested_mm")
            streak["active"] = False
            streak["total"] = 0
            streak["window"] = 0
            streak["limit_mm"] = None
            streak["max_requested_mm"] = None
            streak["window_max_mm"] = None
            streak["last_emit_at"] = None
            streak["last_event_at"] = None
            try:
                requested_text = (
                    f"{float(max_requested):g}mm"
                    if max_requested is not None
                    else "unknown"
                )
            except Exception:
                requested_text = "unknown"
            return [
                f"{EE_CLAMP_SETTLED_PREFIX} | events={total} | "
                f"max_requested={requested_text}"
            ]
        except Exception:
            return []

    def _take_joint_clamp_settled(self, kind, now):
        """Emit one streak-end summary once the streak has gone quiet."""
        try:
            streak = self._joint_clamp_streaks.get(kind)
            if not streak or not streak.get("active"):
                return []
            last_event = streak.get("last_event_at")
            if last_event is None or (now - last_event) < JOINT_CLAMP_SUMMARY_INTERVAL_S:
                return []
            total = streak.get("total", 0)
            joints = list(streak.get("joints") or [])
            streak["active"] = False
            streak["total"] = 0
            streak["window"] = 0
            streak["joints"] = []
            streak["max_correction"] = None
            streak["last_emit_at"] = None
            streak["last_event_at"] = None
            if kind == "joint":
                prefix = JOINT_CLAMP_SETTLED_PREFIX
            else:
                prefix = JOINT_CLAMP_SETTLED_PREFIX
            joints_text = _format_joint_names(joints)
            return [f"{prefix} | joints={joints_text} | events={total} total"]
        except Exception:
            return []

    def _take_buffer(self):
        buffered = self._traceback_lines or []
        self._traceback_lines = None
        return buffered

    @staticmethod
    def _is_all_expected_feetech_motors_missing(lines):
        text = "\n".join(lines)
        if (
            "FeetechMotorsBus motor check failed on port " not in text
            or "Missing motor IDs:" not in text
            or "Full expected motor list (id: model_number):" not in text
            or "Full found motor list (id: model_number):" not in text
        ):
            return False

        missing_section = text.split("Missing motor IDs:", 1)[1].split(
            "Full expected motor list (id: model_number):", 1
        )[0]
        missing_ids = {
            int(match)
            for match in re.findall(
                r"^\s*-\s*(\d+)\s+\(expected model:", missing_section, re.MULTILINE
            )
        }
        expected_section, found_section = text.split(
            "Full expected motor list (id: model_number):", 1
        )[1].split("Full found motor list (id: model_number):", 1)
        try:
            expected = ast.literal_eval(expected_section.strip())
        except (SyntaxError, ValueError):
            return False
        if not isinstance(expected, dict) or len(expected) != 6:
            return False

        found_lines = [line.strip() for line in found_section.splitlines() if line.strip()]
        found_is_empty = bool(found_lines) and found_lines[0] == "{}"
        return found_is_empty and missing_ids == set(expected)

"""Log filtering and narrowly scoped normal-mode compaction rules."""

import ast
import re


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


class NormalModeLogCompactor:
    """Buffer tracebacks until they can be safely classified at process exit."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._traceback_lines = None
        self._clamp_warning_lines = None

    def feed(self, clean_text, *, debug_enabled=False):
        """Return displayable lines; normal-mode tracebacks wait for ``flush``."""
        if debug_enabled:
            buffered = self._take_buffer()
            clamp = self._take_clamp_buffer()
            return buffered + clamp + [clean_text]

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

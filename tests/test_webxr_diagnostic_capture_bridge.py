"""WebXR Testing-tab Diagnostic Capture + telemetry bridge (relay + engine).

The headset Testing tab drives the EXISTING backend motion recorder through
a narrow ``teleop_capture {enabled: bool}`` relay and renders live values
from the ``teleop_telemetry`` push. These tests pin the bridge contract:

* (a) the relay writes the EXISTING ``.quest_motion_capture_command.json``
  atomically with ``{enabled: bool}`` (tmp sibling + atomic replace, no
  new file, no new schema);
* (b) start/stop goes through the single existing ``QuestMotionCapture``
  engine: exactly one engine instantiation (in ``cli.py``), exactly one
  engine class, and no engine construction inside the relay;
* (c) Debug-off / non-owner / malformed requests are rejected fail-closed
  (``False``, nothing written);
* (d) the telemetry publish forwards the already-computed metrics fields
  and performs no new timing computation of its own;
* (e) the capture status fields carried to the tab are truthful
  (active/samples/duration/path derived from the live recorder only).

A final regression pins the desktop capture UI path at exactly one POST
(``test_teleop_observability.py`` owns the deeper desktop assertions).

All relay tests run against a temporary command path: nothing is written
under the repo or ``captures/``.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from telerobot.server.websocket_server import WebSocketServer  # noqa: E402

RELAY_SOURCE = (
    PROJECT_ROOT / "src" / "telerobot" / "server" / "websocket_server.py"
).read_text(encoding="utf-8")
CLI_SOURCE = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
    encoding="utf-8"
)
ENGINE_SOURCE = (
    PROJECT_ROOT / "src" / "telerobot" / "quest_motion_capture.py"
).read_text(encoding="utf-8")
PANEL_SOURCE = (
    PROJECT_ROOT
    / "src"
    / "telerobot"
    / "web_ui"
    / "js"
    / "components"
    / "websocket-panel.js"
).read_text(encoding="utf-8")
DASHBOARD = PROJECT_ROOT / "launcher" / "web_dashboard"

# Existing metrics fields: the same window the desktop log line consumes
# (target/actual/work, jitter_p95, overruns + cycle_count, quest age,
# ik/robot_read/robot_send/command_path).
METRICS_FIELDS = (
    "target_hz",
    "actual_hz",
    "work_ms",
    "jitter_p95_ms",
    "overruns",
    "cycle_count",
    "quest_receive_age_ms",
    "ik_ms",
    "robot_read_ms",
    "robot_send_ms",
    "command_path_ms",
)


def _debug_server(command_path: Path, *, debug: str) -> WebSocketServer:
    with patch.dict("os.environ", {"TELEROBOT_D1B_DIAGNOSTICS": debug}):
        return WebSocketServer(
            use_ssl=False, quest_capture_command_path=command_path
        )


def _read_command(command_path: Path) -> dict:
    return json.loads(command_path.read_text(encoding="utf-8"))


class RelayFileTests(unittest.TestCase):
    def test_relay_writes_the_existing_command_file_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            command_path = (
                Path(directory) / ".quest_motion_capture_command.json"
            )
            server = _debug_server(command_path, debug="1")
            owner = object()
            server._observation_owner = owner
            self.assertTrue(
                server._accept_teleop_capture(
                    {"type": "teleop_capture", "enabled": True}, owner
                )
            )
            command = _read_command(command_path)
            self.assertIs(command["enabled"], True)
            self.assertIsInstance(command["requested_at"], float)
            # Atomic replace: no tmp sibling survives the write.
            self.assertFalse(command_path.with_suffix(".tmp").exists())
            self.assertTrue(
                server._accept_teleop_capture(
                    {"type": "teleop_capture", "enabled": False}, owner
                )
            )
            self.assertIs(_read_command(command_path)["enabled"], False)
            self.assertFalse(command_path.with_suffix(".tmp").exists())

    def test_debug_off_rejects_fail_closed_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            command_path = (
                Path(directory) / ".quest_motion_capture_command.json"
            )
            server = _debug_server(command_path, debug="0")
            owner = object()
            server._observation_owner = owner
            self.assertFalse(
                server._accept_teleop_capture(
                    {"type": "teleop_capture", "enabled": True}, owner
                )
            )
            self.assertFalse(command_path.exists())
            self.assertFalse(command_path.with_suffix(".tmp").exists())

    def test_non_owner_and_malformed_requests_reject_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            command_path = (
                Path(directory) / ".quest_motion_capture_command.json"
            )
            server = _debug_server(command_path, debug="1")
            owner, stranger = object(), object()
            server._observation_owner = owner
            # Another page owns the live session: same owner gating as
            # runtime_settings.
            self.assertFalse(
                server._accept_teleop_capture(
                    {"type": "teleop_capture", "enabled": True}, stranger
                )
            )
            # Malformed payloads: non-bool, missing, or non-mapping.
            for bad in (
                {"type": "teleop_capture", "enabled": "true"},
                {"type": "teleop_capture", "enabled": 1},
                {"type": "teleop_capture"},
                {"type": "teleop_capture", "enabled": None},
                "teleop_capture",
                None,
            ):
                self.assertFalse(
                    server._accept_teleop_capture(bad, owner), repr(bad)
                )
            self.assertFalse(command_path.exists())

    def test_relay_delegates_to_the_existing_command_writer(self):
        body = RELAY_SOURCE.split("def _accept_teleop_capture", 1)[1].split(
            "\n    def ", 1
        )[0]
        self.assertIn("_write_quest_capture_command", body)
        writer = RELAY_SOURCE.split(
            "def _write_quest_capture_command", 1
        )[1].split("\n    def ", 1)[0]
        # Existing file, tmp-sibling atomic replace, {enabled, requested_at}.
        self.assertIn(".quest_motion_capture_command", RELAY_SOURCE)
        self.assertIn('with_suffix(".tmp")', writer)
        self.assertIn('"enabled"', writer)
        self.assertIn('"requested_at"', writer)


class SingleEngineTests(unittest.TestCase):
    def test_start_stop_goes_through_the_single_existing_engine(self):
        # Exactly one QuestMotionCapture instantiation (the CLI teleop loop)
        # and exactly one engine class definition.
        self.assertEqual(CLI_SOURCE.count("QuestMotionCapture("), 1)
        self.assertEqual(ENGINE_SOURCE.count("class QuestMotionCapture"), 1)
        # The relay constructs no engine: no instantiation and no engine
        # class inside the websocket server (docstring mentions of the
        # shared instance are the contract, not a second engine).
        self.assertNotIn("QuestMotionCapture(", RELAY_SOURCE)
        self.assertNotRegex(RELAY_SOURCE, r"(?m)^\s*class\s+\w*Capture")
        # The CLI poller drives start/stop on that single instance from the
        # one-shot command file the relay writes.
        self.assertIn("quest_capture.start(", CLI_SOURCE)
        self.assertIn("quest_capture.stop(", CLI_SOURCE)
        self.assertIn("quest_capture_command_path.exists()", CLI_SOURCE)
        self.assertIn('isinstance(command.get("enabled"), bool)', CLI_SOURCE)


class TelemetryPublishTests(unittest.TestCase):
    def _metrics(self) -> dict:
        return {
            "target_hz": 30.0,
            "actual_hz": 29.8,
            "work_ms": 4.2,
            "jitter_p95_ms": 1.1,
            "overruns": 2,
            "cycle_count": 100,
            "quest_receive_age_ms": 3.0,
            "ik_ms": 0.7,
            "robot_read_ms": 1.0,
            "robot_send_ms": 0.4,
            "command_path_ms": 2.5,
        }

    def _publish(self, server, telemetry):
        sent: list[str] = []

        class FakeSocket:
            async def send(self, text):
                sent.append(text)

        class FakeLoop:
            def is_running(self):
                return True

        server._observation_owner = FakeSocket()
        server._loop = FakeLoop()

        def _run(coro, _loop):
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(coro)
            finally:
                loop.close()
            return Mock()

        with patch(
            "asyncio.run_coroutine_threadsafe", side_effect=_run
        ) as submit:
            accepted = server.publish_teleop_telemetry(telemetry)
        self.assertEqual(submit.call_count, 1 if accepted else 0)
        return accepted, sent

    def test_publish_carries_the_existing_metrics_fields_verbatim(self):
        with tempfile.TemporaryDirectory() as directory:
            server = _debug_server(
                Path(directory) / ".quest_motion_capture_command.json",
                debug="1",
            )
            metrics = self._metrics()
            capture = {
                "active": True,
                "samples": 12,
                "duration_s": 3.2,
                "path": None,
            }
            accepted, sent = self._publish(
                server,
                {
                    "active": True,
                    "teleop_metrics": dict(metrics),
                    "capture": dict(capture),
                },
            )
            self.assertTrue(accepted)
            self.assertEqual(len(sent), 1)
            payload = json.loads(sent[0])
            self.assertEqual(payload["type"], "teleop_telemetry")
            self.assertEqual(payload["active"], True)
            for field in METRICS_FIELDS:
                self.assertEqual(
                    payload["teleop_metrics"][field], metrics[field], field
                )
            self.assertEqual(payload["capture"], capture)

    def test_publish_is_fail_closed_without_debug_owner_or_mapping(self):
        with tempfile.TemporaryDirectory() as directory:
            command_path = (
                Path(directory) / ".quest_motion_capture_command.json"
            )
            telemetry = {
                "active": True,
                "teleop_metrics": self._metrics(),
                "capture": {"active": False},
            }
            # Debug off: nothing is sent even with an owner present.
            off = _debug_server(command_path, debug="0")
            off._observation_owner = object()
            self.assertFalse(off.publish_teleop_telemetry(telemetry))
            # Debug on but no owner, or a non-mapping payload.
            on = _debug_server(command_path, debug="1")
            self.assertFalse(on.publish_teleop_telemetry(telemetry))
            on._observation_owner = object()
            on._loop = None
            self.assertFalse(on.publish_teleop_telemetry(telemetry))
            self.assertFalse(on.publish_teleop_telemetry(["not", "mapping"]))

    def test_publish_performs_no_new_timing_computation(self):
        body = RELAY_SOURCE.split("def publish_teleop_telemetry", 1)[1].split(
            "\n    def ", 1
        )[0]
        for computation in (
            "perf_counter",
            "monotonic",
            "LoopTimingWindow",
            ".take(",
            ".note(",
            "time.time(",
        ):
            self.assertNotIn(computation, body)
        # The payload is a forward of the caller-supplied mapping.
        self.assertIn('{"type": "teleop_telemetry", **dict(telemetry)}', body)

    def test_cli_teleop_loop_reuses_the_computed_window(self):
        branch = CLI_SOURCE.split(
            "if loop_count % TIMING_INTERVAL == 0:", 1
        )[1]
        # Emission lives on the <=1 Hz metrics branch, gated on the
        # diagnostics ring, and reuses the single take() above.
        self.assertIn("timing_take.get(\"teleop_metrics\")", branch)
        self.assertIn("publish_teleop_telemetry", branch)
        self.assertIn(
            "if d1b_ring is not None and teleop_device is not None:", branch
        )
        self.assertIn('"teleop_metrics": dict(_telemetry_metrics)', branch)
        self.assertEqual(CLI_SOURCE.count("loop_timing.take("), 1)
        self.assertNotIn("LoopTimingWindow(", branch)


class CaptureStatusTruthfulnessTests(unittest.TestCase):
    def test_capture_fields_derive_from_the_live_recorder_only(self):
        branch = CLI_SOURCE.split(
            "if loop_count % TIMING_INTERVAL == 0:", 1
        )[1].split("publish_teleop_telemetry", 1)[0]
        self.assertIn("capture_progress", branch)
        self.assertIn('"active": bool(capture_progress[0])', CLI_SOURCE)
        self.assertIn('"samples": int(capture_progress[1])', CLI_SOURCE)
        self.assertIn('"duration_s": capture_progress[2]', CLI_SOURCE)
        self.assertIn('"path": _capture_path', CLI_SOURCE)
        progress = CLI_SOURCE.split("capture_progress = (", 1)[1].split(
            "\n            )", 1
        )[0]
        self.assertIn("quest_capture.active", progress)
        self.assertIn("quest_capture.sample_count", progress)
        self.assertIn("quest_capture.started_monotonic", progress)
        self.assertIn("quest_capture.path", CLI_SOURCE)

    def test_headset_capture_line_renders_truthful_states(self):
        # Active recordings name samples/duration; a finished capture names
        # its path; anything else reads Stopped (never a phantom active).
        self.assertIn("Recording · ", PANEL_SOURCE)
        self.assertIn("Last capture: ", PANEL_SOURCE)
        self.assertIn("'Stopped'", PANEL_SOURCE)
        self.assertIn("capture.active === true", PANEL_SOURCE)
        # Capture buttons follow the pushed state (never auto-start).
        self.assertIn(
            "setButtonDisabled(this.testingCaptureStartButton, captureActive)",
            PANEL_SOURCE,
        )
        self.assertIn(
            "setButtonDisabled(this.testingCaptureStopButton, !captureActive)",
            PANEL_SOURCE,
        )


class DesktopCaptureRegressionTests(unittest.TestCase):
    def test_desktop_capture_ui_path_still_makes_exactly_one_post(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertEqual(app.count("/api/v1/teleop/capture"), 1)
        for button in (
            "diagnostic-capture-start",
            "diagnostic-capture-stop",
        ):
            self.assertIn(f'byId("{button}")', app)


if __name__ == "__main__":
    unittest.main()

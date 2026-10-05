"""Camera-rate telemetry: bridge health URL, poller, transport counter, labels.

Deterministic and hardware-free: injected clocks, ``object.__new__`` readers,
patched ``urlopen``/``Thread``.  These tests pin the counter classification
from the semantic audit: sensor delivery (bridge), MJPEG transport arrival
(reader pre-dedupe), dataset sampling (loop ticks), and pixel-content change
are four distinct measurements and must never be conflated in labels.
"""

import json
import re
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import Mock, patch

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from launcher.log_filters import (  # noqa: E402
    is_live_telemetry_line,
    should_hide_log_line,
)
from telerobot.camera_runtime import (  # noqa: E402
    LatestUrlCameraReader,
    _initialize_reader_frame_state,
    _NativeMjpegReader,
    bridge_health_url,
    recording_camera_sampled_rates,
    update_recording_camera_cadence,
)
from telerobot.logger import maybe_log_loop_timing  # noqa: E402


class BridgeHealthUrlTests(unittest.TestCase):
    def test_token_query_is_preserved_and_path_becomes_health(self):
        self.assertEqual(
            bridge_health_url("http://127.0.0.1:8766/video.mjpg?token=abc123&x=1"),
            "http://127.0.0.1:8766/health?token=abc123&x=1",
        )

    def test_url_without_query_still_derives_health(self):
        self.assertEqual(
            bridge_health_url("https://example.test:8767/video.mjpg"),
            "https://example.test:8767/health",
        )

    def test_non_bridge_sources_return_none(self):
        # Native device paths, malformed URLs, empty netloc, and non-HTTP
        # schemes must never start a poller.
        self.assertIsNone(bridge_health_url("/dev/video0"))
        self.assertIsNone(bridge_health_url("not a url at all"))
        self.assertIsNone(bridge_health_url("http://"))
        self.assertIsNone(bridge_health_url("rtsp://127.0.0.1/stream"))
        self.assertIsNone(bridge_health_url("http://[bad"))


class PollerThreadStartTests(unittest.TestCase):
    def _construct(self, url):
        with (
            patch("telerobot.camera_runtime.threading.Thread") as thread_cls,
            patch("telerobot.camera_runtime.urllib.request.urlopen") as urlopen,
        ):
            reader = _NativeMjpegReader(url)
        return reader, thread_cls, urlopen

    def test_derivable_health_url_starts_both_daemon_threads(self):
        reader, thread_cls, _urlopen = self._construct(
            "http://127.0.0.1:8766/video.mjpg?token=t"
        )
        targets = [
            call.kwargs["target"].__name__ for call in thread_cls.call_args_list
        ]
        self.assertEqual(sorted(targets), ["_bridge_health_loop", "_loop"])
        self.assertEqual(reader._bridge_health_url, "http://127.0.0.1:8766/health?token=t")

    def test_source_without_bridge_health_url_never_starts_the_poller(self):
        reader, thread_cls, _urlopen = self._construct("file:///tmp/stream.mjpg")
        targets = [
            call.kwargs["target"].__name__ for call in thread_cls.call_args_list
        ]
        self.assertEqual(targets, ["_loop"])
        self.assertIsNone(reader._bridge_health_url)


def _poller_reader_stub(url="http://127.0.0.1:8766/video.mjpg?token=tok"):
    """``_NativeMjpegReader`` state without any threads (existing test style)."""
    reader = object.__new__(_NativeMjpegReader)
    reader.url = url
    reader.name = "right_wrist"
    reader.timeout = 5.0
    reader.running = True
    reader.disabled = False
    reader._bridge_health_url = bridge_health_url(url)
    reader._bridge_health_lock = threading.Lock()
    reader._bridge_health = None
    reader._bridge_health_at = None
    reader._bridge_health_failures = 0
    reader._bridge_health_stop = False
    reader._health_thread = None
    return reader


def _health_response(payload):
    response = mock.MagicMock()
    response.read.return_value = json.dumps(payload).encode("utf-8")
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    return response


class BridgeHealthPollerTests(unittest.TestCase):
    def test_bare_instance_tolerates_missing_poller_state(self):
        # ``object.__new__`` instances (some suites bypass ``__init__``) must
        # answer with "no data" instead of crashing.
        bare = object.__new__(_NativeMjpegReader)
        self.assertIsNone(bare.get_bridge_health())
        self.assertIsNone(bare.get_delivered_fps())
        self.assertIsNone(bare.get_transport_fps())

    def test_good_snapshot_is_stored_and_delivery_waits_for_the_bridge_gate(self):
        reader = _poller_reader_stub()
        gated_closed = {
            "delivered_fps": 0.0,
            "capture_measurement_ready": False,
            "width": 640,
        }
        with patch(
            "telerobot.camera_runtime.urllib.request.urlopen",
            return_value=_health_response(gated_closed),
        ):
            self.assertTrue(reader._poll_bridge_health_once())
        self.assertEqual(reader.get_bridge_health(), gated_closed)
        # "Not measured yet" is None, never a printed 0 Hz delivery claim.
        self.assertIsNone(reader.get_delivered_fps())

        gated_open = {
            "delivered_fps": 29.9,
            "capture_measurement_ready": True,
            "width": 640,
        }
        with patch(
            "telerobot.camera_runtime.urllib.request.urlopen",
            return_value=_health_response(gated_open),
        ):
            self.assertTrue(reader._poll_bridge_health_once())
        self.assertEqual(reader.get_delivered_fps(), 29.9)

    def test_release_stops_the_poller_before_any_network_attempt(self):
        reader = _poller_reader_stub()
        reader.running = False
        with patch("telerobot.camera_runtime.urllib.request.urlopen") as urlopen:
            self.assertFalse(reader._poll_bridge_health_once())
        urlopen.assert_not_called()

    def test_three_consecutive_failures_end_polling_permanently(self):
        reader = _poller_reader_stub()
        with patch(
            "telerobot.camera_runtime.urllib.request.urlopen",
            side_effect=OSError("connection refused"),
        ) as urlopen:
            self.assertTrue(reader._poll_bridge_health_once())
            self.assertTrue(reader._poll_bridge_health_once())
            self.assertFalse(reader._poll_bridge_health_once())
            # After the budget the loop must not touch the network again.
            self.assertFalse(reader._poll_bridge_health_once())
            self.assertFalse(reader._poll_bridge_health_once())
        self.assertEqual(urlopen.call_count, 3)
        self.assertTrue(reader._bridge_health_stop)
        self.assertIsNone(reader.get_bridge_health())

    def test_payload_without_delivered_fps_counts_as_a_failure(self):
        reader = _poller_reader_stub()
        with patch(
            "telerobot.camera_runtime.urllib.request.urlopen",
            return_value=_health_response({"ok": True, "frames": 42}),
        ):
            reader._poll_bridge_health_once()
        self.assertEqual(reader._bridge_health_failures, 1)
        self.assertIsNone(reader.get_bridge_health())

    def test_success_resets_the_consecutive_failure_budget(self):
        reader = _poller_reader_stub()
        good = {"delivered_fps": 30.0, "capture_measurement_ready": True}
        good2 = {"delivered_fps": 29.8, "capture_measurement_ready": True}
        with patch(
            "telerobot.camera_runtime.urllib.request.urlopen",
            side_effect=[
                OSError("reset"),
                _health_response(good),
                OSError("reset"),
                OSError("reset"),
                _health_response(good2),
            ],
        ) as urlopen:
            for _ in range(5):
                self.assertTrue(reader._poll_bridge_health_once())
        self.assertEqual(urlopen.call_count, 5)
        self.assertFalse(reader._bridge_health_stop)
        self.assertEqual(reader._bridge_health_failures, 0)
        self.assertEqual(reader.get_bridge_health(), good2)

    def test_poll_loop_exits_when_reader_is_released(self):
        reader = _poller_reader_stub()
        reader.running = False
        # The daemon loop checks the flag each cycle: one pass, no requests.
        with patch("telerobot.camera_runtime.urllib.request.urlopen") as urlopen:
            reader._bridge_health_loop()
        urlopen.assert_not_called()


def _transport_reader_stub():
    reader = object.__new__(_NativeMjpegReader)
    reader.lock = threading.Lock()
    _initialize_reader_frame_state(reader)
    # Deterministic windows starting at t=10.0 for both counters.
    reader._fps_window_start = 10.0
    reader._fps_window_count = 0
    reader._transport_window_start = 10.0
    reader._transport_window_count = 0
    return reader


class ReaderTransportCounterTests(unittest.TestCase):
    def test_thirty_identical_frames_transport_thirty_visual_zero(self):
        reader = _transport_reader_stub()
        base = np.zeros((2, 2, 3), dtype=np.uint8)
        for step in range(1, 31):
            reader._publish_decoded_frame(base.copy(), accepted_at=10.0 + step / 30)
        self.assertAlmostEqual(reader.get_transport_fps(), 30.0, places=6)
        self.assertEqual(reader.get_reader_fps(), 0.0)
        # Dedupe verdict: only the one real identity was published.
        self.assertEqual(reader.frame_id, 1)

    def test_thirty_changing_frames_transport_and_visual_both_thirty(self):
        reader = _transport_reader_stub()
        for step in range(1, 31):
            frame = np.full((2, 2, 3), step, dtype=np.uint8)
            reader._publish_decoded_frame(frame, accepted_at=10.0 + step / 30)
        self.assertAlmostEqual(reader.get_transport_fps(), 30.0, places=6)
        self.assertAlmostEqual(reader.get_reader_fps(), 30.0, places=6)

    def test_half_duplicate_frames_transport_thirty_visual_fifteen(self):
        reader = _transport_reader_stub()
        for step in range(1, 33):
            frame = np.full((2, 2, 3), (step + 1) // 2, dtype=np.uint8)
            reader._publish_decoded_frame(frame, accepted_at=10.0 + step / 30)
        self.assertAlmostEqual(reader.get_transport_fps(), 30.0, places=6)
        # 16 distinct publishes across a 31/30 s window: 480/31 Hz.
        self.assertAlmostEqual(reader.get_reader_fps(), 480 / 31, places=6)

    def test_transport_rate_is_none_before_the_first_window_closes(self):
        reader = _transport_reader_stub()
        self.assertIsNone(reader.get_transport_fps())
        reader._publish_decoded_frame(
            np.zeros((2, 2, 3), dtype=np.uint8), accepted_at=10.1
        )
        self.assertIsNone(reader.get_transport_fps())


class UrlReaderBridgeDelegationTests(unittest.TestCase):
    def test_url_reader_delegates_bridge_counters_to_native_reader(self):
        reader = object.__new__(LatestUrlCameraReader)
        reader._reader = Mock()
        reader._reader.get_bridge_health.return_value = {"delivered_fps": 29.9}
        reader._reader.get_delivered_fps.return_value = 29.9
        reader._reader.get_transport_fps.return_value = 30.0

        self.assertEqual(reader.get_bridge_health(), {"delivered_fps": 29.9})
        self.assertEqual(reader.get_delivered_fps(), 29.9)
        self.assertEqual(reader.get_transport_fps(), 30.0)

    def test_native_source_reader_claims_no_bridge(self):
        reader = object.__new__(LatestUrlCameraReader)
        reader._reader = None
        self.assertIsNone(reader.get_bridge_health())
        self.assertIsNone(reader.get_delivered_fps())
        self.assertIsNone(reader.get_transport_fps())


class DatasetSamplingTelemetryTests(unittest.TestCase):
    def test_repeated_only_samples_still_measure_full_sampling_rate(self):
        # A frozen scene: every loop tick honestly repeats the newest image.
        # Dataset sampling is a loop property and must read ~30 Hz anyway.
        stats = {}
        reader = Mock()
        reader.get_frame_id.return_value = 5
        for step in range(30):
            update_recording_camera_cadence(
                stats,
                {"right_wrist": reader},
                {"right_wrist": 5},
                {"right_wrist": "repeated"},
                recorded_at=10.0 + step / 30,
            )
        rates = recording_camera_sampled_rates(stats)
        self.assertAlmostEqual(rates["right_wrist"], 30.0, places=4)
        self.assertEqual(stats["right_wrist"]["fresh"], 0)

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"})
    def test_recording_line_separates_delivery_transport_sampling_and_content(self):
        stats = {}
        reader = Mock()
        reader.get_frame_id.return_value = 5
        for step in range(30):
            update_recording_camera_cadence(
                stats,
                {"right_wrist": reader},
                {"right_wrist": 5},
                {"right_wrist": "repeated"},
                recorded_at=10.0 + step / 30,
            )

        logger = Mock()
        maybe_log_loop_timing(
            logger,
            3000,
            10.0,
            None,
            None,
            10.002,
            {"right_wrist": {"reader_fps": 0.0}},
            recording=True,
            avg_period_s=1 / 30.0,
            dataset_sampled_rates=recording_camera_sampled_rates(stats),
            camera_delivery_stats={
                "right_wrist": {"delivered_fps": 30.0, "transport_fps": 30.0}
            },
        )
        message = logger.info.call_args.args[0]
        # Segments appear in the specified order and delivery never claims 0
        # while the sensor delivered 30 Hz; the 0.0 belongs to content only.
        self.assertIn(
            "Camera delivery: right_wrist 30.0 FPS"
            " | Bridge transport: right_wrist 30.0 FPS"
            " | Dataset sampling: right_wrist 30.0 FPS"
            " | Cameras: right_wrist 0.0 FPS",
            message,
        )
        self.assertNotIn("Camera delivery: right_wrist 0.0", message)
        self.assertNotIn("camera source", message)
        self.assertNotIn("dataset fresh", message)


class EmittedLineFilterIntegrationTests(unittest.TestCase):
    def test_successful_camera_role_chatter_is_normal_only(self):
        successful_lines = (
            "⚠️ Windows camera connections changed; confirming saved roles.",
            "Camera roles need confirmation. Capturing Windows camera previews before server launch.",
            "Saved camera roles match the scanned cameras. Resuming server launch.",
            "Camera roles saved. Resuming the requested server launch.",
        )
        for line in successful_lines:
            with self.subTest(line=line):
                self.assertTrue(should_hide_log_line(line, debug_enabled=False))
                self.assertFalse(should_hide_log_line(line, debug_enabled=True))
        self.assertFalse(
            should_hide_log_line(
                "Camera identification could not start. No robot, WSL, or USB setup was attempted.",
                debug_enabled=False,
            )
        )
        mismatch_warning = (
            "⚠️ Windows camera roles require confirmation before server launch."
        )
        self.assertFalse(should_hide_log_line(mismatch_warning, debug_enabled=False))
        self.assertTrue(
            should_hide_log_line(
                "[camera-identities] Windows camera availability changed. "
                "Capturing previews for role confirmation.",
                debug_enabled=False,
            )
        )
        self.assertFalse(
            should_hide_log_line(
                "[camera-identities] Windows camera availability changed. "
                "Capturing previews for role confirmation.",
                debug_enabled=True,
            )
        )

    """The real logger output must satisfy the real launcher filters."""

    def _messages(self):
        """Return the (silent) idle emission and the durable recording line.

        The idle (non-recording) branch emits no cadence line anymore: the
        former ``⏱ Loop`` line duplicated rate information that stays
        available via the recording line, Teleop Performance, the trace,
        and the stop summary.  Only the transition metrics call below can
        still emit there (and only on validity transitions carrying
        information, so with no ``teleop_metrics`` here it stays silent).
        """
        logger = Mock()
        with patch.dict("os.environ", {"TELEROBOT_DEBUG": "0"}):
            maybe_log_loop_timing(
                logger,
                100,
                10.0,
                None,
                None,
                10.001,
                {"right_wrist": {"reader_fps": 16.7}},
                avg_period_s=1 / 30.0,
            )
            self.assertEqual(logger.info.call_count, 0)
            maybe_log_loop_timing(
                logger,
                200,
                10.0,
                None,
                None,
                10.001,
                {"right_wrist": {"reader_fps": 16.7}},
                recording=True,
                avg_period_s=1 / 30.0,
                dataset_sampled_rates={"right_wrist": 30.0},
                camera_delivery_stats={
                    "right_wrist": {"delivered_fps": 29.9, "transport_fps": 29.9}
                },
            )
            recording = logger.info.call_args.args[0]
        return None, recording

    def test_idle_is_silent_and_recording_line_with_four_segments_is_retained(self):
        idle, recording = self._messages()
        self.assertIsNone(idle)
        self.assertIn("Camera delivery: right_wrist 29.9 FPS", recording)
        self.assertIn("Bridge transport: right_wrist 29.9 FPS", recording)
        self.assertIn("Dataset sampling: right_wrist 30.0 FPS", recording)
        self.assertIn("Cameras: right_wrist 16.7 FPS", recording)
        self.assertFalse(is_live_telemetry_line(recording))
        self.assertFalse(should_hide_log_line(recording, debug_enabled=False))
        self.assertFalse(should_hide_log_line(recording, debug_enabled=True))

    def test_dashboard_client_regex_parity_for_the_new_lines(self):
        # The shipped client classifier is deliberately unchanged; prove its
        # existing pattern still accepts the historical idle line (older
        # backends still coalesce) and rejects the recording line exactly
        # like the server recognizer does.  The backend no longer emits the
        # idle line, so the live-emission half of the parity is covered by
        # ``test_idle_is_silent_and_recording_line_with_four_segments_is_retained``.
        script = (
            PROJECT_ROOT / "launcher" / "web_dashboard" / "dashboard_view.js"
        ).read_text(encoding="utf-8")
        match = re.search(
            r"function isLiveTelemetry\(line\) \{ return /(.*?)/i\.test", script
        )
        self.assertIsNotNone(match, "dashboard client classifier moved")
        client_pattern = re.compile(match.group(1), re.IGNORECASE)
        _idle, recording = self._messages()
        historical_idle = (
            "⏱ Loop 4499 | visual changes: overhead 16.7 FPS | robot: 16.8 Hz"
        )
        self.assertTrue(client_pattern.match(historical_idle))
        self.assertTrue(is_live_telemetry_line(historical_idle))
        self.assertIsNone(client_pattern.match(recording))
        self.assertFalse(is_live_telemetry_line(recording))


if __name__ == "__main__":
    unittest.main()

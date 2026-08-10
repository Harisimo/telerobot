import importlib.util
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np


MODULE_PATH = Path(__file__).parents[1] / "launcher" / "camera_bridge_windows.py"
SPEC = importlib.util.spec_from_file_location("camera_bridge_windows", MODULE_PATH)
camera_bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(camera_bridge)


class CameraBridgeTokenHandoffTests(unittest.TestCase):
    def _token_file(self, value):
        handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False)
        with handle:
            handle.write(value)
        return Path(handle.name)

    def test_token_file_is_consumed_and_removed(self):
        path = self._token_file("t" * 32)
        self.assertEqual(camera_bridge.consume_token_file(path), "t" * 32)
        self.assertFalse(path.exists())

    def test_invalid_token_file_is_still_removed(self):
        path = self._token_file("short")
        with self.assertRaisesRegex(RuntimeError, "invalid"):
            camera_bridge.consume_token_file(path)
        self.assertFalse(path.exists())

    def test_stream_waits_for_a_new_camera_capture(self):
        state = object.__new__(camera_bridge.CameraState)
        state.lock = threading.Lock()
        state.frame_available = threading.Condition(state.lock)
        state.latest_jpeg = b"old"
        state.latest_ok = True
        state.running = True
        state.frame_count = 4
        state.error = ""
        state.backend_name = "TEST"
        state.actual_width = 640
        state.actual_height = 480
        state.actual_fps = 30.0
        state.actual_fourcc = "MJPG"

        def publish_new_frame():
            time.sleep(0.02)
            with state.frame_available:
                state.latest_jpeg = b"new"
                state.frame_count = 5
                state.frame_available.notify_all()

        publisher = threading.Thread(target=publish_new_frame)
        publisher.start()
        result = state.wait_for_frame(4, timeout=0.5)
        publisher.join()

        self.assertEqual(result[0], b"new")
        self.assertEqual(result[2], 5)

    def test_windows_capture_enforces_mjpg_after_size_and_fps(self):
        class FakeCapture:
            def __init__(self):
                self.settings = []

            def isOpened(self):
                return True

            def set(self, prop, value):
                self.settings.append((prop, value))
                return True

            def get(self, prop):
                values = {
                    camera_bridge.cv2.CAP_PROP_FRAME_WIDTH: 640,
                    camera_bridge.cv2.CAP_PROP_FRAME_HEIGHT: 480,
                    camera_bridge.cv2.CAP_PROP_FPS: 30,
                    camera_bridge.cv2.CAP_PROP_FOURCC: camera_bridge.cv2.VideoWriter_fourcc(
                        *"MJPG"
                    ),
                }
                return values.get(prop, 0)

            def read(self):
                return True, object()

            def release(self):
                return None

        capture = FakeCapture()
        state = camera_bridge.CameraState(
            0, 640, 480, 30, 50, capture_target_fps=60
        )
        with patch.object(camera_bridge.cv2, "VideoCapture", return_value=capture):
            self.assertIs(state._try_open_with_backend("TEST", 0), capture)

        relevant = [
            prop
            for prop, _value in capture.settings
            if prop
            in {
                camera_bridge.cv2.CAP_PROP_FRAME_WIDTH,
                camera_bridge.cv2.CAP_PROP_FRAME_HEIGHT,
                camera_bridge.cv2.CAP_PROP_FPS,
                camera_bridge.cv2.CAP_PROP_FOURCC,
            }
        ]
        self.assertEqual(
            relevant,
            [
                camera_bridge.cv2.CAP_PROP_FRAME_WIDTH,
                camera_bridge.cv2.CAP_PROP_FRAME_HEIGHT,
                camera_bridge.cv2.CAP_PROP_FPS,
                camera_bridge.cv2.CAP_PROP_FOURCC,
            ],
        )
        self.assertIn((camera_bridge.cv2.CAP_PROP_FPS, 60), capture.settings)

    def test_fourcc_formatting_keeps_logs_printable(self):
        self.assertEqual(
            camera_bridge.format_fourcc(
                camera_bridge.cv2.VideoWriter_fourcc(*"MJPG")
            ),
            "MJPG",
        )
        self.assertEqual(camera_bridge.format_fourcc(0x16), "0x00000016")

    def test_open_resets_throughput_measurement_after_warmup(self):
        state = camera_bridge.CameraState(0, 640, 480, 30, 50, backend="msmf")
        state.capture_fps = 22.3
        state._delivery_frame_times.extend((1.0, 1.1))
        state._content_frame_times.extend((1.0, 1.1))
        state._last_content_fingerprint = b"old"
        state._last_content_frame = np.zeros((2, 2, 3), dtype=np.uint8)
        capture = object()

        with patch.object(
            state, "_try_open_with_backend", return_value=capture
        ), patch.object(camera_bridge.time, "perf_counter", return_value=123.5):
            self.assertIs(state._open_camera(), capture)

        self.assertEqual(state.capture_fps, 0.0)
        self.assertEqual(state._published_measurement_started_at, 123.5)
        self.assertFalse(state._delivery_frame_times)
        self.assertFalse(state._content_frame_times)
        self.assertIsNone(state._last_content_fingerprint)
        self.assertIsNone(state._last_content_frame)

    def test_health_reports_automatic_exposure_is_retained(self):
        state = camera_bridge.CameraState(0, 640, 480, 30, 50, backend="msmf")

        self.assertEqual(
            state.health_snapshot()["exposure_priority"],
            {
                "requested": False,
                "supported": None,
                "applied": False,
                "value": None,
                "message": "Windows automatic exposure retained",
            },
        )

    def test_health_reports_sustained_jpeg_delivery_rate_not_negotiated_fps(self):
        state = camera_bridge.CameraState(0, 640, 480, 30, 50, backend="msmf")
        with state.lock:
            state.latest_ok = True
            state.frame_count = 31
            state._published_measurement_started_at = 100.0
            timestamps = (100.0 + step / 30 for step in range(31))
            state._delivery_frame_times.extend(timestamps)
            state._content_frame_times.extend(100.0 + step / 30 for step in range(31))
            state._last_delivered_frame_at = 101.0

        with patch.object(camera_bridge.time, "perf_counter", return_value=101.0):
            health = state.health_snapshot()

        self.assertTrue(health["ok"])
        self.assertTrue(health["capture_measurement_ready"])
        self.assertAlmostEqual(health["capture_fps"], 30.0)

    def test_health_accepts_live_duplicate_delivery_before_full_rate_window(self):
        state = camera_bridge.CameraState(0, 640, 480, 30, 50, backend="msmf")
        with state.lock:
            state.latest_ok = True
            state.frame_count = 4
            state._published_measurement_started_at = 100.0
            state._delivery_frame_times.extend((100.0, 100.05, 100.10, 100.15))
            state._content_frame_times.append(100.0)
            state._last_delivered_frame_at = 100.15

        with patch.object(camera_bridge.time, "perf_counter", return_value=100.16):
            health = state.health_snapshot()

        self.assertTrue(health["ok"])
        self.assertTrue(health["stream_active"])
        self.assertFalse(health["capture_measurement_ready"])
        self.assertEqual(health["capture_fps"], 0.0)

    def test_bridge_encodes_every_fresh_frame_after_30fps_negotiation(self):
        """A second deadline must not drop fresh frames due to phase jitter."""

        class FakeCapture:
            def __init__(self):
                self.reads = 0

            def read(self):
                self.reads += 1
                if self.reads > 6:
                    state.running = False
                    return False, None
                return True, np.full(
                    (480, 640, 3), self.reads, dtype=np.uint8
                )

            def release(self):
                return None

        class FakeBuffer:
            def tobytes(self):
                return b"jpeg"

        state = camera_bridge.CameraState(0, 640, 480, 30, 50, backend="msmf")
        capture = FakeCapture()
        with (
            patch.object(state, "_open_camera", return_value=capture),
            patch.object(camera_bridge.cv2, "imencode", return_value=(True, FakeBuffer())) as encode,
            patch.object(camera_bridge.time, "sleep"),
        ):
            state._loop()

        self.assertEqual(encode.call_count, 6)

    def test_bridge_drops_raw_camera_duplicates_before_jpeg_encoding(self):
        class FakeCapture:
            def __init__(self):
                self.frames = iter(
                    [
                        np.zeros((24, 32, 3), dtype=np.uint8),
                        np.zeros((24, 32, 3), dtype=np.uint8),
                        np.ones((24, 32, 3), dtype=np.uint8),
                    ]
                )

            def read(self):
                try:
                    return True, next(self.frames)
                except StopIteration:
                    state.running = False
                    return False, None

            def release(self):
                return None

        class FakeBuffer:
            def tobytes(self):
                return b"jpeg"

        state = camera_bridge.CameraState(0, 32, 24, 30, 50, backend="msmf")
        with (
            patch.object(state, "_open_camera", return_value=FakeCapture()),
            patch.object(camera_bridge.cv2, "imencode", return_value=(True, FakeBuffer())) as encode,
            patch.object(camera_bridge.time, "sleep"),
        ):
            state._loop()

        self.assertEqual(encode.call_count, 2)
        self.assertEqual(state.frame_count, 2)

    def test_health_measurement_survives_callback_window_rollover(self):
        state = camera_bridge.CameraState(0, 640, 480, 30, 50, backend="msmf")
        with state.lock:
            state.latest_ok = True
            state.frame_count = 31
            state._published_measurement_started_at = 100.0
            state._delivery_frame_times.extend(100.0 + step / 30 for step in range(31))
            state._content_frame_times.extend(100.0 + step / 30 for step in range(31))
            state._last_delivered_frame_at = 101.0

        with patch.object(camera_bridge.time, "perf_counter", return_value=101.0):
            health = state.health_snapshot()

        self.assertTrue(health["capture_measurement_ready"])
        self.assertAlmostEqual(health["capture_measurement_seconds"], 1.0)
        self.assertAlmostEqual(health["capture_fps"], 30.0)

    def test_health_rejects_a_stale_warmup_burst(self):
        state = camera_bridge.CameraState(0, 640, 480, 30, 50, backend="msmf")
        with state.lock:
            state.latest_ok = True
            state.frame_count = 30
            state._published_measurement_started_at = 100.0
            state._delivery_frame_times.extend(100.0 + step / 30 for step in range(30))
            state._content_frame_times.extend(100.0 + step / 30 for step in range(30))
            state._last_delivered_frame_at = 100.0 + 29 / 30

        with patch.object(camera_bridge.time, "perf_counter", return_value=102.0):
            health = state.health_snapshot()

        self.assertFalse(health["ok"])
        self.assertFalse(health["capture_measurement_ready"])
        self.assertEqual(health["capture_fps"], 0.0)
        self.assertGreater(health["last_frame_age_seconds"], 1.0)

    def test_auto_backend_never_selects_directshow(self):
        state = camera_bridge.CameraState(0, 640, 480, 30, 50, backend="auto")

        with patch.object(state, "_try_open_with_backend", return_value=None) as attempt:
            self.assertIsNone(state._open_camera())

        self.assertEqual(
            [call.args for call in attempt.call_args_list],
            [
                ("MSMF", camera_bridge.cv2.CAP_MSMF),
                ("ANY", camera_bridge.cv2.CAP_ANY),
            ],
        )


if __name__ == "__main__":
    unittest.main()

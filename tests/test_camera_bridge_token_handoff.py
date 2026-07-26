import importlib.util
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch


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


if __name__ == "__main__":
    unittest.main()

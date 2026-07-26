import importlib.util
import tempfile
import threading
import time
import unittest
from pathlib import Path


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


if __name__ == "__main__":
    unittest.main()

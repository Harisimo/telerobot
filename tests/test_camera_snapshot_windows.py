import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


MODULE_PATH = Path(__file__).resolve().parents[1] / "launcher" / "camera_snapshot_windows.py"
sys.path.insert(0, str(MODULE_PATH.parent))
fake_cv2 = types.ModuleType("cv2")
fake_cv2.CAP_DSHOW = 700
fake_cv2.CAP_MSMF = 1400
fake_cv2.CAP_ANY = 0
fake_cv2.CAP_PROP_FRAME_WIDTH = 3
fake_cv2.CAP_PROP_FRAME_HEIGHT = 4
fake_cv2.CAP_PROP_FOURCC = 6
fake_cv2.VideoCapture = lambda *_args: None
fake_cv2.VideoWriter_fourcc = lambda *_args: 0
fake_cv2.resize = lambda frame, _size: frame
fake_cv2.imwrite = lambda *_args: True
sys.modules.setdefault("cv2", fake_cv2)
SPEC = importlib.util.spec_from_file_location("camera_snapshot_windows", MODULE_PATH)
camera_snapshot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(camera_snapshot)


class CameraSnapshotWindowsTests(unittest.TestCase):
    def test_probe_requires_a_frame_without_writing_a_snapshot(self):
        cap = Mock()
        cap.isOpened.return_value = True
        cap.read.return_value = (True, object())
        with patch.object(camera_snapshot.cv2, "VideoCapture", return_value=cap) as open_camera:
            self.assertTrue(camera_snapshot.probe_camera_index(3))

        open_camera.assert_called_once_with(3, camera_snapshot.cv2.CAP_MSMF)
        cap.read.assert_called_once()
        cap.release.assert_called_once()

    def test_probe_retries_backend_when_open_handle_delivers_no_frames(self):
        class EmptyCapture:
            def __init__(self):
                self.released = False

            def isOpened(self):
                return True

            def read(self):
                return False, None

            def release(self):
                self.released = True

        class WorkingCapture(EmptyCapture):
            def read(self):
                return True, object()

        msmf = EmptyCapture()
        any_backend = WorkingCapture()
        with patch.object(
            camera_snapshot.cv2,
            "VideoCapture",
            side_effect=[msmf, any_backend],
        ) as open_camera, patch.object(camera_snapshot.time, "sleep"):
            self.assertTrue(camera_snapshot.probe_camera_index(3))

        self.assertEqual(
            [call.args for call in open_camera.call_args_list],
            [
                (3, camera_snapshot.cv2.CAP_MSMF),
                (3, camera_snapshot.cv2.CAP_ANY),
            ],
        )
        self.assertTrue(msmf.released)
        self.assertTrue(any_backend.released)

    def test_preview_uses_msmf_without_selecting_dshow(self):
        class ClosedCapture:
            def __init__(self):
                self.released = False

            def isOpened(self):
                return False

            def release(self):
                self.released = True

        class WorkingCapture:
            def __init__(self):
                self.released = False
                self.reads = 0

            def isOpened(self):
                return True

            def set(self, *_args):
                return True

            def read(self):
                self.reads += 1
                return True, FakeFrame()

            def release(self):
                self.released = True

        class FakeFrame:
            shape = (480, 640, 3)

        msmf = WorkingCapture()
        with tempfile.TemporaryDirectory() as parent:
            output = Path(parent) / "preview.jpg"
            with patch.object(
                camera_snapshot.cv2,
                "VideoCapture",
                side_effect=[msmf],
            ) as video_capture, patch.object(
                camera_snapshot.cv2, "imwrite", return_value=True
            ) as imwrite, patch.object(camera_snapshot.time, "sleep"):
                captured = camera_snapshot.capture_preview(2, output, 640, 480)

        self.assertTrue(captured)
        self.assertEqual(
            [call.args for call in video_capture.call_args_list],
            [
                (2, camera_snapshot.cv2.CAP_MSMF),
            ],
        )
        self.assertTrue(msmf.released)
        self.assertEqual(msmf.reads, 3)
        imwrite.assert_called_once()

    def test_preview_tries_any_after_opened_backends_produce_no_frames(self):
        class EmptyCapture:
            def __init__(self):
                self.released = False

            def isOpened(self):
                return True

            def set(self, *_args):
                return True

            def read(self):
                return False, None

            def release(self):
                self.released = True

        captures = [EmptyCapture(), EmptyCapture()]
        with tempfile.TemporaryDirectory() as parent:
            with patch.object(
                camera_snapshot.cv2, "VideoCapture", side_effect=captures
            ) as video_capture, patch.object(camera_snapshot.time, "sleep"):
                captured = camera_snapshot.capture_preview(
                    1, Path(parent) / "preview.jpg", 640, 480
                )

        self.assertFalse(captured)
        self.assertEqual(
            [call.args for call in video_capture.call_args_list],
            [
                (1, camera_snapshot.cv2.CAP_MSMF),
                (1, camera_snapshot.cv2.CAP_ANY),
            ],
        )
        self.assertTrue(all(capture.released for capture in captures))

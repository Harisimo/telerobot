import importlib.util
import sys
import types
import unittest
import argparse
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "launcher" / "benchmark_windows_cameras.py"
fake_cv2 = types.ModuleType("cv2")
fake_cv2.CAP_MSMF = 1400
fake_cv2.CAP_PROP_FRAME_WIDTH = 3
fake_cv2.CAP_PROP_FRAME_HEIGHT = 4
fake_cv2.CAP_PROP_FPS = 5
fake_cv2.CAP_PROP_FOURCC = 6
fake_cv2.CAP_PROP_BUFFERSIZE = 7
fake_cv2.IMWRITE_JPEG_QUALITY = 8
fake_cv2.VideoWriter_fourcc = lambda *_args: 0x47504A4D
fake_cv2.imencode = lambda *_args: (True, b"jpeg")
fake_cv2.__version__ = "test"
sys.modules["cv2"] = fake_cv2
SPEC = importlib.util.spec_from_file_location("benchmark_windows_cameras", MODULE_PATH)
benchmark = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(benchmark)


class StepClock:
    def __init__(self, step=0.01):
        self.value = 0.0
        self.step = step

    def __call__(self):
        value = self.value
        self.value += self.step
        return value


class FakeCapture:
    def __init__(self, opened=True):
        self.opened = opened
        self.released = False
        self.settings = []
        self.values = {
            fake_cv2.CAP_PROP_FRAME_WIDTH: 640,
            fake_cv2.CAP_PROP_FRAME_HEIGHT: 480,
            fake_cv2.CAP_PROP_FPS: 60.0,
            fake_cv2.CAP_PROP_FOURCC: fake_cv2.VideoWriter_fourcc(*"MJPG"),
        }

    def isOpened(self):
        return self.opened

    def set(self, property_id, value):
        self.settings.append((property_id, value))
        self.values[property_id] = value
        return True

    def get(self, property_id):
        return self.values.get(property_id, 0)

    def read(self):
        return True, object()

    def release(self):
        self.released = True


class BenchmarkWindowsCamerasTests(unittest.TestCase):
    def test_measure_case_is_msmf_only_orders_properties_and_releases(self):
        capture = FakeCapture()
        calls = []

        def factory(index, backend):
            calls.append((index, backend))
            return capture

        result = benchmark.measure_case(
            1,
            640,
            480,
            60,
            "size-fps-fourcc",
            warmup_seconds=0,
            raw_seconds=0.04,
            encode_seconds=0.04,
            capture_factory=factory,
            clock=StepClock(),
        )

        self.assertEqual(calls, [(1, fake_cv2.CAP_MSMF)])
        relevant = [
            property_id
            for property_id, _value in capture.settings
            if property_id
            in {
                fake_cv2.CAP_PROP_FRAME_WIDTH,
                fake_cv2.CAP_PROP_FRAME_HEIGHT,
                fake_cv2.CAP_PROP_FPS,
                fake_cv2.CAP_PROP_FOURCC,
            }
        ]
        self.assertEqual(
            relevant,
            [
                fake_cv2.CAP_PROP_FRAME_WIDTH,
                fake_cv2.CAP_PROP_FRAME_HEIGHT,
                fake_cv2.CAP_PROP_FPS,
                fake_cv2.CAP_PROP_FOURCC,
            ],
        )
        self.assertTrue(capture.released)
        self.assertTrue(result["opened"])
        self.assertGreater(result["raw"]["fps"], 0)
        self.assertGreater(result["encode"]["encode_fps"], 0)
        self.assertEqual(result["reported"]["fourcc"], "MJPG")

    def test_measure_case_releases_a_capture_that_cannot_open(self):
        capture = FakeCapture(opened=False)
        result = benchmark.measure_case(
            0,
            320,
            240,
            30,
            "fourcc-size-fps",
            warmup_seconds=0,
            raw_seconds=0,
            encode_seconds=0,
            capture_factory=lambda *_args: capture,
            clock=StepClock(),
        )

        self.assertFalse(result["opened"])
        self.assertIn("Could not open", result["error"])
        self.assertTrue(capture.released)

    def test_quick_matrix_is_focused_and_bounded(self):
        matrix = list(benchmark.build_matrix(quick=True))
        self.assertEqual(len(matrix), 8)
        self.assertEqual({(width, height) for width, height, _fps, _order in matrix}, {(640, 480), (320, 240)})
        self.assertEqual({fps for _width, _height, fps, _order in matrix}, {30, 60})
        self.assertEqual(
            {order for _width, _height, _fps, order in matrix},
            {"size-fps-fourcc", "fourcc-size-fps"},
        )

    def test_select_best_case_prefers_a_60_fps_request_then_throughput(self):
        at_30 = {
            "opened": True,
            "requested": {"fps": 30},
            "raw": {"fps": 100},
            "encode": {"encode_fps": 100},
        }
        at_60 = {
            "opened": True,
            "requested": {"fps": 60},
            "raw": {"fps": 40},
            "encode": {"encode_fps": 40},
        }
        self.assertIs(benchmark.select_best_case([at_30, at_60]), at_60)

    def test_concurrent_measurement_releases_every_capture(self):
        captures = [FakeCapture(), FakeCapture()]
        created = list(captures)

        def factory(_index, _backend):
            return captures.pop(0)

        case = lambda index: {
            "index": index,
            "requested": {
                "width": 320,
                "height": 240,
                "fps": 60,
                "property_order": "size-fps-fourcc",
            },
        }
        response = benchmark.measure_concurrent_best(
            [case(0), case(1)],
            warmup_seconds=0,
            total_seconds=0,
            capture_factory=factory,
            clock=StepClock(),
        )

        self.assertEqual(response["error"], "")
        self.assertEqual(len(response["results"]), 2)
        self.assertTrue(all(capture.released for capture in created))

    def test_output_must_be_json_under_runtime(self):
        output = benchmark._output_path(str(benchmark.RUNTIME_ROOT / "camera.json"))
        self.assertEqual(output, benchmark.RUNTIME_ROOT / "camera.json")
        with self.assertRaises(argparse.ArgumentTypeError):
            benchmark._output_path("outside.json")


if __name__ == "__main__":
    unittest.main()

import importlib.util
import json
import sys
import types
import unittest
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy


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


class RecordingCapture(FakeCapture):
    """Capture cycling a fixed pattern of real numpy frames."""

    def __init__(self, pattern):
        super().__init__()
        self.pattern = list(pattern)
        self.delivered = []

    def read(self):
        frame = self.pattern[len(self.delivered) % len(self.pattern)]
        self.delivered.append(frame)
        return True, frame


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

    # -- fresh-frame counting and the --fresh-check probe --------------------

    def test_measure_phase_counts_fresh_frames_by_content_fingerprint(self):
        """Duplicate numpy frames count once; every content change is fresh."""
        frame_a = numpy.zeros((4, 4, 3), dtype=numpy.uint8)
        frame_b = numpy.full((4, 4, 3), 7, dtype=numpy.uint8)
        capture = RecordingCapture([frame_a, frame_a, frame_b, frame_b])
        # Step-1 clock: exactly 4 reads fit inside a 12 s window (3 calls/loop).
        measurement = benchmark._measure_phase(
            capture, 12.0, False, 70, StepClock(step=1.0)
        )

        self.assertEqual(len(capture.delivered), 4)
        self.assertEqual(measurement["frames"], 4)
        self.assertEqual(measurement["fresh_frames"], 2)
        self.assertAlmostEqual(
            measurement["fresh_fps"],
            measurement["fresh_frames"] / measurement["elapsed_seconds"],
        )
        for legacy_key in (
            "elapsed_seconds",
            "frames",
            "failures",
            "fps",
            "read_latency_ms_p50",
            "read_latency_ms_p95",
            "encoded_frames",
            "encode_fps",
            "jpeg_bytes_average",
        ):
            self.assertIn(legacy_key, measurement)

    def test_measure_phase_object_frames_report_zero_fresh(self):
        """The legacy object()-frame stub keeps working: no fingerprinting."""
        measurement = benchmark._measure_phase(
            FakeCapture(), 12.0, False, 70, StepClock(step=1.0)
        )

        self.assertGreater(measurement["frames"], 0)
        self.assertEqual(measurement["fresh_frames"], 0)
        self.assertEqual(measurement["fresh_fps"], 0.0)
        self.assertGreater(measurement["fps"], 0)

    def test_fresh_check_verdict_ok_and_throttled_boundaries(self):
        self.assertEqual(
            benchmark.fresh_check_verdict(30, raw_fps=30.2, fresh_fps=27.0), "OK"
        )
        self.assertEqual(
            benchmark.fresh_check_verdict(30, raw_fps=30.2, fresh_fps=30.0), "OK"
        )
        throttled = benchmark.fresh_check_verdict(30, raw_fps=30.1, fresh_fps=26.9)
        self.assertTrue(throttled.startswith("THROTTLED"))
        self.assertIn("fresh below 27", throttled)
        self.assertIn("shared hub/controller or extender", throttled)

    def test_measure_fresh_check_opens_msmf_releases_and_summarizes(self):
        frame_a = numpy.zeros((4, 4, 3), dtype=numpy.uint8)
        frame_b = numpy.full((4, 4, 3), 9, dtype=numpy.uint8)
        created = []

        def factory(index, backend):
            self.assertEqual(backend, fake_cv2.CAP_MSMF)
            capture = RecordingCapture([frame_a, frame_b])
            created.append(capture)
            return capture

        response = benchmark.measure_fresh_check(
            [0],
            640,
            480,
            30,
            warmup_seconds=0,
            fresh_seconds=0.12,
            capture_factory=factory,
            clock=StepClock(),
        )

        self.assertEqual(response["error"], "")
        self.assertEqual(len(response["results"]), 1)
        camera = response["results"][0]
        self.assertEqual(camera["index"], 0)
        self.assertEqual(camera["backend"], "MSMF")
        self.assertEqual(camera["requested"], {
            "width": 640, "height": 480, "fps": 30, "fourcc": "MJPG",
        })
        self.assertEqual(camera["fresh_frames"], camera["frames"])
        self.assertGreater(camera["raw_fps"], 0)
        self.assertEqual(camera["duplicate_pct"], 0.0)
        self.assertEqual(camera["verdict"], "OK")
        self.assertTrue(all(capture.released for capture in created))

    def test_measure_fresh_check_reports_open_failure_and_releases(self):
        capture = FakeCapture(opened=False)
        response = benchmark.measure_fresh_check(
            [3],
            640,
            480,
            30,
            warmup_seconds=0,
            fresh_seconds=0,
            capture_factory=lambda _index, _backend: capture,
            clock=StepClock(step=1.0),
        )
        self.assertIn("Could not open MSMF capture", response["error"])
        self.assertEqual(response["results"], [])
        self.assertTrue(capture.released)

    def test_parse_args_fresh_check_defaults_and_output_validation(self):
        args = benchmark.parse_args(["--fresh-check"])
        self.assertTrue(args.fresh_check)
        self.assertEqual(args.output, benchmark.RUNTIME_ROOT / "camera_fresh_fps.json")
        self.assertEqual((args.width, args.height, args.fps), (640, 480, 30))
        self.assertEqual(args.fresh_seconds, 10.0)

        # Normal mode still requires --output; fresh-check bounds are enforced.
        with self.assertRaises(SystemExit):
            benchmark.parse_args([])
        with self.assertRaises(SystemExit):
            benchmark.parse_args(["--fresh-check", "--fresh-seconds", "1"])
        with self.assertRaises(SystemExit):
            benchmark.parse_args(["--fresh-check", "--fresh-seconds", "61"])

    def test_run_fresh_check_prints_writes_json_and_returns_exit_code(self):
        frame_a = numpy.zeros((4, 4, 3), dtype=numpy.uint8)
        frame_b = numpy.full((4, 4, 3), 5, dtype=numpy.uint8)
        original_capture = getattr(fake_cv2, "VideoCapture", None)
        fake_cv2.VideoCapture = lambda _index, _backend: RecordingCapture(
            [frame_a, frame_b]
        )
        try:
            with TemporaryDirectory() as root:
                args = SimpleNamespace(
                    fresh_check=True,
                    fresh_seconds=2.0,
                    indices=[0, 1],
                    width=640,
                    height=480,
                    fps=30,
                    output=Path(root) / "camera_fresh_fps.json",
                )
                exit_code = benchmark.run_fresh_check(args)
                payload = json.loads(args.output.read_text(encoding="utf-8"))
        finally:
            if original_capture is None:
                del fake_cv2.VideoCapture
            else:
                fake_cv2.VideoCapture = original_capture

        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(payload["mode"], "fresh_check")
        self.assertEqual(payload["passed"], True)
        self.assertEqual(len(payload["results"]), 2)
        for camera in payload["results"]:
            self.assertEqual(camera["backend"], "MSMF")
            self.assertGreaterEqual(camera["fresh_fps"], 0.9 * 30)


if __name__ == "__main__":
    unittest.main()

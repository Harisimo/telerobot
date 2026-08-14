import json
import sys
import time
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "launcher"))

from supervisor_api import FilteredLogBuffer
from webxr_log_mirror import WebXRLogMirror


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class WebXRLogMirrorTests(unittest.TestCase):
    def test_forwards_existing_and_new_filtered_lines(self):
        buffer = FilteredLogBuffer(capacity=20)
        buffer.append("System Ready.")
        requests = []

        def urlopen(request, **_kwargs):
            requests.append(request)
            return _Response()

        mirror = WebXRLogMirror(lambda: buffer, urlopen=urlopen)
        mirror.start("s" * 32)
        deadline = time.monotonic() + 2
        while len(requests) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        buffer.append("Camera ready.")
        while len(requests) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        mirror.stop()

        self.assertGreaterEqual(len(requests), 2)
        sent = [
            line
            for request in requests
            for line in json.loads(request.data.decode("utf-8"))["lines"]
        ]
        self.assertEqual(sent, ["System Ready.", "Camera ready."])
        self.assertEqual(
            requests[0].headers["X-telerobot-action-secret"], "s" * 32
        )


if __name__ == "__main__":
    unittest.main()

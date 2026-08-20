import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from windows_camera_bridge_pipeline import WindowsCameraBridgePipeline  # noqa: E402
from windows_camera_runtime import WindowsCameraRuntime  # noqa: E402
from log_filters import should_hide_log_line  # noqa: E402


class _Process:
    def __init__(self):
        self.stopped = False

    def poll(self):
        return None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.stopped = True


class WindowsCameraBridgePipelineTests(unittest.TestCase):
    def test_failed_camera_has_friendly_log_and_debug_only_details(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = WindowsCameraRuntime(role_store_path=root / "roles.json")
            pipeline = WindowsCameraBridgePipeline(runtime)
            logs = []
            process = _Process()
            clock_values = iter((0.0, 11.0))

            result = pipeline.start(
                [("right_wrist", 1)],
                bridge_script=root / "bridge.py",
                root_dir=root,
                profile=(640, 480, 30, 50),
                saved_vidpid_for_role=lambda _role: "",
                source_ready=lambda _info, _fps: False,
                format_health=lambda _info, _fps: "not ready",
                redact=str,
                log=logs.append,
                stop_event=None,
                process_factory=lambda *_args, **_kwargs: process,
                urlopen=lambda *_args, **_kwargs: None,
                token_factory=lambda _size: "secret",
                token_path_factory=lambda port: root / f"token-{port}",
                wall_clock=lambda: next(clock_values, 11.0),
                sleep=lambda _seconds: None,
                executable="python",
                creationflags=0,
                max_attempts=1,
                retry_delay_seconds=0,
            )

            self.assertEqual(result, {})
            self.assertTrue(process.stopped)
            self.assertTrue(any("close other camera apps" in line for line in logs))
            self.assertTrue(any(line.startswith("[camera-bridge]") for line in logs))
            self.assertFalse(should_hide_log_line(logs[-2]))
            self.assertTrue(should_hide_log_line(logs[-1]))
            self.assertFalse((root / "token-8766").exists())


if __name__ == "__main__":
    unittest.main()

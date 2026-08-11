import sys
import unittest
from pathlib import Path
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from windows_camera_runtime import WindowsCameraRuntime  # noqa: E402


class MemoryConfig:
    def __init__(self, content):
        self.content = content

    def exists(self):
        return True

    def read_text(self, **_kwargs):
        return self.content

    def write_text(self, content, **_kwargs):
        self.content = content


class WindowsCameraRuntimeTests(unittest.TestCase):
    def test_profile_and_credential_redaction_are_owned_without_launcher_state(self):
        runtime = WindowsCameraRuntime()
        runtime.set_profile(640, 480, 30, 50)
        runtime.register_bridge("wrist", object(), "bridge-secret", 8766)

        self.assertEqual(
            (runtime.last_width, runtime.last_height, runtime.last_fps, runtime.last_quality),
            (640, 480, 30, 50),
        )
        self.assertEqual(
            runtime.redact("http://localhost/video?token=bridge-secret&x=1"),
            "http://localhost/video?token=REDACTED&x=1",
        )

    def test_scrub_credentials_updates_camera_and_config_without_leaking_token(self):
        runtime = WindowsCameraRuntime()
        runtime.register_bridge("wrist", object(), "bridge-secret", 8766)
        cameras = [{"index": "http://127.0.0.1/video?token=bridge-secret"}]
        config = MemoryConfig('index: "http://127.0.0.1/video?token=bridge-secret"')

        runtime.scrub_credentials(cameras, config, log=Mock())

        self.assertNotIn("bridge-secret", cameras[0]["index"])
        self.assertNotIn("bridge-secret", config.content)
        self.assertIn("token=REDACTED", config.content)

    def test_stop_gracefully_releases_each_tracked_bridge_then_clears_state(self):
        runtime = WindowsCameraRuntime()
        process = Mock()
        runtime.register_bridge("workspace", process, "bridge-secret", 8766)
        opened = []
        log = Mock()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)

        stopped = runtime.stop(
            cameras=[],
            config_path=MemoryConfig(""),
            log=log,
            orphan_cleanup=Mock(),
            clock=lambda: 42.0,
            urlopen=lambda url, timeout: opened.append((url, timeout)) or response,
        )

        self.assertTrue(stopped)
        self.assertIn("token=bridge-secret", opened[0][0])
        process.wait.assert_called_once_with(timeout=3)
        self.assertEqual(runtime.processes, {})
        self.assertEqual(runtime.tokens, {})
        self.assertEqual(runtime.ports, {})
        self.assertEqual(runtime.released_at, 42.0)
        self.assertEqual(log.call_args.args[0], ">> Windows Native Camera Service stopped.\n")

    def test_settle_waits_only_for_remaining_preview_and_bridge_release_windows(self):
        runtime = WindowsCameraRuntime()
        runtime.released_at = 9.5
        waits = []
        logs = []
        preview = object()

        runtime.settle_preview_handoff(
            preview_process=preview,
            preview_released_at=9.0,
            preview_settle_seconds=1.5,
            bridge_settle_seconds=1.5,
            is_process_live=lambda process: process is preview,
            stop_preview=Mock(),
            log=logs.append,
            clock=lambda: 10.0,
            sleep=waits.append,
        )

        self.assertEqual(waits, [0.5, 1.0])
        self.assertIn(">> Releasing Windows camera previews before native capture...\n", logs)
        self.assertIn(
            ">> Waiting briefly for Windows camera preview handles to release...\n",
            logs,
        )


if __name__ == "__main__":
    unittest.main()

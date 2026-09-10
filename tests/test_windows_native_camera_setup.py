import sys
import unittest
from pathlib import Path
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.launcher_settings import LauncherSettings  # noqa: E402
from launcher.log_filters import should_hide_log_line  # noqa: E402
from launcher.windows_camera_runtime import WindowsCameraRuntime  # noqa: E402
from launcher.windows_native_camera_setup import WindowsNativeCameraSetup  # noqa: E402


class WindowsNativeCameraSetupTests(unittest.TestCase):
    def setUp(self):
        self.runtime = WindowsCameraRuntime()
        self.runtime.set_profile(960, 720, 30, 50)
        self.logs = []
        self.abort = Mock()
        self.release = Mock()
        self.stop = Mock()
        self.service = WindowsNativeCameraSetup(self.runtime)

    @staticmethod
    def _require_index(item):
        value = item.get("windows_index")
        if not isinstance(value, int):
            raise ValueError("missing index")
        return value

    def _setup(self, *, assignments=(), buses=(), prompted=True, browser=True, urls=None):
        start = Mock(return_value={} if urls is None else urls)
        result = self.service.setup(
            LauncherSettings(),
            assignments=assignments,
            camera_buses=buses,
            roles_prompted=prompted,
            explicit_role_indexes=browser,
            require_index=self._require_index,
            release_cameras=self.release,
            start_bridges=start,
            stop_bridges=self.stop,
            log=self.logs.append,
            abort=self.abort,
        )
        return result, start

    def test_browser_assignments_keep_explicit_indices_and_release_selected_buses(self):
        assignments = [
            {"role": "overhead", "windows_index": 4},
            {"role": "disabled", "windows_index": 2},
            {"role": "right_wrist", "windows_index": 1},
        ]
        result, start = self._setup(
            assignments=assignments,
            buses=["1-2", "5-6"],
            urls={
                "overhead": "http://127.0.0.1:8766/video.mjpg?token=one",
                "right_wrist": "http://127.0.0.1:8767/video.mjpg?token=two",
            },
        )

        self.assertTrue(result.ready)
        self.release.assert_called_once_with(["1-2", "5-6"])
        start.assert_called_once_with([("overhead", 4), ("right_wrist", 1)])
        self.assertEqual([camera["name"] for camera in result.detected_cameras], ["overhead", "right_wrist"])
        self.assertEqual(result.detected_cameras[0]["width"], 960)
        self.assertEqual(
            result.detected_cameras[0]["index"],
            "http://127.0.0.1:8766/video.mjpg?token=one",
        )
        self.assertEqual(
            result.detected_cameras[1]["index"],
            "http://127.0.0.1:8767/video.mjpg?token=two",
        )

    def test_service_status_is_debug_only_but_camera_ready_is_normal(self):
        result, _start = self._setup(
            assignments=[{"role": "workspace", "windows_index": 0}],
            urls={"workspace": "http://127.0.0.1:8766/video.mjpg"},
        )

        self.assertTrue(result.ready)
        service_status = (
            "✅ Windows Native Camera Service Active: cameras remain on Windows."
        )
        camera_ready = (
            "✅ Windows-native cameras ready: workspace (960x720@30)."
        )
        self.assertEqual(
            [line.rstrip("\n") for line in self.logs],
            [service_status, camera_ready],
        )
        self.assertTrue(should_hide_log_line(service_status, debug_enabled=False))
        self.assertFalse(should_hide_log_line(service_status, debug_enabled=True))
        self.assertFalse(should_hide_log_line(camera_ready, debug_enabled=False))

    def test_genuine_camera_startup_failure_remains_visible_in_normal_mode(self):
        assignments = [{"role": "workspace", "windows_index": 0}]
        result, _start = self._setup(assignments=assignments, urls={})

        self.assertFalse(result.ready)
        failure = self.abort.call_args.args[0]
        self.assertIn("did not provide live frames", failure)
        self.assertFalse(should_hide_log_line(failure, debug_enabled=False))

    def test_positional_assignments_abort_when_a_required_role_is_missing(self):
        assignments = [
            {"role": "overhead"},
            {"role": "disabled"},
            {"role": "right_wrist"},
        ]
        result, start = self._setup(
            assignments=assignments,
            browser=False,
            urls={"overhead": "ready-url"},
        )

        self.assertFalse(result.ready)
        start.assert_called_once_with([("overhead", 0), ("right_wrist", 2)])
        self.assertEqual(result.detected_cameras, ())
        self.assertIn("Missing roles: right_wrist", self.abort.call_args.args[0])
        self.assertIn("Reconnect or reassign", self.abort.call_args.args[0])
        self.stop.assert_called_once_with()

    def test_no_enabled_role_aborts_before_bridge_start(self):
        result, start = self._setup(
            assignments=[{"role": "disabled", "windows_index": 0}],
            urls={"workspace": "unexpected"},
        )

        self.assertFalse(result.ready)
        start.assert_not_called()
        self.abort.assert_called_once_with(
            "❌ No enabled camera role was selected for Windows-native capture. Server launch aborted."
        )

    def test_no_camera_setting_bypasses_release_and_bridge_start(self):
        start = Mock()
        result = self.service.setup(
            LauncherSettings(no_cameras_mode=True),
            assignments=[{"role": "workspace", "windows_index": 0}],
            camera_buses=["1-2"],
            roles_prompted=True,
            explicit_role_indexes=True,
            require_index=self._require_index,
            release_cameras=self.release,
            start_bridges=start,
            stop_bridges=self.stop,
            log=self.logs.append,
            abort=self.abort,
        )

        self.assertTrue(result.ready)
        self.assertEqual(result.detected_cameras, ())
        self.release.assert_not_called()
        start.assert_not_called()
        self.abort.assert_not_called()

    def test_missing_browser_index_preserves_exact_failure(self):
        result, start = self._setup(
            assignments=[{"role": "workspace"}], urls={"workspace": "unused"}
        )

        self.assertFalse(result.ready)
        start.assert_not_called()
        self.assertEqual(
            self.abort.call_args.args[0],
            "Browser camera roles are missing an explicit Windows camera index. "
            "Scan and save camera roles again before launch.",
        )

    def test_unexpected_or_zero_ready_roles_stop_all_bridges(self):
        assignments = [{"role": "workspace", "windows_index": 0}]
        unexpected, _start = self._setup(
            assignments=assignments, urls={"overhead": "unexpected-url"}
        )
        self.assertFalse(unexpected.ready)
        self.stop.assert_called_once_with()
        self.assertIn("Missing roles: workspace.", self.abort.call_args.args[0])
        self.assertIn("Unexpected roles: overhead.", self.abort.call_args.args[0])

        self.stop.reset_mock()
        self.abort.reset_mock()
        empty, _start = self._setup(assignments=assignments, urls={})
        self.assertFalse(empty.ready)
        self.stop.assert_called_once_with()
        self.abort.assert_called_once_with(
            "❌ Windows-native cameras did not provide live frames. "
            "Check their connection or close other camera apps, then try again. "
            "Server launch aborted."
        )

if __name__ == "__main__":
    unittest.main()

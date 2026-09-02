import json
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.windows_camera_bridge_pipeline import (  # noqa: E402
    WindowsCameraBridgePipeline,
    format_windows_camera_health,
    windows_camera_source_ready,
    windows_camera_usb_bandwidth_advisory,
)
from launcher.windows_camera_runtime import WindowsCameraRuntime  # noqa: E402
from launcher.log_filters import should_hide_log_line  # noqa: E402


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


class _HealthResponse:
    """Minimal stand-in for a urlopen()ed /health JSON response."""

    def __init__(self, payload):
        self._payload = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _StopEventAfterFirstPoll:
    """Fake stop_event that trips when the poll loop first pauses to retry."""

    def __init__(self):
        self._set = False

    def is_set(self):
        return self._set

    def wait(self, timeout=None):
        self._set = True
        return True


def _starved_overhead_health():
    """Health shape captured while a competing bridge holds the USB stream."""
    return {
        "ok": False,
        "frames": 0,
        "error": "Camera read failed",
        "backend": "WINRT",
        "width": 640,
        "height": 480,
        "fps_target": 30,
        "capture_fps_target": 30,
        "actual_width": 640,
        "actual_height": 480,
        "actual_fps": 0.0,
        "capture_fps": 0.0,
        "capture_measurement_seconds": 0.0,
        "capture_measurement_ready": False,
        "stream_active": False,
        "last_frame_age_seconds": None,
        "actual_fourcc": "MJPG",
        "open_attempts": 1,
    }


def _healthy_wrist_health():
    return {
        "ok": True,
        "frames": 41,
        "error": "",
        "backend": "MSMF",
        "width": 640,
        "height": 480,
        "fps_target": 30,
        "capture_fps_target": 30,
        "actual_width": 640,
        "actual_height": 480,
        "actual_fps": 30.0,
        "capture_fps": 16.7,
        "capture_measurement_seconds": 1.2,
        "capture_measurement_ready": True,
        "stream_active": True,
        "last_frame_age_seconds": 0.01,
        "actual_fourcc": "MJPG",
        "open_attempts": 1,
    }


class WindowsCameraBridgePipelineTests(unittest.TestCase):
    def test_wrist_roles_open_before_auxiliary_cameras(self):
        self.assertEqual(
            WindowsCameraBridgePipeline._ordered_role_indices(
                [
                    ("overhead", 0),
                    ("right_wrist", 1),
                    ("workspace", 2),
                    ("left_wrist", 3),
                ]
            ),
            [
                ("right_wrist", 1),
                ("left_wrist", 3),
                ("overhead", 0),
                ("workspace", 2),
            ],
        )

    def test_non_wrist_roles_keep_index_and_name_order(self):
        self.assertEqual(
            WindowsCameraBridgePipeline._ordered_role_indices(
                [("workspace", 2), ("overhead", 0), ("side", 1)]
            ),
            [("overhead", 0), ("side", 1), ("workspace", 2)],
        )

    def test_index_only_bridge_uses_same_msmf_any_fallback_as_preview(self):
        command = WindowsCameraBridgePipeline._command(
            executable="python",
            bridge_script=Path("bridge.py"),
            port=8766,
            token_path=Path("token.txt"),
            camera_index=1,
            width=640,
            height=480,
            fps=30,
            quality=50,
            role="right_wrist",
            device_vidpid="",
        )

        self.assertEqual(command[command.index("--backend") + 1], "auto")
        self.assertNotIn("--device-vidpid", command)

    def test_vidpid_bound_bridge_keeps_winrt_backend(self):
        command = WindowsCameraBridgePipeline._command(
            executable="python",
            bridge_script=Path("bridge.py"),
            port=8766,
            token_path=Path("token.txt"),
            camera_index=1,
            width=640,
            height=480,
            fps=30,
            quality=50,
            role="right_wrist",
            device_vidpid="0c45:64ab",
        )

        self.assertEqual(command[command.index("--backend") + 1], "winrt")
        self.assertEqual(
            command[command.index("--device-vidpid") + 1], "0c45:64ab"
        )

    def test_live_frames_are_accepted_below_requested_fps(self):
        self.assertTrue(
            windows_camera_source_ready(
                {
                    "ok": True,
                    "frames": 8,
                    "stream_active": True,
                    "last_frame_age_seconds": 0.05,
                    "capture_fps": 12.0,
                },
                required_fps=30,
            )
        )

    def test_legacy_health_requires_frames_but_not_target_fps(self):
        self.assertTrue(
            windows_camera_source_ready(
                {"ok": True, "frames": 2, "capture_fps": 4.0},
                required_fps=30,
            )
        )
        self.assertFalse(
            windows_camera_source_ready(
                {"ok": False, "frames": 0, "capture_fps": 30.0},
                required_fps=30,
            )
        )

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


class WindowsCameraUsbBandwidthAdvisoryTests(unittest.TestCase):
    """The advisory fires only on proven starvation evidence (no hardware)."""

    def test_quota_detail_text_names_the_failing_role(self):
        # Literal string captured in _runtime/camera_diag results stderr_tail.
        detail = (
            "[ WARN:1@4.498] global cap_msmf.cpp:1816 "
            "CvCapture_MSMF::grabFrame videoio(MSMF): can't grab frame. "
            "Error: -2147018545"
        )
        advisory = windows_camera_usb_bandwidth_advisory(
            "overhead", detail, None, peer_streaming=False
        )
        self.assertIn("overhead", advisory)
        self.assertIn("USB bandwidth/resources may be exhausted", advisory)
        self.assertIn("different USB port/controller", advisory)

    def test_quota_hex_and_name_aliases_are_recognised(self):
        for detail in (
            "HRESULT 0x800718CF = ERROR_NOT_ENOUGH_QUOTA",
            "read failed with 800718cf",
            "MediaFrameReader start failed: 0x800705AA",
            "error_not_enough_quota",
            "not enough quota resources are available",
        ):
            with self.subTest(detail=detail):
                self.assertTrue(
                    windows_camera_usb_bandwidth_advisory(
                        "overhead", detail, None, peer_streaming=False
                    )
                )

    def test_starved_negotiated_stream_with_healthy_peer_advises(self):
        # Path (b): opened with a negotiated resolution, zero delivered
        # frames, no active stream, while another role reached streaming.
        health = _starved_overhead_health()
        detail = format_windows_camera_health(health, 30)
        advisory = windows_camera_usb_bandwidth_advisory(
            "overhead", detail, health, peer_streaming=True
        )
        self.assertIn("overhead", advisory)
        self.assertIn("USB bandwidth/resources", advisory)

    def test_quota_signature_only_in_health_error_advises(self):
        # Path (a) via the bridge payload alone: the formatted failure
        # detail is clean, but the camera-error text the bridge reported in
        # health["error"] carries the quota HRESULT.
        health = _starved_overhead_health()
        health["error"] = (
            "[ WARN:1@4.498] global cap_msmf.cpp:1816 "
            "CvCapture_MSMF::grabFrame videoio(MSMF): can't grab frame. "
            "Error: -2147018545"
        )
        advisory = windows_camera_usb_bandwidth_advisory(
            "overhead", "not ready yet", health, peer_streaming=False
        )
        self.assertIn("overhead", advisory)
        self.assertIn("USB bandwidth/resources may be exhausted", advisory)

    def test_starved_negotiated_stream_without_peer_keeps_generic(self):
        # Only camera on the machine: never blame bandwidth.
        health = _starved_overhead_health()
        self.assertEqual(
            windows_camera_usb_bandwidth_advisory(
                "overhead",
                format_windows_camera_health(health, 30),
                health,
                peer_streaming=False,
            ),
            "",
        )

    def test_explicit_busy_detail_keeps_generic_message(self):
        self.assertEqual(
            windows_camera_usb_bandwidth_advisory(
                "overhead",
                "Could not open Windows camera index 0: device is reserved "
                "by another application",
                None,
                peer_streaming=True,
            ),
            "",
        )

    def test_not_opened_detail_keeps_generic_message(self):
        # The bridge never negotiated a resolution (frames=0, actual dims=0,
        # explicit opened=False): could be a dead camera, not bandwidth.
        health = _starved_overhead_health()
        health.update(opened=False, actual_width=0, actual_height=0)
        detail = (
            "frames=0; backend=unknown; capture status=Could not open "
            "Windows camera index 0 after attempt 2"
        )
        self.assertEqual(
            windows_camera_usb_bandwidth_advisory(
                "overhead", detail, health, peer_streaming=True
            ),
            "",
        )

    def test_missing_resolution_dimensions_keep_generic_message(self):
        health = _starved_overhead_health()
        health.update(actual_width=0, actual_height=0)
        self.assertEqual(
            windows_camera_usb_bandwidth_advisory(
                "overhead",
                "not ready yet",
                health,
                peer_streaming=True,
            ),
            "",
        )

    def test_unknown_detail_keeps_generic_message(self):
        self.assertEqual(
            windows_camera_usb_bandwidth_advisory(
                "overhead",
                "server start cancelled",
                None,
                peer_streaming=True,
            ),
            "",
        )


class WindowsCameraBandwidthStartupCompositionTests(unittest.TestCase):
    """Composed startup output: advisory plus (not instead of) the detail line."""

    def _start(self, root, logs, role_indices, health_by_port, stop_event=None):
        runtime = WindowsCameraRuntime(role_store_path=root / "roles.json")
        pipeline = WindowsCameraBridgePipeline(runtime)
        clock = iter([float(step) for step in range(0, 100)] + [1000.0] * 100)

        def fake_urlopen(url, timeout=None):
            for port, payload in health_by_port.items():
                if f":{port}/" in url:
                    return _HealthResponse(payload)
            raise AssertionError(f"unexpected health poll: {url}")

        return pipeline.start(
            role_indices,
            bridge_script=root / "bridge.py",
            root_dir=root,
            profile=(640, 480, 30, 50),
            saved_vidpid_for_role=lambda _role: "",
            source_ready=windows_camera_source_ready,
            format_health=format_windows_camera_health,
            redact=str,
            log=logs.append,
            stop_event=stop_event,
            process_factory=lambda *_args, **_kwargs: _Process(),
            urlopen=fake_urlopen,
            token_factory=lambda _size: "secret",
            token_path_factory=lambda port: root / f"token-{port}",
            wall_clock=lambda: next(clock),
            sleep=lambda _seconds: None,
            executable="python",
            creationflags=0,
            max_attempts=1,
            retry_delay_seconds=0,
        )

    def test_advisory_coexists_with_low_level_failure_line(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logs = []
            result = self._start(
                root,
                logs,
                [("overhead", 0), ("right_wrist", 1)],
                {8766: _healthy_wrist_health(), 8767: _starved_overhead_health()},
            )

            self.assertEqual(sorted(result), ["right_wrist"])
            advisory_lines = [line for line in logs if "USB bandwidth/resources" in line]
            self.assertEqual(len(advisory_lines), 1)
            self.assertIn("'overhead'", advisory_lines[0])
            failed_lines = [
                line for line in logs if line.startswith("[camera-bridge] FAILED")
            ]
            self.assertEqual(len(failed_lines), 1)
            # The low-level health detail line is preserved underneath the
            # advisory, unchanged in format.
            self.assertIn("FAILED bridge for 'overhead'", failed_lines[0])
            self.assertIn("frames=0", failed_lines[0])
            self.assertIn("capture status=Camera read failed", failed_lines[0])
            self.assertTrue(should_hide_log_line(failed_lines[0]))
            self.assertFalse(should_hide_log_line(advisory_lines[0]))

    def test_generic_user_message_survives_when_nothing_proves_bandwidth(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logs = []
            result = self._start(
                root,
                logs,
                [("overhead", 0)],
                {8766: _starved_overhead_health()},
            )

            self.assertEqual(result, {})
            self.assertFalse(any("USB bandwidth/resources" in line for line in logs))
            self.assertTrue(
                any(
                    "Camera 'overhead' could not start. Check its USB connection"
                    in line
                    for line in logs
                )
            )
            failed_lines = [
                line for line in logs if line.startswith("[camera-bridge] FAILED")
            ]
            self.assertEqual(len(failed_lines), 1)
            self.assertIn("frames=0", failed_lines[0])
            self.assertIn("capture status=Camera read failed", failed_lines[0])

    def test_user_cancellation_never_gets_the_bandwidth_advisory(self):
        # A cancelled poll can leave a starved-shaped snapshot as the last
        # health even while the wrist streams; the cancellation status must
        # win and keep the generic user message.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logs = []
            result = self._start(
                root,
                logs,
                [("overhead", 0), ("right_wrist", 1)],
                {8766: _healthy_wrist_health(), 8767: _starved_overhead_health()},
                stop_event=_StopEventAfterFirstPoll(),
            )

            self.assertEqual(sorted(result), ["right_wrist"])
            self.assertFalse(any("USB bandwidth/resources" in line for line in logs))
            self.assertTrue(
                any(
                    "Camera 'overhead' could not start. Check its USB connection"
                    in line
                    for line in logs
                )
            )
            failed_lines = [
                line for line in logs if line.startswith("[camera-bridge] FAILED")
            ]
            self.assertEqual(len(failed_lines), 1)
            self.assertIn("server start cancelled", failed_lines[0])


if __name__ == "__main__":
    unittest.main()

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.windows_camera_runtime import CameraAssignmentState, WindowsCameraRuntime  # noqa: E402


class WindowsCameraIdentityStoreTests(unittest.TestCase):
    def test_camera_identities_round_trip_atomically_beside_role_store(self):
        with tempfile.TemporaryDirectory() as parent:
            store = Path(parent) / "windows_camera_roles.json"
            runtime = WindowsCameraRuntime(role_store_path=store)

            runtime.save_camera_identities(
                ["USB\\VID_0C45&PID_64AB\\6&2", "USB\\VID_1BCF&PID_2C99\\5&3",
                 "USB\\VID_0C45&PID_64AB\\6&2", "  "]
            )

            sidecar = Path(parent) / "windows_camera_identities.json"
            self.assertTrue(sidecar.is_file())
            self.assertFalse(sidecar.with_suffix(".tmp").exists())
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertIn("saved_at", payload)
            self.assertEqual(
                payload["identities"],
                [
                    "USB\\VID_0C45&PID_64AB\\6&2",
                    "USB\\VID_1BCF&PID_2C99\\5&3",
                ],
            )
            self.assertEqual(runtime.load_camera_identities(), payload["identities"])

    def test_camera_identities_are_kept_out_of_the_role_store(self):
        with tempfile.TemporaryDirectory() as parent:
            store = Path(parent) / "windows_camera_roles.json"
            runtime = WindowsCameraRuntime(role_store_path=store)
            runtime.save_roles(
                [{"key": "windows-index:0", "role": "right_wrist"}],
                role_presets=("right_wrist", "workspace", "disabled"),
                role_key=lambda camera: camera["key"],
            )
            runtime.save_camera_identities(["USB\\VID_0C45&PID_64AB\\6&2"])

            # The identity sidecar never becomes a role key: index-only stores
            # keep the MSMF/ANY backend coupling intact.
            self.assertEqual(
                runtime.load_roles(), {"windows-index:0": "right_wrist"}
            )
            self.assertEqual(runtime.saved_vidpid_for_role("right_wrist"), "")

    def test_load_camera_identities_missing_or_corrupt_returns_empty(self):
        with tempfile.TemporaryDirectory() as parent:
            store = Path(parent) / "windows_camera_roles.json"
            runtime = WindowsCameraRuntime(role_store_path=store)
            sidecar = Path(parent) / "windows_camera_identities.json"

            self.assertEqual(runtime.load_camera_identities(), [])

            sidecar.write_text("not json", encoding="utf-8")
            self.assertEqual(runtime.load_camera_identities(), [])

            sidecar.write_text(json.dumps(["unexpected", "list"]), encoding="utf-8")
            self.assertEqual(runtime.load_camera_identities(), [])

            sidecar.write_text(
                json.dumps({"saved_at": "x", "identities": "nope"}), encoding="utf-8"
            )
            self.assertEqual(runtime.load_camera_identities(), [])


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

    def test_role_store_persists_atomically_and_resolves_saved_vidpid(self):
        with tempfile.TemporaryDirectory() as parent:
            store = Path(parent) / "camera_roles.json"
            runtime = WindowsCameraRuntime(role_store_path=store)
            assignments = [
                {"key": "0c45:64ab|wrist|1-2", "role": "right_wrist"},
                {"key": "ignore", "role": "not-a-role"},
            ]

            runtime.save_roles(
                assignments,
                role_presets=("right_wrist", "overhead", "disabled"),
                role_key=lambda camera: camera["key"],
            )

            self.assertEqual(
                runtime.load_roles(), {"0c45:64ab|wrist|1-2": "right_wrist"}
            )
            self.assertEqual(
                runtime.saved_vidpid_for_role("right_wrist"), "0c45:64ab"
            )
            self.assertFalse(store.with_suffix(".tmp").exists())

    def test_role_store_removes_stale_key_for_reassigned_enabled_role(self):
        with tempfile.TemporaryDirectory() as parent:
            store = Path(parent) / "nested" / "camera_roles.json"
            runtime = WindowsCameraRuntime(role_store_path=store)
            role_key = lambda camera: camera["key"]
            runtime.save_roles(
                [{"key": "windows-index:0", "role": "right_wrist"}],
                role_presets=("right_wrist", "workspace", "disabled"),
                role_key=role_key,
            )
            runtime.save_roles(
                [{"key": "windows-index:1", "role": "right_wrist"}],
                role_presets=("right_wrist", "workspace", "disabled"),
                role_key=role_key,
            )

            self.assertEqual(runtime.load_roles(), {"windows-index:1": "right_wrist"})

    def test_enabled_buses_use_role_selection_or_candidate_fallback(self):
        selected = WindowsCameraRuntime.enabled_camera_buses(
            "unused",
            roles_prompted=True,
            pending_roles=(
                {"busid": "1-2", "role": "right_wrist"},
                {"busid": "2-3", "role": "disabled"},
            ),
            build_candidates=lambda *_args: self.fail("fallback should not run"),
            is_busid=lambda _value: True,
        )
        fallback = WindowsCameraRuntime.enabled_camera_buses(
            "usb list",
            roles_prompted=False,
            pending_roles=(),
            build_candidates=lambda output, predicate: [
                {"busid": "4-5"}, {"busid": ""}
            ],
            is_busid=lambda _value: True,
        )

        self.assertEqual(selected, ["1-2"])
        self.assertEqual(fallback, ["4-5"])

    def test_assignment_state_rejects_stale_events_and_expires_old_scans(self):
        state = CameraAssignmentState()
        pending = {"launch_id": "one"}
        generation = state.next_generation(pending)
        process = object()
        state.preview_process = process

        self.assertTrue(state.accepts_event(process, generation))
        self.assertFalse(state.accepts_event(object(), generation))
        state.complete_scan(generation, 10.0)
        self.assertTrue(state.scan_is_fresh(pending, 5.0, 15.0))
        self.assertFalse(state.scan_is_fresh(pending, 5.0, 15.1))

    def test_assignment_state_validates_roles_and_projects_saved_fields(self):
        state = CameraAssignmentState()
        state.candidates = [
            {
                "recognized": True,
                "role": "right_wrist",
                "busid": None,
                "vidpid": "0c45:64ab",
                "usb_name": "Arm camera",
                "windows_index": 1,
                "preview_only": "ignored",
            },
            {"recognized": True, "role": "disabled", "windows_index": 0},
        ]

        self.assertTrue(
            state.roles_are_complete(
                state.candidates, ("right_wrist", "workspace", "disabled")
            )
        )
        self.assertEqual(
            state.pending_roles(),
            [
                {
                    "role": "right_wrist",
                    "busid": None,
                    "vidpid": "0c45:64ab",
                    "usb_name": "Arm camera",
                    "windows_index": 1,
                },
                {
                    "role": "disabled",
                    "busid": None,
                    "vidpid": "",
                    "usb_name": "",
                    "windows_index": 0,
                },
            ],
        )


if __name__ == "__main__":
    unittest.main()

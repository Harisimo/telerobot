import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.browser_camera_coordinator import BrowserCameraCoordinator  # noqa: E402


class ImmediateThread:
    def __init__(self, target, **_kwargs):
        self.target = target

    def start(self):
        self.target()


def _raise_oserror():
    raise OSError("injected enumeration failure")


class FakeProcess:
    def __init__(self, output="AVAILABLE\t1\n"):
        self.output = output
        self.killed = False

    def poll(self):
        return None

    def wait(self, timeout=None):
        self.wait_timeout = timeout
        return 0

    def communicate(self, timeout=None):
        return self.output, ""

    def terminate(self):
        self.killed = True

    def kill(self):
        self.killed = True


class BrowserCameraCoordinatorTests(unittest.TestCase):
    def _coordinator(self, root, **overrides):
        events = overrides.pop("events", [])
        starts = overrides.pop("starts", [])
        defaults = dict(
            runtime_dir=Path(root),
            snapshot_script=Path(root) / "snapshot.py",
            root_dir=Path(root),
            max_indices=4,
            role_presets=("disabled", "workspace", "right_wrist"),
            selected_profile=lambda: (640, 480, 30),
            load_roles=lambda: {},
            saved_assignments=lambda roles, presets: [],
            windows_candidates=lambda indexes: [
                {"windows_index": index, "preview_id": f"preview{index}"}
                for index in indexes
            ],
            preview_id=lambda index: f"preview{index}",
            role_key=lambda camera: f"windows-index:{camera['windows_index']}",
            require_index=lambda item: int(item["windows_index"]),
            parse_indices=lambda output: [
                int(line.split("\t")[1])
                for line in output.splitlines()
                if line.startswith("AVAILABLE\t")
            ],
            save_roles=Mock(),
            event_sink=events.append,
            start_callback=lambda decision, assignments: starts.append(
                (decision, assignments)
            )
            or True,
            log=Mock(),
            process_factory=lambda *args, **kwargs: FakeProcess(),
            thread_factory=ImmediateThread,
            launch_id_factory=lambda: "launch-one",
            clock=lambda: 10.0,
        )
        defaults.update(overrides)
        return BrowserCameraCoordinator(**defaults), events, starts

    def test_saved_assignment_probe_produces_data_only_worker_event(self):
        with tempfile.TemporaryDirectory() as root:
            processes = []

            def process_factory(command, **_kwargs):
                processes.append(command)
                return FakeProcess()

            coordinator, events, _starts = self._coordinator(
                root,
                saved_assignments=lambda roles, presets: [
                    {"windows_index": 1, "role": "workspace"}
                ],
                process_factory=process_factory,
            )

            self.assertTrue(coordinator.queue_start({"recording_mode": "new"}))

        self.assertIn("--probe-indices", processes[0])
        self.assertEqual(events[0]["type"], "camera_probe_finished")
        self.assertEqual(events[0]["generation"], 1)
        self.assertEqual(coordinator.state.pending_start["scan_generation"], 1)

    def test_stale_scan_event_cannot_replace_newer_state(self):
        with tempfile.TemporaryDirectory() as root:
            coordinator, _events, _starts = self._coordinator(root)
            current = object()
            coordinator.state.preview_process = current
            coordinator.state.generation = 2
            coordinator.state.candidates = [{"key": "newer"}]

            outcome = coordinator.apply_scan_event(
                {
                    "process": object(),
                    "generation": 1,
                    "preview_dir": Path(root),
                }
            )

        self.assertEqual(outcome, "stale")
        self.assertEqual(coordinator.state.candidates, [{"key": "newer"}])
        self.assertIs(coordinator.state.preview_process, current)

    def test_roles_apply_is_ttl_bound_and_resumes_exactly_once(self):
        with tempfile.TemporaryDirectory() as root:
            starts = []
            now = [10.0]
            coordinator, _events, _unused = self._coordinator(
                root, starts=starts, clock=lambda: now[0]
            )
            coordinator.state.pending_start = {
                "launch_id": "launch-one",
                "recording_decision": {"recording_mode": "resume"},
                "scan_generation": 3,
            }
            coordinator.state.launch_id = "launch-one"
            coordinator.state.generation = 3
            coordinator.state.completed_generation = 3
            coordinator.state.completed_at = 10.0
            coordinator.state.candidates = [
                {"key": "windows-index:1", "windows_index": 1}
            ]
            assignment = [
                {"key": "windows-index:1", "role": "workspace"}
            ]

            first = coordinator.apply_roles("launch-one", assignment)
            second = coordinator.apply_roles("launch-one", assignment)

        self.assertEqual(first, {"status": "succeeded"})
        self.assertEqual(second["reason_code"], "stale_camera_assignment")
        self.assertEqual(len(starts), 1)
        self.assertIsNone(coordinator.state.pending_start)
        self.assertEqual(coordinator.state.workflow, "idle")

    def test_expired_assignment_and_stale_cancel_preserve_pending_start(self):
        with tempfile.TemporaryDirectory() as root:
            coordinator, _events, _starts = self._coordinator(
                root, clock=lambda: 400.1, assignment_ttl=300
            )
            coordinator.state.pending_start = {
                "launch_id": "launch-one",
                "scan_generation": 1,
            }
            coordinator.state.completed_generation = 1
            coordinator.state.completed_at = 100.0
            coordinator.state.candidates = [
                {"key": "windows-index:1", "windows_index": 1}
            ]
            result = coordinator.apply_roles(
                "launch-one",
                [{"key": "windows-index:1", "role": "workspace"}],
            )

            self.assertFalse(coordinator.cancel("wrong-launch"))

        self.assertEqual(result["reason_code"], "camera_scan_expired")
        self.assertIsNotNone(coordinator.state.pending_start)
        self.assertEqual(coordinator.state.workflow, "awaiting_roles")

    def test_cancel_uses_fast_preview_shutdown(self):
        with tempfile.TemporaryDirectory() as root:
            process = FakeProcess()
            coordinator, _events, _starts = self._coordinator(root)
            coordinator.state.pending_start = {"launch_id": "launch-one"}
            coordinator.state.preview_process = process

            self.assertTrue(coordinator.cancel("launch-one", stop_scan=True))

        self.assertTrue(process.killed)
        self.assertEqual(process.wait_timeout, 0.25)

    def test_failed_scan_releases_pending_start_so_the_user_can_retry(self):
        with tempfile.TemporaryDirectory() as root:
            coordinator, _events, _starts = self._coordinator(
                root, scan_starter=lambda: False
            )

            self.assertFalse(coordinator.queue_start({"recording_mode": "new"}))
            self.assertIsNone(coordinator.state.pending_start)
            self.assertIsNone(coordinator.state.launch_id)

            self.assertFalse(coordinator.queue_start({"recording_mode": "new"}))

    def test_empty_scan_releases_pending_start(self):
        with tempfile.TemporaryDirectory() as root:
            coordinator, _events, _starts = self._coordinator(root)
            process = FakeProcess()
            coordinator.state.preview_process = process
            coordinator.state.generation = 1
            coordinator.state.pending_start = {
                "launch_id": "launch-one",
                "scan_generation": 1,
            }
            coordinator.state.launch_id = "launch-one"

            outcome = coordinator.apply_scan_event(
                {
                    "process": process,
                    "generation": 1,
                    "preview_dir": Path(root),
                }
            )

        self.assertEqual(outcome, "failed")
        self.assertIsNone(coordinator.state.pending_start)
        self.assertIsNone(coordinator.state.launch_id)

    def test_changed_saved_probe_releases_pending_start_if_rescan_cannot_start(self):
        with tempfile.TemporaryDirectory() as root:
            coordinator, _events, _starts = self._coordinator(
                root, scan_starter=lambda: False
            )
            process = FakeProcess(output="AVAILABLE\t0\n")
            coordinator.state.preview_process = process
            coordinator.state.generation = 1
            coordinator.state.pending_start = {
                "launch_id": "launch-one",
                "scan_generation": 1,
            }
            coordinator.state.launch_id = "launch-one"

            outcome = coordinator.apply_probe_event(
                {
                    "process": process,
                    "generation": 1,
                    "output": "AVAILABLE\t0\n",
                    "expected": (1,),
                    "assignments": ({"windows_index": 1, "role": "workspace"},),
                }
            )

        self.assertEqual(outcome, "failed")
        self.assertIsNone(coordinator.state.pending_start)
        self.assertIsNone(coordinator.state.launch_id)

    def test_failed_scan_discards_partial_previews_and_never_resumes(self):
        with tempfile.TemporaryDirectory() as root:
            starts = []
            coordinator, _events, _starts = self._coordinator(root, starts=starts)
            process = FakeProcess()
            coordinator.state.preview_process = process
            coordinator.state.generation = 1
            coordinator.state.pending_start = {"launch_id": "launch-one", "scan_generation": 1}
            coordinator.state.launch_id = "launch-one"
            (Path(root) / "preview0.jpg").write_bytes(b"partial")
            outcome = coordinator.apply_scan_event({
                "process": process, "generation": 1, "preview_dir": Path(root),
                "timed_out": True, "exit_code": None,
            })
            self.assertEqual(outcome, "failed")
            self.assertFalse((Path(root) / "preview0.jpg").exists())
            self.assertEqual(starts, [])
            self.assertIsNone(coordinator.state.pending_start)

    def test_saved_two_roles_do_not_auto_resume_after_partial_preview_scan(self):
        with tempfile.TemporaryDirectory() as root:
            starts = []
            coordinator, _events, _starts = self._coordinator(
                root,
                starts=starts,
                saved_assignments=lambda _roles, _presets: [
                    {"windows_index": 0, "role": "workspace"},
                    {"windows_index": 1, "role": "right_wrist"},
                ],
                load_roles=lambda: {
                    "windows-index:0": "workspace",
                    "windows-index:1": "right_wrist",
                },
                scan_starter=lambda: True,
                process_factory=lambda *args, **kwargs: FakeProcess(),
            )
            self.assertTrue(coordinator.queue_start({"recording_mode": "new"}))
            self.assertEqual(
                coordinator.state.expected_roles, {"workspace", "right_wrist"}
            )
            generation = 1
            coordinator.state.generation = generation
            coordinator.state.pending_start["scan_generation"] = generation
            coordinator.state.preview_process = FakeProcess()
            # Only index 0 produced a preview; the missing role must remain
            # actionable instead of being treated as a matching saved set.
            (Path(root) / "preview0.jpg").write_bytes(b"preview")

            outcome = coordinator.apply_scan_event(
                {
                    "process": coordinator.state.preview_process,
                    "generation": generation,
                    "preview_dir": Path(root),
                }
            )

        self.assertEqual(outcome, "awaiting_roles")
        self.assertEqual(starts, [])
        self.assertEqual(coordinator.state.workflow, "awaiting_roles")

    # -- camera USB-identity topology sidecar --------------------------------

    def _identity_fixture(self, root, **overrides):
        defaults = dict(
            saved_assignments=lambda roles, presets: [
                {"windows_index": 1, "role": "workspace"}
            ],
            camera_identity_enumeration=lambda: ["USB\\VID_B\\2"],
            save_camera_identities=Mock(),
            load_camera_identities=lambda: ["USB\\VID_A\\1"],
        )
        defaults.update(overrides)
        processes = []

        def process_factory(command, **_kwargs):
            processes.append(command)
            return FakeProcess()

        defaults.setdefault("process_factory", process_factory)
        coordinator, events, starts = self._coordinator(root, **defaults)
        return coordinator, processes, events, starts

    def test_changed_camera_identities_skip_probe_fast_path(self):
        with tempfile.TemporaryDirectory() as root:
            coordinator, processes, _events, _starts = self._identity_fixture(root)

            self.assertTrue(coordinator.queue_start({"recording_mode": "new"}))

        # The probe fast-path was skipped; only the preview scan launched.
        self.assertEqual(len(processes), 1)
        self.assertIn("--scan-indices", processes[0])
        logged = [call.args[0] for call in coordinator.log.call_args_list]
        warnings = [line for line in logged if line.startswith("⚠️ ")]
        self.assertEqual(len(warnings), 1)
        self.assertIn(
            "⚠️ Windows camera connections changed; confirming saved roles.",
            warnings[0],
        )
        details = [
            line for line in logged if "[camera-identities]" in line
        ]
        self.assertEqual(len(details), 1)
        self.assertIn(r"removed: ['USB\\VID_A\\1']", details[0])
        self.assertIn(r"added: ['USB\\VID_B\\2']", details[0])

        from launcher.log_filters import should_hide_log_line

        self.assertTrue(
            should_hide_log_line(warnings[0], debug_enabled=False)
        )
        self.assertFalse(
            should_hide_log_line(warnings[0], debug_enabled=True)
        )
        self.assertTrue(
            should_hide_log_line(details[0], debug_enabled=False)
        )
        self.assertFalse(
            should_hide_log_line(details[0], debug_enabled=True)
        )

    def test_unchanged_camera_identities_keep_probe_fast_path(self):
        with tempfile.TemporaryDirectory() as root:
            coordinator, processes, _events, _starts = self._identity_fixture(
                root,
                camera_identity_enumeration=lambda: ["USB\\VID_A\\1"],
            )

            self.assertTrue(coordinator.queue_start({"recording_mode": "new"}))

        self.assertIn("--probe-indices", processes[0])
        logged = [call.args[0] for call in coordinator.log.call_args_list]
        self.assertFalse(any(line.startswith("⚠️ ") for line in logged))

    def test_missing_saved_identities_keep_legacy_probe_fast_path(self):
        with tempfile.TemporaryDirectory() as root:
            enumerations = []
            coordinator, processes, _events, _starts = self._identity_fixture(
                root,
                load_camera_identities=lambda: [],
                camera_identity_enumeration=lambda: enumerations.append(1) or ["X"],
            )

            self.assertTrue(coordinator.queue_start({"recording_mode": "new"}))

        # Unknown saved identities never enumerate and never block startup.
        self.assertEqual(enumerations, [])
        self.assertIn("--probe-indices", processes[0])

    def test_failing_identity_enumeration_keeps_legacy_probe_fast_path(self):
        with tempfile.TemporaryDirectory() as root:
            def boom():
                raise OSError("powershell unavailable")

            coordinator, processes, _events, _starts = self._identity_fixture(
                root, camera_identity_enumeration=boom
            )

            self.assertTrue(coordinator.queue_start({"recording_mode": "new"}))

        self.assertIn("--probe-indices", processes[0])
        logged = [call.args[0] for call in coordinator.log.call_args_list]
        self.assertFalse(any(line.startswith("⚠️ ") for line in logged))

    def test_apply_roles_saves_enumerated_camera_identities(self):
        with tempfile.TemporaryDirectory() as root:
            saved = []
            coordinator, _events, _starts = self._coordinator(
                root,
                camera_identity_enumeration=lambda: ["USB\\VID_B\\2", "USB\\VID_A\\1"],
                save_camera_identities=saved.append,
                load_camera_identities=lambda: [],
            )
            coordinator.state.pending_start = {
                "launch_id": "launch-one",
                "recording_decision": {"recording_mode": "resume"},
                "scan_generation": 3,
            }
            coordinator.state.launch_id = "launch-one"
            coordinator.state.generation = 3
            coordinator.state.completed_generation = 3
            coordinator.state.completed_at = 10.0
            coordinator.state.candidates = [
                {"key": "windows-index:1", "windows_index": 1}
            ]

            result = coordinator.apply_roles(
                "launch-one", [{"key": "windows-index:1", "role": "workspace"}]
            )

        self.assertEqual(result, {"status": "succeeded"})
        self.assertEqual(saved, [["USB\\VID_B\\2", "USB\\VID_A\\1"]])

    def test_apply_roles_ignores_empty_or_failing_identity_enumeration(self):
        for enumerator in (lambda: [], _raise_oserror):
            with self.subTest(enumerator=enumerator):
                with tempfile.TemporaryDirectory() as root:
                    saver = Mock()
                    coordinator, _events, _starts = self._coordinator(
                        root,
                        camera_identity_enumeration=enumerator,
                        save_camera_identities=saver,
                        load_camera_identities=lambda: [],
                    )
                    coordinator.state.pending_start = {
                        "launch_id": "launch-one",
                        "recording_decision": {},
                        "scan_generation": 3,
                    }
                    coordinator.state.launch_id = "launch-one"
                    coordinator.state.generation = 3
                    coordinator.state.completed_generation = 3
                    coordinator.state.completed_at = 10.0
                    coordinator.state.candidates = [
                        {"key": "windows-index:1", "windows_index": 1}
                    ]

                    result = coordinator.apply_roles(
                        "launch-one",
                        [{"key": "windows-index:1", "role": "workspace"}],
                    )

                self.assertEqual(result, {"status": "succeeded"})
                saver.assert_not_called()

    def test_single_saved_enabled_camera_can_auto_resume(self):
        with tempfile.TemporaryDirectory() as root:
            starts = []
            coordinator, _events, _starts = self._coordinator(
                root,
                starts=starts,
                saved_assignments=lambda _roles, _presets: [
                    {"windows_index": 0, "role": "workspace"},
                ],
                load_roles=lambda: {"windows-index:0": "workspace"},
                probe_starter=lambda _assignments: False,
                scan_starter=lambda: True,
                process_factory=lambda *args, **kwargs: FakeProcess(),
            )
            self.assertTrue(coordinator.queue_start({"recording_mode": "new"}))
            generation = 1
            process = FakeProcess()
            coordinator.state.generation = generation
            coordinator.state.pending_start["scan_generation"] = generation
            coordinator.state.preview_process = process
            (Path(root) / "preview0.jpg").write_bytes(b"preview")

            outcome = coordinator.apply_scan_event(
                {
                    "process": process,
                    "generation": generation,
                    "preview_dir": Path(root),
                }
            )

        self.assertEqual(outcome, "resumed")
        self.assertEqual(len(starts), 1)


if __name__ == "__main__":
    unittest.main()

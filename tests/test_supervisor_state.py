import json
import sys
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from supervisor_state import (  # noqa: E402
    RevisionConflict,
    SupervisorStateStore,
)


class SupervisorStateStoreTests(unittest.TestCase):
    def _store(self):
        times = iter(
            [
                datetime(2026, 7, 29, 10, 0, 0, tzinfo=timezone.utc),
                datetime(2026, 7, 29, 10, 0, 1, tzinfo=timezone.utc),
                datetime(2026, 7, 29, 10, 0, 2, tzinfo=timezone.utc),
            ]
        )
        return SupervisorStateStore(instance_id="test-instance", clock=lambda: next(times))

    def test_initial_snapshot_is_complete_and_json_safe(self):
        snapshot = self._store().snapshot()

        self.assertEqual(snapshot["schema_version"], 1)
        self.assertEqual(snapshot["supervisor_instance_id"], "test-instance")
        self.assertEqual(snapshot["revision"], 0)
        self.assertEqual(snapshot["server"]["status"], "idle")
        self.assertEqual(snapshot["robot"]["status"], "disconnected")
        self.assertEqual(snapshot["recording"]["status"], "disabled")
        for section in (
            "cameras",
            "dataset",
            "validation",
            "training",
            "checkpoint",
            "policy",
            "settings",
            "interlocks",
            "logs",
        ):
            self.assertIn(section, snapshot)
        json.dumps(snapshot, allow_nan=False)

    def test_update_advances_revision_but_identical_update_does_not(self):
        store = self._store()

        self.assertEqual(
            store.update_section("server", {"status": "starting"}), 1
        )
        first = store.snapshot()
        self.assertEqual(first["generated_at"], "2026-07-29T10:00:01Z")
        self.assertEqual(
            store.update_section("server", {"status": "starting"}), 1
        )
        self.assertEqual(store.snapshot()["generated_at"], first["generated_at"])

    def test_snapshots_and_inputs_are_defensive_copies(self):
        store = self._store()
        desired = {"workspace_scale": "1:1"}
        store.update_section("settings", {"desired": desired})
        desired["workspace_scale"] = "changed"
        snapshot = store.snapshot()
        snapshot["settings"]["desired"]["workspace_scale"] = "also changed"

        self.assertEqual(
            store.snapshot()["settings"]["desired"]["workspace_scale"], "1:1"
        )

    def test_status_values_are_section_specific(self):
        store = self._store()

        with self.assertRaises(ValueError):
            store.update_section("robot", {"status": "running"})
        with self.assertRaises(ValueError):
            store.update_section("recording", {"status": "ready"})
        with self.assertRaises(ValueError):
            store.update_section("training", {"status": "recording"})

    def test_stale_expected_revision_is_rejected(self):
        store = self._store()
        store.update_section("server", {"status": "starting"})

        with self.assertRaises(RevisionConflict):
            store.update_section(
                "server", {"status": "running"}, expected_revision=0
            )

    def test_sensitive_and_non_json_values_are_rejected(self):
        store = self._store()

        for changes in (
            {"action_secret": "secret"},
            {"bridge_url": "http://127.0.0.1"},
            {"nested": {"camera_token": "secret"}},
            {"progress": float("nan")},
            {"progress": object()},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    store.update_section("training", changes)

    def test_camera_and_interlock_replacement_is_bounded(self):
        store = self._store()
        cameras = [{"role": "right_wrist", "status": "running"}]
        self.assertEqual(store.replace_cameras(cameras), 1)
        cameras[0]["role"] = "changed"
        self.assertEqual(
            store.snapshot()["cameras"][0]["role"], "right_wrist"
        )
        with self.assertRaises(ValueError):
            store.replace_cameras([{"role": str(index)} for index in range(9)])
        with self.assertRaises(ValueError):
            store.replace_interlocks([{}] * 129)

    def test_unknown_sections_and_wrong_collection_types_fail(self):
        store = self._store()

        with self.assertRaises(KeyError):
            store.update_section("unknown", {})
        with self.assertRaises(ValueError):
            store.update_section("cameras", {})
        with self.assertRaises(TypeError):
            store.replace_cameras("not-a-camera-list")

    def test_updates_are_thread_safe_and_revisions_are_monotonic(self):
        store = SupervisorStateStore(instance_id="thread-test")
        revisions = []
        revisions_lock = threading.Lock()

        def update(index):
            revision = store.update_section("logs", {"cursor": index + 1})
            with revisions_lock:
                revisions.append(revision)

        threads = [threading.Thread(target=update, args=(index,)) for index in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(store.revision, 20)
        self.assertEqual(sorted(revisions), list(range(1, 21)))


if __name__ == "__main__":
    unittest.main()

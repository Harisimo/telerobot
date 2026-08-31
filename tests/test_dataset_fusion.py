import json
import os
import hashlib
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

from launcher.dataset_fusion import (
    STALE_STAGING_GRACE_SECONDS,
    DatasetFusionController,
    FusionRequest,
    _directory_has_links,
    _is_reclaimable_directory,
    _path_is_link,
    _pid_is_alive,
    summarize_fusion_source,
)
from launcher.policy_runtime import extract_dataset_task, extract_dataset_tasks


class _ImmediateThread:
    def __init__(self, *, target, args, daemon):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class _Process:
    def __init__(self, argv):
        self.argv = argv
        self.returncode = 0

    def communicate(self, timeout):
        if self.argv and self.argv[0] == "validate":
            return (
                "__VALIDATION_JSON_START__\n"
                + json.dumps({"passed": True, "dataset_info": {"num_frames": 1}, "lerobot_frames_ok": 1, "lerobot_frames_fail": 0})
                + "\n__VALIDATION_JSON_END__",
                None,
            )
        if "--output" in self.argv:
            output = Path(self.argv[self.argv.index("--output") + 1])
            (output / "meta").mkdir(parents=True)
            (output / "meta" / "info.json").write_text(
                json.dumps({"total_episodes": 2}), encoding="utf-8"
            )
            (output / "meta" / "telerobot_fusion.json").write_text(
                json.dumps({"type": "telerobot_dataset_fusion"}), encoding="utf-8"
            )
        return "__DATASET_FUSION_JSON_START__\n{}\n__DATASET_FUSION_JSON_END__", None

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9


class _FailingProcess(_Process):
    def communicate(self, timeout):
        return "schema mismatch from helper", None

    def __init__(self, argv):
        super().__init__(argv)
        self.returncode = 2


def _make_directory_link(link, target):
    """Create a junction (Windows) or directory symlink (POSIX) for tests.

    ``mklink /J`` needs no admin rights, so on the supported hosts this is
    deterministic; a ``False`` return only means the environment forbids link
    creation, and the caller then skips (or monkeypatches the predicate).
    """
    link, target = str(link), str(target)
    if os.name == "nt":
        return os.system(f'mklink /J "{link}" "{target}" >nul 2>&1') == 0
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


class FakePath:
    """Minimal stand-in exercising the link-decision predicates directly."""

    def __init__(self, *, symlink=False, junction=False, is_directory=True):
        self._symlink, self._junction = symlink, junction
        self._mode = (stat.S_IFDIR if is_directory else stat.S_IFREG) | 0o700

    def is_symlink(self):
        return self._symlink

    def is_junction(self):
        return self._junction

    def lstat(self):
        class _Result:
            st_mode = self._mode

        return _Result()


class DatasetFusionTests(unittest.TestCase):
    def _source(self, root, name, task="pick cube", episodes=2):
        path = Path(root) / "recorded" / name
        (path / "meta").mkdir(parents=True)
        (path / "data" / "chunk-000").mkdir(parents=True)
        (path / "meta" / "info.json").write_text(
            json.dumps({"total_episodes": episodes, "fps": 30, "robot_type": "arm"}),
            encoding="utf-8",
        )
        (path / "meta" / "tasks.jsonl").write_text(
            json.dumps({"task_index": 0, "task": task}) + "\n", encoding="utf-8"
        )
        return path

    def test_canonical_task_reader_distinguishes_multi_task(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._source(directory, "one")
            (path / "meta" / "tasks.jsonl").write_text(
                '\n'.join(json.dumps({"task_index": i, "task": task}) for i, task in enumerate(("pick", "place"))) + "\n",
                encoding="utf-8",
            )
            info = json.loads((path / "meta" / "info.json").read_text())
            self.assertEqual(extract_dataset_tasks(info, path), ("pick", "place"))
            self.assertIsNone(extract_dataset_task(info, path))

    def test_fusion_request_rejects_duplicate_and_external_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one = self._source(root, "one")
            request = FusionRequest((one, one), "combined")
            with self.assertRaises(ValueError):
                request.normalized()
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [],
                thread_factory=_ImmediateThread,
            )
            self.assertFalse(controller.start(request))

    def test_controller_publishes_only_after_both_helpers_succeed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            calls = []
            def command(request, output):
                calls.append(("fuse", output))
                return ["fusion", "--output", str(output)]
            def validate(output):
                calls.append(("validate", output))
                return ["validate"]
            events = []
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=command,
                validation_command=validate,
                process_factory=lambda argv, **_kwargs: _Process(argv),
                thread_factory=_ImmediateThread,
                event_sink=events.append,
            )
            self.assertTrue(controller.start(FusionRequest((one, two), "combined")))
            output = root / "recorded" / "combined"
            self.assertEqual(controller.snapshot().status, "succeeded")
            self.assertTrue((output / "meta" / "info.json").is_file())
            self.assertEqual([kind for kind, _ in calls], ["fuse", "validate"])
            self.assertEqual(events[-1]["type"], "dataset_fusion_finished")

    def test_source_summary_exposes_canonical_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._source(directory, "one", task="place cube", episodes=3)
            self.assertEqual(summarize_fusion_source(path)["tasks"], ["place cube"])

    def test_output_collision_and_external_source_report_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            (root / "recorded" / "combined").mkdir()
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
            )
            self.assertFalse(controller.start(FusionRequest((one, two), "combined")))
            self.assertIn("already exists", controller.snapshot().error)
            external = root / "external"
            external.mkdir()
            self.assertFalse(controller.start(FusionRequest((one, external), "new")))
            self.assertIn("local library", controller.snapshot().error)

    def test_start_rejects_insufficient_staging_space_before_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
            )
            with patch("launcher.dataset_fusion.shutil.disk_usage") as usage:
                usage.return_value.free = 1
                self.assertFalse(controller.start(FusionRequest((one, two), "space")))
            self.assertIn("insufficient disk space", controller.snapshot().error)

    def test_failed_helper_does_not_publish_or_leave_visible_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: ["fusion", "--output", str(output)],
                validation_command=lambda output: ["validate", str(output)],
                process_factory=lambda argv, **_kwargs: _FailingProcess(argv),
                thread_factory=_ImmediateThread,
            )
            self.assertTrue(controller.start(FusionRequest((one, two), "failed")))
            self.assertEqual(controller.snapshot().status, "failed")
            self.assertFalse((root / "recorded" / "failed").exists())
            self.assertIn("schema mismatch", controller.snapshot().error)

    def test_source_change_during_helper_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")

            def factory(argv, **_kwargs):
                process = _Process(argv)
                if "--output" in argv:
                    original = one / "meta" / "info.json"
                    def communicate(timeout):
                        original.write_text(original.read_text() + " ", encoding="utf-8")
                        return _Process.communicate(process, timeout)
                    process.communicate = communicate
                return process

            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: ["fusion", "--output", str(output)],
                validation_command=lambda output: ["validate", str(output)],
                process_factory=factory, thread_factory=_ImmediateThread,
            )
            self.assertTrue(controller.start(FusionRequest((one, two), "changed")))
            self.assertEqual(controller.snapshot().status, "failed")
            self.assertIn("changed during fusion", controller.snapshot().error)

    def test_real_helper_cancel_proves_no_late_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            code = (
                "import pathlib,time,sys; out=pathlib.Path(sys.argv[1]); time.sleep(2); "
                "(out/'meta').mkdir(parents=True); (out/'meta'/'info.json').write_text('{}'); "
                "(out/'meta'/'telerobot_fusion.json').write_text('{}')"
            )
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: [sys.executable, "-c", code, str(output)],
                validation_command=lambda output: [sys.executable, "-c", "pass"],
            )
            self.assertTrue(controller.start(FusionRequest((one, two), "cancelled")))
            time.sleep(0.15)
            self.assertTrue(controller.cancel())
            time.sleep(0.5)
            self.assertIn(controller.snapshot().status, {"cancelled", "failed"})
            self.assertFalse((root / "recorded" / "cancelled").exists())
            time.sleep(2.1)
            self.assertFalse((root / "recorded" / "cancelled").exists())

    def test_windows_termination_path_proves_death_before_staging_cleanup(self):
        # Mirrors the Windows supervisor contract (headless_windows_main's
        # terminate_fusion fires an asynchronous taskkill): the fusion worker
        # must prove the helper actually exited before removing its private
        # staging, and must quarantine it when proof is unavailable.  The
        # injected terminate fake makes this deterministic on every platform,
        # with no POSIX-only gate and no real waits.
        for termination_provable in (True, False):
            with self.subTest(termination_provable=termination_provable), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                one, two = self._source(root, "one"), self._source(root, "two")
                terminations = []
                holder: dict = {}

                class _TaskkillProcess:
                    def __init__(self, argv):
                        self.argv, self.returncode = argv, None
                        self.pid = 4242

                    def communicate(self, timeout):
                        if self.returncode is not None:
                            return "", None
                        holder["controller"].cancel()
                        raise subprocess.TimeoutExpired(self.argv, timeout)

                    def poll(self):
                        return self.returncode

                    def wait(self, timeout=None):
                        if self.returncode is None:
                            raise subprocess.TimeoutExpired(self.argv, timeout)
                        return self.returncode

                def terminate(process):
                    terminations.append(process)
                    if termination_provable:
                        # taskkill succeeded and the tree exited: death proven.
                        process.returncode = 1

                controller = DatasetFusionController(
                    library_root=root,
                    fusion_command=lambda _request, output: ["fusion", "--output", str(output)],
                    validation_command=lambda output: ["validate", str(output)],
                    process_factory=lambda argv, **_kwargs: _TaskkillProcess(argv),
                    thread_factory=_ImmediateThread,
                    terminate_process=terminate,
                )
                holder["controller"] = controller
                self.assertTrue(controller.start(FusionRequest((one, two), "cancelled")))
                snapshot = controller.snapshot()
                self.assertEqual(snapshot.status, "cancelled")
                self.assertTrue(snapshot.error)
                self.assertEqual(len(terminations), 1)
                destination = root / "recorded" / "cancelled"
                self.assertFalse(destination.exists())
                staging = controller.staging_root
                operations = [item for item in staging.iterdir() if item.is_dir()]
                markers = [item for item in staging.iterdir() if item.is_file()]
                if termination_provable:
                    # Death was proven, so only now may the private staging and
                    # the cancellation marker be reclaimed.
                    self.assertEqual(operations, [])
                    self.assertEqual(markers, [])
                else:
                    # Without exit proof the directory and marker are
                    # quarantined rather than removed under a live helper.
                    self.assertEqual(len(operations), 1)
                    owned = operations[0] / ".telerobot-fusion-owned"
                    self.assertTrue(owned.is_file())
                    self.assertEqual(
                        json.loads(owned.read_text(encoding="utf-8"))["pid"], os.getpid()
                    )
                    self.assertEqual(len(markers), 1)
                    self.assertTrue(markers[0].name.endswith(".cancel"))
                    # A late survivor writing complete-looking output into the
                    # quarantined private staging still cannot publish.
                    late = operations[0] / "dataset"
                    (late / "meta").mkdir(parents=True)
                    (late / "meta" / "info.json").write_text("{}", encoding="utf-8")
                    (late / "meta" / "telerobot_fusion.json").write_text("{}", encoding="utf-8")
                    self.assertFalse(destination.exists())
                    self.assertEqual(controller.snapshot().status, "cancelled")

    def test_controller_records_structured_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            queued: list = []
            stages: list = []

            class _CapturingThread(_ImmediateThread):
                def start(self):
                    queued.append(dict(controller.snapshot().progress))
                    super().start()

            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: ["fusion", "--output", str(output)],
                validation_command=lambda output: ["validate", str(output)],
                process_factory=lambda argv, **_kwargs: _Process(argv),
                thread_factory=_CapturingThread,
                progress_sink=stages.append,
            )
            self.assertTrue(controller.start(FusionRequest((one, two), "combined", "equalized")))
            self.assertEqual(controller.snapshot().status, "succeeded")
            self.assertEqual(queued[0]["stage"], "queued")
            self.assertIn("combined", queued[0]["message"])
            self.assertEqual(
                [stage["stage"] for stage in stages],
                ["inspecting_sources", "merging", "validating", "publishing"],
            )
            self.assertIn("equalized", stages[1]["message"])
            self.assertTrue(all(stage["message"] for stage in stages))
            self.assertEqual(controller.snapshot().progress["stage"], "publishing")

            class _CompatibleReviewProcess(_Process):
                def communicate(self, timeout):
                    return (
                        "__DATASET_FUSION_JSON_START__\n"
                        '{"compatible": true}\n__DATASET_FUSION_JSON_END__',
                        None,
                    )

            review = DatasetFusionController(
                library_root=root,
                fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [],
                review_command=lambda sources: ["review"],
                process_factory=lambda argv, **_kwargs: _CompatibleReviewProcess(argv),
                thread_factory=_ImmediateThread,
            )
            self.assertTrue(review.start_review([one, two]))
            self.assertEqual(review.snapshot().status, "succeeded")
            self.assertEqual(review.snapshot().progress["stage"], "reviewing")
            self.assertIn("Reviewing source metadata", review.snapshot().progress["message"])

    def _dead_pid(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = child.pid
        child.wait()
        deadline = time.monotonic() + 2.0
        while _pid_is_alive(dead_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        return dead_pid

    def test_reclaim_stale_staging_removes_only_provably_dead_owners(self):
        dead_pid = self._dead_pid()
        self.assertFalse(_pid_is_alive(dead_pid))
        self.assertTrue(_pid_is_alive(os.getpid()))
        events = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
                event_sink=events.append,
            )
            staging = controller.staging_root
            staging.mkdir(parents=True)

            def staged(name, marker=None, age_seconds=None):
                item = staging / name
                item.mkdir()
                if marker is not None:
                    (item / ".telerobot-fusion-owned").write_text(marker, encoding="ascii")
                if age_seconds is not None:
                    aged = time.time() - age_seconds
                    os.utime(item / ".telerobot-fusion-owned" if marker is not None else item, (aged, aged))
                return item

            staged("live", json.dumps({"pid": os.getpid(), "session": "other"}) + "\n")
            staged("session", json.dumps({"pid": dead_pid, "session": controller.session_id}) + "\n")
            dead = staged("dead", json.dumps({"pid": dead_pid, "session": "other"}) + "\n")
            legacy_old = staged("legacy-old", "owned\n", STALE_STAGING_GRACE_SECONDS + 3600)
            staged("legacy-fresh", "owned\n")
            ancient = staged("unmarked-old", age_seconds=STALE_STAGING_GRACE_SECONDS + 3600)
            staged("unmarked-fresh")

            summary = controller.reclaim_stale_staging()
            reclaimed = {Path(path).name for path in summary["reclaimed"]}
            self.assertEqual(reclaimed, {"dead", "legacy-old", "unmarked-old"})
            for gone in (dead, legacy_old, ancient):
                self.assertFalse(gone.exists())
            for kept in ("live", "session", "legacy-fresh", "unmarked-fresh"):
                self.assertTrue((staging / kept).is_dir())
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["type"], "dataset_fusion_staging_reclaimed")
            self.assertEqual({Path(path).name for path in events[0]["reclaimed"]}, reclaimed)

    def test_reclaim_stale_staging_failures_are_non_fatal(self):
        dead_pid = self._dead_pid()

        def bad_sink(_event):
            raise RuntimeError("sink down")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
                event_sink=bad_sink,
            )
            staging = controller.staging_root
            staging.mkdir(parents=True)
            owned = staging / "dead"
            owned.mkdir()
            (owned / ".telerobot-fusion-owned").write_text(
                json.dumps({"pid": dead_pid, "session": "other"}), encoding="ascii"
            )
            with patch("launcher.dataset_fusion.shutil.rmtree", side_effect=OSError("denied")):
                summary = controller.reclaim_stale_staging()
            self.assertEqual(summary["reclaimed"], [])
            self.assertIn(str(owned), summary["retained"])
            self.assertTrue(owned.is_dir())
            # Reclaim still works and survives even a raising event sink.
            summary = controller.reclaim_stale_staging()
            self.assertEqual([Path(path).name for path in summary["reclaimed"]], ["dead"])
            self.assertFalse(owned.exists())

    def test_staging_link_predicates_are_conservative(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real_dir = root / "op"
            real_dir.mkdir()
            a_file = root / "file.txt"
            a_file.write_text("x", encoding="ascii")
            # A plain directory is reclaimable; files and missing paths are not.
            self.assertTrue(_is_reclaimable_directory(real_dir))
            self.assertFalse(_is_reclaimable_directory(a_file))
            self.assertFalse(_is_reclaimable_directory(root / "nope"))
            self.assertFalse(_path_is_link(real_dir))
            # A directory whose subtree has only files/real subdirs has no links.
            (real_dir / "nested").mkdir()
            (real_dir / "nested" / "leaf.txt").write_text("x", encoding="ascii")
            self.assertFalse(_directory_has_links(real_dir))

    def test_staging_link_predicates_reject_junctions_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target"
            target.mkdir()
            link = root / "link"
            if not _make_directory_link(link, target):
                self.skipTest("environment cannot create directory links")
            # Junctions are not symlinks but must still be refused by the link
            # predicate; the decision must match regardless of which reparse
            # flavour the platform reports.
            self.assertTrue(_path_is_link(link))
            self.assertFalse(_is_reclaimable_directory(link))
            parent = root / "parent"
            parent.mkdir()
            nested = parent / "junction"
            if not _make_directory_link(nested, target):
                self.skipTest("environment cannot create directory links")
            self.assertTrue(_directory_has_links(parent))

    def test_staging_symlink_detection_via_monkeypatch(self):
        # The sandbox may forbid real symlink creation, so assert the decision
        # predicate directly for each is_symlink/is_junction outcome.
        for symlink, junction, expected in (
            (True, False, True), (False, True, True), (False, False, False),
        ):
            with self.subTest(symlink=symlink, junction=junction):
                fake = FakePath(symlink=symlink, junction=junction, is_directory=True)
                self.assertEqual(_path_is_link(fake), expected)
                self.assertEqual(_is_reclaimable_directory(fake), not expected)

    def test_reclaim_never_deletes_through_links_and_keeps_external_targets(self):
        dead_pid = self._dead_pid()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # External payload a hostile junction points at.
            external = root / "external"
            (external / "meta").mkdir(parents=True)
            (external / "meta" / "info.json").write_text("{}", encoding="ascii")

            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
            )
            staging = controller.staging_root
            staging.mkdir(parents=True)

            # (a) Top-level candidate that is itself a link: excluded outright.
            junction_candidate = staging / "op-junction"
            if not _make_directory_link(junction_candidate, external):
                self.skipTest("environment cannot create directory links")
            # (b) A genuine stale directory that hides a junction inside: the
            # whole candidate must be retained rather than walked through.
            nested = staging / "op-nested"
            nested.mkdir()
            (nested / ".telerobot-fusion-owned").write_text(
                json.dumps({"pid": dead_pid, "session": "other"}), encoding="ascii",
            )
            if not _make_directory_link(nested / "escape", external):
                self.skipTest("environment cannot create directory links")
            # (c) A genuine stale directory with no links: reclaimable.
            clean = staging / "op-clean"
            clean.mkdir()
            (clean / ".telerobot-fusion-owned").write_text(
                json.dumps({"pid": dead_pid, "session": "other"}), encoding="ascii",
            )

            summary = controller.reclaim_stale_staging()
            reclaimed = {Path(path).name for path in summary["reclaimed"]}
            self.assertEqual(reclaimed, {"op-clean"})
            self.assertIn(str(nested), summary["retained"])
            # The junction candidate is neither reclaimed nor claimed.
            self.assertNotIn(str(junction_candidate), summary["retained"])
            # Both stale-link directories and the external target are intact.
            self.assertTrue(nested.is_dir())
            self.assertTrue(junction_candidate.exists())
            self.assertTrue((external / "meta" / "info.json").is_file())
            self.assertFalse(clean.exists())

    def test_reclaim_retains_entry_when_candidate_predicate_raises_oserror(self):
        # A single pathological entry must never abort the whole sweep: when
        # the per-entry reclaimability probe raises OSError (e.g. an lstat that
        # fails on a flaky mount) the entry is retained and the loop keeps
        # reclaiming the other provably-dead staging directories.
        dead_pid = self._dead_pid()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
            )
            staging = controller.staging_root
            staging.mkdir(parents=True)

            def staged(name):
                item = staging / name
                item.mkdir()
                (item / ".telerobot-fusion-owned").write_text(
                    json.dumps({"pid": dead_pid, "session": "other"}), encoding="ascii",
                )
                return item

            raiser = staged("op-raiser")
            clean = staged("op-clean")

            real = _is_reclaimable_directory

            def probe(path):
                if Path(path).name == "op-raiser":
                    raise OSError("flaky mount")
                return real(path)

            with patch("launcher.dataset_fusion._is_reclaimable_directory", side_effect=probe):
                # No exception escapes the documented non-fatal sweep.
                summary = controller.reclaim_stale_staging()

            # The entry whose predicate raised is retained, never deleted.
            self.assertIn(str(raiser), summary["retained"])
            self.assertNotIn(str(raiser), summary["reclaimed"])
            self.assertTrue(raiser.is_dir())
            # The one failure did not stop the sweep: the other stale dir is gone.
            self.assertIn("op-clean", {Path(path).name for path in summary["reclaimed"]})
            self.assertFalse(clean.exists())

    def test_reclaim_sweeps_orphaned_cancel_marker_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
            )
            staging = controller.staging_root
            staging.mkdir(parents=True)

            def marker(name: str, seconds):
                path = staging / name
                path.write_text("cancelled\n", encoding="ascii")
                if seconds is not None:
                    moment = time.time() - seconds
                    os.utime(path, (moment, moment))
                return path

            old = STALE_STAGING_GRACE_SECONDS + 3600
            # Orphan whose operation directory is gone, beyond the grace window.
            orphan_old = marker(".aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.cancel", old)
            # Orphan that is still fresh, inside the grace window.
            orphan_fresh = marker(".bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.cancel", 10)
            # A marker whose directory still exists (suffix match) -> keep it.
            surviving_op = staging / "combined-cccccccccccccccccccccccccccccccc"
            surviving_op.mkdir()
            matched = marker(".cccccccccccccccccccccccccccccccc.cancel", old)
            # A fresh marker this session is actively using -> never touched.
            active = marker(".dddddddddddddddddddddddddddddddd.cancel", None)
            controller._cancel_marker = active

            summary = controller.reclaim_stale_staging()
            reclaimed = {Path(path).name for path in summary["reclaimed_markers"]}
            self.assertEqual(reclaimed, {orphan_old.name})
            self.assertFalse(orphan_old.exists())
            self.assertTrue(orphan_fresh.exists())
            self.assertTrue(matched.exists())
            self.assertTrue(active.exists())
            self.assertIn(str(matched), summary["retained_markers"])
            self.assertIn(str(active), summary["retained_markers"])

    def test_reclaim_events_report_directories_and_files_together(self):
        dead_pid = self._dead_pid()
        events = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
                event_sink=events.append,
            )
            staging = controller.staging_root
            staging.mkdir(parents=True)
            dead = staging / "dead"
            dead.mkdir()
            (dead / ".telerobot-fusion-owned").write_text(
                json.dumps({"pid": dead_pid, "session": "other"}), encoding="ascii",
            )
            orphan = staging / ".eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee.cancel"
            orphan.write_text("cancel\n", encoding="ascii")
            moment = time.time() - (STALE_STAGING_GRACE_SECONDS + 3600)
            os.utime(orphan, (moment, moment))

            summary = controller.reclaim_stale_staging()
            self.assertEqual(len(events), 1)
            event = events[0]
            self.assertEqual(event["type"], "dataset_fusion_staging_reclaimed")
            # The merged ``reclaimed`` list drives the supervisor count.
            self.assertEqual(
                {Path(path).name for path in event["reclaimed"]},
                {"dead", orphan.name},
            )
            self.assertEqual(
                {Path(path).name for path in event["reclaimed_markers"]},
                {orphan.name},
            )
            self.assertTrue(summary["reclaimed"] and summary["reclaimed_markers"])

    @unittest.skipUnless(os.name == "posix", "Owned Linux helper uses POSIX process groups")
    def test_owned_wsl_wrapper_kills_child_group_before_acknowledging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker, late_file = root / "cancel", root / "late-output"
            child_code = (
                "import pathlib,time,sys; time.sleep(2); "
                "pathlib.Path(sys.argv[1]).write_text('late')"
            )
            wrapper = Path(__file__).parents[1] / "scripts" / "run_owned_subprocess.py"
            process = subprocess.Popen(
                [sys.executable, str(wrapper), "--cancel-file", str(marker), "--", sys.executable, "-c", child_code, str(late_file)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            time.sleep(0.2)
            marker.write_text("cancel\n", encoding="ascii")
            output, _ = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 143, output)
            self.assertIn("__OWNED_SUBPROCESS_EXITED__", output)
            time.sleep(2.1)
            self.assertFalse(late_file.exists())

    def test_real_lerobot_all_and_equalized_fusion_round_trip(self):
        try:
            import numpy as np
            from lerobot.datasets.lerobot_dataset import LeRobotDataset
            import pyarrow.parquet as pq
        except ImportError:
            self.skipTest("LeRobot/pyarrow runtime unavailable")
        from scripts.fuse_datasets import fuse

        features = {
            "action": {"dtype": "float32", "shape": [6], "names": [f"joint_{i}" for i in range(6)]},
            "observation.state": {"dtype": "float32", "shape": [6], "names": [f"joint_{i}" for i in range(6)]},
            "observation.images.workspace": {"dtype": "image", "shape": [3, 8, 8]},
            "observation.images.wrist": {"dtype": "image", "shape": [3, 8, 8]},
        }

        def make_dataset(root, name, task, episode_count):
            path = Path(root) / name
            dataset = LeRobotDataset.create(
                repo_id=name, root=path, fps=10, robot_type="test-arm",
                features=features, use_videos=False,
            )
            for episode in range(episode_count):
                for frame in range(2):
                    value = np.full((6,), episode + frame, dtype=np.float32)
                    image = np.full((3, 8, 8), episode + frame, dtype=np.uint8)
                    dataset.add_frame({
                        "action": value, "observation.state": value,
                        "observation.images.workspace": image,
                        "observation.images.wrist": image,
                        "task": task,
                    })
                dataset.save_episode()
            dataset.finalize()
            return path

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            one = make_dataset(base, "one", "pick cube", 2)
            two = make_dataset(base, "two", "place cube", 1)
            def digest(path):
                digest = hashlib.sha256()
                for item in sorted(path.rglob("*")):
                    if item.is_file():
                        digest.update(item.relative_to(path).as_posix().encode())
                        digest.update(item.read_bytes())
                return digest.digest()
            source_digests = (digest(one), digest(two))
            all_output = base / "all"
            all_manifest = fuse([one, two], all_output, "combined_all", "all", 0)
            equal_output = base / "equal"
            equal_manifest = fuse([one, two], equal_output, "combined_equal", "equalized", 0)
            self.assertEqual(all_manifest["total_episodes"], 3)
            self.assertEqual(equal_manifest["total_episodes"], 2)
            self.assertEqual(equal_manifest["tasks"], ["pick cube", "place cube"])
            self.assertEqual([item["included_episodes"] for item in equal_manifest["sources"]], [1, 1])
            for output, expected in ((all_output, 3), (equal_output, 2)):
                info = json.loads((output / "meta" / "info.json").read_text(encoding="utf-8"))
                self.assertEqual(info["total_episodes"], expected)
                rows = sum(
                    pq.read_table(path, columns=["task_index"]).num_rows
                    for path in output.joinpath("data").glob("chunk-*/file-*.parquet")
                )
                self.assertEqual(rows, info["total_frames"])
                LeRobotDataset(repo_id=output.name, root=output)
                validation = subprocess.run(
                    [sys.executable, "scripts/validate_dataset.py", str(output), "--json"],
                    check=False, capture_output=True, text=True,
                )
                self.assertEqual(validation.returncode, 0, validation.stdout + validation.stderr)
            self.assertEqual((digest(one), digest(two)), source_digests)

    def test_real_lerobot_video_fusion_round_trip(self):
        try:
            import numpy as np
            from lerobot.datasets.lerobot_dataset import LeRobotDataset
            import pyarrow.parquet as pq
        except ImportError:
            self.skipTest("LeRobot/pyarrow runtime unavailable")
        from scripts.fuse_datasets import fuse

        # Video datasets use the "video" dtype with a (H, W, 3) shape and
        # ``use_videos=True``.  LeRobot 0.6.0 encodes through its default
        # RGBEncoderConfig (libsvtav1) when none is supplied, which this WSL
        # ffmpeg build provides (verified end-to-end before writing this test).
        features = {
            "action": {"dtype": "float32", "shape": [6], "names": [f"joint_{i}" for i in range(6)]},
            "observation.state": {"dtype": "float32", "shape": [6], "names": [f"joint_{i}" for i in range(6)]},
            "observation.images.workspace": {"dtype": "video", "shape": [96, 64, 3], "names": ["height", "width", "channels"]},
        }

        def make_dataset(root, name, task, episode_count):
            path = Path(root) / name
            dataset = LeRobotDataset.create(
                repo_id=name, root=path, fps=30, robot_type="test-arm",
                features=features, use_videos=True,
            )
            for episode in range(episode_count):
                for frame in range(4):
                    value = np.full((6,), episode + frame, dtype=np.float32)
                    image = np.zeros((96, 64, 3), dtype=np.uint8)
                    image[:, :, :] = (episode * 40 + frame * 7) % 255
                    dataset.add_frame({
                        "action": value, "observation.state": value,
                        "observation.images.workspace": image,
                        "task": task,
                    })
                dataset.save_episode()
            dataset.finalize()
            return path

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            one = make_dataset(base, "one", "pick cube", 2)
            two = make_dataset(base, "two", "place cube", 1)
            def digest(path):
                digest = hashlib.sha256()
                for item in sorted(path.rglob("*")):
                    if item.is_file():
                        digest.update(item.relative_to(path).as_posix().encode())
                        digest.update(item.read_bytes())
                return digest.digest()
            source_digests = (digest(one), digest(two))
            all_output = base / "all"
            all_manifest = fuse([one, two], all_output, "combined_all", "all", 0)
            equal_output = base / "equal"
            equal_manifest = fuse([one, two], equal_output, "combined_equal", "equalized", 0)
            self.assertEqual(all_manifest["total_episodes"], 3)
            self.assertEqual(equal_manifest["total_episodes"], 2)
            self.assertEqual(all_manifest["tasks"], ["pick cube", "place cube"])
            self.assertEqual(equal_manifest["tasks"], ["pick cube", "place cube"])
            self.assertEqual([item["included_episodes"] for item in equal_manifest["sources"]], [1, 1])
            for output, expected in ((all_output, 3), (equal_output, 2)):
                info = json.loads((output / "meta" / "info.json").read_text(encoding="utf-8"))
                self.assertEqual(info["total_episodes"], expected)
                self.assertEqual(
                    info["features"]["observation.images.workspace"]["dtype"], "video",
                    "fused dataset must stay video-backed",
                )
                videos = sorted((output / "videos").rglob("*.mp4"))
                self.assertTrue(videos, "fused output must contain real .mp4 files")
                for video in videos:
                    self.assertGreater(video.stat().st_size, 0)
                tasks = pq.read_table(
                    output / "meta" / "tasks.parquet", columns=["task_index", "task"]
                ).to_pydict()
                self.assertEqual(sorted(tasks["task"]), ["pick cube", "place cube"])
                rows = sum(
                    pq.read_table(path, columns=["task_index"]).num_rows
                    for path in output.joinpath("data").glob("chunk-*/file-*.parquet")
                )
                self.assertEqual(rows, info["total_frames"])
                reloaded = LeRobotDataset(repo_id=output.name, root=output)
                sample = reloaded[0]["observation.images.workspace"]
                self.assertEqual(tuple(sample.shape), (3, 96, 64))
                validation = subprocess.run(
                    [sys.executable, "scripts/validate_dataset.py", str(output), "--json"],
                    check=False, capture_output=True, text=True,
                )
                self.assertEqual(validation.returncode, 0, validation.stdout + validation.stderr)
            self.assertEqual((digest(one), digest(two)), source_digests)


if __name__ == "__main__":
    unittest.main()

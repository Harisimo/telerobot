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

import launcher.dataset_fusion as dataset_fusion_module
from launcher.dataset_fusion import (
    STALE_STAGING_GRACE_SECONDS,
    DatasetFusionController,
    FusionRequest,
    FusionSnapshot,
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


class _DeferredThread:
    """Captures the worker so a test can interleave with its lifecycle."""

    started: list["_DeferredThread"] = []

    def __init__(self, *, target, args, daemon):
        self._invoke = lambda: target(*args)

    def start(self):
        _DeferredThread.started.append(self)

    def run(self):
        self._invoke()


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


class _FriendlyFusionFailureProcess(_Process):
    def communicate(self, timeout):
        return (
            "fusion failed: RuntimeError: dataset 'broken' is damaged; restore it\n"
            "__OWNED_SUBPROCESS_EXITED__\n",
            None,
        )

    def __init__(self, argv):
        super().__init__(argv)
        self.returncode = 1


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

    def test_owned_helper_surfaces_the_friendly_fusion_failure_only(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = DatasetFusionController(
                library_root=Path(directory),
                fusion_command=lambda _request, _output: ["fusion"],
                validation_command=lambda _output: ["validate"],
                process_factory=lambda argv, **_kwargs: _FriendlyFusionFailureProcess(argv),
            )
            with self.assertRaisesRegex(
                RuntimeError,
                r"^dataset 'broken' is damaged; restore it$",
            ):
                controller._run_process(
                    ["run_owned_subprocess.py"],
                    dataset_fusion_module.threading.Event(),
                )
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

    def test_staging_space_failure_flips_background_operation_to_failed(self):
        # B4 moved the tree-walking disk reservation off the admission path,
        # so start() returns promptly and the worker fails the operation it
        # committed through the guarded terminal write.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
            )
            with patch("launcher.dataset_fusion.shutil.disk_usage") as usage:
                usage.return_value.free = 1
                self.assertTrue(controller.start(FusionRequest((one, two), "space")))
            snapshot = controller.snapshot()
            self.assertEqual(snapshot.status, "failed")
            self.assertIn("insufficient disk space", snapshot.error)
            self.assertFalse((root / "recorded" / "space").exists())
            self.assertEqual([item for item in controller.staging_root.iterdir()], [])

    def test_stale_admission_failure_cannot_clobber_a_live_operation(self):
        # B1: if another caller commits an operation while this attempt is
        # still validating (the slow pre-lock window), the stale failure must
        # be dropped: it may neither overwrite the live snapshot nor set
        # active=False and admit a second concurrent worker.
        for review in (False, True):
            with self.subTest(review=review), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                one = self._source(root, "one")
                external = root / "external"
                external.mkdir()
                controller = DatasetFusionController(
                    library_root=root, fusion_command=lambda *_args: [],
                    validation_command=lambda *_args: [],
                    review_command=lambda *_args: [], thread_factory=_ImmediateThread,
                )

                def clobbered_probe(_path, _library_root):
                    # A newer operation commits while this admission runs.
                    with controller._lock:
                        controller._snapshot = FusionSnapshot(
                            status="running", operation_id="newer-op",
                            progress={"stage": "queued", "message": "live"},
                        )
                    return False

                with patch.object(dataset_fusion_module, "_is_library_source", side_effect=clobbered_probe):
                    if review:
                        self.assertFalse(controller.start_review([one, external]))
                    else:
                        self.assertFalse(controller.start(FusionRequest((one, external), "x")))
                snapshot = controller.snapshot()
                self.assertEqual((snapshot.status, snapshot.operation_id), ("running", "newer-op"))
                self.assertIsNone(snapshot.error)
                self.assertTrue(controller.active)

    def test_admission_failure_keeps_the_controller_reusable(self):
        # B1: the synchronous rejection still surfaces its error, with a fresh
        # per-attempt operation id, and never blocks a later accepted request.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            external = root / "external"
            external.mkdir()
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: ["fusion", "--output", str(output)],
                validation_command=lambda output: ["validate", str(output)],
                process_factory=lambda argv, **_kwargs: _Process(argv),
                thread_factory=_ImmediateThread,
            )
            self.assertFalse(controller.start(FusionRequest((one, external), "x")))
            rejected = controller.snapshot()
            self.assertEqual(rejected.status, "failed")
            self.assertIn("local library", rejected.error)
            self.assertTrue(rejected.operation_id)
            self.assertFalse(controller.active)
            self.assertTrue(controller.start(FusionRequest((one, two), "combined")))
            self.assertEqual(controller.snapshot().status, "succeeded")

    def test_terminal_writes_require_the_captured_operation_id(self):
        # B2: _finish/_finish_review identity comes from the finishing
        # operation's captured id, never from the current snapshot; a stale
        # worker's terminal write must not touch a newer operation's panel.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            events: list = []
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
                event_sink=events.append,
            )
            with controller._lock:
                controller._snapshot = FusionSnapshot(
                    status="running", operation_id="live-op",
                    progress={"stage": "merging", "message": "live"},
                )
            controller._finish("failed", {}, "stale", "gone-op")
            controller._finish_review("failed", {}, "stale", "gone-op")
            snapshot = controller.snapshot()
            self.assertEqual((snapshot.status, snapshot.operation_id), ("running", "live-op"))
            self.assertEqual(events, [])
            controller._finish("succeeded", {"episodes": 4}, None, "live-op")
            snapshot = controller.snapshot()
            self.assertEqual((snapshot.status, snapshot.operation_id), ("succeeded", "live-op"))
            self.assertEqual(snapshot.result, {"episodes": 4})
            self.assertEqual([event["type"] for event in events], ["dataset_fusion_finished"])
            with controller._lock:
                controller._snapshot = FusionSnapshot(
                    status="reviewing", operation_id="review-op",
                    progress={"stage": "reviewing", "message": "live"},
                )
            controller._finish_review("failed", {}, "stale", "gone-op")
            self.assertEqual(controller.snapshot().status, "reviewing")
            controller._finish_review("succeeded", {"compatible": True}, None, "review-op")
            snapshot = controller.snapshot()
            self.assertEqual((snapshot.status, snapshot.operation_id), ("succeeded", "review-op"))
            self.assertEqual(
                [event["type"] for event in events],
                ["dataset_fusion_finished", "dataset_fusion_review_finished"],
            )

    def test_client_minted_operation_id_threads_through_every_snapshot_path(self):
        # FIX 1d: a submitting client's operation id becomes the snapshot
        # identity on every path so the browser-visible admission response and
        # every later snapshot name the same operation -- accepted, guarded
        # admission-rejected, and background-failed -- for both start and review.
        # With no id supplied a fresh non-empty hex is minted (CLI unchanged).
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            external = root / "external"
            external.mkdir()
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: ["fusion", "--output", str(output)],
                validation_command=lambda output: ["validate", str(output)],
                review_command=lambda _sources: ["review"],
                process_factory=lambda argv, **_kwargs: _Process(argv),
                thread_factory=_ImmediateThread,
            )
            # Accepted terminal keeps the client id.
            self.assertTrue(
                controller.start(FusionRequest((one, two), "combined"), operation_id="client-ok")
            )
            self.assertEqual(
                (controller.snapshot().status, controller.snapshot().operation_id),
                ("succeeded", "client-ok"),
            )
            # Guarded admission rejection (external source) keeps the client id.
            self.assertFalse(
                controller.start(FusionRequest((one, external), "x"), operation_id="client-rej")
            )
            self.assertEqual(
                (controller.snapshot().status, controller.snapshot().operation_id),
                ("failed", "client-rej"),
            )
            # Background failure: the worker commits under the client id, then
            # the guarded terminal write keeps naming the same operation.
            with patch("launcher.dataset_fusion.shutil.disk_usage") as usage:
                usage.return_value.free = 1
                self.assertTrue(
                    controller.start(FusionRequest((one, two), "space"), operation_id="client-bg")
                )
            snapshot = controller.snapshot()
            self.assertEqual((snapshot.status, snapshot.operation_id), ("failed", "client-bg"))
            self.assertIn("insufficient disk space", snapshot.error)
            # An explicit admission failure (no live op) honors the client id.
            controller.fail("boom", "manual-id")
            self.assertEqual(
                (controller.snapshot().status, controller.snapshot().operation_id),
                ("failed", "manual-id"),
            )
            # No id supplied -> a fresh, distinct, non-empty hex id is minted.
            self.assertTrue(
                controller.start(FusionRequest((one, two), "combined2"), operation_id=None)
            )
            minted = controller.snapshot().operation_id
            self.assertEqual(controller.snapshot().status, "succeeded")
            self.assertTrue(minted and minted != "client-ok")

    def test_client_operation_id_threads_review_accept_and_rejection(self):
        # FIX 1d (review half): start_review commits the reviewing snapshot under
        # the client id before its background worker runs, and a rejection while
        # a live review owns the panel is a guarded no-op: the live review keeps
        # its own identity and the rejected client id never lands.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            external = root / "external"
            external.mkdir()
            _DeferredThread.started = []
            review = DatasetFusionController(
                library_root=root,
                fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [],
                review_command=lambda _sources: ["review"],
                thread_factory=_DeferredThread,
            )
            self.assertTrue(review.start_review([one, two], operation_id="rev-ok"))
            self.assertEqual(
                (review.snapshot().status, review.snapshot().operation_id),
                ("reviewing", "rev-ok"),
            )
            self.assertEqual(len(_DeferredThread.started), 1)
            # Rejected while rev-ok owns the panel: per B1 the guarded
            # rejection never clobbers the live review, so the live snapshot
            # keeps its own id/status, the rejected id never appears, and no
            # second worker starts.
            self.assertFalse(review.start_review([one, external], operation_id="rev-rej"))
            snapshot = review.snapshot()
            self.assertEqual(
                (snapshot.status, snapshot.operation_id), ("reviewing", "rev-ok")
            )
            self.assertNotEqual(snapshot.operation_id, "rev-rej")
            self.assertIsNone(snapshot.error)
            self.assertEqual(len(_DeferredThread.started), 1)

    def test_duplicate_in_flight_id_and_cancel_scoping(self):
        # FIX 1d/1e: while an operation is active no second worker starts -- even
        # for a duplicate submission repeating the in-flight id -- and a cancel
        # carries the expected id so a mismatched client can never kill another
        # client's live run (returns False with no side effect).
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            _DeferredThread.started = []
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: ["fusion", "--output", str(output)],
                validation_command=lambda output: ["validate", str(output)],
                process_factory=lambda argv, **_kwargs: _Process(argv),
                thread_factory=_DeferredThread,
            )
            self.assertTrue(
                controller.start(FusionRequest((one, two), "late"), operation_id="op-A")
            )
            self.assertEqual(len(_DeferredThread.started), 1)
            self.assertTrue(controller.active)
            self.assertEqual(controller.snapshot().operation_id, "op-A")
            # Repeating the in-flight id, or a foreign id, starts no second worker.
            self.assertFalse(
                controller.start(FusionRequest((one, two), "late"), operation_id="op-A")
            )
            self.assertFalse(
                controller.start(FusionRequest((one, two), "late"), operation_id="op-B")
            )
            self.assertEqual(len(_DeferredThread.started), 1)
            # Cancel scoped to a mismatched id is refused without touching state.
            self.assertFalse(controller.cancel("op-B"))
            self.assertTrue(controller.active)
            self.assertFalse(controller._cancel.is_set())
            # Cancel scoped to the owning id succeeds; the worker then finishes.
            self.assertTrue(controller.cancel("op-A"))
            _DeferredThread.started[0].run()
            self.assertEqual(controller.snapshot().status, "cancelled")
            self.assertFalse(controller.active)
            # A terminal operation is no longer cancellable, matched id or not.
            self.assertFalse(controller.cancel("op-A"))

    def test_cancel_marker_lifecycle_and_post_completion_cancel(self):
        # B3: the marker write happens inside the same lock critical section
        # as the status check and event set, the worker's finally removes it,
        # and a cancel arriving after completion returns False without ever
        # re-creating an orphan marker file.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            _DeferredThread.started = []
            controller = DatasetFusionController(
                library_root=root,
                fusion_command=lambda _request, output: ["fusion", "--output", str(output)],
                validation_command=lambda output: ["validate", str(output)],
                process_factory=lambda argv, **_kwargs: _Process(argv),
                thread_factory=_DeferredThread,
            )
            self.assertTrue(controller.start(FusionRequest((one, two), "late")))
            self.assertEqual(len(_DeferredThread.started), 1)

            def markers():
                return [
                    item.name for item in controller.staging_root.iterdir()
                    if item.name.endswith(".cancel")
                ]

            self.assertTrue(controller.cancel())
            self.assertEqual(len(markers()), 1)
            _DeferredThread.started[0].run()
            self.assertEqual(controller.snapshot().status, "cancelled")
            self.assertEqual(markers(), [])
            self.assertFalse(controller.cancel())
            self.assertEqual(markers(), [])

    def test_background_source_validation_failure_is_guarded(self):
        # B1/B4: a summarize_fusion_source failure raised inside the worker
        # after commit finishes exactly that operation and nothing else.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, two = self._source(root, "one"), self._source(root, "two")
            controller = DatasetFusionController(
                library_root=root, fusion_command=lambda *_args: [],
                validation_command=lambda *_args: [], thread_factory=_ImmediateThread,
            )
            with patch.object(
                dataset_fusion_module, "summarize_fusion_source",
                side_effect=ValueError("dataset has no valid episodes: one"),
            ):
                self.assertTrue(controller.start(FusionRequest((one, two), "deep")))
            snapshot = controller.snapshot()
            self.assertEqual(snapshot.status, "failed")
            self.assertIn("no valid episodes", snapshot.error)
            self.assertFalse(controller.active)
            self.assertFalse((root / "recorded" / "deep").exists())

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

    def test_structural_fusion_validation_does_not_require_decoded_frame_count(self):
        report = {
            "passed": True,
            "validation_mode": "structure",
            "lerobot_frames_ok": 0,
            "lerobot_frames_fail": 0,
        }
        DatasetFusionController._check_validation_output(
            "__VALIDATION_JSON_START__\n"
            + json.dumps(report)
            + "\n__VALIDATION_JSON_END__"
        )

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

    def test_task_union_invariant_rejects_task_loss(self):
        # B8: a LeRobot merge that collapses/dedups the task table while
        # reindexing task_index must fail instead of publishing single-task.
        from scripts.fuse_datasets import _assert_task_union_preserved, _task_union

        self.assertEqual(_task_union(("pick", "place"), ("place", "stow")), ["pick", "place", "stow"])
        _assert_task_union_preserved([("pick", "place"), ("place",)], ["place", "pick"])
        with self.assertRaisesRegex(RuntimeError, "lost source tasks"):
            _assert_task_union_preserved([("pick", "place"), ("stow",)], ["pick"])

    def test_source_preflight_names_an_incomplete_parquet_file(self):
        from scripts.fuse_datasets import _local_source

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "damaged_dataset"
            (source / "meta").mkdir(parents=True)
            (source / "data" / "chunk-000").mkdir(parents=True)
            (source / "meta" / "info.json").write_text("{}", encoding="utf-8")
            broken = source / "data" / "chunk-000" / "file-000.parquet"
            broken.write_bytes(b"PAR1unfinished")

            with self.assertRaisesRegex(
                RuntimeError,
                "dataset 'damaged_dataset' is damaged.*data/chunk-000/file-000.parquet",
            ):
                _local_source(source)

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

    def test_real_lerobot_video_equalized_fusion_decodes_selected_frames(self):
        # T1: the equalized VIDEO path must prove CONTENT correspondence, not
        # just counts.  Every source frame carries a distinct gray level, so a
        # wrong mp4 from/to segment offset in LeRobot's split_dataset decodes
        # to a different level and fails here; varying seeds exercise a genuine
        # multi-episode subset, and the per-episode task check proves the merge
        # never silently collapses back to a single task.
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
            "observation.images.workspace": {"dtype": "video", "shape": [96, 64, 3], "names": ["height", "width", "channels"]},
        }
        frames_per_episode = 3

        def fill_value(source_id, episode, frame):
            return source_id * 100 + episode * 30 + frame * 10

        def make_dataset(root, name, task, episode_count, source_id):
            path = Path(root) / name
            dataset = LeRobotDataset.create(
                repo_id=name, root=path, fps=30, robot_type="test-arm",
                features=features, use_videos=True,
            )
            for episode in range(episode_count):
                for frame in range(frames_per_episode):
                    value = fill_value(source_id, episode, frame)
                    image = np.full((96, 64, 3), value, dtype=np.uint8)
                    vector = np.full((6,), value, dtype=np.float32)
                    dataset.add_frame({
                        "action": vector, "observation.state": vector,
                        "observation.images.workspace": image,
                        "task": task,
                    })
                dataset.save_episode()
            dataset.finalize()
            return path

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            one = make_dataset(base / "src", "one", "pick cube", 3, 1)
            two = make_dataset(base / "src", "two", "place cube", 2, 2)

            # Fingerprint each source episode's decoded frame CONTENT through
            # the same video path the merged output will use.
            fingerprints: dict[tuple[int, int, int], float] = {}
            for dataset_path, source_id, episodes in ((one, 1, 3), (two, 2, 2)):
                dataset = LeRobotDataset(repo_id=dataset_path.name, root=dataset_path)
                for episode in range(episodes):
                    for frame in range(frames_per_episode):
                        decoded = dataset[episode * frames_per_episode + frame]["observation.images.workspace"]
                        fingerprints[(source_id, episode, frame)] = float(decoded.float().mean()) * 255.0
            self.assertEqual(len(set(fingerprints.values())), len(fingerprints))

            selections = []
            for seed in (0, 1):
                with self.subTest(seed=seed):
                    output = base / f"equal-{seed}"
                    manifest = fuse([one, two], output, f"combined-{seed}", "equalized", seed)
                    first, second = manifest["sources"]
                    first_selected = list(first["selected_episode_indices"])
                    second_selected = list(second["selected_episode_indices"])
                    self.assertEqual(len(set(first_selected)), 2)
                    self.assertEqual(len(set(second_selected)), 2)
                    selections.append((tuple(first_selected), tuple(second_selected)))
                    info = json.loads((output / "meta" / "info.json").read_text(encoding="utf-8"))
                    self.assertEqual(info["total_episodes"], 4)
                    self.assertEqual(
                        info["features"]["observation.images.workspace"]["dtype"], "video",
                    )
                    task_rows = pq.read_table(
                        output / "meta" / "tasks.parquet", columns=["task_index", "task"]
                    ).to_pydict()
                    tasks_by_index = dict(zip(task_rows["task_index"], task_rows["task"]))
                    merged = LeRobotDataset(repo_id=output.name, root=output)
                    layout = (
                        [(1, episode) for episode in first_selected]
                        + [(2, episode) for episode in second_selected]
                    )
                    seen_tasks: set[str] = set()
                    for position, (source_id, episode) in enumerate(layout):
                        expected_task = "pick cube" if source_id == 1 else "place cube"
                        for frame in range(frames_per_episode):
                            sample = merged[position * frames_per_episode + frame]
                            decoded = sample["observation.images.workspace"]
                            self.assertEqual(tuple(decoded.shape), (3, 96, 64))
                            observed = float(decoded.float().mean()) * 255.0
                            expected = fingerprints[(source_id, episode, frame)]
                            nearest = min(
                                fingerprints,
                                key=lambda key: abs(observed - fingerprints[key]),
                            )
                            self.assertEqual(
                                nearest, (source_id, episode, frame),
                                f"merged frame ({position}, {frame}) decoded to "
                                f"{observed:.2f}, nearest source frame {nearest}",
                            )
                            self.assertLess(abs(observed - expected), 4.0)
                            self.assertEqual(
                                tasks_by_index[int(sample["task_index"])], expected_task,
                            )
                            seen_tasks.add(expected_task)
                    # No silent single-task collapse: both source tasks survive
                    # into merged episodes, and the manifest records them.
                    self.assertEqual(seen_tasks, {"pick cube", "place cube"})
                    self.assertEqual(
                        sorted(manifest["tasks"]), ["pick cube", "place cube"],
                    )
            self.assertGreater(len(set(selections)), 1, "seeds must vary the subset")


if __name__ == "__main__":
    unittest.main()

"""Small, host-side controller for safe staged LeRobot dataset fusion.

The LeRobot operation itself runs in the selected platform runtime through an
injected command builder.  This module owns lifecycle, cancellation, staging,
and publication; it never loads a dataset or writes source trees.
"""

from __future__ import annotations

import json
import inspect
import os
import shutil
import stat
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .config_writer import recording_dataset_dirname
from .policy_runtime import extract_dataset_tasks


class _ProcessTerminationTimeout(RuntimeError):
    """A helper could not be proven stopped; its private staging is quarantined."""


# Unmarked staging directories older than this grace window are treated as
# abandoned.  The generous threshold avoids racing a run that crashed between
# creating its operation root and writing its ownership marker.
STALE_STAGING_GRACE_SECONDS = 24 * 60 * 60


def _pid_is_alive(pid: int) -> bool:
    """Conservatively report whether a process id may still be running.

    Uncertainty (permissions, unsupported queries) answers ``True`` so a
    reclaim can never remove staging belonging to a live fusion run.
    """
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        # ``os.kill`` would terminate the target on Windows, so query
        # kernel32 for liveness instead.
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            # Explicit prototypes: the default ``c_int`` restype would
            # truncate 64-bit HANDLEs, and wintypes.DWORD argtypes keep the
            # signatures validatable on every Python 3.12 patch release.
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.GetExitCodeProcess.argtypes = (
                wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
            )
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                # ERROR_ACCESS_DENIED proves the process exists.
                return ctypes.get_last_error() == 5
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return True
                return code.value == 259  # STILL_ACTIVE
            finally:
                # A failed CloseHandle is a leaked handle, not liveness
                # uncertainty, so it must not flip the conservative answer.
                try:
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def build_fusion_command(
    project_root: str | Path,
    python_executable: str,
    request: FusionRequest,
    output: Path,
) -> list[str]:
    """Build a native shell-free command for the LeRobot fusion helper."""
    argv = [str(Path(python_executable).resolve()), str(Path(project_root).resolve() / "scripts" / "fuse_datasets.py")]
    for source in request.sources:
        argv.extend(("--source", str(source)))
    argv.extend(("--output", str(output), "--repo-id", request.output_name, "--mode", request.mode, "--seed", str(request.seed)))
    return argv


def build_fusion_review_command(
    project_root: str | Path,
    python_executable: str,
    sources: Sequence[Path],
) -> list[str]:
    """Build a native shell-free metadata compatibility review command."""
    argv = [str(Path(python_executable).resolve()), str(Path(project_root).resolve() / "scripts" / "fuse_datasets.py"), "--review"]
    for source in sources:
        argv.extend(("--source", str(source)))
    return argv


def build_wsl_fusion_command(
    project_root_wsl: str,
    venv_path: str,
    request: FusionRequest,
    output: Path,
    to_wsl_path: Callable[[str], str],
    cancel_marker: Path | None = None,
) -> list[str]:
    """Build the Windows supervisor's local-only WSL fusion command."""
    argv = _wsl_owned_prefix(project_root_wsl, venv_path, to_wsl_path, cancel_marker)
    argv.append(f"{project_root_wsl.rstrip('/')}/scripts/fuse_datasets.py")
    for source in request.sources:
        argv.extend(("--source", to_wsl_path(str(source))))
    argv.extend(("--output", to_wsl_path(str(output)), "--repo-id", request.output_name, "--mode", request.mode, "--seed", str(request.seed)))
    return argv


def build_wsl_fusion_review_command(
    project_root_wsl: str,
    venv_path: str,
    sources: Sequence[Path],
    to_wsl_path: Callable[[str], str],
    cancel_marker: Path | None = None,
) -> list[str]:
    argv = _wsl_owned_prefix(project_root_wsl, venv_path, to_wsl_path, cancel_marker)
    argv.extend((f"{project_root_wsl.rstrip('/')}/scripts/fuse_datasets.py", "--review"))
    for source in sources:
        argv.extend(("--source", to_wsl_path(str(source))))
    return argv


def build_wsl_validation_command(
    project_root_wsl: str,
    venv_path: str,
    output: Path,
    to_wsl_path: Callable[[str], str],
    cancel_marker: Path | None = None,
    structure_only: bool = False,
) -> list[str]:
    argv = _wsl_owned_prefix(project_root_wsl, venv_path, to_wsl_path, cancel_marker)
    # Fusion publication needs a structural/loadability check, not the
    # intentionally expensive camera-frame freshness audit.  The latter
    # remains available through the dashboard's explicit Deep Validation
    # action.  Keeping the same validator with an explicit mode avoids a
    # second bespoke validation pipeline while making fusion proportional to
    # the amount of metadata it creates.
    argv.extend((f"{project_root_wsl.rstrip('/')}/scripts/validate_dataset.py", to_wsl_path(str(output)), "--json"))
    if structure_only:
        argv.append("--structure-only")
    return argv


def _wsl_owned_prefix(
    project_root_wsl: str,
    venv_path: str,
    to_wsl_path: Callable[[str], str],
    cancel_marker: Path | None,
) -> list[str]:
    python = f"{venv_path.rstrip('/')}/bin/python"
    if cancel_marker is None:
        return ["wsl.exe", python]
    wrapper = f"{project_root_wsl.rstrip('/')}/scripts/run_owned_subprocess.py"
    argv = ["wsl.exe", python, wrapper]
    if cancel_marker is not None:
        argv.extend(("--cancel-file", to_wsl_path(str(cancel_marker))))
    argv.extend(("--", python))
    return argv


@dataclass(frozen=True)
class FusionRequest:
    sources: tuple[Path, ...]
    output_name: str
    mode: str = "all"
    seed: int = 0

    def normalized(self) -> "FusionRequest":
        paths = tuple(Path(path).resolve() for path in self.sources)
        if len(paths) < 2:
            raise ValueError("at least two datasets are required")
        if len(set(paths)) != len(paths):
            raise ValueError("the same dataset cannot be selected twice")
        if self.mode not in {"all", "equalized"}:
            raise ValueError("unsupported fusion mode")
        name = str(self.output_name or "").strip()
        if not name or recording_dataset_dirname(name) != name:
            raise ValueError("invalid fused dataset name")
        return FusionRequest(paths, name, self.mode, int(self.seed))


@dataclass(frozen=True)
class FusionSnapshot:
    status: str = "idle"
    operation_id: str = ""
    request: FusionRequest | None = None
    output_path: str = ""
    progress: Mapping[str, Any] = field(default_factory=dict)
    result: Mapping[str, Any] = field(default_factory=dict)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "operation_id": self.operation_id,
            "output_path": self.output_path,
            "progress": dict(self.progress),
            "result": dict(self.result),
            "error": self.error,
        }


def _read_info(path: Path) -> dict[str, Any]:
    info_path = path / "meta" / "info.json"
    if not info_path.is_file():
        raise ValueError(f"missing dataset metadata: {info_path}")
    try:
        info = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid dataset metadata: {info_path}") from exc
    if not isinstance(info, dict):
        raise ValueError(f"invalid dataset metadata: {info_path}")
    return info


def summarize_fusion_source(path: str | Path) -> dict[str, Any]:
    """Read cheap local source metadata for wizard/review display."""
    root = Path(path).resolve()
    if not root.is_dir():
        raise ValueError(f"dataset does not exist: {root}")
    info = _read_info(root)
    episodes = info.get("total_episodes")
    if type(episodes) is not int or episodes < 1:
        raise ValueError(f"dataset has no valid episodes: {root.name}")
    tasks = extract_dataset_tasks(info, root)
    return {
        "name": root.name,
        "path": str(root),
        "episodes": episodes,
        "tasks": list(tasks),
        "fps": info.get("fps"),
        "robot_type": info.get("robot_type"),
    }


def _tree_fingerprint(root: Path) -> tuple[tuple[str, int, int, int], ...]:
    """Capture source entries so runtime loaders cannot mutate them silently."""
    entries: list[tuple[str, int, int, int]] = []
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        stat = item.lstat()
        if item.is_symlink() or bool(getattr(item, "is_junction", lambda: False)()):
            raise ValueError(f"dataset contains a symlink: {root / rel}")
        entries.append((rel, int(stat.st_size), int(stat.st_mtime_ns), int(stat.st_mode)))
    return tuple(entries)


def _assert_no_overlap(sources: Sequence[Path], output: Path) -> None:
    output = output.resolve()
    for source in sources:
        source = source.resolve()
        if output == source or source in output.parents or output in source.parents:
            raise ValueError("fusion output overlaps a source dataset")


def _assert_disk_space(sources: Sequence[Path], destination: Path, mode: str) -> None:
    """Reserve room for copied output and equalization subsets on one volume."""
    source_bytes = sum(
        item.stat().st_size
        for source in sources
        for item in source.rglob("*")
        if item.is_file()
    )
    # Output is a complete independent copy. Equalization also materializes
    # temporary subsets, so retain a larger conservative headroom multiplier.
    multiplier = 3 if mode == "equalized" else 2
    required = max(64 * 1024 * 1024, source_bytes * multiplier)
    volume = destination.parent
    while not volume.exists() and volume != volume.parent:
        volume = volume.parent
    free = shutil.disk_usage(volume).free
    if free < required:
        raise ValueError(
            f"insufficient disk space for fusion staging (need {required} bytes, have {free})"
        )


def _is_library_source(path: Path, library_root: Path) -> bool:
    return any(
        not _relative_fails(path, library_root / category)
        for category in ("recorded", "imported")
    )


def _relative_fails(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return True
    return False


def _assert_independent(output: Path, sources: Sequence[Path]) -> None:
    source_inodes = {
        (item.stat().st_dev, item.stat().st_ino)
        for source in sources
        for item in source.rglob("*")
        if item.is_file()
    }
    for item in output.rglob("*"):
        if item.is_symlink() or bool(getattr(item, "is_junction", lambda: False)()):
            raise ValueError(f"fused output contains a symlink: {item}")
        if item.is_file() and (item.stat().st_dev, item.stat().st_ino) in source_inodes:
            raise ValueError(f"fused output shares a source file: {item}")


def _path_is_link(path: Path) -> bool:
    """Symlink or Windows junction; an unreadable entry answers ``True``.

    Either probe can raise ``OSError`` on a flaky or pathological mount, so
    both are guarded and uncertainty always resolves to ``True`` (treat as a
    link).  Every caller maps a link to retain-rather-than-delete, so a failed
    probe can only ever protect an entry, never expose it to ``shutil.rmtree``.
    """
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    try:
        return bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return True


def _is_reclaimable_directory(path: Path) -> bool:
    """A real private staging directory, never a link that redirects deletion.

    ``Path.is_dir`` gained a ``follow_symlinks`` argument only after 3.12, so
    the lstat directory test plus the :func:`_path_is_link` rule below give the
    same answer as ``entry.is_dir(follow_symlinks=False)`` and no junction or
    symlink can ever be handed to ``shutil.rmtree``.
    """
    try:
        if not stat.S_ISDIR(path.lstat().st_mode):
            return False
    except OSError:
        return False
    return not _path_is_link(path)


def _directory_has_links(root: Path) -> bool:
    """True when a staging subtree contains any symlink/junction.

    Whether ``shutil.rmtree`` follows a nested reparse point varies across
    CPython patch releases, so a stale candidate whose tree contains a link is
    retained whole rather than deleted through it.  The top-down scan reports
    every entry of a directory before anything below it is visited, so a link
    is always detected without relying on descending through it.
    """
    try:
        for directory, names, filenames in os.walk(root):
            for name in (*names, *filenames):
                if _path_is_link(Path(directory) / name):
                    return True
    except OSError:
        return True
    return False


class DatasetFusionController:
    """Run one cancellable fusion and atomically publish only validated output."""

    def __init__(
        self,
        *,
        library_root: str | Path,
        fusion_command: Callable[[FusionRequest, Path], list[str]],
        validation_command: Callable[[Path], list[str]],
        review_command: Callable[[Sequence[Path]], list[str]] | None = None,
        process_factory: Callable[..., Any] = subprocess.Popen,
        thread_factory: Callable[..., Any] = threading.Thread,
        terminate_process: Callable[[Any], None] | None = None,
        event_sink: Callable[[Mapping[str, Any]], None] | None = None,
        progress_sink: Callable[[Mapping[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Bind configuration.  ``progress_sink`` is a test/extension seam for
        observing lifecycle progress out-of-band; the UI consumes progress by
        polling :meth:`snapshot`, never through this callback.
        """
        self.library_root = Path(library_root).resolve()
        self.staging_root = self.library_root / ".telerobot-fusion-staging"
        self.session_id = uuid.uuid4().hex
        self.fusion_command = fusion_command
        self.review_command = review_command
        self.validation_command = validation_command
        self.process_factory = process_factory
        self.thread_factory = thread_factory
        self.terminate_process = terminate_process or self._kill
        self.event_sink = event_sink or (lambda _event: None)
        self.progress_sink = progress_sink or (lambda _progress: None)
        self.clock = clock
        self._lock = threading.RLock()
        self._snapshot = FusionSnapshot()
        self._cancel = threading.Event()
        self._process: Any = None
        self._cancel_marker: Path | None = None

    @property
    def active(self) -> bool:
        return self.snapshot().status in {"reviewing", "running"}

    def snapshot(self) -> FusionSnapshot:
        with self._lock:
            return self._snapshot

    def start(
        self, request: FusionRequest, operation_id: str | None = None
    ) -> bool:
        """Admit cheaply and validate heavily inside the background worker.

        The owner/command loop must return promptly (the 'Command accepted'
        stall class), so only path/whitespace/normalization checks (already
        covered by :meth:`FusionRequest.normalized`), the library-membership,
        overlap, and name-existence rules run synchronously.  Reading every
        source's metadata and reserving disk space walk whole trees and move
        into ``_run``'s ``inspecting_sources`` phase; a failure there flips
        this operation to ``failed`` through the same guarded terminal write.

        ``operation_id`` threads the submitting client's minted identity
        end-to-end: when provided it becomes the snapshot id on every path
        (accepted, background-failed, and admission-rejected), so the queued
        command's browser-visible admission response and later snapshots name
        the same operation.  When absent a fresh ``uuid4().hex`` is minted as
        before (CLI and legacy callers unchanged).  While any operation is
        active no second worker starts — including a duplicate submission that
        repeats the in-flight id, which is a consistent no-op rejection.
        """
        operation_id = (
            str(operation_id) if operation_id is not None else uuid.uuid4().hex
        )
        with self._lock:
            if self.active:
                return False
        try:
            request = request.normalized()
            for source in request.sources:
                if not _is_library_source(source, self.library_root):
                    raise ValueError("source dataset is not in the local library")
            destination = (self.library_root / "recorded" / request.output_name).resolve()
            _assert_no_overlap(request.sources, destination)
            if destination.exists():
                raise ValueError("fused dataset name already exists")
        except (OSError, TypeError, ValueError) as exc:
            self._reject_admission(operation_id, f"{type(exc).__name__}: {exc}")
            return False
        with self._lock:
            if self.active:
                return False
            self._cancel = threading.Event()
            self.staging_root.mkdir(parents=True, exist_ok=True)
            self._cancel_marker = self.staging_root / f".{operation_id}.cancel"
            self._snapshot = FusionSnapshot(
                status="running", operation_id=operation_id,
                request=request, output_path=str(destination),
                progress={
                    "stage": "queued",
                    "message": (
                        f"Queued fusion of {len(request.sources)} datasets as "
                        f"{request.output_name}"
                    ),
                },
            )
        thread = self.thread_factory(
            target=self._run,
            args=(request, destination, self._cancel, operation_id),
            daemon=True,
        )
        thread.start()
        return True

    def _reject_admission(self, operation_id: str, error: str) -> None:
        """Publish an admission failure without ever clobbering a live operation.

        The caller supplies the per-attempt ``operation_id`` (its own minted
        id, or the submitting client's so the browser can match the terminal
        snapshot) and a rejected request can never be mistaken for a later
        accepted one.  The write is guarded exactly like
        :meth:`_report_progress`: once any operation owns the panel (committed
        while this admission was being validated), this stale failure is
        dropped rather than freeing the controller for a second concurrent
        worker.
        """
        with self._lock:
            if self._snapshot.status in {"reviewing", "running"}:
                return
            self._snapshot = FusionSnapshot(
                status="failed", operation_id=operation_id, error=error,
            )

    def fail(self, error: str, operation_id: str | None = None) -> None:
        """Publish a fresh failed operation for an admission-time rejection.

        A submitting browser passes the id it minted so the rejection lands
        in its own operation's terminal snapshot; :meth:`_reject_admission`
        still refuses to clobber any live operation (B1), so a foreign
        in-flight op simply keeps its panel.
        """
        self._reject_admission(
            str(operation_id) if operation_id is not None else uuid.uuid4().hex,
            str(error),
        )

    def reclaim_stale_staging(self, *, now: float | None = None) -> dict[str, list[str]]:
        """Reclaim startup staging dirs whose owning process is demonstrably dead.

        A private operation directory is removed only when its
        ``.telerobot-fusion-owned`` marker proves the owner is gone; a missing
        or unparseable marker must exceed the grace window before it is
        touched.  Directories owned by this session or by any live process are
        always retained, so this can never race an active run.  Link-shaped
        candidates (symlink/junction, anywhere in their subtree) are retained
        whole so deletion never follows a reparse point into an external
        target.  Orphaned ``.<operation-id>.cancel`` marker files whose
        operation directory is gone are reclaimed on the same grace window;
        markers of this session or of a surviving operation are never touched.
        Every failure is non-fatal: an unreclaimable entry simply stays
        private until an operator inspects it.
        """
        summary: dict[str, list[str]] = {
            "reclaimed": [], "retained": [], "reclaimed_markers": [], "retained_markers": [],
        }
        reference_time = time.time() if now is None else float(now)
        try:
            entries = list(self.staging_root.iterdir())
        except OSError:
            return summary
        candidates = []
        for item in entries:
            try:
                if _is_reclaimable_directory(item):
                    candidates.append(item)
            except OSError:
                # A per-entry predicate failure (an OSError probing a
                # pathological entry on a flaky mount) is uncertainty, and
                # uncertainty resolves to retain: record the entry and keep
                # sweeping so one bad child can never abort the whole startup.
                summary["retained"].append(str(item))
        for directory in candidates:
            try:
                stale = self._staging_directory_is_stale(directory, reference_time)
                # Never let rmtree descend through a link: an unreadable or
                # link-containing tree is retained instead of partially deleted.
                if stale and _directory_has_links(directory):
                    stale = False
                if stale:
                    shutil.rmtree(directory)
                summary["reclaimed" if stale else "retained"].append(str(directory))
            except Exception:
                summary["retained"].append(str(directory))
        # Reclaim orphaned cancellation marker files.  The operation root is
        # named "<dataset>-<operation-id>", so a surviving entry with that
        # suffix proves some operation (live or quarantined) still owns it.
        try:
            surviving = {item.name for item in self.staging_root.iterdir()}
            markers = [
                item for item in entries
                if item.name.startswith(".") and item.name.endswith(".cancel")
                and item.is_file() and not _path_is_link(item)
            ]
        except OSError:
            surviving, markers = set(), []
        active_marker = self._cancel_marker
        for marker in markers:
            try:
                operation_id = marker.name[1:-len(".cancel")]
                if active_marker == marker or any(
                    name.endswith(f"-{operation_id}") for name in surviving
                ):
                    summary["retained_markers"].append(str(marker))
                    continue
                stamp = marker.lstat().st_mtime
                # Age is measured against wall-clock file mtimes, so a clock
                # jump can only stretch the 24h grace window in one direction;
                # both live-owner and surviving-operation checks above short-
                # circuit first, keeping every uncertain case on the retain side.
                if reference_time - stamp > STALE_STAGING_GRACE_SECONDS:
                    marker.unlink()
                    summary["reclaimed_markers"].append(str(marker))
                else:
                    summary["retained_markers"].append(str(marker))
            except Exception:
                summary["retained_markers"].append(str(marker))
        reclaimed_all = summary["reclaimed"] + summary["reclaimed_markers"]
        if reclaimed_all:
            try:
                self.event_sink({
                    "type": "dataset_fusion_staging_reclaimed",
                    "reclaimed": list(reclaimed_all),
                    "retained": list(summary["retained"]),
                    "reclaimed_markers": list(summary["reclaimed_markers"]),
                })
            except Exception:
                pass
        return summary

    def _staging_directory_is_stale(self, directory: Path, now: float) -> bool:
        marker = directory / ".telerobot-fusion-owned"
        owned: Mapping[str, Any] | None = None
        stamp: float | None = None
        try:
            stamp = marker.stat().st_mtime
            payload = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(payload, Mapping):
                owned = payload
        except (OSError, ValueError):
            owned = None
        if owned is not None:
            if owned.get("session") == self.session_id:
                return False
            pid = owned.get("pid")
            if type(pid) is int and pid > 0:
                return not _pid_is_alive(pid)
            # A marker that parses but names no owner falls back to age only.
        elif stamp is None:
            try:
                stamp = directory.stat().st_mtime
            except OSError:
                return False
        # Wall-clock time.time() versus file mtimes: an NTP or manual clock
        # jump only skews the 24h grace, never the live-owner answers above.
        return now - stamp > STALE_STAGING_GRACE_SECONDS

    def start_review(
        self, sources: Sequence[str | Path], operation_id: str | None = None
    ) -> bool:
        """Start compatibility review asynchronously so the owner stays responsive.

        Only cheap admission checks run here; reading every source's canonical
        task metadata moves into ``_run_review`` so a large library or a
        ``/mnt/c`` mount cannot stall the command/owner loop.

        Like :meth:`start`, an ``operation_id`` supplied by the submitting
        client becomes the snapshot identity on every path (accepted,
        background-failed, and admission-rejected); without it a fresh
        ``uuid4().hex`` is minted.  A duplicate submission that repeats the
        in-flight id cannot start a second worker while the operation is
        active.
        """
        operation_id = (
            str(operation_id) if operation_id is not None else uuid.uuid4().hex
        )
        with self._lock:
            if self.active:
                return False
        try:
            paths = tuple(Path(path).resolve() for path in sources)
            if len(paths) < 2 or len(set(paths)) != len(paths):
                raise ValueError("at least two unique datasets are required")
            for path in paths:
                if not _is_library_source(path, self.library_root):
                    raise ValueError("source dataset is not in the local library")
        except (OSError, TypeError, ValueError) as exc:
            self._reject_admission(operation_id, f"{type(exc).__name__}: {exc}")
            return False
        with self._lock:
            if self.active:
                return False
            self._cancel = threading.Event()
            self.staging_root.mkdir(parents=True, exist_ok=True)
            self._cancel_marker = self.staging_root / f".{operation_id}.cancel"
            self._snapshot = FusionSnapshot(
                status="reviewing", operation_id=operation_id,
                progress={
                    "stage": "reviewing",
                    "message": (
                        f"Reviewing source metadata for {len(paths)} datasets"
                    ),
                },
            )
        thread = self.thread_factory(target=self._run_review, args=(paths, self._cancel, operation_id), daemon=True)
        thread.start()
        return True

    def _run_review(self, paths: tuple[Path, ...], cancel: threading.Event, operation_id: str) -> None:
        operation_cancel_marker = self._cancel_marker
        preserve_marker = False
        try:
            if self.review_command is None:
                raise RuntimeError("fusion review is unavailable")
            for path in paths:
                summarize_fusion_source(path)
            if cancel.is_set():
                raise RuntimeError("fusion review cancelled")
            output = self._run_process(
                self._build_command(self.review_command, (paths,), self._cancel_marker), cancel
            )
            marker, end = "__DATASET_FUSION_JSON_START__", "__DATASET_FUSION_JSON_END__"
            begin, finish = output.find(marker), output.find(end)
            if begin < 0 or finish <= begin:
                raise RuntimeError("fusion review returned no structured result")
            payload = json.loads(output[begin + len(marker):finish])
            if not isinstance(payload, Mapping) or payload.get("compatible") is not True:
                raise RuntimeError("datasets are not compatible")
            self._finish_review("succeeded", dict(payload), None, operation_id)
        except _ProcessTerminationTimeout as exc:
            preserve_marker = True
            self._finish_review("failed", {}, f"{type(exc).__name__}: {exc}", operation_id)
        except Exception as exc:
            self._finish_review(
                "cancelled" if cancel.is_set() else "failed", {},
                f"{type(exc).__name__}: {exc}", operation_id,
            )
        finally:
            if not preserve_marker:
                self._clear_cancel_marker(operation_cancel_marker)

    def _finish_review(self, status: str, result: Mapping[str, Any], error: str | None, operation_id: str) -> None:
        # Terminal writes follow the same guard as ``_report_progress``: only
        # the operation still recorded in the snapshot may finish, so a stale
        # review can never overwrite a newer committed operation.
        with self._lock:
            if self._snapshot.operation_id != operation_id or self._snapshot.status not in {
                "reviewing", "running"
            }:
                return
            self._snapshot = FusionSnapshot(
                status=status, operation_id=operation_id,
                progress=dict(self._snapshot.progress),
                result=dict(result), error=error,
            )
            event = {"type": "dataset_fusion_review_finished", **self._snapshot.as_dict()}
        self.event_sink(event)

    def cancel(self, operation_id: str | None = None) -> bool:
        """Request cancellation, optionally scoped to one operation id.

        A browser submission carries the id it minted; the cancel then lands
        only when the active snapshot still belongs to exactly that
        operation, so one tab can never kill another tab's live run
        (mismatched ids return ``False`` with no side effects).  Callers
        without an id (CLI/shutdown paths) keep the previous unscoped
        behavior.
        """
        with self._lock:
            # The status check, the event, and the marker write share one
            # critical section: a worker whose ``finally`` already cleared the
            # marker has also moved the snapshot to a terminal status under
            # this lock, so cancelling a finished operation can never
            # re-create an orphan ``.<operation-id>.cancel`` file.
            if self._snapshot.status not in {"reviewing", "running"}:
                return False
            if (
                operation_id is not None
                and self._snapshot.operation_id != str(operation_id)
            ):
                return False
            self._cancel.set()
            marker = self._cancel_marker
            if marker is not None:
                try:
                    marker.write_text("cancelled\n", encoding="ascii")
                except OSError:
                    pass
        # Never wait on the command/owner loop.  The worker observes the event,
        # terminates its owned process tree, and proves exit before removing
        # staging (or quarantines it when proof is unavailable).
        return True

    def _run(
        self, request: FusionRequest, destination: Path, cancel: threading.Event,
        operation_id: str,
    ) -> None:
        operation_cancel_marker = self._cancel_marker
        # Naming the private operation root with the same operation id as the
        # ".<operation-id>.cancel" marker lets the startup sweep prove which
        # cancel files still belong to an existing operation directory.
        operation_root = self.staging_root / f"{request.output_name}-{operation_id}"
        staged_output = operation_root / "dataset"
        source_fingerprints: tuple[tuple[tuple[str, int, int, int], ...], ...] = ()
        preserve_staging = False
        try:
            operation_root.mkdir(parents=True, exist_ok=False)
            (operation_root / ".telerobot-fusion-owned").write_text(
                json.dumps({"pid": os.getpid(), "session": self.session_id}) + "\n",
                encoding="ascii",
            )
            self._report_progress(
                operation_id, "inspecting_sources",
                f"Validating and fingerprinting {len(request.sources)} source datasets",
            )
            # Heavy admission validation (the tree-walking disk reservation and
            # every source's canonical task metadata) runs in this background
            # phase so the admission command returned promptly; a failure here
            # finishes through the guarded terminal write below.
            for source in request.sources:
                summarize_fusion_source(source)
            _assert_disk_space(request.sources, destination, request.mode)
            if cancel.is_set():
                raise RuntimeError("fusion cancelled")
            source_fingerprints = tuple(_tree_fingerprint(path) for path in request.sources)
            marker = self._cancel_marker
            if request.mode == "equalized":
                self._report_progress(
                    operation_id, "merging",
                    f"Building equalized episode subsets and merging {len(request.sources)} datasets",
                )
            else:
                self._report_progress(
                    operation_id, "merging",
                    f"Merging all episodes from {len(request.sources)} datasets",
                )
            fusion_output = self._run_process(
                self._build_command(self.fusion_command, (request, staged_output), marker), cancel
            )
            if cancel.is_set():
                raise RuntimeError("fusion cancelled")
            self._report_progress(
                operation_id, "validating",
                "Checking merged metadata, Parquet files, and video containers",
            )
            validation_output = self._run_process(
                self._build_command(self.validation_command, (staged_output,), marker), cancel
            )
            self._check_validation_output(validation_output)
            if cancel.is_set():
                raise RuntimeError("fusion cancelled")
            if (
                not staged_output.is_dir()
                or not (staged_output / "meta" / "info.json").is_file()
                or not (staged_output / "meta" / "telerobot_fusion.json").is_file()
            ):
                raise RuntimeError("fusion output is incomplete")
            if any(_tree_fingerprint(path) != before for path, before in zip(request.sources, source_fingerprints, strict=True)):
                raise RuntimeError("source dataset changed during fusion")
            _assert_independent(staged_output, request.sources)
            self._report_progress(
                operation_id, "publishing",
                f"Publishing validated dataset as {request.output_name}",
            )
            with self._lock:
                if cancel.is_set():
                    raise RuntimeError("fusion cancelled")
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    raise RuntimeError("fused dataset name already exists")
                # All callers serialize publication through this lock.  The
                # second existence check closes the normal overwrite race;
                # os.rename is intentionally used so Windows never replaces
                # an existing destination.
                os.rename(staged_output, destination)
            result = {"status": "succeeded", "output_path": str(destination)}
            try:
                marker = "__DATASET_FUSION_JSON_START__"
                end = "__DATASET_FUSION_JSON_END__"
                start_index = fusion_output.find(marker)
                end_index = fusion_output.find(end)
                if start_index >= 0 and end_index > start_index:
                    payload = json.loads(fusion_output[start_index + len(marker):end_index])
                    if isinstance(payload, Mapping):
                        result.update(dict(payload))
                        result["output_path"] = str(destination)
            except (ValueError, TypeError, json.JSONDecodeError):
                pass
            self._finish("succeeded", result, None, operation_id)
        except _ProcessTerminationTimeout as exc:
            preserve_staging = True
            self._finish("cancelled" if cancel.is_set() else "failed", {}, f"{type(exc).__name__}: {exc}", operation_id)
        except Exception as exc:
            self._finish("cancelled" if cancel.is_set() else "failed", {}, f"{type(exc).__name__}: {exc}", operation_id)
        finally:
            # This path is operation-owned and is always private to this run.
            if not preserve_staging:
                shutil.rmtree(operation_root, ignore_errors=True)
                self._clear_cancel_marker(operation_cancel_marker)

    @staticmethod
    def _build_command(
        builder: Callable[..., list[str]], args: tuple[Any, ...], marker: Path | None
    ) -> list[str]:
        if marker is None:
            return builder(*args)
        try:
            parameters = inspect.signature(builder).parameters.values()
            accepts_marker = any(
                parameter.name == "cancel_marker"
                or parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters
            )
        except (TypeError, ValueError):
            accepts_marker = True
        return builder(*args, cancel_marker=marker) if accepts_marker else builder(*args)

    def _clear_cancel_marker(self, marker: Path | None) -> None:
        with self._lock:
            if self._cancel_marker == marker:
                self._cancel_marker = None
        if marker is not None:
            try:
                marker.unlink()
            except OSError:
                pass

    @staticmethod
    def _check_validation_output(output: str) -> None:
        """Require a structured validator pass before publishing.

        Fusion invokes the validator in ``--structure-only`` mode, while the
        injected legacy/test command may still return a full deep report.  Both
        must prove a passing structured result; only deep mode must prove every
        frame was decoded.
        """
        marker, end = "__VALIDATION_JSON_START__", "__VALIDATION_JSON_END__"
        begin, finish = output.find(marker), output.find(end)
        if begin < 0 or finish <= begin:
            raise RuntimeError("deep validation returned malformed structured output")
        try:
            report = json.loads(output[begin + len(marker):finish])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("deep validation returned invalid structured output") from exc
        if not isinstance(report, Mapping) or report.get("passed") is not True:
            raise RuntimeError("deep validation failed")
        if int(report.get("lerobot_frames_fail", 0)) != 0:
            raise RuntimeError("deep validation reported frame failures")
        if report.get("validation_mode") == "structure":
            return
        expected = report.get("dataset_info", {}).get("num_frames")
        checked = int(report.get("lerobot_frames_ok", 0))
        if type(expected) is not int or expected <= 0 or checked != expected:
            raise RuntimeError("deep validation did not check every frame")

    def _run_process(self, argv: list[str], cancel: threading.Event) -> str:
        owned_wrapper = any("run_owned_subprocess.py" in str(value) for value in argv)
        process = self.process_factory(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            start_new_session=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        with self._lock:
            self._process = process
            cancelled_before_start = cancel.is_set()
        try:
            if cancelled_before_start and not owned_wrapper:
                if not self._terminate_and_wait(process):
                    raise _ProcessTerminationTimeout("fusion helper did not stop after cancellation")
                raise RuntimeError("fusion cancelled")
            started = self.clock()
            cancel_started: float | None = None
            timed_out = False
            while True:
                try:
                    output, _ = process.communicate(timeout=0.5)
                    break
                except subprocess.TimeoutExpired as exc:
                    timed_out = timed_out or self.clock() - started >= 1800
                    if not cancel.is_set() and not timed_out:
                        continue
                    if owned_wrapper:
                        if cancel_started is None:
                            cancel_started = self.clock()
                        if self._cancel_marker is not None:
                            try:
                                self._cancel_marker.write_text("stop\n", encoding="ascii")
                            except OSError:
                                pass
                        if self.clock() - cancel_started < 35:
                            continue
                        self._terminate_and_wait(process)
                        # A stopped wsl.exe is not proof that its Linux child
                        # stopped. Keep staging and cancellation marker private.
                        raise _ProcessTerminationTimeout("owned helper did not acknowledge cancellation") from exc
                    if not self._terminate_and_wait(process):
                        raise _ProcessTerminationTimeout("fusion helper did not stop") from exc
            if owned_wrapper and "__OWNED_SUBPROCESS_EXITED__" not in (output or ""):
                raise _ProcessTerminationTimeout("owned helper exited without termination proof")
            if timed_out:
                raise RuntimeError("fusion helper timed out")
            if cancel.is_set():
                raise RuntimeError("fusion cancelled")
            if process.returncode != 0:
                detail = (output or "").strip()[-1000:]
                for line in reversed((output or "").splitlines()):
                    if line.startswith("fusion failed: "):
                        detail = line.removeprefix("fusion failed: ").strip()
                        if detail.startswith("RuntimeError: "):
                            detail = detail.removeprefix("RuntimeError: ")
                        raise RuntimeError(detail)
                suffix = f": {detail}" if detail else ""
                raise RuntimeError(
                    f"fusion helper exited with code {process.returncode}{suffix}"
                )
            return output or ""
        finally:
            with self._lock:
                self._process = None

    def _finish(self, status: str, result: Mapping[str, Any], error: str | None, operation_id: str) -> None:
        # Terminal writes carry the finishing operation's captured id and are
        # guarded exactly like :meth:`_report_progress`: identity is never
        # re-derived from the current snapshot, so a stale worker cannot
        # finalize (or clobber) an operation that no longer owns the panel.
        with self._lock:
            if self._snapshot.operation_id != operation_id or self._snapshot.status not in {
                "reviewing", "running"
            }:
                return
            self._snapshot = FusionSnapshot(
                status=status,
                operation_id=operation_id,
                request=self._snapshot.request,
                output_path=self._snapshot.output_path,
                progress=dict(self._snapshot.progress),
                result=dict(result),
                error=error,
            )
            event = {"type": "dataset_fusion_finished", **self._snapshot.as_dict()}
        self.event_sink(event)

    def _report_progress(self, operation_id: str, stage: str, message: str) -> None:
        """Record one lifecycle progress step without ever failing the run."""
        progress = {"stage": stage, "message": message}
        with self._lock:
            if self._snapshot.operation_id != operation_id or self._snapshot.status not in {
                "reviewing", "running"
            }:
                return
            self._snapshot = replace(self._snapshot, progress=progress)
        try:
            self.progress_sink(dict(progress))
        except Exception:
            pass

    @staticmethod
    def _kill(process: Any) -> None:
        try:
            if process.poll() is None:
                process.kill()
        except Exception:
            pass

    def _terminate_and_wait(self, process: Any) -> bool:
        self.terminate_process(process)
        try:
            waiter = getattr(process, "wait", None)
            if callable(waiter):
                waiter(timeout=30)
            else:
                process.communicate(timeout=30)
            return True
        except (subprocess.TimeoutExpired, OSError):
            # The platform terminator owns process-tree escalation.  If it
            # cannot finish within the bounded wait, staging remains private
            # and invisible rather than being removed while a child runs.
            return False

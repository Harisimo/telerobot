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
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .config_writer import recording_dataset_dirname
from .policy_runtime import extract_dataset_tasks


class _ProcessTerminationTimeout(RuntimeError):
    """A helper could not be proven stopped; its private staging is quarantined."""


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
) -> list[str]:
    argv = _wsl_owned_prefix(project_root_wsl, venv_path, to_wsl_path, cancel_marker)
    argv.extend((f"{project_root_wsl.rstrip('/')}/scripts/validate_dataset.py", to_wsl_path(str(output)), "--json"))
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
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.library_root = Path(library_root).resolve()
        self.staging_root = self.library_root / ".telerobot-fusion-staging"
        self.fusion_command = fusion_command
        self.review_command = review_command
        self.validation_command = validation_command
        self.process_factory = process_factory
        self.thread_factory = thread_factory
        self.terminate_process = terminate_process or self._kill
        self.event_sink = event_sink or (lambda _event: None)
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

    def start(self, request: FusionRequest) -> bool:
        operation_id = uuid.uuid4().hex
        with self._lock:
            if self.active:
                return False
        try:
            request = request.normalized()
            for source in request.sources:
                if not _is_library_source(source, self.library_root):
                    raise ValueError("source dataset is not in the local library")
                summarize_fusion_source(source)
            destination = (self.library_root / "recorded" / request.output_name).resolve()
            _assert_no_overlap(request.sources, destination)
            if destination.exists():
                raise ValueError("fused dataset name already exists")
            _assert_disk_space(request.sources, destination, request.mode)
        except (OSError, TypeError, ValueError) as exc:
            with self._lock:
                self._snapshot = FusionSnapshot(
                    status="failed", operation_id=operation_id,
                    error=f"{type(exc).__name__}: {exc}"
                )
            return False
        with self._lock:
            if self.active:
                return False
            self._cancel = threading.Event()
            self.staging_root.mkdir(parents=True, exist_ok=True)
            self._cancel_marker = self.staging_root / f".{operation_id}.cancel"
            self._snapshot = FusionSnapshot(
                status="running", operation_id=operation_id,
                request=request, output_path=str(destination)
            )
        thread = self.thread_factory(target=self._run, args=(request, destination, self._cancel), daemon=True)
        thread.start()
        return True

    def fail(self, error: str) -> None:
        """Publish a fresh failed operation for an admission-time rejection."""
        with self._lock:
            if self.active:
                return
            self._snapshot = FusionSnapshot(
                status="failed", operation_id=uuid.uuid4().hex, error=str(error),
            )

    def start_review(self, sources: Sequence[str | Path]) -> bool:
        """Start compatibility review asynchronously so the owner stays responsive."""
        operation_id = uuid.uuid4().hex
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
                summarize_fusion_source(path)
        except (OSError, TypeError, ValueError) as exc:
            with self._lock:
                self._snapshot = FusionSnapshot(
                    status="failed", operation_id=operation_id,
                    error=f"{type(exc).__name__}: {exc}",
                )
            return False
        with self._lock:
            if self.active:
                return False
            self._cancel = threading.Event()
            self.staging_root.mkdir(parents=True, exist_ok=True)
            self._cancel_marker = self.staging_root / f".{operation_id}.cancel"
            self._snapshot = FusionSnapshot(status="reviewing", operation_id=operation_id)
        thread = self.thread_factory(target=self._run_review, args=(paths, self._cancel, operation_id), daemon=True)
        thread.start()
        return True

    def _run_review(self, paths: tuple[Path, ...], cancel: threading.Event, operation_id: str) -> None:
        operation_cancel_marker = self._cancel_marker
        preserve_marker = False
        try:
            if self.review_command is None:
                raise RuntimeError("fusion review is unavailable")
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
        with self._lock:
            self._snapshot = FusionSnapshot(
                status=status, operation_id=operation_id, result=dict(result), error=error,
            )
            event = {"type": "dataset_fusion_review_finished", **self._snapshot.as_dict()}
        self.event_sink(event)

    def cancel(self) -> bool:
        with self._lock:
            if self._snapshot.status not in {"reviewing", "running"}:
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

    def _run(self, request: FusionRequest, destination: Path, cancel: threading.Event) -> None:
        operation_cancel_marker = self._cancel_marker
        operation_root = self.staging_root / f"{request.output_name}-{uuid.uuid4().hex}"
        staged_output = operation_root / "dataset"
        source_fingerprints: tuple[tuple[tuple[str, int, int, int], ...], ...] = ()
        preserve_staging = False
        try:
            operation_root.mkdir(parents=True, exist_ok=False)
            (operation_root / ".telerobot-fusion-owned").write_text("owned\n", encoding="ascii")
            source_fingerprints = tuple(_tree_fingerprint(path) for path in request.sources)
            marker = self._cancel_marker
            fusion_output = self._run_process(
                self._build_command(self.fusion_command, (request, staged_output), marker), cancel
            )
            if cancel.is_set():
                raise RuntimeError("fusion cancelled")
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
            self._finish("succeeded", result, None)
        except _ProcessTerminationTimeout as exc:
            preserve_staging = True
            self._finish("cancelled" if cancel.is_set() else "failed", {}, f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            self._finish("cancelled" if cancel.is_set() else "failed", {}, f"{type(exc).__name__}: {exc}")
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
        """Require the structured deep validator's full-frame pass.

        The real ``validate_dataset.py --json`` helper emits these markers, so
        a helper that only exits zero without proving the full frame pass cannot
        publish.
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
                suffix = f": {detail}" if detail else ""
                raise RuntimeError(
                    f"fusion helper exited with code {process.returncode}{suffix}"
                )
            return output or ""
        finally:
            with self._lock:
                self._process = None

    def _finish(self, status: str, result: Mapping[str, Any], error: str | None) -> None:
        with self._lock:
            self._snapshot = FusionSnapshot(
                status=status,
                operation_id=self._snapshot.operation_id,
                request=self._snapshot.request,
                output_path=self._snapshot.output_path,
                result=dict(result),
                error=error,
            )
            event = {"type": "dataset_fusion_finished", **self._snapshot.as_dict()}
        self.event_sink(event)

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

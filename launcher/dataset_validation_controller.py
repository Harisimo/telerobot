"""Tk-free, generation-safe dataset validation owner."""

from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .dataset_validation import (
    build_validation_details,
    extract_marked_text,
    format_deep_dataset_summary,
    format_quick_dataset_summary,
    summarize_dataset_validation,
)
from .policy_runtime import extract_dataset_task, extract_dataset_tasks


@dataclass(frozen=True)
class ValidationSnapshot:
    status: str = "idle"
    mode: str = ""
    dataset_path: str = ""
    progress: Mapping[str, Any] = field(default_factory=dict)
    summary: Mapping[str, Any] = field(default_factory=dict)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        summary = dict(self.summary)
        display = summary.get("display")
        if isinstance(display, str):
            summary["lines"] = display.splitlines()
        details = summary.get("details")
        if isinstance(details, str):
            summary["details_lines"] = details.splitlines()
        labels = {
            "running": "Dataset Status: Validating...",
            "succeeded": "Dataset Status: Valid",
            "failed": "Dataset Status: Invalid",
            "cancelled": "Dataset Status: Validation cancelled",
            "idle": "Dataset Status: Not selected",
        }
        summary.setdefault("status_text", labels.get(self.status, "Dataset Status: Unknown"))
        return {
            "status": self.status,
            "mode": self.mode,
            "dataset_id": self.dataset_path,
            "progress": dict(self.progress),
            "summary": summary,
            "error": self.error,
        }


class DatasetValidationController:
    """Own one quick/audit/deep operation without UI callbacks."""

    def __init__(
        self,
        *,
        event_sink: Callable[[Mapping[str, Any]], None],
        project_root: str | Path,
        wsl_venv_path: str | None = None,
        to_wsl_path: Callable[[str], str] | None = None,
        command_builder: Callable[[str, Path], list[str]] | None = None,
        process_factory: Callable[..., Any] = subprocess.Popen,
        thread_factory: Callable[..., Any] = threading.Thread,
        terminate_process: Callable[[Any], None] | None = None,
    ) -> None:
        self._event_sink = event_sink
        self._project_root = Path(project_root)
        if command_builder is None:
            if not wsl_venv_path or not callable(to_wsl_path):
                raise ValueError(
                    "wsl_venv_path and to_wsl_path are required without a command builder"
                )
            self._wsl_venv_path = wsl_venv_path
            self._to_wsl_path = to_wsl_path
            self._command_builder = self._build_wsl_command
        elif not callable(command_builder):
            raise TypeError("command_builder must be callable")
        else:
            self._wsl_venv_path = None
            self._to_wsl_path = None
            self._command_builder = command_builder
        self._process_factory = process_factory
        self._thread_factory = thread_factory
        self._terminate_process = terminate_process or self._kill
        self._lock = threading.RLock()
        self._generation = 0
        self._snapshot = ValidationSnapshot()
        self._last_summary: dict[str, Any] = {}
        self._last_dataset_path = ""
        self._process: Any = None
        self._cancel = threading.Event()

    @property
    def active(self) -> bool:
        return self.snapshot().status == "running"

    def snapshot(self) -> ValidationSnapshot:
        with self._lock:
            return self._snapshot

    def motion_audit(self) -> Mapping[str, Any]:
        """Return the validated motion report, or an empty mapping."""
        summary = self.snapshot().summary
        report = summary.get("motion_audit") if isinstance(summary, Mapping) else None
        return dict(report) if isinstance(report, Mapping) else {}

    def start_quick(self, dataset_path: str | Path) -> bool:
        return self._start("quick", dataset_path, self._run_quick)

    def start_deep(self, dataset_path: str | Path) -> bool:
        return self._start("deep", dataset_path, self._run_deep)

    def cancel_deep(self) -> bool:
        with self._lock:
            if self._snapshot.status != "running" or self._snapshot.mode != "deep":
                return False
            self._cancel.set()
            process = self._process
        if process is not None:
            self._terminate_process(process)
        return True

    def shutdown(self) -> None:
        with self._lock:
            self._cancel.set()
            process = self._process
            self._generation += 1
            self._process = None
            self._snapshot = ValidationSnapshot()
        if process is not None:
            self._terminate_process(process)

    def apply_event(self, event: Mapping[str, Any]) -> bool:
        if event.get("type") != "dataset_validation_finished":
            return False
        with self._lock:
            if int(event.get("generation", -1)) != self._generation:
                return False
            self._process = None
            self._snapshot = ValidationSnapshot(
                status=str(event.get("status", "failed")),
                mode=str(event.get("mode", "")),
                dataset_path=str(event.get("dataset_path", "")),
                progress=dict(event.get("progress", {})),
                summary=dict(event.get("summary", {})),
                error=event.get("error"),
            )
            self._last_summary = dict(event.get("summary", {}))
            self._last_dataset_path = str(event.get("dataset_path", ""))
        return True

    def _start(self, mode: str, dataset_path: str | Path, worker: Callable) -> bool:
        path = Path(dataset_path).resolve()
        if not path.is_dir():
            return False
        with self._lock:
            if self._snapshot.status == "running":
                return False
            self._generation += 1
            generation = self._generation
            self._cancel = threading.Event()
            self._snapshot = ValidationSnapshot(
                status="running", mode=mode, dataset_path=str(path)
            )
        thread = self._thread_factory(
            target=worker, args=(generation, path, self._cancel), daemon=True
        )
        thread.start()
        return True

    def _run_quick(self, generation: int, path: Path, cancel: threading.Event) -> None:
        try:
            info = json.loads((path / "meta" / "info.json").read_text(encoding="utf-8"))
            summary = self._quick_summary(info, path)
            if not summary["passed"] or cancel.is_set():
                self._finish(generation, "quick", path, summary, cancelled=cancel.is_set())
                return
            # A dataset is not declared valid until the motion audit completes.
            audit = self._run_json_process(
                generation,
                self._command_builder("quick", path),
                "__MOTION_AUDIT_JSON_START__",
                "__MOTION_AUDIT_JSON_END__",
                300,
                cancel,
            )
            combined = dict(summary)
            combined["motion_audit"] = audit
            runtime_tasks = audit.get("tasks") if isinstance(audit, Mapping) else None
            if isinstance(runtime_tasks, list) and runtime_tasks:
                combined["tasks"] = list(runtime_tasks)
                combined["tasks_present"] = True
                combined["task_instruction"] = runtime_tasks[0] if len(runtime_tasks) == 1 else None
            if isinstance(audit, Mapping) and audit.get("task_associations_valid") is False:
                combined["task_associations_valid"] = False
            combined["passed"] = bool(
                summary["passed"]
                and audit.get("finite_failures", 0) == 0
                and combined.get("task_associations_valid", True)
            )
            # Keep the compact quick result in the summary and retain the
            # complete evidence for the optional details panel.
            combined["details"] = summarize_dataset_validation(combined, audit)
            combined["details_model"] = build_validation_details(combined, audit)
            combined["display"] = format_quick_dataset_summary(combined)
            self._finish(generation, "quick", path, combined, cancelled=cancel.is_set())
        except Exception as exc:
            self._finish(
                generation, "quick", path, {}, cancelled=cancel.is_set(),
                error=f"{type(exc).__name__}: {exc}",
            )

    def _run_deep(self, generation: int, path: Path, cancel: threading.Event) -> None:
        try:
            # Reuse the already-computed read-only motion audit when the user
            # runs deep validation after quick validation.  This keeps the
            # unified details report complete without a second Parquet pass.
            with self._lock:
                prior_summary = dict(self._last_summary) if self._last_dataset_path == str(path) else {}
            report = self._run_json_process(
                generation,
                self._command_builder("deep", path),
                "__VALIDATION_JSON_START__",
                "__VALIDATION_JSON_END__",
                1800,
                cancel,
            )
            report = dict(report)
            dataset_info = report.get("dataset_info")
            if isinstance(dataset_info, Mapping):
                tasks = dataset_info.get("tasks")
                if isinstance(tasks, list):
                    report["tasks"] = list(tasks)
                    report["tasks_present"] = bool(tasks)
                    report["task_instruction"] = tasks[0] if len(tasks) == 1 else None
                if "task_associations_valid" in dataset_info:
                    report["task_associations_valid"] = bool(dataset_info["task_associations_valid"])
            prior_audit = prior_summary.get("motion_audit")
            if isinstance(prior_audit, Mapping):
                report.setdefault("inference_start_pose", prior_audit.get("inference_start_pose"))
            try:
                manifest = json.loads((path / "meta" / "telerobot_fusion.json").read_text(encoding="utf-8"))
                if isinstance(manifest, Mapping) and manifest.get("type") == "telerobot_dataset_fusion":
                    report["fusion"] = dict(manifest)
            except (OSError, ValueError, json.JSONDecodeError):
                pass
            # Deep validation supplies the same unified details model.  The
            # browser opens it automatically when this operation completes.
            report["details"] = format_deep_dataset_summary(report)
            report["details_model"] = build_validation_details(report)
            report["display"] = format_quick_dataset_summary({
                "episodes_total": (dataset_info or {}).get("num_episodes", "?") if isinstance(dataset_info, Mapping) else "?",
                "cameras": [
                    {"key": key.removeprefix("observation.images.")}
                    for key in ((dataset_info or {}).get("features", {}) if isinstance(dataset_info, Mapping) else {})
                    if key.startswith("observation.images.")
                ],
                "passed": report.get("passed"),
            })
            self._finish(generation, "deep", path, report, cancelled=cancel.is_set())
        except Exception as exc:
            self._finish(
                generation, "deep", path, {}, cancelled=cancel.is_set(),
                error=f"{type(exc).__name__}: {exc}",
            )

    def _run_json_process(
        self, generation: int, argv: list[str], start: str, end: str,
        timeout: float, cancel: threading.Event,
    ) -> Mapping[str, Any]:
        process = self._process_factory(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        with self._lock:
            if generation != self._generation:
                self._terminate_process(process)
                raise RuntimeError("stale validation operation")
            self._process = process
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._terminate_process(process)
            raise RuntimeError("validation timed out")
        if cancel.is_set():
            raise RuntimeError("validation cancelled")
        if process.returncode != 0:
            raise RuntimeError(f"validator exited with code {process.returncode}")
        payload = extract_marked_text(output or "", start, end)
        if not payload:
            raise RuntimeError("validator did not return a JSON report")
        result = json.loads(payload)
        if not isinstance(result, Mapping):
            raise RuntimeError("validator returned an invalid report")
        return result

    def _finish(
        self, generation: int, mode: str, path: Path, summary: Mapping[str, Any],
        *, cancelled: bool = False, error: str | None = None,
    ) -> None:
        if cancelled or (error and "cancelled" in error):
            status = "cancelled"
        elif error:
            status = "failed"
        else:
            status = "succeeded" if summary.get("passed") else "failed"
        self._event_sink({
            "type": "dataset_validation_finished",
            "generation": generation,
            "status": status,
            "mode": mode,
            "dataset_path": str(path),
            "progress": {},
            "summary": dict(summary),
            "error": error,
        })

    @staticmethod
    def _quick_summary(info: Mapping[str, Any], path: Path) -> dict[str, Any]:
        features = info.get("features", {}) if isinstance(info.get("features", {}), Mapping) else {}
        action_shape = features.get("action", {}).get("shape", [])
        state_shape = features.get("observation.state", {}).get("shape", [])
        action_dim = action_shape[0] if action_shape else None
        state_dim = state_shape[0] if state_shape else None
        cameras = [{"key": key.removeprefix("observation.images.")} for key in features if key.startswith("observation.images.")]
        issues = []
        for field_name in ("total_episodes", "total_frames", "fps"):
            if info.get(field_name) is None:
                issues.append(f"missing {field_name}")
        if action_dim != 6:
            issues.append(f"action dim is {action_dim}, expected 6")
        if state_dim != 6:
            issues.append(f"state dim is {state_dim}, expected 6")
        if len(cameras) < 2:
            issues.append(f"only {len(cameras)} camera(s), expected at least 2")
        data_exists = (path / "data").is_dir()
        if not data_exists:
            issues.append("data/ folder missing")
        summary = {
            "passed": not issues, "mode": "quick",
            "episodes_total": info.get("total_episodes", 0),
            "total_frames": info.get("total_frames", 0), "fps": info.get("fps", 0),
            "action_dim": action_dim or 0, "state_dim": state_dim or 0,
            "cameras": cameras, "data_folder": data_exists, "issues": issues,
            "task_instruction": extract_dataset_task(info, path),
            "tasks": list(extract_dataset_tasks(info, path)),
            "tasks_present": bool(extract_dataset_tasks(info, path)),
        }
        manifest_path = path / "meta" / "telerobot_fusion.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, Mapping) and manifest.get("type") == "telerobot_dataset_fusion":
                summary["fusion"] = dict(manifest)
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        summary["display"] = format_quick_dataset_summary(summary)
        return summary

    def _build_wsl_command(self, mode: str, path: Path) -> list[str]:
        script_name = (
            "audit_dataset_motion.py" if mode == "quick" else "validate_dataset.py"
        )
        assert self._wsl_venv_path is not None and self._to_wsl_path is not None
        return [
            "wsl.exe",
            f"{self._wsl_venv_path}/bin/python",
            self._to_wsl_path(str(self._project_root / "scripts" / script_name)),
            self._to_wsl_path(str(path)),
            "--json",
        ]

    @staticmethod
    def _kill(process: Any) -> None:
        try:
            if process.poll() is None:
                process.kill()
        except Exception:
            pass

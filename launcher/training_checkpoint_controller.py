"""Tk-free owner for training processes and checkpoint selection.

The controller deliberately knows nothing about browser or desktop widgets.  Its
owner applies the small events it emits and renders :meth:`snapshot` however it
wants.  All WSL/process operations are injected so the state machine is safe to
exercise without hardware or WSL.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from .training_configuration import (
    TRAINING_BATCH_SIZES,
    TRAINING_PRESETS,
    build_lerobot_training_arguments,
    get_policy_spec,
    resolve_training_configuration,
)
from .policy_runtime import extract_dataset_tasks
from .training_runtime import build_training_wsl_command, parse_training_progress_line
from .training_runs import (
    load_training_run_links,
    normalize_checkpoint_path,
    training_runs_for_dataset,
)


@dataclass(frozen=True)
class OperationResult:
    accepted: bool
    reason_code: str | None = None
    checkpoint_path: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class TrainingCheckpointSnapshot:
    status: str = "idle"
    run_id: str | None = None
    policy_type: str = "act"
    batch_size: str = str(get_policy_spec("act").default_batch_size)
    preset: str = get_policy_spec("act").default_preset
    checkpoint_interval: int = 5_000
    custom_steps: int | None = None
    resume: bool = False
    output_name: str = "telerobot_training_run"
    output_dir: str | None = None
    step: int = 0
    total: int = 0
    loss: float | None = None
    steps_per_second: str | None = None
    stop_requested: bool = False
    message: str = "Training: idle"
    checkpoint_path: str = ""
    checkpoint_valid: bool = False
    checkpoint_policy_type: str = ""
    checkpoint_details: str = "Checkpoint Status: Not selected"
    environment_available: bool | None = None
    environment_message: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "training": {
                "status": self.status,
                "run_id": self.run_id,
                "policy_type": self.policy_type,
                "progress": {
                    "step": self.step,
                    "total": self.total,
                    "loss": self.loss,
                    "steps_per_second": self.steps_per_second,
                    "message": self.message,
                },
                "output_id": self.output_dir,
                "stop_requested": self.stop_requested,
                "environment": {
                    "available": self.environment_available,
                    "message": self.environment_message,
                },
            },
            "checkpoint": {
                "status": "valid" if self.checkpoint_valid else "invalid",
                "selection": self.checkpoint_path or None,
                "policy_type": self.checkpoint_policy_type or None,
                "details": self.checkpoint_details,
            },
            "checkpoint_interval": self.checkpoint_interval,
            "custom_steps": self.custom_steps,
        }


class TrainingCheckpointController:
    """Own a single cancellable LeRobot training operation and checkpoints."""

    def __init__(
        self,
        *,
        event_sink: Callable[[Mapping[str, Any]], None],
        project_wsl: str,
        venv_path: str,
        output_root: str,
        to_wsl_path: Callable[[str], str],
        registry_path: str | Path,
        training_command_builder: Callable[
            [str, str, list[str], str, str], list[str]
        ] = build_training_wsl_command,
        process_factory: Callable[..., Any] = subprocess.Popen,
        thread_factory: Callable[..., Any] = threading.Thread,
        checkpoint_file_exists: Callable[[str], bool] | None = None,
        read_json: Callable[[str], Mapping[str, Any]] | None = None,
        resume_inspector: Callable[[str, bool], Mapping[str, Any]] | None = None,
        output_exists: Callable[[str], bool] | None = None,
        checkpoint_resolver: Callable[[str, int], str | None] | None = None,
        terminate_process: Callable[[Any], None] | None = None,
        output_opener: Callable[[str], bool] | None = None,
        timestamp: Callable[[], str] | None = None,
        environment_checker: Callable[[str], Mapping[str, Any]] | None = None,
        environment_resolver: Callable[[str], Mapping[str, Any]] | None = None,
    ) -> None:
        self._event_sink = event_sink
        self._project_wsl = project_wsl.rstrip("/")
        self._venv_path = venv_path.rstrip("/")
        self._output_root = output_root.rstrip("/")
        self._to_wsl_path = to_wsl_path
        self._registry_path = Path(registry_path)
        if not callable(training_command_builder):
            raise TypeError("training_command_builder must be callable")
        self._training_command_builder = training_command_builder
        self._process_factory = process_factory
        self._thread_factory = thread_factory
        self._checkpoint_file_exists = checkpoint_file_exists or (lambda _path: False)
        self._read_json = read_json or self._missing_json
        self._resume_inspector = resume_inspector
        self._output_exists = output_exists or (lambda _path: False)
        # A concrete checkpoint must be verified by the platform adapter.  Never
        # claim that the conventional path exists merely because training exited.
        self._checkpoint_resolver = checkpoint_resolver or (lambda _output, _step: None)
        self._terminate_process = terminate_process or self._kill
        self._output_opener = output_opener or (lambda _path: False)
        self._timestamp = timestamp or (lambda: time.strftime("%Y%m%d_%H%M%S"))
        self._environment_checker = environment_checker
        self._environment_resolver = environment_resolver
        self._lock = threading.RLock()
        self._generation = 0
        self._process: Any = None
        self._snapshot = TrainingCheckpointSnapshot()

    @property
    def active(self) -> bool:
        return self.snapshot().status in {"starting", "running", "stopping"}

    def snapshot(self) -> TrainingCheckpointSnapshot:
        with self._lock:
            return self._snapshot

    def refresh_environment(self) -> None:
        """Refresh the selected policy's local prerequisites without loading weights."""
        if self._environment_checker is None and self._environment_resolver is None:
            return
        policy = self.snapshot().policy_type
        try:
            environment = self._resolve_environment(policy)
            available = bool(environment.get("available"))
            message = str(environment.get("message") or "")
        except Exception as exc:
            available = False
            message = f"Policy environment check failed: {type(exc).__name__}: {exc}"
        with self._lock:
            self._snapshot = replace(
                self._snapshot,
                environment_available=available,
                environment_message=message,
            )

    def configure(self, payload: Mapping[str, Any]) -> OperationResult:
        expected = {"policy", "batch_size", "preset", "resume", "output_name"}
        if "custom_steps" in payload:
            expected.add("custom_steps")
        if "checkpoint_interval" in payload:
            expected = expected | {"checkpoint_interval"}
        checkpoint_interval = payload.get("checkpoint_interval", 5_000)
        output_name = str(payload.get("output_name", "")).strip()
        try:
            policy_spec = get_policy_spec(str(payload.get("policy", "")))
        except (TypeError, ValueError):
            policy_spec = None
        if (
            set(payload) != expected
            or policy_spec is None
            or str(payload.get("batch_size")) not in TRAINING_BATCH_SIZES
            or (payload.get("preset") != "Custom" and payload.get("preset") not in TRAINING_PRESETS)
            or ("custom_steps" in payload and (payload.get("custom_steps") is not None and (type(payload["custom_steps"]) is not int or payload["custom_steps"] < 1)))
            or (payload.get("preset") == "Custom" and (type(payload.get("custom_steps")) is not int or payload["custom_steps"] < 1))
            or not isinstance(payload.get("resume"), bool)
            or type(checkpoint_interval) is not int
            or not 1 <= checkpoint_interval <= 10_000_000
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", output_name)
        ):
            return OperationResult(False, "invalid_training_config")
        with self._lock:
            if self.active:
                return OperationResult(False, "training_active")
            policy_changed = policy_spec.type != self._snapshot.policy_type
            configured_preset = policy_spec.default_preset if policy_changed else str(payload["preset"])
            configured_batch = str(policy_spec.default_batch_size) if policy_changed else str(payload["batch_size"])
            environment_available = self._snapshot.environment_available
            environment_message = self._snapshot.environment_message
            if self._environment_checker is not None or self._environment_resolver is not None:
                try:
                    environment = self._resolve_environment(policy_spec.type)
                    environment_available = bool(environment.get("available"))
                    environment_message = str(environment.get("message") or "")
                except Exception as exc:
                    environment_available = False
                    environment_message = (
                        f"Policy environment check failed: {type(exc).__name__}: {exc}"
                    )
            self._snapshot = replace(
                self._snapshot,
                policy_type=policy_spec.type, batch_size=configured_batch,
                preset=configured_preset, resume=bool(payload["resume"]),
                checkpoint_interval=int(checkpoint_interval),
                custom_steps=payload.get("custom_steps") if payload.get("preset") == "Custom" else None,
                output_name=output_name,
                environment_available=environment_available,
                environment_message=environment_message,
            )
        return OperationResult(True)

    def select_checkpoint_path(self, requested: str) -> OperationResult:
        path = self._normalise_checkpoint(requested)
        if not path:
            self._set_checkpoint("", False, "Checkpoint Status: Not selected")
            return OperationResult(False, "checkpoint_not_valid")
        valid, details, policy_type = self._inspect_checkpoint_report(path)
        self._set_checkpoint(path, valid, details, policy_type)
        return OperationResult(valid, None if valid else "checkpoint_not_valid", path)

    def select_trained_run(self, label: str, dataset_path: str) -> OperationResult:
        choices = self.trained_run_choices(dataset_path)
        checkpoint = choices.get(label)
        if not checkpoint:
            return OperationResult(False, "unknown_trained_run")
        return self.select_checkpoint_path(checkpoint)

    def clear_checkpoint_selection(self) -> None:
        """Drop a checkpoint when the dataset context changes."""
        with self._lock:
            self._snapshot = replace(
                self._snapshot,
                checkpoint_path="",
                checkpoint_valid=False,
                checkpoint_policy_type="",
                checkpoint_details="Checkpoint Status: Not selected",
                resume=False,
            )

    def resume_available(self, dataset_path: str) -> bool:
        """Whether a registered trained checkpoint belongs to this dataset."""
        choices = self.trained_run_choices(dataset_path)
        selected = normalize_checkpoint_path(self.snapshot().checkpoint_path)
        return bool(self.snapshot().checkpoint_valid) and bool(choices) and bool(selected) and selected in {
            normalize_checkpoint_path(path) for path in choices.values()
        }

    def trained_run_choices(self, dataset_path: str) -> dict[str, str]:
        choices: dict[str, str] = {}
        for label, checkpoint, _step in training_runs_for_dataset(
            load_training_run_links(self._registry_path), dataset_path
        ):
            unique = label
            suffix = 2
            while unique in choices:
                unique = f"{label} ({suffix})"
                suffix += 1
            choices[unique] = checkpoint
        return choices

    def start(
        self, *, dataset_path: str, dataset_valid: bool,
        confirm_batch_change: bool = False, dataset_task: str | None = None,
        tasks_present: bool = False,
    ) -> OperationResult:
        if self.active:
            return OperationResult(False, "training_active")
        if not dataset_valid:
            return OperationResult(False, "dataset_not_valid")
        dataset_wsl = self._to_wsl_path(dataset_path.strip()) if dataset_path else ""
        if not dataset_wsl:
            return OperationResult(False, "dataset_not_selected")
        snapshot = self.snapshot()
        try:
            policy, steps, batch_size = resolve_training_configuration(
                snapshot.policy_type, snapshot.preset, snapshot.batch_size, snapshot.custom_steps
            )
            spec = get_policy_spec(policy)
            if spec.requires_task and not tasks_present and not extract_dataset_tasks(
                {"task": dataset_task} if dataset_task else {}, dataset_path
            ):
                raise ValueError("vla_task_required")
            if self._environment_checker is not None or self._environment_resolver is not None:
                try:
                    environment = self._resolve_environment(policy)
                except Exception as exc:
                    return OperationResult(
                        False, "policy_environment_unavailable",
                        message=f"Policy environment check failed: {type(exc).__name__}: {exc}",
                    )
                if not environment.get("available"):
                    with self._lock:
                        self._snapshot = replace(
                            self._snapshot,
                            environment_available=False,
                            environment_message=str(environment.get("message") or "Policy environment is unavailable"),
                        )
                    return OperationResult(
                        False, "policy_environment_unavailable",
                        message=str(environment.get("message") or "Policy environment is unavailable"),
                    )
            resume_step, resume_config = self._prepare_resume(
                snapshot, dataset_wsl, policy, steps, batch_size, confirm_batch_change,
                dataset_path,
            )
        except ValueError as exc:
            return OperationResult(False, str(exc))
        output_name = snapshot.output_name
        output_dir = f"{self._output_root}/train/{output_name}"
        if self._output_exists(output_dir):
            output_name = f"{output_name}_{self._timestamp()}"
            output_dir = f"{self._output_root}/train/{output_name}"
        run_id = uuid.uuid4().hex
        with self._lock:
            if self.active:
                return OperationResult(False, "training_active")
            self._generation += 1
            generation = self._generation
            self._snapshot = replace(
                snapshot, status="starting", run_id=run_id, policy_type=policy,
                output_name=output_name, output_dir=output_dir, step=resume_step,
                total=steps, loss=None, steps_per_second=None, stop_requested=False,
                message=f"Preparing training — {resume_step} / {steps} — Loss: waiting...",
            )
        command = self._build_command(
            policy, dataset_wsl, output_dir, batch_size, steps, resume_config,
            output_name, dataset_task=dataset_task,
            tasks_present=tasks_present,
            environment_path=str(environment.get("python_environment") or self._venv_path)
            if (self._environment_checker is not None or self._environment_resolver is not None)
            else self._venv_path,
        )
        thread = self._thread_factory(
            target=self._run, args=(generation, run_id, command, dataset_path), daemon=True
        )
        thread.start()
        return OperationResult(True)

    def stop(self) -> OperationResult:
        with self._lock:
            if not self.active:
                return OperationResult(False, "training_not_running")
            process = self._process
            self._snapshot = replace(self._snapshot, status="stopping", stop_requested=True)
        if process is not None:
            self._terminate_process(process)
        return OperationResult(True)

    def open_output(self) -> OperationResult:
        output_dir = self.snapshot().output_dir
        if not output_dir:
            return OperationResult(False, "training_output_not_available")
        opened = bool(self._output_opener(output_dir))
        return OperationResult(opened, None if opened else "output_open_failed")

    def shutdown(self) -> None:
        with self._lock:
            self._generation += 1
            process = self._process
            self._process = None
            self._snapshot = replace(self._snapshot, status="idle", run_id=None, stop_requested=True)
        if process is not None:
            self._terminate_process(process)

    def apply_event(self, event: Mapping[str, Any]) -> bool:
        if event.get("type") not in {"training_progress", "training_finished"}:
            return False
        with self._lock:
            if event.get("generation") != self._generation:
                return False
            if event["type"] == "training_progress":
                self._snapshot = replace(
                    self._snapshot, status="running", step=int(event["step"]),
                    total=int(event["total"]), loss=event.get("loss"),
                    steps_per_second=event.get("steps_per_second"),
                    message=str(event.get("message", self._snapshot.message)),
                )
                return True
            self._process = None
            checkpoint = str(event.get("checkpoint_path") or "")
            checkpoint_valid, checkpoint_details, checkpoint_policy_type = (
                self._inspect_checkpoint_report(checkpoint)
                if checkpoint else (
                    self._snapshot.checkpoint_valid,
                    self._snapshot.checkpoint_details,
                    self._snapshot.checkpoint_policy_type,
                )
            )
            self._snapshot = replace(
                self._snapshot, status=str(event["status"]), run_id=None,
                step=int(event["step"]), total=int(event["total"]),
                loss=event.get("loss"), message=str(event["message"]),
                checkpoint_path=checkpoint or self._snapshot.checkpoint_path,
                checkpoint_valid=checkpoint_valid,
                checkpoint_policy_type=checkpoint_policy_type,
                checkpoint_details=checkpoint_details,
            )
        return True

    def inspect_checkpoint(self, path: str) -> tuple[bool, str]:
        valid, details, _policy_type = self._inspect_checkpoint_report(path)
        return valid, details

    def _inspect_checkpoint_report(self, path: str) -> tuple[bool, str, str]:
        config_path = f"{path}/pretrained_model/config.json"
        model_path = f"{path}/pretrained_model/model.safetensors"
        if not self._checkpoint_file_exists(config_path):
            return False, "Checkpoint Status: Not a valid checkpoint", ""
        if not self._checkpoint_file_exists(model_path):
            return False, "Checkpoint Status: Missing model.safetensors", ""
        try:
            config = self._read_json(config_path)
        except Exception:
            return False, "Checkpoint Status: Failed to read config.json", ""
        name = path.rsplit("/", 1)[-1]
        step: Any = int(name) if name.isdigit() else "?"
        try:
            step = self._read_json(f"{path}/training_state/training_step.json").get("step", step)
        except Exception:
            pass
        policy = config.get("type") or config.get("policy", {}).get("type") or "?"
        try:
            policy_spec = get_policy_spec(str(policy))
        except ValueError:
            return False, f"Checkpoint Status: Unsupported policy type: {policy}", ""
        input_features = config.get("input_features", {})
        output_features = config.get("output_features", {})
        action_shape = output_features.get("action", {}).get("shape", [])
        state_shape = input_features.get("observation.state", {}).get("shape", [])
        cameras = [key.removeprefix("observation.images.") for key in input_features if key.startswith("observation.images.")]
        return True, "\n".join((
            f"Checkpoint: {name}", f"Policy: {policy}", f"Step: {step}",
            f"Action dim: {action_shape[0] if action_shape else '?'}",
            f"State dim: {state_shape[0] if state_shape else '?'}",
            f"Cameras: {', '.join(cameras) if cameras else '?'}", "Status: Valid",
            f"Rollout: {'available' if policy_spec.rollout_supported else 'gated for this policy'}",
        )), policy_spec.type

    def remember_training_run(self, checkpoint_path: str, dataset_path: str, **metadata: Any) -> None:
        key = normalize_checkpoint_path(checkpoint_path)
        if not key or not dataset_path:
            return
        links = load_training_run_links(self._registry_path)
        links[key] = {"dataset_path": str(dataset_path), **metadata}
        self._registry_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._registry_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(links, indent=2, sort_keys=True), encoding="utf-8")
        temporary.replace(self._registry_path)

    def _prepare_resume(self, snapshot, dataset_wsl, policy, steps, batch_size, confirmed, dataset_path):
        if not snapshot.resume:
            return 0, None
        checkpoint = snapshot.checkpoint_path
        if not checkpoint:
            raise ValueError("resume_checkpoint_missing")
        # Registry association is the backend authority for dataset-scoped
        # resume.  Never trust a stale or forged client checkbox/selection.
        choices = self.trained_run_choices(dataset_path)
        if normalize_checkpoint_path(checkpoint) not in {
            normalize_checkpoint_path(path) for path in choices.values()
        }:
            raise ValueError("resume_checkpoint_not_available_for_dataset")
        if self._resume_inspector is None:
            raise ValueError("resume_unavailable")
        report = self._resume_inspector(checkpoint, False)
        resume_step = int(report["step"])
        if str(report["policy_type"]).lower() != policy:
            raise ValueError("resume_policy_mismatch")
        if str(report["dataset_root"]).rstrip("/") != dataset_wsl.rstrip("/"):
            raise ValueError("resume_dataset_mismatch")
        if steps <= resume_step:
            raise ValueError("resume_step_not_below_preset")
        if int(report["batch_size"]) != batch_size and not confirmed:
            raise ValueError("resume_batch_change_not_confirmed")
        prepared = self._resume_inspector(checkpoint, True)
        return resume_step, str(prepared["resume_config_path"])

    def _build_command(
        self, policy, dataset, output_dir, batch_size, steps, resume_config,
        output_name, *, dataset_task=None, tasks_present=False, environment_path=None,
    ):
        args = build_lerobot_training_arguments(
            policy, dataset, output_dir, batch_size, steps,
            resume_config_path=resume_config, task_instruction=dataset_task,
            tasks_present=tasks_present,
            checkpoint_interval=self.snapshot().checkpoint_interval,
        )
        log_dir = f"{self._output_root}/train/logs"
        return self._training_command_builder(
            self._project_wsl, f"{(environment_path or self._venv_path).rstrip('/')}/bin/lerobot-train", args,
            log_dir, f"{log_dir}/{output_name}.log",
        )

    def _resolve_environment(self, policy: str) -> Mapping[str, Any]:
        if self._environment_resolver is not None:
            return self._environment_resolver(policy)
        if self._environment_checker is not None:
            return self._environment_checker(policy)
        return {"available": True, "python_environment": self._venv_path}

    def _run(self, generation: int, run_id: str, command: list[str], dataset_path: str) -> None:
        process = None
        tail: list[str] = []
        initial = self.snapshot()
        step, total, loss, sps = initial.step, initial.total, initial.loss, initial.steps_per_second
        try:
            process = self._process_factory(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding="utf-8", errors="replace", bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            with self._lock:
                if generation != self._generation or self._snapshot.stop_requested:
                    self._terminate_process(process)
                    return
                self._process = process
            for raw in iter(process.stdout.readline, ""):
                for line in raw.replace("\r", "\n").splitlines():
                    if line.strip():
                        tail.append(line.strip())
                        del tail[:-30]
                        step, total, loss, sps = self._progress(
                            generation, line, step, total, loss, sps
                        )
            process.wait()
            stopped = self.snapshot().stop_requested
            snapshot = self.snapshot()
            success = process.returncode == 0 and step >= total > 0 and not stopped
            checkpoint = self._checkpoint_resolver(snapshot.output_dir or "", step) if success else None
            if checkpoint:
                self.remember_training_run(checkpoint, dataset_path, policy=snapshot.policy_type, step=step, output_dir=snapshot.output_dir)
            message = (
                f"Training completed {step} / {total}"
                if success else f"Training stopped — {step} / {total}"
                if stopped else self._failure_message(step, total, tail)
            )
            self._event_sink({"type": "training_finished", "generation": generation, "run_id": run_id,
                              "status": "succeeded" if success else "stopped" if stopped else "failed",
                              "step": step, "total": total, "loss": loss,
                              "message": message, "checkpoint_path": checkpoint, "tail": tail})
        except Exception as exc:
            snapshot = self.snapshot()
            self._event_sink({"type": "training_finished", "generation": generation, "run_id": run_id,
                              "status": "failed", "step": snapshot.step, "total": snapshot.total,
                              "loss": snapshot.loss, "message": f"Training failed — {type(exc).__name__}: {exc}",
                              "checkpoint_path": None, "tail": tail})

    @staticmethod
    def _failure_message(step: int, total: int, tail: list[str]) -> str:
        """Turn common dependency/Hub/GPU failures into actionable UI text."""
        text = "\n".join(tail).lower()
        if "out of memory" in text or "cuda out of memory" in text:
            detail = "GPU memory is insufficient; reduce batch size or use a smaller policy."
        elif "huggingface" in text or "401" in text or "403" in text or "download" in text:
            detail = "Hugging Face access or pretrained model download failed; check network/authentication."
        elif "modulenotfounderror" in text or "no module named" in text:
            detail = "A policy dependency is missing; run the matching locked environment setup."
        else:
            detail = "See the Activity Log for the training process details."
        return f"Training failed/incomplete — {step} / {total}. {detail}"

    def _progress(self, generation: int, line: str, step: int, total: int,
                  loss: float | None, sps: str | None) -> tuple[int, int, float | None, str | None]:
        step, total, loss, sps, messages = parse_training_progress_line(
            line, step, total, loss, sps
        )
        if messages:
            self._event_sink({"type": "training_progress", "generation": generation,
                              "step": step, "total": total, "loss": loss,
                              "steps_per_second": sps, "message": messages[-1]})
        return step, total, loss, sps

    def _set_checkpoint(
        self, path: str, valid: bool, details: str, policy_type: str = ""
    ) -> None:
        with self._lock:
            self._snapshot = replace(
                self._snapshot, checkpoint_path=path, checkpoint_valid=valid,
                checkpoint_policy_type=policy_type if valid else "",
                checkpoint_details=details,
            )

    def _normalise_checkpoint(self, requested: str) -> str:
        path = self._to_wsl_path(str(requested).strip()).replace("\\", "/").rstrip("/")
        return path.rsplit("/", 1)[0] if path.endswith("/pretrained_model") else path

    @staticmethod
    def _missing_json(path: str) -> Mapping[str, Any]:
        raise FileNotFoundError(path)

    @staticmethod
    def _kill(process: Any) -> None:
        try:
            if process.poll() is None:
                process.kill()
        except Exception:
            pass

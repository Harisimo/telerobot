"""Concrete, Tk-free transport for deliberate policy and pose operations.

``PolicyPoseController`` owns the safety decisions.  This module owns the
short-lived Windows/WSL helper processes that carry out an already-approved
decision.  It never reads widgets and never starts the teleoperation backend;
the only authority it receives is the current in-memory action secret from the
``WindowsBackendProcess`` that owns that backend session.

Workers report plain completion events.  The supervisor must feed those events
back to the controller on its owner thread, where the controller checks the
captured readiness context again.  Consequently, an old helper cannot make a
new server or a newly selected dataset appear pose-verified.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .path_utils import to_wsl_path as _to_wsl_path
from .policy_pose_controller import PolicyPoseReadiness
from .policy_runtime import (
    build_dataset_pose_helper_argv,
    is_policy_rollout_progress_line,
    parse_dataset_pose_output,
)
from .process_runtime import taskkill_argv, wsl_termination_argv


JOINT_COUNT = 6
_RESET_START = "__RESET_JSON_START__"
_RESET_END = "__RESET_JSON_END__"


@dataclass(frozen=True)
class PolicyPoseTransportSnapshot:
    """Non-secret view of the one helper process currently owned."""

    operation: str = "idle"
    generation: int = 0
    error: str | None = None

    @property
    def active(self) -> bool:
        return self.operation != "idle"


def dataset_pose_digest(dataset_path: str, target: Sequence[float]) -> str:
    """Return the backend's stable binding for one validated dataset pose."""
    values = _finite_joint_values(target)
    if not isinstance(dataset_path, str) or not dataset_path.strip():
        raise ValueError("dataset path is unavailable")
    payload = {
        "dataset": dataset_path,
        "joint_order": [
            "shoulder_pan.pos", "shoulder_lift.pos", "elbow_flex.pos",
            "wrist_flex.pos", "wrist_roll.pos", "gripper.pos",
        ],
        "target": values,
    }
    canonical = json.dumps(
        payload, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def signed_action_request(
    secret: str,
    request_type: str,
    *,
    prepared_state: Sequence[float],
    target_state: Sequence[float],
    request_id: str,
    issued_at: float,
    dataset_digest_value: str | None = None,
) -> dict[str, Any]:
    """Build the exact canonical HMAC envelope accepted by the backend."""
    if not isinstance(secret, str) or len(secret) < 32:
        raise ValueError("backend action authorization is unavailable")
    if request_type not in {"execute_dataset_pose", "execute_reset"}:
        raise ValueError("unsupported action request")
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request id is invalid")
    if not isinstance(issued_at, (int, float)) or not math.isfinite(float(issued_at)):
        raise ValueError("issued time is invalid")
    payload: dict[str, Any] = {
        "issued_at": float(issued_at),
        "prepared_state": _finite_joint_values(prepared_state),
        "request_id": request_id,
        "target_state": _finite_joint_values(target_state),
    }
    if request_type == "execute_dataset_pose":
        if not isinstance(dataset_digest_value, str) or len(dataset_digest_value) != 64:
            raise ValueError("dataset digest is invalid")
        payload["dataset_digest"] = dataset_digest_value
    canonical = json.dumps(
        payload, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return {"type": request_type, **payload, "signature": signature}


class PolicyPoseTransport:
    """Launch, track, and terminate signed policy/pose helper processes.

    ``dataset_pose_target`` and the checkpoint/camera providers are deliberately
    injected.  They let the composition root use its already-validated data and
    make all transport behaviour unit-testable without a robot, WSL, or Tk.

    Event protocol:

    * ``policy_pose_finished``: ``operation`` is ``dataset_pose``, ``reset``,
      or ``policy``; it includes the original ``readiness`` and a current
      ``generation``.  The supervisor should call the matching
      ``PolicyPoseController.complete_*`` method with that readiness value.
    * ``policy_pose_progress``: optional non-authoritative rollout text.
    """

    def __init__(
        self,
        *,
        project_root: str | Path,
        wsl_venv_path: str,
        backend_process: object,
        event_sink: Callable[[Mapping[str, Any]], None],
        checkpoint_path: Callable[[], str],
        dataset_pose_target: Callable[[], Sequence[float]],
        policy_camera_map: Callable[[], Mapping[str, str] | None],
        dataset_fps: Callable[[], float | int] | None = None,
        path_to_wsl: Callable[[str], str] = _to_wsl_path,
        process_factory: Callable[..., Any] = subprocess.Popen,
        thread_factory: Callable[..., Any] = threading.Thread,
        command_runner: Callable[[list[str], float], Any] | None = None,
        command_prefix: Sequence[str] = ("wsl.exe",),
        terminate_process: Callable[[Any], None] | None = None,
        clock: Callable[[], float] = time.time,
        request_id_factory: Callable[[], str] = lambda: secrets.token_hex(16),
        environment_resolver: Callable[[str], Mapping[str, Any]] | None = None,
    ) -> None:
        callbacks = (
            event_sink, checkpoint_path, dataset_pose_target, policy_camera_map,
            path_to_wsl, process_factory, thread_factory, clock, request_id_factory,
        )
        if not all(callable(callback) for callback in callbacks):
            raise TypeError("policy transport dependencies must be callable")
        if not isinstance(wsl_venv_path, str) or not wsl_venv_path.strip():
            raise ValueError("wsl_venv_path must be non-empty")
        if not isinstance(command_prefix, Sequence) or isinstance(
            command_prefix, (str, bytes)
        ) or not all(isinstance(item, str) and item for item in command_prefix):
            raise ValueError("command_prefix must contain executable arguments")
        if terminate_process is not None and not callable(terminate_process):
            raise TypeError("terminate_process must be callable")
        self._project_root = Path(project_root).resolve()
        self._venv = wsl_venv_path.rstrip("/")
        self._backend_process = backend_process
        self._event_sink = event_sink
        self._checkpoint_path = checkpoint_path
        self._dataset_pose_target = dataset_pose_target
        self._policy_camera_map = policy_camera_map
        self._dataset_fps = dataset_fps or (lambda: 30.0)
        self._path_to_wsl = path_to_wsl
        self._process_factory = process_factory
        self._thread_factory = thread_factory
        self._command_runner = command_runner or self._run_command
        self._command_prefix = tuple(command_prefix)
        self._terminate_process = terminate_process
        self._clock = clock
        self._request_id_factory = request_id_factory
        self._environment_resolver = environment_resolver
        self._lock = threading.RLock()
        self._generation = 0
        self._operation = "idle"
        self._process: Any = None
        self._readiness: PolicyPoseReadiness | None = None
        self._error: str | None = None

    @property
    def active(self) -> bool:
        return self.snapshot().active

    def snapshot(self) -> PolicyPoseTransportSnapshot:
        with self._lock:
            return PolicyPoseTransportSnapshot(self._operation, self._generation, self._error)

    # These five callbacks bind directly to PolicyPoseController.
    def prepare_dataset_pose(self, readiness: PolicyPoseReadiness, purpose: str) -> bool:
        if purpose not in {"policy", "manual"}:
            raise ValueError("dataset pose purpose is invalid")
        target = _finite_joint_values(self._dataset_pose_target())
        digest = dataset_pose_digest(readiness.dataset_path, target)
        if digest != readiness.dataset_digest:
            raise RuntimeError("validated dataset pose context changed")
        generation = self._begin("dataset_pose", readiness)
        self._spawn(self._run_dataset_pose, generation, readiness, target, digest, purpose)
        return True

    def start_policy(self, readiness: PolicyPoseReadiness) -> bool:
        checkpoint = str(self._checkpoint_path() or "").strip()
        if not checkpoint:
            raise RuntimeError("checkpoint is unavailable")
        camera_map = self._policy_camera_map() or {}
        if not isinstance(camera_map, Mapping) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in camera_map.items()
        ):
            raise RuntimeError("policy camera mapping is invalid")
        environment = (
            self._environment_resolver(readiness.policy_type)
            if self._environment_resolver is not None else {}
        )
        if self._environment_resolver is not None and not environment.get("available"):
            raise RuntimeError(str(environment.get("message") or "Policy environment is unavailable"))
        environment_path = str(environment.get("python_environment") or self._venv).rstrip("/")
        fps = self._normalise_fps(self._dataset_fps())
        generation = self._begin("policy", readiness)
        try:
            secret = self._require_authorization(readiness)
            argv = [
                *self._command_prefix, f"{environment_path}/bin/python", "-u",
                self._path_to_wsl(str(self._project_root / "scripts" / "run_policy_rollout.py")),
                self._path_to_wsl(checkpoint), "--cam-map",
                json.dumps(dict(camera_map), allow_nan=False, separators=(",", ":")),
                "--fps", f"{fps:g}",
            ]
            if readiness.task_instruction.strip():
                argv.extend(["--task", readiness.task_instruction])
            argv.extend(["--action-smoothing", readiness.action_smoothing])
            process = self._process_factory(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                bufsize=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._attach(generation, "policy", process)
            if getattr(process, "stdin", None) is None:
                raise RuntimeError("policy helper did not expose standard input")
            process.stdin.write(json.dumps({"action_secret": secret}) + "\n")
            process.stdin.close()
        except Exception:
            self._cancel_generation(generation)
            raise
        self._spawn(self._watch_policy, generation, readiness, process)
        return True

    def stop_policy(self) -> bool:
        return self._cancel_current("policy")

    def cancel_dataset_pose(self) -> bool:
        return self._cancel_current("dataset_pose")

    def reset_server_pose(self, readiness: PolicyPoseReadiness) -> bool:
        generation = self._begin("reset", readiness)
        self._spawn(self._run_reset, generation, readiness)
        return True

    def shutdown(self) -> None:
        """Stop the one owned helper without touching the backend itself."""
        with self._lock:
            generation = self._generation
            process = self._process
            label = self._label_for(self._operation)
            self._generation += 1
            self._operation = "idle"
            self._process = None
            self._readiness = None
        if process is not None:
            self._terminate(process, label)

    def _run_dataset_pose(
        self, generation: int, readiness: PolicyPoseReadiness, target: list[float],
        digest: str, purpose: str,
    ) -> None:
        try:
            preview = self._run_dataset_pose_helper(
                generation, readiness, target, digest, preview=True
            )
            body = preview.get("preview")
            if not preview.get("passed") or not isinstance(body, Mapping):
                raise RuntimeError(str(preview.get("error") or "dataset-pose preview failed"))
            prepared = _finite_joint_values(body.get("current_state", []))
            if list(body.get("target_state", [])) != target or body.get("dataset_digest") != digest:
                raise RuntimeError("backend preview does not match selected dataset")
            request = signed_action_request(
                self._require_authorization(readiness), "execute_dataset_pose",
                prepared_state=prepared, target_state=target,
                dataset_digest_value=digest, request_id=self._request_id_factory(),
                issued_at=self._clock(),
            )
            result = self._run_dataset_pose_helper(
                generation, readiness, target, digest, preview=False, request=request
            )
            verified, error = self._verify_pose_result(result, target)
            self._finished(generation, "dataset_pose", readiness, verified, error, purpose=purpose)
        except Exception as exc:
            self._finished(
                generation, "dataset_pose", readiness, False,
                f"{type(exc).__name__}: {exc}", purpose=purpose,
            )

    def _run_reset(self, generation: int, readiness: PolicyPoseReadiness) -> None:
        try:
            preview = self._run_reset_helper(generation, readiness, preview=True)
            body = preview.get("preview")
            if not preview.get("passed") or not isinstance(body, Mapping):
                raise RuntimeError(str(preview.get("error") or "reset preview failed"))
            prepared = _finite_joint_values(body.get("current_state", []))
            target = _finite_joint_values(body.get("target_state", []))
            request = signed_action_request(
                self._require_authorization(readiness), "execute_reset",
                prepared_state=prepared, target_state=target,
                request_id=self._request_id_factory(), issued_at=self._clock(),
            )
            result = self._run_reset_helper(generation, readiness, preview=False, request=request)
            verified, error = self._verify_reset_result(result)
            self._finished(generation, "reset", readiness, verified, error)
        except Exception as exc:
            self._finished(generation, "reset", readiness, False, f"{type(exc).__name__}: {exc}")

    def _run_dataset_pose_helper(
        self, generation: int, readiness: PolicyPoseReadiness, target: list[float], digest: str,
        *, preview: bool, request: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        argv = build_dataset_pose_helper_argv(
            self._path_to_wsl(str(self._project_root / "scripts" / "_request_dataset_pose.py")),
            target, digest, preview=preview, venv_python=f"{self._venv}/bin/python",
            command_prefix=self._command_prefix,
        )
        output = self._run_helper(generation, "dataset_pose", argv, request, 35)
        return parse_dataset_pose_output(output)

    def _run_reset_helper(
        self, generation: int, readiness: PolicyPoseReadiness, *, preview: bool,
        request: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        argv = [
            *self._command_prefix, f"{self._venv}/bin/python", "-u",
            self._path_to_wsl(str(self._project_root / "scripts" / "_request_server_reset.py")),
        ]
        if preview:
            argv.append("--preview")
        output = self._run_helper(generation, "reset", argv, request, 30)
        return _parse_marked_json(output, _RESET_START, _RESET_END, "reset")

    def _run_helper(
        self, generation: int, operation: str, argv: list[str],
        request: Mapping[str, Any] | None, timeout: float,
    ) -> str:
        self._require_current(generation, operation)
        process = self._process_factory(
            argv, stdin=subprocess.PIPE if request is not None else None,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._attach(generation, operation, process)
        try:
            payload = None if request is None else json.dumps(dict(request), allow_nan=False)
            output, _ = process.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            self._terminate(process, self._label_for(operation))
            raise RuntimeError(f"{operation} helper timed out")
        finally:
            self._detach(generation, process)
        self._require_current(generation, operation)
        if getattr(process, "returncode", None) != 0:
            raise RuntimeError(f"{operation} helper exited with code {process.returncode}")
        return output or ""

    def _watch_policy(self, generation: int, readiness: PolicyPoseReadiness, process: Any) -> None:
        tail: list[str] = []
        try:
            stream = getattr(process, "stdout", None)
            if stream is not None:
                for raw in iter(stream.readline, ""):
                    line = str(raw).strip()
                    if not line:
                        continue
                    tail.append(line)
                    del tail[:-20]
                    if is_policy_rollout_progress_line(line) and self._is_current(generation, "policy"):
                        self._event_sink({
                            "type": "policy_pose_progress", "generation": generation,
                            "operation": "policy", "line": line,
                        })
            process.wait()
            requested_stop = not self._is_current(generation, "policy")
            error = None if requested_stop or getattr(process, "returncode", None) == 0 else (
                "policy rollout failed" + (f": {tail[-1]}" if tail else "")
            )
            self._finished(generation, "policy", readiness, error is None, error)
        except Exception as exc:
            self._finished(generation, "policy", readiness, False, f"{type(exc).__name__}: {exc}")
        finally:
            self._detach(generation, process)

    def _begin(self, operation: str, readiness: PolicyPoseReadiness | None = None) -> int:
        with self._lock:
            if self._operation != "idle":
                raise RuntimeError("robot operation is already active")
            self._generation += 1
            self._operation = operation
            self._readiness = readiness
            self._error = None
            return self._generation

    def _spawn(self, target: Callable[..., None], *args: object) -> None:
        worker = self._thread_factory(target=target, args=args, daemon=True)
        worker.start()

    def _attach(self, generation: int, operation: str, process: Any) -> None:
        with self._lock:
            if generation != self._generation or operation != self._operation:
                self._terminate(process, self._label_for(operation))
                raise RuntimeError("stale robot operation")
            self._process = process

    def _detach(self, generation: int, process: Any) -> None:
        with self._lock:
            if generation == self._generation and self._process is process:
                self._process = None

    def _finished(
        self, generation: int, operation: str, readiness: PolicyPoseReadiness,
        verified: bool, error: str | None, **extra: Any,
    ) -> None:
        with self._lock:
            if generation != self._generation or operation != self._operation:
                return
            self._operation = "idle"
            self._process = None
            self._readiness = None
            self._error = error
        self._event_sink({
            "type": "policy_pose_finished", "generation": generation,
            "operation": operation, "readiness": readiness,
            "verified": bool(verified), "error": error, **extra,
        })

    def _cancel_current(self, operation: str) -> bool:
        with self._lock:
            if self._operation != operation:
                return False
            process = self._process
            readiness = self._readiness
            generation = self._generation
            self._generation += 1
            self._operation = "idle"
            self._process = None
            self._readiness = None
        if process is not None:
            self._terminate(process, self._label_for(operation))
        # Stopping a live rollout must also settle PolicyPoseController's
        # ``stopping`` state.  The reader has been made stale above, so it
        # cannot report an old exit as a later session's completion.
        if operation == "policy" and readiness is not None:
            self._event_sink({
                "type": "policy_pose_finished", "generation": generation,
                "operation": "policy", "readiness": readiness,
                "verified": True, "error": None, "stopped": True,
            })
        return True

    def _cancel_generation(self, generation: int) -> None:
        with self._lock:
            if generation != self._generation:
                return
            process = self._process
            operation = self._operation
            self._generation += 1
            self._operation = "idle"
            self._process = None
            self._readiness = None
        if process is not None:
            self._terminate(process, self._label_for(operation))

    def _require_authorization(self, readiness: PolicyPoseReadiness) -> str:
        lifecycle = getattr(self._backend_process, "lifecycle", None)
        snapshot = lifecycle.snapshot() if lifecycle is not None else {}
        secret = getattr(self._backend_process, "action_secret", None)
        if (
            not readiness.action_authorized or not isinstance(secret, str) or len(secret) < 32
            or snapshot.get("status") != "running" or not snapshot.get("ready")
            or snapshot.get("session_id") != readiness.backend_session_id
        ):
            raise RuntimeError("backend action authorization is no longer active")
        return secret

    def _require_current(self, generation: int, operation: str) -> None:
        if not self._is_current(generation, operation):
            raise RuntimeError("stale robot operation")

    def _is_current(self, generation: int, operation: str) -> bool:
        with self._lock:
            return generation == self._generation and operation == self._operation

    def _terminate(self, process: Any, label: str | None) -> None:
        if self._terminate_process is not None:
            self._terminate_process(process)
            return
        try:
            if getattr(process, "poll", lambda: None)() is None:
                process.terminate()
        except Exception:
            pass
        pid = getattr(process, "pid", None)
        if pid:
            try:
                self._command_runner(taskkill_argv(process), 10)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
        command = wsl_termination_argv(label or "")
        if command is not None:
            try:
                self._command_runner(command, 8)
            except Exception:
                pass

    @staticmethod
    def _label_for(operation: str) -> str | None:
        return {
            "policy": "policy rollout", "dataset_pose": "dataset pose helper",
            "reset": "reset helper",
        }.get(operation)

    @staticmethod
    def _normalise_fps(value: float | int) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 30.0
        value = float(value)
        return value if math.isfinite(value) and 1 <= value <= 60 else 30.0

    @staticmethod
    def _verify_pose_result(result: Mapping[str, Any], target: list[float]) -> tuple[bool, str | None]:
        if not result.get("passed"):
            return False, str(result.get("error") or "dataset pose result unknown")
        try:
            after = _finite_joint_values(result.get("after_state", []))
        except ValueError as exc:
            return False, str(exc)
        errors = [abs(value - target[index]) for index, value in enumerate(after)]
        if any(error > (2.0 if index < 5 else 5.0) for index, error in enumerate(errors)):
            return False, f"robot stopped outside tolerance (maximum error {max(errors):.3f})"
        return True, None

    @staticmethod
    def _verify_reset_result(result: Mapping[str, Any]) -> tuple[bool, str | None]:
        if not result.get("passed"):
            return False, str(result.get("error") or "reset result unknown")
        error = result.get("max_target_error")
        if isinstance(error, bool) or not isinstance(error, (int, float)) or not math.isfinite(float(error)):
            return False, "reset after-state verification is invalid"
        if float(error) > 2.0:
            return False, f"reset exceeded tolerance ({float(error):.3f})"
        return True, None

    @staticmethod
    def _run_command(argv: list[str], timeout: float) -> Any:
        return subprocess.run(
            argv, capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def _finite_joint_values(values: Sequence[float]) -> list[float]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)) or len(values) != JOINT_COUNT:
        raise ValueError("six finite joint values are required")
    if any(isinstance(value, bool) for value in values):
        raise ValueError("six finite joint values are required")
    converted = [float(value) for value in values]
    if any(not math.isfinite(value) for value in converted):
        raise ValueError("six finite joint values are required")
    return converted


def _parse_marked_json(output: str, start: str, end: str, label: str) -> Mapping[str, Any]:
    left, right = output.find(start), output.find(end)
    if left < 0 or right < left:
        raise RuntimeError(f"{label} helper returned no structured result")
    result = json.loads(output[left + len(start):right])
    if not isinstance(result, Mapping):
        raise RuntimeError(f"{label} helper returned an invalid result")
    return result

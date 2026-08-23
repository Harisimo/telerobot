"""Native Linux owner for the supervised TeLeRobot backend child."""

from __future__ import annotations

import ipaddress
import os
import secrets
import signal
import subprocess
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from .launcher_settings import LauncherSettings
    from .supervisor_runtime import BackendLifecycle, BackendProcessIdentity, ShutdownRequest
except ImportError:  # pragma: no cover - direct launcher imports
    from launcher_settings import LauncherSettings
    from supervisor_runtime import BackendLifecycle, BackendProcessIdentity, ShutdownRequest


@dataclass(frozen=True)
class LinuxBackendProcessHandle:
    process: object
    identity: BackendProcessIdentity
    session_id: str


class LinuxBackendProcess:
    """Launch one native child without a shell and stop its captured group."""

    def __init__(
        self,
        *,
        root_dir: str | Path,
        runtime_dir: str | Path,
        config_path: str | Path,
        python_executable: str | Path,
        lifecycle: BackendLifecycle,
        emit_event: Callable[[dict[str, Any]], None],
        stop_helpers: Callable[[], None] | None = None,
        on_attached: Callable[[LinuxBackendProcessHandle], None] | None = None,
        on_secret_cleared: Callable[[], None] | None = None,
        start_log_mirror: Callable[[str], None] | None = None,
        stop_log_mirror: Callable[[], None] | None = None,
        process_factory: Callable[..., object] = subprocess.Popen,
        thread_factory: Callable[..., object] = threading.Thread,
        session_id_factory: Callable[[], str] | None = None,
        secret_factory: Callable[[], str] | None = None,
        signal_process_group: Callable[[object, int], None] | None = None,
        base_environment: Mapping[str, str] | None = None,
        public_host: str | None = None,
        library_dirs: Sequence[str | Path] = (),
    ) -> None:
        callbacks = (emit_event, process_factory, thread_factory)
        if not all(callable(callback) for callback in callbacks):
            raise TypeError("Linux backend process dependencies must be callable")
        if not isinstance(lifecycle, BackendLifecycle):
            raise TypeError("lifecycle must be a BackendLifecycle")
        python_text = str(python_executable).strip()
        if not python_text:
            raise ValueError("python_executable must be non-empty")
        if public_host is not None:
            try:
                parsed = ipaddress.ip_address(public_host)
            except ValueError as exc:
                raise ValueError("public_host must be an IP address") from exc
            if parsed.is_unspecified:
                raise ValueError("public_host must not be unspecified")
            public_host = str(parsed)

        self.root_dir = Path(root_dir).resolve()
        self.runtime_dir = Path(runtime_dir).resolve()
        self.config_path = Path(config_path).resolve()
        self.python_executable = python_text
        self.lifecycle = lifecycle
        self._emit_event = emit_event
        self._stop_helpers = stop_helpers or (lambda: None)
        self._on_attached = on_attached or (lambda _handle: None)
        self._on_secret_cleared = on_secret_cleared or (lambda: None)
        self._start_log_mirror = start_log_mirror or (lambda _secret: None)
        self._stop_log_mirror = stop_log_mirror or (lambda: None)
        self._process_factory = process_factory
        self._thread_factory = thread_factory
        self._session_id_factory = session_id_factory or (lambda: uuid.uuid4().hex)
        self._secret_factory = secret_factory or (lambda: secrets.token_urlsafe(32))
        self._signal_process_group = signal_process_group or self._signal_group
        self._base_environment = dict(base_environment or os.environ)
        self._public_host = public_host
        self._library_dirs = tuple(Path(path).resolve() for path in library_dirs)
        if any(not path.is_absolute() for path in self._library_dirs):
            raise ValueError("library_dirs must contain absolute paths")
        self._secret_lock = threading.RLock()
        self._action_secret: str | None = None
        self._action_secret_path: Path | None = None

    @property
    def action_secret(self) -> str | None:
        with self._secret_lock:
            return self._action_secret

    @property
    def action_secret_path(self) -> Path | None:
        with self._secret_lock:
            return self._action_secret_path

    def start(
        self,
        *,
        settings: LauncherSettings,
        detected_port: str,
        inference_only: bool = False,
    ) -> LinuxBackendProcessHandle:
        if not isinstance(settings, LauncherSettings):
            raise TypeError("settings must be a LauncherSettings value")
        if not isinstance(detected_port, str) or not detected_port.strip():
            raise ValueError("detected_port must be non-empty")
        session_id = self._session_id_factory()
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id_factory must return a non-empty string")
        secret, secret_path = self._create_action_secret(session_id)
        command = self.build_command(settings)
        environment = self.build_environment(
            settings,
            detected_port=detected_port,
            inference_only=inference_only,
            secret_path=secret_path,
        )
        process = None
        try:
            process = self._process_factory(
                command,
                cwd=str(self.root_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=environment,
                start_new_session=True,
            )
            identity = self.lifecycle.attach_process(process, session_id)
        except Exception:
            if process is not None:
                try:
                    process.kill()
                except Exception:
                    pass
            self.clear_action_secret()
            self.lifecycle.abort(error_code="backend_spawn_failed")
            raise

        handle = LinuxBackendProcessHandle(process, identity, session_id)
        try:
            self._on_attached(handle)
            self._start_log_mirror(secret)
            reader = self._thread_factory(
                target=self.read_stdout, args=(process, identity), daemon=True
            )
            reader.start()
        except Exception:
            request = self.lifecycle.request_shutdown()
            if request is not None:
                self.begin_shutdown(request)
            raise
        return handle

    def build_command(self, settings: LauncherSettings) -> list[str]:
        command = [
            self.python_executable,
            "-u",
            "-m",
            "telerobot.cli",
            "--config",
            str(self.config_path),
        ]
        if settings.dummy_mode:
            command.append("--dummy")
        return command

    def build_environment(
        self,
        settings: LauncherSettings,
        *,
        detected_port: str,
        inference_only: bool,
        secret_path: Path,
    ) -> dict[str, str]:
        environment = dict(self._base_environment)
        environment.update({
            "PYTHONUNBUFFERED": "1",
            "TELEROBOT_DEBUG": "1" if settings.debug_logs else "0",
            "TELEROBOT_MOCK_CAMERAS": "1" if settings.no_cameras_mode else "0",
            "TELEROBOT_INFERENCE_ONLY": "1" if inference_only else "0",
            "TELEROBOT_PORT": detected_port,
            "TELEROBOT_ACTION_SECRET_FILE": str(secret_path),
        })
        source_dir = str(self.root_dir / "src")
        existing_python_path = environment.get("PYTHONPATH", "").strip()
        environment["PYTHONPATH"] = os.pathsep.join(
            item for item in (source_dir, existing_python_path) if item
        )
        if self._library_dirs:
            existing_library_path = environment.get("LD_LIBRARY_PATH", "").strip()
            environment["LD_LIBRARY_PATH"] = os.pathsep.join(
                [*(str(path) for path in self._library_dirs), existing_library_path]
            ).rstrip(os.pathsep)
        if self._public_host is not None:
            environment["TELEROBOT_LAN_IP"] = self._public_host
        return environment

    def clear_action_secret(self) -> None:
        mirror_error = None
        try:
            self._stop_log_mirror()
        except Exception as exc:
            mirror_error = exc
        with self._secret_lock:
            path = self._action_secret_path
            self._action_secret = None
            self._action_secret_path = None
        if path is not None:
            try:
                path.unlink()
            except (FileNotFoundError, OSError):
                pass
        self._on_secret_cleared()
        if mirror_error is not None:
            raise mirror_error

    def read_stdout(self, process: object, identity: BackendProcessIdentity) -> None:
        for line in iter(process.stdout.readline, ""):
            if not line:
                continue
            self._emit_event({
                "type": "backend_output",
                "process": process,
                "identity": identity,
                "line": line,
            })
            if "Starting teleop loop" in line:
                self._emit_event({
                    "type": "backend_ready",
                    "process": process,
                    "identity": identity,
                })
        process.stdout.close()
        try:
            process.wait(timeout=1)
        except (subprocess.TimeoutExpired, TimeoutError):
            pass
        self._emit_event({
            "type": "backend_exited",
            "process": process,
            "identity": identity,
        })

    def begin_shutdown(self, request: ShutdownRequest) -> object:
        if not isinstance(request, ShutdownRequest):
            raise TypeError("request must be a ShutdownRequest")
        errors: list[str] = []
        self._safe_stage(errors, "action secret cleanup", self.clear_action_secret)
        worker = self._thread_factory(
            target=self.shutdown_worker,
            args=(request.process, errors, request.generation),
            daemon=False,
        )
        try:
            worker.start()
        except Exception:
            self.shutdown_worker(request.process, errors, request.generation)
        return worker

    def shutdown_worker(
        self, process: object | None, errors: list[str], generation: int
    ) -> None:
        stopped = process is None
        if process is not None:
            for label, signum, timeout in (
                ("graceful backend stop", signal.SIGINT, 15),
                ("backend terminate", signal.SIGTERM, 5),
                ("backend kill", signal.SIGKILL, 2),
            ):
                if stopped:
                    break
                signalled = self._safe_stage(
                    errors, label, lambda value=signum: self._signal_process_group(process, value)
                )
                if signalled is None and errors and errors[-1].startswith(label):
                    continue
                try:
                    process.wait(timeout=timeout)
                    stopped = True
                except (subprocess.TimeoutExpired, TimeoutError):
                    stopped = False
        self._safe_stage(errors, "AI helper process stop", self._stop_helpers)
        exit_code = 0 if process is not None and stopped and not errors else None
        if process is not None and not stopped:
            errors.append("backend process did not stop after SIGKILL")
            try:
                exit_code = process.poll()
            except Exception:
                pass
        self._emit_event({
            "type": "shutdown_finished",
            "generation": generation,
            "errors": tuple(errors),
            "had_process": process is not None,
            "exit_code": exit_code,
        })

    def _create_action_secret(self, session_id: str) -> tuple[str, Path]:
        secret = self._secret_factory()
        if not isinstance(secret, str) or len(secret) < 32:
            raise ValueError("secret_factory must return at least 32 characters")
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        path = self.runtime_dir / f"action_secret_{session_id}.txt"
        path.write_text(secret, encoding="utf-8")
        path.chmod(0o600)
        with self._secret_lock:
            self._action_secret = secret
            self._action_secret_path = path
        return secret, path

    @staticmethod
    def _signal_group(process: object, signum: int) -> None:
        pid = getattr(process, "pid", None)
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise RuntimeError("backend process has no valid process-group id")
        os.killpg(pid, signum)

    @staticmethod
    def _safe_stage(
        errors: list[str], label: str, callback: Callable[[], object]
    ) -> object | None:
        try:
            return callback()
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}: {exc}")
            return None

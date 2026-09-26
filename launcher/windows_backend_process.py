"""Tk-free Windows owner for the WSL backend process boundary.

The physical USB/camera launch pipeline remains elsewhere.  This module owns
only the backend subprocess, its owner-only action-secret handoff, immutable
lifecycle identity, stdout events, and ordered shutdown cleanup.
"""

from __future__ import annotations

import ipaddress
import re
import secrets
import shlex
import subprocess
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .launcher_settings import LauncherSettings
from .path_utils import to_wsl_path
from .supervisor_runtime import (
    BackendLifecycle,
    BackendProcessIdentity,
    ShutdownRequest,
)


@dataclass(frozen=True)
class BackendProcessHandle:
    """One successfully attached backend process and its lifecycle identity."""

    process: object
    identity: BackendProcessIdentity
    session_id: str


class WindowsBackendProcess:
    """Own backend spawn/output/shutdown mechanics without Tk or hardware UI."""

    def __init__(
        self,
        *,
        root_dir: str | Path,
        runtime_dir: str | Path,
        wsl_venv_path: str,
        lifecycle: BackendLifecycle,
        emit_event: Callable[[dict[str, Any]], None],
        stop_keepalive: Callable[[], None] | None = None,
        stop_camera: Callable[[], None] | None = None,
        stop_helpers: Callable[[], None] | None = None,
        on_attached: Callable[[BackendProcessHandle], None] | None = None,
        on_secret_cleared: Callable[[], None] | None = None,
        start_log_mirror: Callable[[str], None] | None = None,
        stop_log_mirror: Callable[[], None] | None = None,
        process_factory: Callable[..., object] = subprocess.Popen,
        command_runner: Callable[[list[str], float], object] | None = None,
        thread_factory: Callable[..., object] = threading.Thread,
        session_id_factory: Callable[[], str] | None = None,
        secret_factory: Callable[[], str] | None = None,
        path_to_wsl: Callable[[object], str] = to_wsl_path,
        public_host: str | None = None,
    ):
        callbacks = (emit_event, process_factory, thread_factory, path_to_wsl)
        if not all(callable(callback) for callback in callbacks):
            raise TypeError("Backend process dependencies must be callable")
        if on_attached is not None and not callable(on_attached):
            raise TypeError("on_attached must be callable")
        if on_secret_cleared is not None and not callable(on_secret_cleared):
            raise TypeError("on_secret_cleared must be callable")
        if not isinstance(lifecycle, BackendLifecycle):
            raise TypeError("lifecycle must be a BackendLifecycle")
        if not isinstance(wsl_venv_path, str) or not wsl_venv_path:
            raise ValueError("wsl_venv_path must be a non-empty string")
        if public_host is not None:
            try:
                parsed_host = ipaddress.ip_address(public_host)
            except ValueError as exc:
                raise ValueError("public_host must be an IP address") from exc
            if parsed_host.is_unspecified:
                raise ValueError("public_host must not be an unspecified address")
            public_host = str(parsed_host)

        self.root_dir = Path(root_dir).resolve()
        self.runtime_dir = Path(runtime_dir).resolve()
        self.wsl_venv_path = wsl_venv_path
        self.lifecycle = lifecycle
        self._emit_event = emit_event
        self._stop_keepalive = stop_keepalive or (lambda: None)
        self._stop_camera = stop_camera or (lambda: None)
        self._stop_helpers = stop_helpers or (lambda: None)
        self._on_attached = on_attached or (lambda _handle: None)
        self._on_secret_cleared = on_secret_cleared or (lambda: None)
        self._start_log_mirror = start_log_mirror or (lambda _secret: None)
        self._stop_log_mirror = stop_log_mirror or (lambda: None)
        self._process_factory = process_factory
        self._command_runner = command_runner or self._run_shutdown_command
        self._thread_factory = thread_factory
        self._session_id_factory = session_id_factory or (lambda: uuid.uuid4().hex)
        self._secret_factory = secret_factory or (lambda: secrets.token_urlsafe(32))
        self._path_to_wsl = path_to_wsl
        self._public_host = public_host
        self._secret_lock = threading.RLock()
        self._action_secret: str | None = None
        self._action_secret_path: Path | None = None

    @property
    def action_secret(self) -> str | None:
        """Return the in-memory action secret for authenticated local clients."""
        with self._secret_lock:
            return self._action_secret

    @property
    def action_secret_path(self) -> Path | None:
        """Return the unconsumed handoff path, if it still exists."""
        with self._secret_lock:
            return self._action_secret_path

    def start(
        self,
        *,
        settings: LauncherSettings,
        detected_port: str,
        inference_only: bool = False,
    ) -> BackendProcessHandle:
        """Create, attach, and begin reading one WSL backend process."""
        if not isinstance(settings, LauncherSettings):
            raise TypeError("settings must be a LauncherSettings value")
        if not isinstance(detected_port, str) or not detected_port:
            raise ValueError("detected_port must be a non-empty string")

        session_id = self._session_id_factory()
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id_factory must return a non-empty string")
        action_secret, secret_path = self._create_action_secret(session_id)
        command = self._build_command(
            settings=settings,
            detected_port=detected_port,
            inference_only=inference_only,
            secret_path=secret_path,
        )

        process = None
        try:
            process = self._process_factory(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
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

        handle = BackendProcessHandle(process, identity, session_id)
        # Publish process ownership before any reader can emit readiness/exit.
        # Preserve the launcher's remaining established order: the real backend
        # replaces the temporary keepalive, then log mirroring starts, then
        # stdout is consumed by its reader thread.
        try:
            self._on_attached(handle)
            self._stop_keepalive()
            self._start_log_mirror(action_secret)
            reader = self._thread_factory(
                target=self.read_stdout,
                args=(process, identity),
                daemon=True,
            )
            reader.start()
        except Exception:
            request = self.lifecycle.request_shutdown()
            if request is not None:
                self.begin_shutdown(request)
            raise
        return handle

    def clear_action_secret(self) -> None:
        """Forget the secret and remove any unconsumed owner-only handoff."""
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

    def read_stdout(
        self, process: object, identity: BackendProcessIdentity
    ) -> None:
        """Emit identity-tagged output/readiness/exit events for one process."""
        for line in iter(process.stdout.readline, ""):
            if not line:
                continue
            self._emit_event(
                {
                    "type": "backend_output",
                    "process": process,
                    "identity": identity,
                    "line": line,
                }
            )
            if "Starting teleop loop" in line:
                self._emit_event(
                    {
                        "type": "backend_ready",
                        "process": process,
                        "identity": identity,
                    }
                )
        process.stdout.close()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        self._emit_event(
            {
                "type": "backend_exited",
                "process": process,
                "identity": identity,
            }
        )

    def begin_shutdown(
        self,
        request: ShutdownRequest,
        *,
        errors: list[str] | None = None,
        before_worker: Callable[[], None] | None = None,
        worker_target: Callable[[object | None, list[str], int], None] | None = None,
    ) -> object:
        """Run immediate cleanup, then start the captured shutdown worker."""
        if not isinstance(request, ShutdownRequest):
            raise TypeError("request must be a ShutdownRequest")
        cleanup_errors = errors if errors is not None else []
        process = request.process

        self._safe_stage(
            cleanup_errors, "action secret cleanup", self.clear_action_secret
        )
        self._safe_stage(
            cleanup_errors, "WSL keepalive stop", self._stop_keepalive
        )
        self._safe_stage(
            cleanup_errors, "Windows camera service stop", self._stop_camera
        )
        if before_worker is not None:
            self._safe_stage(
                cleanup_errors, "shutdown presentation", before_worker
            )

        worker_callback = worker_target or self.shutdown_worker
        worker = self._thread_factory(
            target=worker_callback,
            args=(process, cleanup_errors, request.generation),
            daemon=False,
        )
        try:
            worker.start()
        except Exception:
            worker_callback(process, cleanup_errors, request.generation)
        return worker

    def _create_action_secret(self, session_id: str) -> tuple[str, Path]:
        secret = self._secret_factory()
        if not isinstance(secret, str) or len(secret) < 32:
            raise ValueError("secret_factory must return at least 32 characters")
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        path = self.runtime_dir / f"action_secret_{session_id}.txt"
        path.write_text(secret, encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        with self._secret_lock:
            self._action_secret = secret
            self._action_secret_path = path
        return secret, path

    def _build_command(
        self,
        *,
        settings: LauncherSettings,
        detected_port: str,
        inference_only: bool,
        secret_path: Path,
    ) -> list[str]:
        wsl_path = self._path_to_wsl(str(self.root_dir))
        wsl_secret_path = self._path_to_wsl(str(secret_path))
        python_path = f"{self.wsl_venv_path}/bin/python"
        dummy_flag = " --dummy" if settings.dummy_mode else ""
        debug_flag = "1" if settings.debug_logs else "0"
        d1b_flag = "1" if settings.debug_logs else "0"
        mock_camera_flag = "1" if settings.no_cameras_mode else "0"
        inference_only_flag = "1" if inference_only else "0"
        active_src = f"{wsl_path.rstrip('/')}/src"
        config_path = f"{wsl_path.rstrip('/')}/config.yaml"
        provenance_code = (
            "import os,pathlib,telerobot,telerobot.cli; "
            "root=pathlib.Path(os.environ['TELEROBOT_ACTIVE_WSL_ROOT']).resolve(); "
            "src=(root/'src').resolve(); "
            "paths=[pathlib.Path(telerobot.__file__).resolve(), "
            "pathlib.Path(telerobot.cli.__file__).resolve()]; "
            "assert all(p == src or src in p.parents for p in paths), "
            "f'wrong TeLeRobot import: {paths}'; "
            "assert pathlib.Path('config.yaml').resolve().is_relative_to(root), "
            "'config outside active checkout'"
        )
        public_host_export = (
            f"export TELEROBOT_LAN_IP={shlex.quote(self._public_host)} && "
            if self._public_host is not None
            else ""
        )
        script = (
            f"cd {shlex.quote(wsl_path)} && export PYTHONUNBUFFERED=1 && "
            # The Windows edition owns camera capture in the native camera
            # service.  The backend must identify that contract explicitly so
            # a stale/manual WSL config cannot silently open /dev/videoN.
            "export TELEROBOT_WINDOWS_NATIVE=1 && "
            "export TELEROBOT_RUNTIME_SETTINGS_FRESH=1 && "
            f"export TELEROBOT_ACTIVE_WSL_ROOT={shlex.quote(wsl_path)} && "
            f"export PYTHONPATH={shlex.quote(active_src)} && "
            f"{shlex.quote(python_path)} -c {shlex.quote(provenance_code)} && "
            f"export TELEROBOT_DEBUG={debug_flag} && "
            f"export TELEROBOT_D1B_DIAGNOSTICS={d1b_flag} && "
            f"export TELEROBOT_MOCK_CAMERAS={mock_camera_flag} && "
            f"export TELEROBOT_INFERENCE_ONLY={inference_only_flag} && "
            f"{public_host_export}"
            f"PY_SITE=$({shlex.quote(python_path)} -c "
            f"{shlex.quote('import site; print(site.getsitepackages()[0])')}) && "
            'export LD_LIBRARY_PATH="$PY_SITE/cmeel.prefix/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" && '
            f"export TELEROBOT_PORT={shlex.quote(detected_port)} && "
            f"export TELEROBOT_ACTION_SECRET_FILE={shlex.quote(wsl_secret_path)} && "
            f"exec {shlex.quote(python_path)} -u -m telerobot.cli{dummy_flag} "
            f"--config {shlex.quote(config_path)}"
        )
        return ["wsl.exe", "--", "bash", "-lc", script]

    @staticmethod
    def _safe_stage(
        errors: list[str], label: str, callback: Callable[[], object]
    ) -> object | None:
        try:
            return callback()
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}: {exc}")
            return None

    @staticmethod
    def _run_shutdown_command(args: list[str], timeout: float) -> object:
        return subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def shutdown_worker(
        self, process: object | None, errors: list[str], generation: int
    ) -> None:
        backend_pattern = shlex.quote(
            re.escape(f"{self.wsl_venv_path}/bin/python -u -m ")
            + r"[t]elerobot\.cli"
        )
        exited_cleanly = process is None
        if process is not None:
            signal_result = self._safe_stage(
                errors,
                "graceful backend stop",
                lambda: self._command_runner(
                    [
                        "wsl", "--", "bash", "-lc",
                        f"pkill -INT -f -- {backend_pattern} || true",
                    ],
                    5,
                ),
            )
            if signal_result is not None:
                try:
                    process.wait(timeout=15)
                    exited_cleanly = True
                except (subprocess.TimeoutExpired, TimeoutError):
                    exited_cleanly = False

        if not exited_cleanly and process is not None and getattr(process, "pid", None):
            self._safe_stage(
                errors,
                "Windows backend process tree",
                lambda: self._command_runner(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)], 5
                ),
            )
        if not exited_cleanly:
            self._safe_stage(
                errors,
                "WSL backend kill",
                lambda: self._command_runner(
                    [
                        "wsl", "--", "bash", "-lc",
                        f"pkill -9 -f -- {backend_pattern} || true",
                    ],
                    8,
                ),
            )
        self._safe_stage(errors, "AI helper process stop", self._stop_helpers)
        result = self._safe_stage(
            errors,
            "WSL shutdown",
            lambda: self._command_runner(["wsl", "--shutdown"], 20),
        )
        if result is not None and getattr(result, "returncode", 0) != 0:
            errors.append(f"WSL shutdown: exit {result.returncode}")

        # A requested shutdown deliberately kills the backend process, so its
        # OS return code is commonly non-zero even when every cleanup stage
        # succeeded.  Report that intentional, clean stop as exit code 0.
        exit_code = 0 if process is not None and not errors else None
        if process is not None and errors:
            try:
                exit_code = process.poll()
            except Exception:
                pass
        self._emit_event(
            {
                "type": "shutdown_finished",
                "generation": generation,
                "errors": tuple(errors),
                "had_process": process is not None,
                "exit_code": exit_code,
            }
        )

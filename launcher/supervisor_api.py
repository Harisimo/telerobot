"""Loopback-only browser supervisor API core.

It exposes authenticated, state-checked lifecycle and configuration writes
without directly accessing hardware or returning secrets.
Callers must append only already-filtered/redacted launcher log lines.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import secrets
import threading
import uuid

from .launcher_options import (
    CAMERA_ROLE_PRESETS,
)
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import parse_qs, urlsplit, urlunsplit

from .supervisor_state import SupervisorStateStore
from .supervisor_contract import ACTION_ENDPOINTS
from .policy_runtime import normalize_task_instruction
from .config_writer import recording_dataset_dirname
from .training_configuration import TRAINING_PRESETS
from .dashboard_assets import DASHBOARD_ASSET_ROUTES, validate_dashboard_asset_directory
from .teleop_settings_contract import is_valid_teleop_settings_payload

from .log_filters import is_live_telemetry_line
from .qr_code import QRCodeUnavailable, render_qr_svg


DEFAULT_LOG_LIMIT = 100
MAX_LOG_LIMIT = 200
MAX_COMMAND_BODY_BYTES = 8192
# Server-side D1B trace downloads ride the same loopback API. Files are
# tens of MB (bounded ring dumps), so the endpoint streams in chunks with
# an explicit cap instead of buffering whole files in memory.
TRACE_FILE_MAX_BYTES = 256 * 1024 * 1024
TRACE_FILE_CHUNK_BYTES = 65536
MAX_TRACE_FILE_NAME_LENGTH = 128
MAX_COMMAND_VALIDITY_SECONDS = 30
MAX_FUTURE_SKEW_SECONDS = 0
MAX_REPLAY_ENTRIES = 256
_COMMAND_FIELDS = {
    "command_id",
    "expected_revision",
    "issued_at",
    "expires_at",
    "payload",
}

# The three dataset.fusion commands accept an optional client-minted
# operation id.  The browser generates it (crypto.randomUUID) *before*
# submission because the command queue executes handlers after the admission
# response, so no dispatcher-provided admission-time id is possible.  The
# bounded [A-Za-z0-9-] shape keeps fusion staging names filesystem-safe.
_FUSION_OPERATION_ID_PATTERN = re.compile(r"[A-Za-z0-9-]{1,64}")


def _validate_optional_operation_id(payload: dict) -> None:
    if "operation_id" in payload and (
        not isinstance(payload["operation_id"], str)
        or _FUSION_OPERATION_ID_PATTERN.fullmatch(payload["operation_id"]) is None
    ):
        raise _RequestError(
            "invalid_payload",
            "Fusion operation id must be 1-64 letters, digits, or dashes",
        )


class FilteredLogBuffer:
    """Bounded, thread-safe log storage with process-local monotonic cursors."""

    def __init__(
        self,
        *,
        capacity: int = 2000,
        max_line_length: int = 2000,
        filter_line: Callable[[str], str | None] | None = None,
    ):
        if capacity < 1 or max_line_length < 1:
            raise ValueError("Log bounds must be positive")
        self._capacity = capacity
        self._max_line_length = max_line_length
        self._filter_line = filter_line or self._default_filter
        self._entries: deque[tuple[int, str]] = deque(maxlen=capacity)
        self._cursor = 0
        self._lock = threading.RLock()

    @staticmethod
    def _default_filter(line: str) -> str | None:
        line = line.strip("\r\n")
        return line or None

    def append(self, line: str) -> int | None:
        if not isinstance(line, str):
            raise TypeError("Log line must be a string")
        filtered = self._filter_line(line)
        if filtered is None:
            return None
        if not isinstance(filtered, str):
            raise TypeError("Log filter must return a string or None")
        filtered = filtered[: self._max_line_length]
        with self._lock:
            # Loop/camera throughput is a live status, not a growing history.
            # Remove an earlier sample even if normal logs arrived after it,
            # then append the current one with a new cursor so connected
            # clients reliably receive the update.
            if is_live_telemetry_line(filtered):
                self._entries = deque(
                    (
                        entry
                        for entry in self._entries
                        if not is_live_telemetry_line(entry[1])
                    ),
                    maxlen=self._capacity,
                )
            self._cursor += 1
            self._entries.append((self._cursor, filtered))
            return self._cursor

    def drop_live_telemetry(self) -> None:
        """Remove replaceable live status lines after the session that made them.

        The cursor deliberately keeps advancing: already-connected readers and
        the headset terminal must not resynchronize or replay, so dropped
        cursors simply never reappear.  Only ``is_live_telemetry_line``
        matches are removed; durable ``⏱ Recording loop`` history survives.
        """
        with self._lock:
            self._entries = deque(
                (
                    entry
                    for entry in self._entries
                    if not is_live_telemetry_line(entry[1])
                ),
                maxlen=self._capacity,
            )

    def read(self, *, after: int, limit: int) -> dict:
        if after < 0 or not 1 <= limit <= MAX_LOG_LIMIT:
            raise ValueError("Invalid log bounds")
        with self._lock:
            current = self._cursor
            entries = list(self._entries)
        oldest = entries[0][0] if entries else current + 1
        resync_required = bool(entries and after < oldest - 1)
        available = [(cursor, line) for cursor, line in entries if cursor > after]
        selected = available[:limit]
        next_cursor = selected[-1][0] if selected else min(after, current)
        return {
            "after": after,
            "next_cursor": next_cursor,
            "latest_cursor": current,
            "oldest_cursor": oldest,
            "truncated": resync_required,
            "resync_required": resync_required,
            "has_more": len(available) > len(selected),
            "entries": [
                {"cursor": cursor, "line": line} for cursor, line in selected
            ],
        }


class _LoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # A second supervisor must never be allowed to share or replace the
    # management port while the owning process is still alive.
    allow_reuse_address = False


class SupervisorAPIServer:
    """Cleanly startable/stoppable loopback HTTP server for supervisor reads."""

    def __init__(
        self,
        state_store: SupervisorStateStore,
        *,
        log_buffer: FilteredLogBuffer | None = None,
        ai_log_buffer: FilteredLogBuffer | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        command_token: str | None = None,
        command_dispatch: Callable[[str, dict], Mapping] | None = None,
        camera_preview_provider: Callable[[str], bytes | None] | None = None,
        calibration_export_provider: Callable[[], Mapping | None] | None = None,
        trace_file_provider: Callable[[str], Path | None] | None = None,
        clock: Callable[[], datetime] | None = None,
        asset_dir: str | Path | None = None,
        secure_cookie: bool = False,
        authentication_required: bool = True,
        ssl_context=None,
        public_base_url: str | None = None,
        request_activity: Callable[[], None] | None = None,
        qr_renderer: Callable[[str], bytes] | None = None,
        startup_status_provider: Callable[[], Mapping] | None = None,
    ):
        if host not in {"127.0.0.1", "0.0.0.0"}:
            raise ValueError("Supervisor API host is not supported")
        if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
            raise ValueError("Port must be an integer from 0 to 65535")
        self.state_store = state_store
        self.log_buffer = log_buffer or FilteredLogBuffer()
        self.ai_log_buffer = ai_log_buffer or self.log_buffer
        self.host = host
        self.port = port
        self._command_token = command_token
        self._command_dispatch = command_dispatch
        self._camera_preview_provider = camera_preview_provider
        self._calibration_export_provider = calibration_export_provider
        self._trace_file_provider = trace_file_provider
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._asset_dir = (
            Path(asset_dir)
            if asset_dir is not None
            else Path(__file__).resolve().parent / "web_dashboard"
        )
        self._secure_cookie = bool(secure_cookie)
        self._authentication_required = bool(authentication_required)
        self._ssl_context = ssl_context
        self._public_base_url = public_base_url
        self._qr_renderer = qr_renderer or render_qr_svg
        if startup_status_provider is not None and not callable(
            startup_status_provider
        ):
            raise TypeError("startup_status_provider must be callable")
        self._startup_status_provider = startup_status_provider
        if request_activity is not None and not callable(request_activity):
            raise TypeError("request_activity must be callable")
        self._request_activity = request_activity
        self._command_lock = threading.RLock()
        self._replay_cache: OrderedDict[str, tuple[str, dict, datetime]] = (
            OrderedDict()
        )
        self._server: _LoopbackHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()

    @property
    def address(self) -> tuple[str, int]:
        with self._lock:
            if self._server is None:
                return self.host, self.port
            host, port = self._server.server_address[:2]
            return str(host), int(port)

    def start(self) -> tuple[str, int]:
        with self._lock:
            if self._server is not None:
                return self.address
            validate_dashboard_asset_directory(self._asset_dir)
            handler = self._handler_type()
            server = _LoopbackHTTPServer((self.host, self.port), handler)
            if self._ssl_context is not None:
                server.socket = self._ssl_context.wrap_socket(
                    server.socket, server_side=True
                )
            thread = threading.Thread(
                target=server.serve_forever,
                name="telerobot-supervisor-api",
                daemon=True,
            )
            self._server = server
            self._thread = thread
            thread.start()
            return self.address

    def stop(self) -> None:
        with self._lock:
            server, thread = self._server, self._thread
            self._server = None
            self._thread = None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        self.stop()

    def _handler_type(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    self._handle_get()
                except _RequestError as exc:
                    self._json_error(exc.status, exc.code, exc.message)
                except Exception:
                    self._json_error(500, "internal_error", "Request failed")

            def _handle_get(self):
                parsed = urlsplit(self.path)
                if parsed.path == "/healthz":
                    self._require_no_query(parsed.query)
                    self._json(200, {"status": "ok"})
                elif parsed.path == "/api/v1/snapshot":
                    self._require_no_query(parsed.query)
                    self._authenticate()
                    if api._request_activity is not None:
                        try:
                            api._request_activity()
                        except Exception:
                            pass
                    snapshot = dict(api.state_store.snapshot())
                    if api._startup_status_provider is not None:
                        try:
                            startup = api._startup_status_provider()
                            if isinstance(startup, Mapping):
                                snapshot["startup"] = dict(startup)
                        except Exception:
                            pass
                    server_now = api._clock()
                    if server_now.tzinfo is None:
                        raise RuntimeError("Supervisor API clock must be timezone-aware")
                    snapshot["server_time"] = (
                        server_now.astimezone(timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                    self._json(200, snapshot)
                elif parsed.path == "/api/v1/logs":
                    self._authenticate()
                    after, limit = self._parse_log_query(parsed.query)
                    self._json(200, api.log_buffer.read(after=after, limit=limit))
                elif parsed.path == "/api/v1/logs/ai":
                    self._authenticate()
                    after, limit = self._parse_log_query(parsed.query)
                    self._json(200, api.ai_log_buffer.read(after=after, limit=limit))
                elif parsed.path == "/api/v1/remote-link":
                    self._require_no_query(parsed.query)
                    self._authenticate()
                    remote_url = api._connection_url("dashboard")
                    if remote_url is None:
                        self._json_error(404, "remote_unavailable", "Remote access is unavailable")
                    else:
                        self._json(200, {"url": remote_url})
                elif parsed.path == "/api/v1/webxr-link":
                    self._require_no_query(parsed.query)
                    self._authenticate()
                    webxr_url = api._connection_url("webxr")
                    if webxr_url is None:
                        self._json_error(404, "webxr_unavailable", "WebXR access is unavailable")
                    else:
                        self._json(200, {"url": webxr_url})
                elif parsed.path in {
                    "/api/v1/qr/dashboard.svg",
                    "/api/v1/qr/webxr.svg",
                }:
                    self._require_no_query(parsed.query)
                    self._authenticate()
                    target = api._connection_url(
                        "dashboard" if parsed.path.endswith("dashboard.svg") else "webxr"
                    )
                    if target is None:
                        self._json_error(404, "qr_unavailable", "Connection link is unavailable")
                    else:
                        try:
                            body = api._qr_renderer(target)
                        except QRCodeUnavailable as exc:
                            self._json_error(503, "qr_unavailable", str(exc))
                        else:
                            self._bytes(200, body, "image/svg+xml; charset=utf-8")
                elif parsed.path == "/api/v1/calibration/export":
                    self._require_no_query(parsed.query)
                    self._authenticate()
                    exported = (
                        api._calibration_export_provider()
                        if api._calibration_export_provider is not None
                        else None
                    )
                    if exported is None:
                        self._json_error(
                            404,
                            "calibration_unavailable",
                            "No calibration file is available",
                        )
                    else:
                        self._json(200, dict(exported))
                elif re.fullmatch(
                    r"/api/v1/cameras/previews/[0-9a-f]{16}\.jpg",
                    parsed.path,
                ):
                    self._require_no_query(parsed.query)
                    self._authenticate()
                    preview_id = parsed.path.rsplit("/", 1)[-1][:-4]
                    body = (
                        api._camera_preview_provider(preview_id)
                        if api._camera_preview_provider is not None
                        else None
                    )
                    if body is None:
                        self._json_error(
                            404, "preview_unavailable", "Camera preview unavailable"
                        )
                    else:
                        self._bytes(200, body, "image/jpeg")
                elif parsed.path == "/api/v1/teleop/trace/file":
                    self._authenticate()
                    name = self._parse_trace_file_query(parsed.query)
                    resolved = None
                    if api._trace_file_provider is not None:
                        try:
                            resolved = api._trace_file_provider(name)
                        except Exception:
                            resolved = None
                    if resolved is None:
                        self._json_error(
                            404, "trace_file_not_found", "Teleop trace file not found"
                        )
                    else:
                        self._trace_file(resolved, name)
                elif parsed.path in DASHBOARD_ASSET_ROUTES:
                    self._require_no_query(parsed.query)
                    self._asset(parsed.path)
                else:
                    self._json_error(404, "not_found", "Unknown path")

            def do_POST(self):
                try:
                    parsed = urlsplit(self.path)
                    if parsed.path == "/api/v1/session":
                        self._require_no_query(parsed.query)
                        self._authenticate()
                        self._session_established()
                        return
                    action = ACTION_ENDPOINTS.get(parsed.path)
                    if action is None:
                        if parsed.path in {
                            "/healthz",
                            "/api/v1/snapshot",
                            "/api/v1/logs",
                        }:
                            self._method_not_allowed()
                        else:
                            self._json_error(404, "not_found", "Unknown path")
                        return
                    self._require_no_query(parsed.query)
                    self._authenticate()
                    envelope = self._read_command_envelope(action)
                    status, response = api._dispatch_command(action, envelope)
                    self._json(status, response)
                except _RequestError as exc:
                    self._json_error(exc.status, exc.code, exc.message)
                except Exception:
                    self._json_error(500, "internal_error", "Request failed")

            def do_HEAD(self):
                self._method_not_allowed()

            do_PUT = do_HEAD
            do_PATCH = do_HEAD
            do_DELETE = do_HEAD
            do_OPTIONS = do_HEAD

            def _method_not_allowed(self):
                self._json_error(405, "method_not_allowed", "Method is not supported")

            def send_error(self, code, _message=None, _explain=None):
                if code == 501:
                    self._method_not_allowed()
                else:
                    self._json_error(code, "http_error", "Request rejected")

            @staticmethod
            def _require_no_query(query):
                if query:
                    raise _RequestError("invalid_query", "Query is not allowed")

            def _authenticate(self):
                if not api._authentication_required:
                    if api._command_dispatch is None:
                        raise _RequestError(
                            "command_unavailable",
                            "Command dispatcher is unavailable",
                            status=503,
                        )
                    return
                supplied = self.headers.get("X-Telerobot-Supervisor-Token", "")
                if not supplied:
                    cookie = SimpleCookie(self.headers.get("Cookie", ""))
                    morsel = cookie.get("telerobot_supervisor")
                    supplied = morsel.value if morsel is not None else ""
                configured = api._command_token
                if (
                    not isinstance(configured, str)
                    or not configured
                    or not secrets.compare_digest(supplied, configured)
                ):
                    raise _RequestError(
                        "unauthorized", "Command authentication failed", status=401
                    )
                if api._command_dispatch is None:
                    raise _RequestError(
                        "command_unavailable",
                        "Command dispatcher is unavailable",
                        status=503,
                    )

            def _session_established(self):
                if not api._authentication_required:
                    self.send_response(204)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                body = b'{"status":"ok"}'
                cookie = (
                    "telerobot_supervisor=" + api._command_token
                    + "; HttpOnly; SameSite=Strict; Path=/"
                )
                if api._secure_cookie:
                    cookie += "; Secure"
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Set-Cookie", cookie)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_command_envelope(self, action):
                content_type = self.headers.get("Content-Type", "")
                if content_type.split(";", 1)[0].strip().lower() != "application/json":
                    raise _RequestError(
                        "invalid_content_type",
                        "Content-Type must be application/json",
                        status=415,
                    )
                length_text = self.headers.get("Content-Length")
                if (
                    length_text is None
                    or len(length_text) > 10
                    or not re.fullmatch(r"\d+", length_text)
                ):
                    raise _RequestError(
                        "invalid_content_length", "Valid Content-Length is required"
                    )
                length = int(length_text)
                if length > MAX_COMMAND_BODY_BYTES:
                    raise _RequestError(
                        "body_too_large", "Command body is too large", status=413
                    )
                if length < 2:
                    raise _RequestError("invalid_json", "Command body must be an object")
                try:
                    body = self.rfile.read(length).decode("utf-8")
                    envelope = json.loads(
                        body,
                        object_pairs_hook=_reject_duplicate_keys,
                        parse_constant=lambda value: (_ for _ in ()).throw(
                            ValueError(value)
                        ),
                    )
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    raise _RequestError("invalid_json", "Command body is invalid")
                return api._validate_command_envelope(envelope, action)

            @staticmethod
            def _parse_log_query(query):
                values = parse_qs(query, keep_blank_values=True)
                if set(values) - {"after", "limit"}:
                    raise _RequestError("invalid_query", "Unknown query parameter")
                if any(len(items) != 1 for items in values.values()):
                    raise _RequestError("invalid_query", "Duplicate query parameter")
                after_text = values.get("after", ["0"])[0]
                limit_text = values.get("limit", [str(DEFAULT_LOG_LIMIT)])[0]
                if len(after_text) > 20 or not re.fullmatch(r"\d+", after_text):
                    raise _RequestError("invalid_after", "after must be nonnegative")
                if len(limit_text) > 20 or not re.fullmatch(r"\d+", limit_text):
                    raise _RequestError("invalid_limit", "limit must be an integer")
                after, limit = int(after_text), int(limit_text)
                if not 1 <= limit <= MAX_LOG_LIMIT:
                    raise _RequestError(
                        "invalid_limit", f"limit must be between 1 and {MAX_LOG_LIMIT}"
                    )
                return after, limit

            @staticmethod
            def _parse_trace_file_query(query):
                values = parse_qs(query, keep_blank_values=True)
                if set(values) != {"name"}:
                    raise _RequestError("invalid_query", "Unknown query parameter")
                items = values.get("name", [])
                if len(items) != 1:
                    raise _RequestError("invalid_query", "Duplicate query parameter")
                name = items[0]
                if (
                    not isinstance(name, str)
                    or not 1 <= len(name) <= MAX_TRACE_FILE_NAME_LENGTH
                ):
                    raise _RequestError("invalid_query", "Trace file name is invalid")
                return name

            def _trace_file(self, path, name):
                try:
                    resolved = Path(path)
                    if not resolved.is_file():
                        raise _RequestError(
                            "trace_file_not_found", "Teleop trace file not found"
                        )
                    size = resolved.stat().st_size
                except _RequestError:
                    raise
                except (OSError, ValueError):
                    raise _RequestError(
                        "trace_file_not_found", "Teleop trace file not found"
                    )
                if size > TRACE_FILE_MAX_BYTES:
                    raise _RequestError(
                        "trace_file_too_large",
                        "Teleop trace file exceeds the download limit",
                        status=413,
                    )
                safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(name).name)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header(
                    "Content-Disposition", f'attachment; filename="{safe_name}"'
                )
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                try:
                    with resolved.open("rb") as handle:
                        while True:
                            chunk = handle.read(TRACE_FILE_CHUNK_BYTES)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                except (ConnectionError, BrokenPipeError, OSError):
                    pass

            def _asset(self, request_path):
                path = api._asset_dir / DASHBOARD_ASSET_ROUTES[request_path]
                try:
                    body = path.read_bytes()
                except OSError:
                    self._json_error(404, "asset_unavailable", "Dashboard asset unavailable")
                    return
                content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", f"{content_type}; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self'; style-src 'self'; "
                    "connect-src 'self'; img-src 'self'; object-src 'none'; "
                    "base-uri 'none'; frame-ancestors 'none'",
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _json(self, status, payload):
                body = json.dumps(
                    payload, allow_nan=False, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _bytes(self, status, body, content_type):
                if not isinstance(body, bytes) or len(body) > 5_000_000:
                    raise _RequestError(
                        "invalid_preview", "Camera preview is invalid"
                    )
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _json_error(self, status, code, message):
                self._json(status, {"error": {"code": code, "message": message}})

            def log_message(self, _format, *_args):
                return

        return Handler

    def _connection_url(self, kind: str) -> str | None:
        if not self._public_base_url:
            return None
        if kind == "dashboard":
            if not self._authentication_required:
                return f"{self._public_base_url}/"
            if not self._command_token:
                return None
            return f"{self._public_base_url}/#token={self._command_token}"
        if kind != "webxr":
            raise ValueError("Unknown connection link kind")
        public_url = urlsplit(self._public_base_url)
        if not public_url.scheme or not public_url.hostname:
            return None
        host = public_url.hostname
        if ":" in host:
            host = f"[{host}]"
        return urlunsplit((public_url.scheme, f"{host}:8765", "/", "", ""))

    def _validate_command_envelope(self, envelope, action: str) -> dict:
        if not isinstance(envelope, dict) or set(envelope) != _COMMAND_FIELDS:
            raise _RequestError("invalid_envelope", "Command envelope fields are invalid")
        command_id = envelope["command_id"]
        try:
            parsed_id = uuid.UUID(command_id)
        except (AttributeError, TypeError, ValueError):
            raise _RequestError("invalid_command_id", "command_id must be a UUID")
        if str(parsed_id) != command_id:
            raise _RequestError("invalid_command_id", "command_id must be canonical")
        revision = envelope["expected_revision"]
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise _RequestError(
                "invalid_revision", "expected_revision must be nonnegative"
            )
        payload = envelope["payload"]
        if action == "start":
            valid_start = payload == {} or (
                isinstance(payload, dict)
                and (
                    (set(payload) == {"recording_mode"} and payload["recording_mode"] == "resume")
                    or (
                        set(payload)
                        == {"recording_mode", "new_dataset_name", "task_instruction"}
                        and payload["recording_mode"] == "new"
                        and isinstance(payload["new_dataset_name"], str)
                        and 1 <= len(payload["new_dataset_name"].strip()) <= 120
                        and normalize_task_instruction(payload["task_instruction"])
                        is not None
                    )
                )
            )
            if not valid_start:
                raise _RequestError(
                    "invalid_payload",
                    "Start requires an empty payload or an explicit recording decision",
                )
        elif action in {"camera.profile", "camera.profile.restart"}:
            expected = {"resolution", "fps"}
            if action == "camera.profile.restart":
                expected.add("confirmed")
            if (
                not isinstance(payload, dict)
                or set(payload) != expected
                or not isinstance(payload["resolution"], str)
                or re.fullmatch(r"\d{2,4}x\d{2,4}", payload["resolution"]) is None
                or isinstance(payload["fps"], bool)
                or not isinstance(payload["fps"], int)
                or not 1 <= payload["fps"] <= 120
                or (
                    action == "camera.profile.restart"
                    and payload["confirmed"] is not True
                )
            ):
                raise _RequestError(
                    "invalid_payload",
                    "Camera profile requires resolution and integer fps",
                )
        elif action == "camera.scan":
            if payload != {}:
                raise _RequestError("invalid_payload", "Camera scan payload must be empty")
        elif action == "camera.assignment.cancel":
            if (
                not isinstance(payload, dict)
                or set(payload) != {"launch_id"}
                or not isinstance(payload["launch_id"], str)
                or re.fullmatch(r"[0-9a-f]{32}", payload["launch_id"]) is None
            ):
                raise _RequestError(
                    "invalid_payload", "Camera assignment cancel requires its launch id"
                )
        elif action == "camera.roles":
            assignments = payload.get("assignments") if isinstance(payload, dict) else None
            valid_roles = set(CAMERA_ROLE_PRESETS)
            valid_fields = {
                frozenset({"assignments"}),
                frozenset({"assignments", "launch_id"}),
                frozenset({"assignments", "serial_key"}),
                frozenset({"assignments", "launch_id", "serial_key"}),
            }
            if (
                not isinstance(payload, dict)
                or frozenset(payload) not in valid_fields
                or (
                    "launch_id" in payload
                    and (
                        not isinstance(payload["launch_id"], str)
                        or re.fullmatch(r"[0-9a-f]{32}", payload["launch_id"])
                        is None
                    )
                )
                or (
                    "serial_key" in payload
                    and (
                        not isinstance(payload["serial_key"], str)
                        or not 1 <= len(payload["serial_key"]) <= 512
                    )
                )
                or not isinstance(assignments, list)
                or not 1 <= len(assignments) <= 8
                or any(
                    not isinstance(item, dict)
                    or set(item) != {"key", "role"}
                    or not isinstance(item["key"], str)
                    or not 1 <= len(item["key"]) <= 512
                    or item["role"] not in valid_roles
                    for item in assignments
                )
                or len({item["key"] for item in assignments}) != len(assignments)
                or len(
                    {
                        item["role"]
                        for item in assignments
                        if item["role"] != "disabled"
                    }
                )
                != len(
                    [
                        item
                        for item in assignments
                        if item["role"] != "disabled"
                    ]
                )
                or not any(item["role"] != "disabled" for item in assignments)
            ):
                raise _RequestError(
                    "invalid_payload",
                    "Camera roles require unique camera keys and enabled roles",
                )
        elif action == "launcher.toggles":
            if (
                not isinstance(payload, dict)
                or set(payload) != {"dummy_mode", "no_cameras_mode", "debug_logs"}
                or any(not isinstance(value, bool) for value in payload.values())
            ):
                raise _RequestError("invalid_payload", "Launcher toggles must be boolean values")
        elif action == "teleop.settings":
            if (
                not isinstance(payload, dict)
                or not is_valid_teleop_settings_payload(payload)
            ):
                raise _RequestError(
                    "invalid_payload",
                    "Teleoperation settings contain unsupported values",
                )
        elif action == "teleop.capture":
            if (
                not isinstance(payload, dict)
                or set(payload) != {"enabled"}
                or not isinstance(payload["enabled"], bool)
            ):
                raise _RequestError(
                    "invalid_payload",
                    "Quest capture payload must contain a boolean enabled field",
                )
        elif action == "teleop.trace":
            if (
                not isinstance(payload, dict)
                or set(payload) != {"action"}
                or payload["action"] not in {"start", "stop", "save"}
            ):
                raise _RequestError(
                    "invalid_payload",
                    "Teleop trace payload must contain an action of start, stop, or save",
                )
        elif action == "recording.config":
            if (
                not isinstance(payload, dict)
                or set(payload) not in (
                    {"enabled", "dataset_name", "repository_id", "push_to_hub"},
                    {"enabled", "dataset_name", "repository_id", "push_to_hub", "reset_after_recording"},
                )
                or not isinstance(payload["enabled"], bool)
                or not isinstance(payload["dataset_name"], str)
                or not 1 <= len(payload["dataset_name"].strip()) <= 120
                or not isinstance(payload["repository_id"], str)
                or len(payload["repository_id"].strip()) > 255
                or not isinstance(payload["push_to_hub"], bool)
                or (
                    "reset_after_recording" in payload
                    and not isinstance(payload["reset_after_recording"], bool)
                )
                or (payload["push_to_hub"] and not payload["repository_id"].strip())
            ):
                raise _RequestError("invalid_payload", "Recording configuration is invalid")
        elif action in {"dataset.select", "dataset.import_path"}:
            if (
                not isinstance(payload, dict)
                or set(payload) != {"path"}
                or not isinstance(payload["path"], str)
                or not 1 <= len(payload["path"]) <= 1024
            ):
                raise _RequestError("invalid_payload", "Dataset selection is invalid")
        elif action in {"validation.deep.start", "validation.deep.cancel"}:
            if payload != {}:
                raise _RequestError("invalid_payload", "Validation command payload must be empty")
        elif action == "dataset.fusion.review":
            sources = payload.get("sources") if isinstance(payload, dict) else None
            if (
                not isinstance(payload, dict)
                or not set(payload) <= {"sources", "operation_id"}
                or "sources" not in payload
                or not isinstance(sources, list)
                or len(sources) < 2
                or any(not isinstance(value, str) or not 1 <= len(value) <= 1024 for value in sources)
            ):
                raise _RequestError("invalid_payload", "Fusion review requires at least two dataset paths")
            _validate_optional_operation_id(payload)
        elif action == "dataset.fusion.start":
            sources = payload.get("sources") if isinstance(payload, dict) else None
            if (
                not isinstance(payload, dict)
                or not set(payload) <= {"sources", "name", "mode", "seed", "operation_id"}
                or not {"sources", "name", "mode", "seed"} <= set(payload)
                or not isinstance(sources, list)
                or len(sources) < 2
                or any(not isinstance(value, str) or not 1 <= len(value) <= 1024 for value in sources)
                or not isinstance(payload.get("name"), str)
                or not 1 <= len(payload["name"].strip()) <= 120
                or recording_dataset_dirname(payload["name"].strip()) != payload["name"].strip()
                or payload.get("mode") not in {"all", "equalized"}
                or type(payload.get("seed")) is not int
            ):
                raise _RequestError("invalid_payload", "Fusion start payload is invalid")
            _validate_optional_operation_id(payload)
        elif action == "dataset.fusion.cancel":
            if (
                not isinstance(payload, dict)
                or set(payload) not in (set(), {"operation_id"})
            ):
                raise _RequestError(
                    "invalid_payload",
                    "Fusion cancel payload must be empty or name an operation id",
                )
            _validate_optional_operation_id(payload)
        elif action == "training.config":
            training_keys = {"policy", "batch_size", "preset", "resume", "output_name"}
            if isinstance(payload, dict) and "checkpoint_interval" in payload:
                training_keys.add("checkpoint_interval")
            if isinstance(payload, dict) and "custom_steps" in payload:
                training_keys.add("custom_steps")
            if (
                not isinstance(payload, dict)
                or set(payload) != training_keys
                or not all(isinstance(payload[key], str) for key in ("policy", "batch_size", "preset", "output_name"))
                or not isinstance(payload["resume"], bool)
                or ("custom_steps" in payload and payload["custom_steps"] is not None and (type(payload["custom_steps"]) is not int or payload["custom_steps"] < 1))
                or (isinstance(payload, dict) and payload.get("preset") == "Custom" and (type(payload.get("custom_steps")) is not int or payload["custom_steps"] < 1))
                or ("checkpoint_interval" in payload and (
                    type(payload["checkpoint_interval"]) is not int
                    or not 1 <= payload["checkpoint_interval"] <= 10_000_000
                ))
                or not 1 <= len(payload["output_name"].strip()) <= 120
                or (payload.get("preset") != "Custom" and payload.get("preset") not in TRAINING_PRESETS)
            ):
                raise _RequestError("invalid_payload", "Training configuration is invalid")
        elif action == "training.start":
            if payload != {} and (
                not isinstance(payload, dict)
                or set(payload) != {"confirm_batch_change"}
                or not isinstance(payload["confirm_batch_change"], bool)
            ):
                raise _RequestError("invalid_payload", "Training start payload is invalid")
        elif action in {"checkpoint.select", "checkpoint.select_path"}:
            if (
                not isinstance(payload, dict)
                or set(payload) != ({"label"} if action == "checkpoint.select" else {"path"})
                or not isinstance(payload["label" if action == "checkpoint.select" else "path"], str)
                or not 1 <= len(payload["label" if action == "checkpoint.select" else "path"]) <= 1024
            ):
                raise _RequestError("invalid_payload", "Checkpoint selection is invalid")
        elif action in {"policy.start", "policy.pose", "server.reset_pose"}:
            if (
                not isinstance(payload, dict)
                or set(payload) != {"pose_notice_acknowledged"}
                or payload["pose_notice_acknowledged"] is not True
            ):
                raise _RequestError(
                    "invalid_payload",
                    "Robot movement notice must be explicitly acknowledged",
                )
        elif action == "policy.config":
            if (
                not isinstance(payload, dict)
                or set(payload) != {"task_instruction", "action_smoothing"}
                or not isinstance(payload["task_instruction"], str)
                or len(payload["task_instruction"].strip()) > 500
                or payload["action_smoothing"] not in {"off", "light", "balanced"}
            ):
                raise _RequestError(
                    "invalid_payload", "Policy inference configuration is invalid"
                )
        elif action in {"policy.environment.install", "policy.environment.uninstall"}:
            if not isinstance(payload, dict):
                raise _RequestError("invalid_payload", "Policy environment selection is invalid")
            allowed = (
                {"policy", "download_weights"}
                if action == "policy.environment.install"
                else {"policy"}
            )
            if set(payload) - allowed:
                raise _RequestError("invalid_payload", "Policy environment selection is invalid")
            if (
                not isinstance(payload["policy"], str)
                or not 1 <= len(payload["policy"].strip()) <= 120
            ):
                raise _RequestError("invalid_payload", "Policy environment selection is invalid")
            if "download_weights" in payload and not isinstance(payload["download_weights"], bool):
                raise _RequestError(
                    "invalid_payload",
                    "Policy environment download_weights must be a boolean",
                )
        elif action == "calibration.import":
            if (
                not isinstance(payload, dict)
                or set(payload) != {"filename", "content"}
                or not isinstance(payload["filename"], str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.json", payload["filename"])
                is None
                or not isinstance(payload["content"], dict)
                or len(json.dumps(payload["content"], separators=(",", ":"))) > 4096
            ):
                raise _RequestError("invalid_payload", "Calibration file is invalid")
        elif action == "calibration.delete":
            if payload != {"confirmed": True}:
                raise _RequestError(
                    "invalid_payload",
                    "Calibration deletion must be explicitly confirmed",
                )
        elif action in {
            "training.stop",
            "training.output.open",
            "policy.stop",
            "health.refresh",
            "health.repair",
            "health.certificates",
            "launcher.restart",
            "launcher.exit",
        }:
            if payload != {}:
                raise _RequestError("invalid_payload", "Command payload must be empty")
        elif payload != {}:
            raise _RequestError("invalid_payload", "Start/Stop payload must be empty")

        issued = _parse_rfc3339(envelope["issued_at"], "issued_at")
        expires = _parse_rfc3339(envelope["expires_at"], "expires_at")
        validity = (expires - issued).total_seconds()
        if not 0 < validity <= MAX_COMMAND_VALIDITY_SECONDS:
            raise _RequestError(
                "invalid_validity", "Command validity window is invalid"
            )
        now = self._clock()
        if now.tzinfo is None:
            raise RuntimeError("Supervisor API clock must be timezone-aware")
        now = now.astimezone(timezone.utc)
        if issued > now + timedelta(seconds=MAX_FUTURE_SKEW_SECONDS):
            raise _RequestError("future_command", "Command was issued in the future")
        if expires <= now:
            raise _RequestError("expired_command", "Command has expired")
        return envelope

    def _dispatch_command(self, action: str, envelope: dict) -> tuple[int, dict]:
        canonical = json.dumps(
            envelope, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256(f"{action}\n{canonical}".encode("utf-8")).hexdigest()
        now = self._clock().astimezone(timezone.utc)
        command_id = envelope["command_id"]
        with self._command_lock:
            self._prune_replays(now)
            prior = self._replay_cache.get(command_id)
            if prior is not None:
                prior_digest, prior_response, _expiry = prior
                if not secrets.compare_digest(digest, prior_digest):
                    raise _RequestError(
                        "replay_conflict",
                        "command_id was already used with different content",
                        status=409,
                    )
                replay = dict(prior_response)
                replay["original_status"] = replay["status"]
                replay["status"] = "already_applied"
                replay["revision"] = self.state_store.revision
                return 200, replay

            if envelope["expected_revision"] != self.state_store.revision:
                raise _RequestError(
                    "stale_revision",
                    "expected_revision does not match current state",
                    status=409,
                )
            result = self._command_dispatch(action, json.loads(canonical))
            if not isinstance(result, Mapping) or result.get("status") not in {
                "accepted",
                "rejected",
            }:
                raise RuntimeError("Dispatcher returned an invalid result")
            response = {
                "status": result["status"],
                "command_id": command_id,
                "revision": self.state_store.revision,
            }
            for key in ("reason_code", "operation_id", "message"):
                value = result.get(key)
                exposes_token = (
                    isinstance(value, str)
                    and isinstance(self._command_token, str)
                    and self._command_token in value
                )
                if (
                    value is not None
                    and isinstance(value, (str, int, bool))
                    and not exposes_token
                ):
                    response[key] = value
            expiry = _parse_rfc3339(envelope["expires_at"], "expires_at")
            self._replay_cache[command_id] = (digest, response, expiry)
            while len(self._replay_cache) > MAX_REPLAY_ENTRIES:
                self._replay_cache.popitem(last=False)
            return (202 if response["status"] == "accepted" else 409), response

    def _prune_replays(self, now: datetime) -> None:
        expired = [
            command_id
            for command_id, (_digest, _response, expiry) in self._replay_cache.items()
            if expiry <= now
        ]
        for command_id in expired:
            self._replay_cache.pop(command_id, None)


class _RequestError(ValueError):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key: {key}")
        result[key] = value
    return result


_RFC3339 = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


def _parse_rfc3339(value, field: str) -> datetime:
    if not isinstance(value, str) or not _RFC3339.fullmatch(value):
        raise _RequestError("invalid_timestamp", f"{field} must be RFC3339")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise _RequestError("invalid_timestamp", f"{field} must be RFC3339")
    return parsed.astimezone(timezone.utc)

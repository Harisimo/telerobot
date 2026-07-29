"""Loopback-only, read-only Phase 3.3a supervisor API core.

This reusable component is not auto-started or integrated with Tk. It exposes
no writes, events, TLS, authentication, hardware access, or secrets yet.
Callers must append only already-filtered/redacted launcher log lines.
"""

from __future__ import annotations

import json
import re
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlsplit

try:
    from .supervisor_state import SupervisorStateStore
except ImportError:  # Support direct imports with launcher/ on sys.path.
    from supervisor_state import SupervisorStateStore


DEFAULT_LOG_LIMIT = 100
MAX_LOG_LIMIT = 200


class FilteredLogBuffer:
    """Bounded, thread-safe log storage with process-local monotonic cursors."""

    def __init__(
        self,
        *,
        capacity: int = 500,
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
            self._cursor += 1
            self._entries.append((self._cursor, filtered))
            return self._cursor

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
    allow_reuse_address = True


class SupervisorAPIServer:
    """Cleanly startable/stoppable loopback HTTP server for supervisor reads."""

    def __init__(
        self,
        state_store: SupervisorStateStore,
        *,
        log_buffer: FilteredLogBuffer | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
    ):
        if host != "127.0.0.1":
            raise ValueError("Phase 3.3a API must bind to 127.0.0.1")
        if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
            raise ValueError("Port must be an integer from 0 to 65535")
        self.state_store = state_store
        self.log_buffer = log_buffer or FilteredLogBuffer()
        self.host = host
        self.port = port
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
            handler = self._handler_type()
            server = _LoopbackHTTPServer((self.host, self.port), handler)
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
                    self._json_error(400, exc.code, exc.message)
                except Exception:
                    self._json_error(500, "internal_error", "Request failed")

            def _handle_get(self):
                parsed = urlsplit(self.path)
                if parsed.path == "/healthz":
                    self._require_no_query(parsed.query)
                    self._json(200, {"status": "ok"})
                elif parsed.path == "/api/v1/snapshot":
                    self._require_no_query(parsed.query)
                    self._json(200, api.state_store.snapshot())
                elif parsed.path == "/api/v1/logs":
                    after, limit = self._parse_log_query(parsed.query)
                    self._json(200, api.log_buffer.read(after=after, limit=limit))
                else:
                    self._json_error(404, "not_found", "Unknown path")

            def do_HEAD(self):
                self._method_not_allowed()

            do_POST = do_HEAD
            do_PUT = do_HEAD
            do_PATCH = do_HEAD
            do_DELETE = do_HEAD
            do_OPTIONS = do_HEAD

            def _method_not_allowed(self):
                self._json_error(405, "method_not_allowed", "Only GET is supported")

            def send_error(self, code, _message=None, _explain=None):
                if code == 501:
                    self._method_not_allowed()
                else:
                    self._json_error(code, "http_error", "Request rejected")

            @staticmethod
            def _require_no_query(query):
                if query:
                    raise _RequestError("invalid_query", "Query is not allowed")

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

            def _json_error(self, status, code, message):
                self._json(status, {"error": {"code": code, "message": message}})

            def log_message(self, _format, *_args):
                return

        return Handler


class _RequestError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

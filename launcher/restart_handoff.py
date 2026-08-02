"""One-time, local-only authentication handoff for launcher restarts.

The dashboard's session cookie is deliberately bound to the supervisor token.
An intentional launcher restart may retain that token long enough for the
already-open page to reconnect.  The token is never put on a command line or
in a URL: the parent writes it to a randomly named, owner-only temporary file
which the successor consumes and removes exactly once.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path


HANDOFF_TTL_SECONDS = 30
_HANDOFF_ID_RE = re.compile(r"[0-9a-f]{32}")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,128}")


def _path(runtime_dir: str | Path, handoff_id: str) -> Path:
    if not isinstance(handoff_id, str) or _HANDOFF_ID_RE.fullmatch(handoff_id) is None:
        raise ValueError("Invalid restart handoff id")
    return Path(runtime_dir) / f".supervisor-restart-{handoff_id}.json"


def create_restart_handoff(
    runtime_dir: str | Path,
    command_token: str,
    *,
    clock=time.time,
) -> str:
    """Store a short-lived token for exactly one successor process."""
    if not isinstance(command_token, str) or _TOKEN_RE.fullmatch(command_token) is None:
        raise ValueError("Invalid supervisor command token")
    directory = Path(runtime_dir)
    directory.mkdir(parents=True, exist_ok=True)
    handoff_id = secrets.token_hex(16)
    path = _path(directory, handoff_id)
    payload = json.dumps(
        {"created_at": float(clock()), "token": command_token},
        separators=(",", ":"),
    ).encode("utf-8")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    # POSIX enforces this mode.  On Windows it still avoids accidentally
    # inheriting a permissive mode; the file remains in the user's runtime dir.
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return handoff_id


def consume_restart_handoff(
    runtime_dir: str | Path,
    handoff_id: str | None,
    *,
    clock=time.time,
) -> str | None:
    """Return a valid unexpired token and remove its handoff file.

    Invalid, expired, and malformed handoffs are all consumed so a supplied
    handoff id cannot be retried indefinitely.
    """
    try:
        path = _path(runtime_dir, handoff_id)
    except ValueError:
        return None
    try:
        with path.open("rb") as source:
            raw = source.read(1024)
    except OSError:
        return None
    finally:
        try:
            path.unlink()
        except OSError:
            pass
    try:
        decoded = json.loads(raw.decode("utf-8"))
        if set(decoded) != {"created_at", "token"}:
            return None
        created_at = decoded["created_at"]
        token = decoded["token"]
        if isinstance(created_at, bool) or not isinstance(created_at, (int, float)):
            return None
        age = float(clock()) - float(created_at)
        if not 0 <= age <= HANDOFF_TTL_SECONDS:
            return None
        if not isinstance(token, str) or _TOKEN_RE.fullmatch(token) is None:
            return None
        return token
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def discard_restart_handoff(runtime_dir: str | Path, handoff_id: str) -> None:
    """Best-effort cleanup when the successor cannot be spawned."""
    try:
        _path(runtime_dir, handoff_id).unlink()
    except (OSError, ValueError):
        pass

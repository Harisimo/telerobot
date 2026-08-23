"""Single-instance ownership for the native Linux launcher."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import TextIO


class LinuxInstanceGuard:
    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def close(self) -> None:
        stream = self._stream
        if stream.closed:
            return
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()

    def __enter__(self):
        return self

    def __exit__(self, _type, _value, _traceback):
        self.close()


def acquire_linux_instance(lock_path: str | Path) -> LinuxInstanceGuard | None:
    """Acquire one nonblocking advisory lock, or return ``None`` if owned."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        stream.close()
        return None
    stream.seek(0)
    stream.truncate()
    stream.write(str(os.getpid()))
    stream.flush()
    return LinuxInstanceGuard(stream)

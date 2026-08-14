"""Bounded forwarding of filtered supervisor logs to the local WebXR UI."""

from __future__ import annotations

import json
import ssl
import threading
import urllib.request
from collections.abc import Callable


class WebXRLogMirror:
    def __init__(self, log_buffer: Callable[[], object], *, urlopen=urllib.request.urlopen):
        if not callable(log_buffer) or not callable(urlopen):
            raise TypeError("log mirror dependencies must be callable")
        self._log_buffer = log_buffer
        self._urlopen = urlopen
        self._stop = threading.Event()
        self._thread = None
        self._secret = ""

    def start(self, action_secret: str) -> None:
        if not isinstance(action_secret, str) or not action_secret:
            raise ValueError("action secret is required")
        self.stop()
        self._secret = action_secret
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="telerobot-webxr-log-mirror", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._thread = None
        self._secret = ""

    def _run(self) -> None:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        cursor = 0
        endpoint = "https://127.0.0.1:8765/api/control-terminal"
        while not self._stop.is_set():
            payload = self._log_buffer().read(after=cursor, limit=200)
            entries = payload.get("entries", [])
            if not entries:
                self._stop.wait(0.1)
                continue
            request = urllib.request.Request(
                endpoint,
                data=json.dumps({
                    "lines": [str(item.get("line", "")) for item in entries]
                }).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Telerobot-Action-Secret": self._secret,
                },
            )
            try:
                with self._urlopen(request, timeout=2.0, context=context) as response:
                    if getattr(response, "status", 200) != 200:
                        raise OSError("WebXR log mirror rejected")
            except Exception:
                self._stop.wait(0.5)
                continue
            cursor = int(payload.get("next_cursor", cursor))

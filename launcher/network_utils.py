"""Small platform-neutral network helpers for launcher composition."""

from __future__ import annotations

import socket


def local_lan_ip() -> str:
    """Return the route-selected LAN address without sending application data."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return str(probe.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()

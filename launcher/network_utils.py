"""Small platform-neutral network helpers for launcher composition."""

from __future__ import annotations

import ipaddress
import os
import socket


def local_lan_ip() -> str:
    """Return the route-selected LAN address without sending application data."""
    configured = os.environ.get("TELEROBOT_LAN_IP", "").strip()
    if configured:
        try:
            address = ipaddress.ip_address(configured)
        except ValueError:
            pass
        else:
            if address.version == 4:
                return str(address)
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return str(probe.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()

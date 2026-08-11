"""Shared localhost WebSocket transport for backend helper commands."""

import asyncio
import json
import ssl


def local_ssl_context():
    """Trust TeLeRobot's localhost-only self-signed backend certificate."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


async def exchange(
    protocol, request, *, timeout, ping_timeout=5, open_timeout=None
):
    """Send one JSON request over a short-lived localhost connection."""
    import websockets

    kwargs = {"ping_timeout": ping_timeout}
    if open_timeout is not None:
        kwargs["open_timeout"] = open_timeout
    if protocol == "wss":
        kwargs["ssl"] = local_ssl_context()
    async with websockets.connect(
        f"{protocol}://127.0.0.1:8080", **kwargs
    ) as websocket:
        await websocket.send(json.dumps(request, allow_nan=False))
        message = await asyncio.wait_for(websocket.recv(), timeout=timeout)
        return json.loads(message)

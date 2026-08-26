"""Server exports with optional WebXR dependencies kept lazy.

The authenticated WebSocket safety server has no WebRTC dependency. Keep the
WebXR import behind ``__getattr__`` so read-only WebSocket tests and helpers
remain importable in minimal environments while the normal WebXR entrypoint
still exposes the same public names.
"""

from telerobot.server.websocket_server import WebSocketServer, setup_websocket_server

__all__ = [
    "CameraStreamTrack",
    "WebXRServer",
    "create_ssl_context",
    "create_webxr_server",
    "setup_webxr_server",
    "WebSocketServer",
    "setup_websocket_server",
]

_WEBXR_EXPORTS = frozenset({
    "CameraStreamTrack",
    "WebXRServer",
    "create_ssl_context",
    "create_webxr_server",
    "setup_webxr_server",
})


def __getattr__(name: str):
    if name not in _WEBXR_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from telerobot.server import webxr_server

    value = getattr(webxr_server, name)
    globals()[name] = value
    return value

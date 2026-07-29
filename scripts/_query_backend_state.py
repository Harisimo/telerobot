#!/usr/bin/env python3
"""Read authoritative dataset state from the localhost-only backend."""

import asyncio
import json
import ssl


def _ssl_context():
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


async def _query(protocol):
    import websockets

    kwargs = {"ping_timeout": 5, "open_timeout": 3}
    if protocol == "wss":
        kwargs["ssl"] = _ssl_context()
    async with websockets.connect(
        f"{protocol}://127.0.0.1:8080", **kwargs
    ) as websocket:
        await websocket.send(json.dumps({"type": "get_dataset_state"}))
        response = json.loads(await asyncio.wait_for(websocket.recv(), timeout=3))
        if response.get("type") != "dataset_state":
            raise RuntimeError("Unexpected backend response")
        if not isinstance(response.get("configured"), bool):
            raise RuntimeError("Missing configured state")
        if not isinstance(response.get("recording"), bool):
            raise RuntimeError("Missing recording state")
        return response


async def _run():
    errors = []
    for protocol in ("wss", "ws"):
        try:
            return await _query(protocol)
        except Exception as exc:
            errors.append(f"{protocol}: {type(exc).__name__}")
    raise RuntimeError("; ".join(errors))


def main():
    try:
        report = asyncio.run(_run())
    except Exception as exc:
        print(json.dumps({"type": "error", "error": str(exc)}))
        raise SystemExit(1)
    print(json.dumps(report, allow_nan=False))


if __name__ == "__main__":
    main()

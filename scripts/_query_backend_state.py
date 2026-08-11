#!/usr/bin/env python3
"""Read authoritative dataset state from the localhost-only backend."""

import asyncio
import json

from backend_client import exchange


async def _query(protocol):
    response = await exchange(
        protocol,
        {"type": "get_dataset_state"},
        timeout=3,
        open_timeout=3,
    )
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

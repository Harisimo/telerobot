#!/usr/bin/env python3
"""Preview or execute one confirmed return to the captured server-start pose."""

import argparse
import asyncio
import json
import ssl
import sys


def _ssl_context():
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


async def _exchange(protocol, request, timeout=15):
    import websockets

    kwargs = {"ping_timeout": 5}
    if protocol == "wss":
        kwargs["ssl"] = _ssl_context()
    async with websockets.connect(
        f"{protocol}://127.0.0.1:8080", **kwargs
    ) as websocket:
        await websocket.send(json.dumps(request, allow_nan=False))
        return json.loads(await asyncio.wait_for(websocket.recv(), timeout=timeout))


async def _select_protocol():
    errors = []
    for protocol in ("wss", "ws"):
        try:
            response = await _exchange(protocol, {"type": "get_observation"})
            if isinstance(response, dict) and isinstance(response.get("data"), dict):
                return protocol
            errors.append(f"{protocol}: invalid observation response")
        except Exception as exc:
            errors.append(f"{protocol}: {type(exc).__name__}")
    raise RuntimeError("Could not connect to backend (" + ", ".join(errors) + ")")


async def _run(preview, request=None):
    protocol = await _select_protocol()
    if preview:
        response = await _exchange(protocol, {"type": "get_reset_preview"})
        if not isinstance(response, dict) or response.get("type") != "reset_preview":
            raise RuntimeError(response.get("message", "Reset preview failed"))
        return {"passed": True, "preview": response, "motor_commands_sent": 0}

    print("[progress] Starting confirmed soft reset...", flush=True)
    try:
        response = await _exchange(protocol, request, timeout=20)
    except Exception as exc:
        return {
            "passed": False,
            "error": f"Reset result unknown: {type(exc).__name__}",
            "motor_commands_sent": "unknown_sequence",
        }
    if (
        not isinstance(response, dict)
        or response.get("type") != "reset_completed"
        or response.get("status") != "ok"
        or response.get("request_id") != request.get("request_id")
    ):
        return {
            "passed": False,
            "error": response.get("message", "Backend did not confirm reset completion"),
            "backend_response": response,
            "motor_commands_sent": response.get("motor_commands_sent", "unknown_sequence")
            if isinstance(response, dict)
            else "unknown_sequence",
        }
    return {
        "passed": True,
        "after_state": response.get("after_state"),
        "target_state": response.get("target_state"),
        "max_target_error": response.get("max_target_error"),
        "motor_commands_sent": response.get("motor_commands_sent"),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    try:
        request = None if args.preview else json.loads(sys.stdin.read())
        if not args.preview and not isinstance(request, dict):
            raise ValueError("Reset request must be supplied on standard input")
        report = asyncio.run(_run(args.preview, request))
    except Exception as exc:
        report = {"passed": False, "error": str(exc), "motor_commands_sent": 0}
    print("__RESET_JSON_START__")
    print(json.dumps(report, allow_nan=False))
    print("__RESET_JSON_END__")
    raise SystemExit(0 if report.get("passed") else 1)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Preview or execute one confirmed dataset-derived pose transition."""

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


async def _exchange(protocol, request, timeout=20):
    import websockets

    kwargs = {"ping_timeout": 5}
    if protocol == "wss":
        kwargs["ssl"] = _ssl_context()
    async with websockets.connect(
        f"{protocol}://127.0.0.1:8080", **kwargs
    ) as websocket:
        await websocket.send(json.dumps(request, allow_nan=False))
        return json.loads(await asyncio.wait_for(websocket.recv(), timeout=timeout))


async def _protocol():
    for protocol in ("wss", "ws"):
        try:
            response = await _exchange(protocol, {"type": "get_observation"})
            if isinstance(response.get("data"), dict):
                return protocol
        except Exception:
            pass
    raise RuntimeError("Could not connect to backend")


async def _run(preview, target, digest, request):
    protocol = await _protocol()
    if preview:
        response = await _exchange(
            protocol,
            {
                "type": "get_dataset_pose_preview",
                "target_state": target,
                "dataset_digest": digest,
            },
        )
        if response.get("type") != "dataset_pose_preview":
            raise RuntimeError(response.get("message", "Dataset-pose preview failed"))
        return {"passed": True, "preview": response, "motor_commands_sent": 0}

    print("[progress] Moving to recorded dataset start pose...", flush=True)
    try:
        response = await _exchange(protocol, request, timeout=25)
    except Exception as exc:
        return {
            "passed": False,
            "error": f"Dataset-pose result unknown: {type(exc).__name__}",
            "motor_commands_sent": "unknown_sequence",
        }
    passed = (
        response.get("type") == "dataset_pose_completed"
        and response.get("status") == "ok"
        and response.get("request_id") == request.get("request_id")
    )
    return {
        "passed": passed,
        "error": None if passed else response.get("message", "Transition failed"),
        "after_state": response.get("after_state"),
        "target_state": response.get("target_state"),
        "max_target_error": response.get("max_target_error"),
        "motor_commands_sent": response.get("motor_commands_sent", "unknown_sequence"),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--target-json", required=True)
    parser.add_argument("--dataset-digest", required=True)
    args = parser.parse_args()
    try:
        target = json.loads(args.target_json)
        request = None if args.preview else json.loads(sys.stdin.read())
        report = asyncio.run(
            _run(args.preview, target, args.dataset_digest, request)
        )
    except Exception as exc:
        report = {"passed": False, "error": str(exc), "motor_commands_sent": 0}
    print("__DATASET_POSE_JSON_START__")
    print(json.dumps(report, allow_nan=False))
    print("__DATASET_POSE_JSON_END__")
    raise SystemExit(0 if report.get("passed") else 1)


if __name__ == "__main__":
    main()

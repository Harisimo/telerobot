#!/usr/bin/env python3
"""Send one pre-authorized gripper request and verify its acknowledgement."""

import asyncio
import json
import math
import ssl
import sys
import time


JOINT_ORDER = (
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
)


def _ssl_context():
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


async def _exchange(protocol, request):
    import websockets

    kwargs = {"ping_timeout": 5}
    if protocol == "wss":
        kwargs["ssl"] = _ssl_context()
    async with websockets.connect(
        f"{protocol}://127.0.0.1:8080", **kwargs
    ) as websocket:
        await websocket.send(json.dumps(request, allow_nan=False))
        response = await asyncio.wait_for(websocket.recv(), timeout=10)
        return json.loads(response)


async def _select_protocol():
    """Probe read-only before sending; never fall back after a motor request."""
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


def _validate_ack(response, request_id):
    expected = {
        "type": "gripper_action_sent",
        "status": "ok",
        "request_id": request_id,
        "motor_commands_sent": 1,
    }
    if response != expected:
        raise RuntimeError("Backend did not return the exact one-command acknowledgement")


def _extract_completed_state(response, request_id):
    expected_keys = {
        "type",
        "status",
        "request_id",
        "after_state",
        "motor_commands_sent",
    }
    if (
        not isinstance(response, dict)
        or set(response) != expected_keys
        or response.get("type") != "gripper_action_completed"
        or response.get("status") != "ok"
        or response.get("request_id") != request_id
        or response.get("motor_commands_sent") != 1
    ):
        raise RuntimeError("Backend did not complete the matching gripper interlock")

    values = response.get("after_state")
    if not isinstance(values, list) or len(values) != len(JOINT_ORDER):
        raise RuntimeError("After-state is missing required .pos values")
    state = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RuntimeError("After-state contains a non-numeric .pos value")
        value = float(value)
        if not math.isfinite(value):
            raise RuntimeError("After-state contains a non-finite .pos value")
        state.append(value)
    return state


def _emit(report):
    print("__GRIPPER_EXEC_JSON_START__")
    print(json.dumps(report, allow_nan=False))
    print("__GRIPPER_EXEC_JSON_END__")


async def _run(request):
    protocol = await _select_protocol()
    print("[progress] Sending command...", flush=True)

    # This exchange is attempted exactly once. Any exception after send starts is
    # an unknown result and must never trigger a retry or protocol fallback.
    try:
        response = await _exchange(protocol, request)
    except Exception as exc:
        return {
            "passed": False,
            "error": f"Command result unknown: {type(exc).__name__}",
            "motor_commands_sent": "unknown",
        }

    if not isinstance(response, dict):
        return {
            "passed": False,
            "error": "Backend returned an invalid command response",
            "motor_commands_sent": "unknown",
        }
    if response.get("motor_commands_sent") == "unknown":
        return {
            "passed": False,
            "error": response.get("message", "Backend reported an unknown result"),
            "backend_response": response,
            "motor_commands_sent": "unknown",
        }

    try:
        _validate_ack(response, request["request_id"])
    except Exception as exc:
        return {
            "passed": False,
            "error": str(exc),
            "backend_response": response,
            "motor_commands_sent": response.get("motor_commands_sent", "unknown"),
        }

    print("[progress] Command acknowledged, verifying after state...", flush=True)
    time.sleep(0.5)
    try:
        completion = {
            "type": "complete_gripper_action",
            "request_id": request["request_id"],
            "signature": request["signature"],
        }
        completion_response = await _exchange(protocol, completion)
        after_state = _extract_completed_state(
            completion_response, request["request_id"]
        )
    except Exception as exc:
        return {
            "passed": False,
            "error": f"Command acknowledged but after-state failed: {exc}",
            "backend_response": response,
            "motor_commands_sent": 1,
        }

    return {
        "passed": True,
        "after_state": after_state,
        "backend_response": response,
        "motor_commands_sent": 1,
    }


def main():
    try:
        if len(sys.argv) != 1:
            raise ValueError("Gripper request must be supplied on standard input")
        request = json.loads(sys.stdin.read())
        if not isinstance(request, dict):
            raise ValueError("Gripper request must be a JSON object")
        request_id = request.get("request_id")
        if not isinstance(request_id, str):
            raise ValueError("Gripper request ID is missing")
        print("[progress] Import OK", flush=True)
        report = asyncio.run(_run(request))
    except Exception as exc:
        report = {
            "passed": False,
            "error": str(exc),
            "motor_commands_sent": 0,
        }

    _emit(report)
    raise SystemExit(0 if report.get("passed") else 1)


if __name__ == "__main__":
    main()

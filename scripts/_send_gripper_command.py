#!/usr/bin/env python3
"""Send one gripper command via WebSocket. Called from launcher execution phase."""

import json, sys, asyncio


async def send_action_ws(action_dict):
    import ssl
    import websockets

    for proto, use_ssl in [("wss", True), ("ws", False)]:
        try:
            if use_ssl:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                async with websockets.connect(
                    f"{proto}://127.0.0.1:8080", ssl=ctx, ping_timeout=5
                ) as ws:
                    await ws.send(
                        json.dumps({"type": "send_action", "action": action_dict})
                    )
                    return json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            else:
                async with websockets.connect(
                    f"{proto}://127.0.0.1:8080", ping_timeout=5
                ) as ws:
                    await ws.send(
                        json.dumps({"type": "send_action", "action": action_dict})
                    )
                    return json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        except:
            continue
    return {"error": "Could not connect to backend"}


async def read_state_ws():
    import ssl
    import websockets

    for proto, use_ssl in [("wss", True), ("ws", False)]:
        try:
            if use_ssl:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                async with websockets.connect(
                    f"{proto}://127.0.0.1:8080", ssl=ctx, ping_timeout=5
                ) as ws:
                    await ws.send(json.dumps({"type": "get_observation"}))
                    return json.loads(
                        await asyncio.wait_for(ws.recv(), timeout=10)
                    ).get("data", {})
            else:
                async with websockets.connect(
                    f"{proto}://127.0.0.1:8080", ping_timeout=5
                ) as ws:
                    await ws.send(json.dumps({"type": "get_observation"}))
                    return json.loads(
                        await asyncio.wait_for(ws.recv(), timeout=10)
                    ).get("data", {})
        except:
            continue
    return {}


def main():
    action_json = sys.argv[1]
    action = json.loads(action_json)

    print("[progress] Import OK", flush=True)
    print("[progress] Sending command...", flush=True)

    result = asyncio.run(send_action_ws(action))

    if result.get("error"):
        print(
            json.dumps(
                {"passed": False, "error": result["error"], "motor_commands_sent": 0}
            )
        )
        sys.exit(1)

    print("[progress] Command sent, reading after state...", flush=True)
    import time

    time.sleep(0.5)
    after = asyncio.run(read_state_ws())

    joint_order = [
        "shoulder_pan.pos",
        "shoulder_lift.pos",
        "elbow_flex.pos",
        "wrist_flex.pos",
        "wrist_roll.pos",
        "gripper.pos",
    ]
    after_state = [float(after.get(k, 0)) for k in joint_order]

    report = {
        "passed": True,
        "after_state": after_state,
        "backend_response": result,
        "motor_commands_sent": 1,
    }
    print("__GRIPPER_EXEC_JSON_START__")
    print(json.dumps(report))
    print("__GRIPPER_EXEC_JSON_END__")
    sys.exit(0)


if __name__ == "__main__":
    main()

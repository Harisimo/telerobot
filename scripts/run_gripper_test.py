#!/usr/bin/env python3
"""Gripper-Only Test: one clamped gripper command. Zero arm movement. No autonomous rollout."""

import json, sys, argparse, asyncio, time
from pathlib import Path

JOINT_ORDER = [
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
]


async def get_observation_ws():
    import ssl
    import websockets

    for protocol, use_ssl in [("wss", True), ("ws", False)]:
        try:
            if use_ssl:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                async with websockets.connect(
                    f"{protocol}://127.0.0.1:8080", ssl=ctx, ping_timeout=5
                ) as ws:
                    await ws.send(json.dumps({"type": "get_observation"}))
                    return json.loads(
                        await asyncio.wait_for(ws.recv(), timeout=10)
                    ).get("data", {})
            else:
                async with websockets.connect(
                    f"{protocol}://127.0.0.1:8080", ping_timeout=5
                ) as ws:
                    await ws.send(json.dumps({"type": "get_observation"}))
                    return json.loads(
                        await asyncio.wait_for(ws.recv(), timeout=10)
                    ).get("data", {})
        except:
            continue
    return {}


async def send_command_ws(action_dict):
    import ssl
    import websockets

    for protocol, use_ssl in [("wss", True), ("ws", False)]:
        try:
            if use_ssl:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                async with websockets.connect(
                    f"{protocol}://127.0.0.1:8080", ssl=ctx
                ) as ws:
                    await ws.send(
                        json.dumps({"type": "send_action", "action": action_dict})
                    )
                    resp = await asyncio.wait_for(ws.recv(), timeout=10)
                    return json.loads(resp)
            else:
                async with websockets.connect(f"{protocol}://127.0.0.1:8080") as ws:
                    await ws.send(
                        json.dumps({"type": "send_action", "action": action_dict})
                    )
                    return json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        except:
            continue
    return {"error": "Could not send command"}


def build_state_list(obs_data):
    state_list = obs_data.get("observation.state")
    if state_list is not None:
        return state_list
    values = []
    for key in JOINT_ORDER:
        val = obs_data.get(key)
        if val is None:
            return None
        values.append(float(val))
    return values


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--max-delta", type=float, default=10.0)
    parser.add_argument("--cam-map", type=str, default="{}")
    parser.add_argument("--camera-mode", type=str, default="direct_wsl")
    parser.add_argument("--wsl-cameras", type=str, default="{}")
    parser.add_argument("--bridge-cams", type=str, default="{}")
    args = parser.parse_args()

    # Resolve checkpoint
    ckpt = args.checkpoint.resolve()
    pm = ckpt / "pretrained_model"
    policy_path = pm if (pm / "config.json").exists() else ckpt

    import torch
    from lerobot.policies.diffusion.modeling_diffusion import DiffusionPolicy

    print("[progress] Loading checkpoint...", flush=True)
    policy = DiffusionPolicy.from_pretrained(str(policy_path))
    policy.eval()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    if device == "cuda":
        policy.cuda()

    # Read BEFORE state
    print("[progress] Reading current robot state...", flush=True)
    obs_data = asyncio.run(get_observation_ws())
    before_list = build_state_list(obs_data)
    if before_list is None:
        result = {
            "passed": False,
            "error": "No state",
            "obs_keys": list(obs_data.keys()),
            "motor_commands_sent": 0,
        }
        print("__GRIPPER_JSON_START__")
        print(json.dumps(result))
        print("__GRIPPER_JSON_END__")
        sys.exit(1)

    # Build policy obs (state + cameras from WebSocket)
    state_tensor = torch.tensor(
        before_list, dtype=torch.float32, device=device
    ).unsqueeze(0)
    policy_obs = {"observation.state": state_tensor}

    # Camera frames from WebSocket
    cam_map = json.loads(args.cam_map)
    cameras_data = obs_data.get("cameras", {})
    for live_name, cam_info in cameras_data.items():
        target = cam_map.get(live_name)
        if target is None:
            if "right_wrist" in live_name:
                target = "wrist"
            elif "overhead" in live_name:
                target = "overhead"
        if target is None:
            continue
        mapped = f"observation.images.{target}"
        if cam_info.get("encoding") == "jpeg_base64" and cam_info.get("data"):
            import base64, numpy as np, cv2

            frame = cv2.imdecode(
                np.frombuffer(base64.b64decode(cam_info["data"]), np.uint8),
                cv2.IMREAD_COLOR,
            )
            if frame is not None:
                torch_frame = (
                    torch.from_numpy(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).float()
                    / 255.0
                )
                if torch_frame.shape[-1] == 3:
                    torch_frame = torch_frame.permute(2, 0, 1)
                policy_obs[mapped] = torch_frame.unsqueeze(0).to(device)

    # Run inference
    print("[progress] Running inference...", flush=True)
    with torch.no_grad():
        action = policy.select_action(policy_obs)
    action = action.cpu().squeeze(0).tolist()
    all_finite = all(abs(v) != float("inf") and v == v for v in action)

    if not all_finite or len(action) != 6:
        print("__GRIPPER_JSON_START__")
        print(
            json.dumps(
                {
                    "passed": False,
                    "error": "Non-finite inference",
                    "action": action,
                    "motor_commands_sent": 0,
                }
            )
        )
        print("__GRIPPER_JSON_END__")
        sys.exit(1)

    # Build command: hold arm joints, apply clamped gripper
    raw_gripper = action[5]
    current_gripper = before_list[5] if len(before_list) > 5 else 0
    clamped_gripper = max(
        -1.0, min(1.0, current_gripper + (raw_gripper * args.max_delta / 100.0))
    )

    action_dict = {}
    for i, name in enumerate(JOINT_ORDER):
        if i == 5:
            action_dict[name] = clamped_gripper
        else:
            action_dict[name] = before_list[i]

    print(f"[progress] Current gripper: {current_gripper:.4f}", flush=True)
    print(f"[progress] Predicted raw: {raw_gripper:.4f}", flush=True)
    print(f"[progress] Clamped target: {clamped_gripper:.4f}", flush=True)
    print(f"[progress] Delta: {abs(clamped_gripper - current_gripper):.4f}", flush=True)

    # Send command via WebSocket
    print("[progress] Sending one command...", flush=True)
    result = asyncio.run(send_command_ws(action_dict))

    # Read AFTER state
    time.sleep(0.5)
    after_data = asyncio.run(get_observation_ws())
    after_list = build_state_list(after_data) or [0] * 6

    # Compute drift
    arm_drift = [abs(after_list[i] - before_list[i]) for i in range(5)]
    max_drift = max(arm_drift) if arm_drift else 0

    passed = max_drift < 2.0 and result.get("status") != "error"

    report = {
        "passed": passed,
        "before_state": before_list,
        "after_state": after_list,
        "arm_drift": arm_drift,
        "max_arm_drift": round(max_drift, 4),
        "gripper_before": round(before_list[5], 4),
        "gripper_target": round(clamped_gripper, 4),
        "gripper_after": round(after_list[5], 4),
        "gripper_delta": round(abs(clamped_gripper - before_list[5]), 4),
        "max_allowed_delta": args.max_delta,
        "command": action_dict,
        "backend_response": result,
        "motor_commands_sent": 1,
    }
    print("__GRIPPER_JSON_START__")
    print(json.dumps(report))
    print("__GRIPPER_JSON_END__")


if __name__ == "__main__":
    main()

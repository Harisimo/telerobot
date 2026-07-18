#!/usr/bin/env python3
"""Gripper-Only Test: preparation only. No motor commands in this run."""

import json, sys, argparse, asyncio, time, traceback as _tb
from pathlib import Path

JOINT_ORDER = [
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
]
JOINT_NAMES = [
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
    "gripper",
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
                    d = json.loads(await asyncio.wait_for(ws.recv(), timeout=10)).get(
                        "data", {}
                    )
                    return d
            else:
                async with websockets.connect(
                    f"{protocol}://127.0.0.1:8080", ping_timeout=5
                ) as ws:
                    await ws.send(json.dumps({"type": "get_observation"}))
                    d = json.loads(await asyncio.wait_for(ws.recv(), timeout=10)).get(
                        "data", {}
                    )
                    return d
        except:
            continue
    return {}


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


def emit_failure(stage, error, exc_type="Exception", tb=""):
    print("__GRIPPER_JSON_START__")
    print(
        json.dumps(
            {
                "passed": False,
                "stage": stage,
                "error": error,
                "exception_type": exc_type,
                "traceback": tb[-2000:],
                "motor_commands_sent": 0,
            }
        )
    )
    print("__GRIPPER_JSON_END__")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--max-delta", type=float, default=10.0)
    parser.add_argument("--camera-mode", type=str, default="direct_wsl")
    args = parser.parse_args()

    # Stage: loading_checkpoint
    print("[progress] Loading checkpoint...", flush=True)
    ckpt = args.checkpoint.resolve()
    pm = ckpt / "pretrained_model"
    policy_path = pm if (pm / "config.json").exists() else ckpt
    if not (policy_path / "config.json").exists():
        emit_failure("loading_checkpoint", f"Checkpoint not found at {policy_path}")
        sys.exit(1)

    with open(policy_path / "config.json", encoding="utf-8") as f:
        cfg = json.load(f)
    policy_type = cfg.get("type")
    if policy_type not in {"act", "diffusion"}:
        emit_failure(
            "loading_checkpoint", f"Unsupported policy type: {policy_type}"
        )
        sys.exit(1)

    import torch
    from lerobot.policies.factory import get_policy_class, make_pre_post_processors

    policy = get_policy_class(policy_type).from_pretrained(str(policy_path))
    policy.eval()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    if device == "cuda":
        policy.cuda()
    preprocessor, postprocessor = make_pre_post_processors(
        policy_cfg=policy.config,
        pretrained_path=str(policy_path),
        preprocessor_overrides={"device_processor": {"device": device}},
    )

    # Read checkpoint config for camera expectations
    expected_cam_keys = [
        k.replace("observation.images.", "")
        for k in cfg.get("input_features", {})
        if k.startswith("observation.images.")
    ]
    expected_cam_shapes = {}
    for k, v in cfg.get("input_features", {}).items():
        if k.startswith("observation.images."):
            name = k.replace("observation.images.", "")
            shape = v.get("shape", [])
            if len(shape) == 3:
                expected_cam_shapes[name] = tuple(shape)

    # Stage: requesting_observation
    print("[progress] Requesting observation from backend...", flush=True)
    obs_data = asyncio.run(get_observation_ws())
    if not obs_data:
        emit_failure("requesting_observation", "No observation data from backend")
        sys.exit(1)

    before_list = build_state_list(obs_data)
    if before_list is None:
        emit_failure(
            "requesting_observation",
            f"No state in observation. Keys: {list(obs_data.keys())}",
        )
        sys.exit(1)

    # Stage: building_policy_input
    print("[progress] Building policy input...", flush=True)
    state_tensor = torch.tensor(before_list, dtype=torch.float32)
    policy_obs = {"observation.state": state_tensor}

    # Camera frames (same path as run_live_inference.py)
    cameras_data = obs_data.get("cameras", {})
    camera_shapes = {}
    cam_map = {}
    for live_name in cameras_data:
        target = None
        if "right_wrist" in live_name and "wrist" in expected_cam_keys:
            target = "wrist"
        elif "overhead" in live_name and "overhead" in expected_cam_keys:
            target = "overhead"
        elif live_name in expected_cam_keys:
            target = live_name
        if not target:
            continue
        cam_map[live_name] = target

        cam_info = cameras_data[live_name]
        if cam_info.get("encoding") == "jpeg_base64" and cam_info.get("data"):
            import base64, numpy as np, cv2

            frame = cv2.imdecode(
                np.frombuffer(base64.b64decode(cam_info["data"]), np.uint8),
                cv2.IMREAD_COLOR,
            )
            if frame is not None:
                # Resize to expected dims
                if target in expected_cam_shapes:
                    chw = expected_cam_shapes[target]
                    frame = cv2.resize(frame, (chw[2], chw[1]))
                frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                torch_frame = torch.from_numpy(frame).float() / 255.0
                if torch_frame.shape[-1] == 3:
                    torch_frame = torch_frame.permute(2, 0, 1)
                mapped = f"observation.images.{target}"
                policy_obs[mapped] = torch_frame
                camera_shapes[live_name] = list(torch_frame.shape)

    print(f"[progress] policy_obs keys: {list(policy_obs.keys())}", flush=True)

    # Stage: running_inference
    print("[progress] Running inference...", flush=True)
    try:
        with torch.no_grad():
            processed_obs = preprocessor(policy_obs)
            normalized_action_batch = policy.select_action(processed_obs)
    except Exception as e:
        emit_failure("running_inference", str(e), type(e).__name__, _tb.format_exc())
        sys.exit(1)

    normalized_action = normalized_action_batch.cpu().squeeze(0)
    if normalized_action.dim() == 0:
        normalized_action = normalized_action.unsqueeze(0)
    normalized_action_list = normalized_action.tolist()
    if not isinstance(normalized_action_list, list):
        normalized_action_list = [normalized_action_list]
    if len(normalized_action_list) != 6:
        emit_failure(
            "running_inference", f"Action shape {len(normalized_action_list)} != 6"
        )
        sys.exit(1)
    if not all(abs(v) != float("inf") and v == v for v in normalized_action_list):
        emit_failure(
            "running_inference",
            f"Non-finite normalized action values: {normalized_action_list}",
        )
        sys.exit(1)

    # Stage: postprocessing_gripper
    print("[progress] Applying saved checkpoint postprocessor...", flush=True)
    try:
        unnormalized = postprocessor(normalized_action_batch)
    except Exception as e:
        emit_failure(
            "postprocessing_gripper", str(e), type(e).__name__, _tb.format_exc()
        )
        sys.exit(1)
    unnormalized = unnormalized.cpu().squeeze(0)
    if unnormalized.dim() == 0:
        unnormalized = unnormalized.unsqueeze(0)
    unnormalized_list = unnormalized.tolist()
    if len(unnormalized_list) != 6 or not all(
        abs(v) != float("inf") and v == v for v in unnormalized_list
    ):
        emit_failure(
            "postprocessing_gripper",
            f"Invalid postprocessed action values: {unnormalized_list}",
        )
        sys.exit(1)

    raw_gripper = unnormalized_list[5]
    current_gripper = before_list[5]
    raw_delta = raw_gripper - current_gripper
    clamped_delta = max(-args.max_delta, min(args.max_delta, raw_delta))
    final_target = current_gripper + clamped_delta

    print(
        f"[progress] Normalized gripper: {normalized_action_list[5]:.4f}",
        flush=True,
    )
    print(f"[progress] Postprocessed target: {raw_gripper:.4f}", flush=True)
    print(f"[progress] Current gripper: {current_gripper:.4f}", flush=True)
    print(f"[progress] Unclamped delta: {raw_delta:.4f}", flush=True)
    print(
        f"[progress] Clamped delta ({args.max_delta}): {clamped_delta:.4f}", flush=True
    )
    print(f"[progress] Final target: {final_target:.4f}", flush=True)

    # Build proposed command (hold arm joints)
    proposed = {}
    for i, name in enumerate(JOINT_ORDER):
        if i == 5:
            proposed[name] = final_target
        else:
            proposed[name] = before_list[i]

    # Verify arm joints
    arm_drift = [
        abs(proposed[name] - before_list[i])
        for i, name in enumerate(JOINT_ORDER)
        if i < 5
    ]
    if any(d > 0.001 for d in arm_drift):
        print(f"[progress] WARNING: arm joints not held! drift={arm_drift}", flush=True)

    print("[progress] prepared", flush=True)

    # Emit preparation result (no motor command)
    print("__GRIPPER_JSON_START__")
    print(
        json.dumps(
            {
                "passed": True,
                "stage": "prepared",
                "current_state": before_list,
                "normalized_gripper": normalized_action_list[5],
                "postprocessed_gripper": raw_gripper,
                "unnormalized_action": unnormalized_list,
                "current_gripper_pos": current_gripper,
                "unclamped_delta": raw_delta,
                "max_delta": args.max_delta,
                "clamped_delta": clamped_delta,
                "final_gripper_target": final_target,
                "proposed_action": proposed,
                "camera_shapes": camera_shapes,
                "motor_commands_sent": 0,
            }
        )
    )
    print("__GRIPPER_JSON_END__")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Live policy inference via WebSocket + bridge cameras. No motor commands."""

import json, sys, argparse, asyncio
from pathlib import Path
from run_offline_inference import (
    apply_saved_safety_envelope,
    prepare_supervised_single_step,
)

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

    try:
        import websockets
    except ImportError:
        return {"error": "websockets not installed"}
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
                    resp = await asyncio.wait_for(ws.recv(), timeout=10)
                    data = json.loads(resp)
                    return data.get("data", data)
            else:
                async with websockets.connect(
                    f"{protocol}://127.0.0.1:8080", ping_timeout=5
                ) as ws:
                    await ws.send(json.dumps({"type": "get_observation"}))
                    resp = await asyncio.wait_for(ws.recv(), timeout=10)
                    data = json.loads(resp)
                    return data.get("data", data)
        except asyncio.TimeoutError:
            continue
        except Exception:
            continue
    return {"error": "Could not connect to backend WebSocket on 8080"}


def build_state_tensor(obs_data):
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
    parser.add_argument("--envelope-report", type=Path, required=True)
    parser.add_argument("--cam-map", type=str, default="{}")
    parser.add_argument(
        "--camera-mode",
        type=str,
        default="direct_wsl",
        choices=["direct_wsl", "windows_bridge"],
    )
    args = parser.parse_args()

    camera_mode = args.camera_mode
    print(f"[progress] Camera mode: {camera_mode}", flush=True)

    # Resolve checkpoint
    ckpt = args.checkpoint.resolve()
    pm = ckpt / "pretrained_model"
    if (
        pm.is_dir()
        and (pm / "config.json").exists()
        and (pm / "model.safetensors").exists()
    ):
        policy_path = pm
    elif (ckpt / "config.json").exists() and (ckpt / "model.safetensors").exists():
        policy_path = ckpt
    else:
        print("__LIVE_JSON_START__")
        print(json.dumps({"passed": False, "error": "Checkpoint not found"}))
        print("__LIVE_JSON_END__")
        sys.exit(1)

    with open(policy_path / "config.json", encoding="utf-8") as f:
        cfg = json.load(f)
    policy_type = cfg.get("type")
    if policy_type not in {"act", "diffusion"}:
        print("__LIVE_JSON_START__")
        print(json.dumps({"passed": False, "error": f"Unsupported policy type: {policy_type}"}))
        print("__LIVE_JSON_END__")
        sys.exit(1)

    try:
        with args.envelope_report.open(encoding="utf-8") as file:
            offline_report = json.load(file)
        expected_processor = policy_path.resolve()
        expected_stats = (args.dataset / "meta" / "stats.json").resolve()
        report_processor = Path(
            offline_report.get("normalization", {}).get("processor_source", "")
        ).resolve()
        report_stats = Path(
            offline_report.get("normalization", {}).get(
                "dataset_statistics_source", ""
            )
        ).resolve()
        envelope_config = offline_report.get("safety_envelope_simulation", {})
        envelope_matches = bool(
            report_processor == expected_processor
            and report_stats == expected_stats
            and envelope_config.get("configuration_valid")
        )
    except Exception:
        envelope_matches = False
        envelope_config = {}
    if not envelope_matches:
        print("__LIVE_JSON_START__")
        print(
            json.dumps(
                {
                    "passed": False,
                    "error": (
                        "Matching offline safety-envelope report not found; "
                        "run Offline Policy Diagnostics first"
                    ),
                    "motor_commands_sent": 0,
                }
            )
        )
        print("__LIVE_JSON_END__")
        sys.exit(1)

    import torch
    from lerobot.policies.factory import get_policy_class, make_pre_post_processors

    print("[progress] Loading checkpoint...", flush=True)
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

    print("[progress] Requesting observation from backend...", flush=True)
    obs_data = asyncio.run(get_observation_ws())

    if "error" in obs_data:
        print("__LIVE_JSON_START__")
        print(json.dumps({"passed": False, "error": obs_data["error"]}))
        print("__LIVE_JSON_END__")
        sys.exit(1)

    state_list = build_state_tensor(obs_data)
    if state_list is None:
        print("__LIVE_JSON_START__")
        print(
            json.dumps(
                {
                    "passed": False,
                    "error": "No state",
                    "obs_keys": list(obs_data.keys()),
                }
            )
        )
        print("__LIVE_JSON_END__")
        sys.exit(1)

    state_tensor = torch.tensor(state_list, dtype=torch.float32)
    policy_obs = {"observation.state": state_tensor}

    # Read expected camera keys from checkpoint config
    expected_cam_keys = [
        k.replace("observation.images.", "")
        for k in cfg.get("input_features", {})
        if k.startswith("observation.images.")
    ]
    print(f"[progress] Expected cameras: {expected_cam_keys}", flush=True)

    # Read expected camera shapes from checkpoint (CHW format)
    expected_cam_shapes = {}
    for k, v in cfg.get("input_features", {}).items():
        if k.startswith("observation.images."):
            name = k.replace("observation.images.", "")
            shape = v.get("shape", [])
            if len(shape) == 3:
                expected_cam_shapes[name] = tuple(shape)  # [C, H, W]
    print(f"[progress] Expected shapes: {expected_cam_shapes}", flush=True)

    # Build camera mapping
    cam_map = json.loads(args.cam_map)

    # Auto-detect mapping from live camera roles to expected keys
    cameras_data = obs_data.get("cameras", {})
    live_roles = list(cameras_data.keys())
    print(f"[progress] Live camera roles: {live_roles}", flush=True)

    # Known mappings (explicit takes priority, then auto-detect)
    auto_map = {}
    for live_name in live_roles:
        # right_wrist -> wrist
        if "right_wrist" in live_name and "wrist" in expected_cam_keys:
            auto_map[live_name] = "wrist"
        # overhead -> overhead
        elif "overhead" in live_name and "overhead" in expected_cam_keys:
            auto_map[live_name] = "overhead"
        # Direct match
        elif live_name in expected_cam_keys:
            auto_map[live_name] = live_name

    # Merge: explicit cam_map overrides auto-detect
    for k, v in auto_map.items():
        if k not in cam_map:
            cam_map[k] = v

    # Remove any mappings not needed
    cam_map = {
        k: v for k, v in cam_map.items() if k in live_roles and v in expected_cam_keys
    }

    print(f"[progress] Camera mapping: {cam_map}", flush=True)

    # Decode and map camera frames
    camera_shapes = {}
    for live_name, cam_info in cameras_data.items():
        target = cam_map.get(live_name)
        if target is None:
            print(f"[progress] Skipping unmapped camera: {live_name}", flush=True)
            continue
        mapped_key = f"observation.images.{target}"

        encoding = cam_info.get("encoding")
        data = cam_info.get("data")
        if encoding == "jpeg_base64" and data:
            import base64
            import numpy as np
            import cv2

            jpeg_bytes = base64.b64decode(data)
            arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if frame is not None:
                # Resize to match checkpoint expected dimensions
                if target in expected_cam_shapes:
                    chw = expected_cam_shapes[target]  # [C, H, W]
                    target_w, target_h = chw[2], chw[1]  # HWC: (W, H)
                    frame = cv2.resize(frame, (target_w, target_h))
                    print(
                        f"[progress] Resized {live_name} to {target_w}x{target_h}",
                        flush=True,
                    )
                # BGR -> RGB
                frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                torch_frame = torch.from_numpy(frame).float() / 255.0
                if torch_frame.shape[-1] == 3:
                    torch_frame = torch_frame.permute(2, 0, 1)
                policy_obs[mapped_key] = torch_frame
                camera_shapes[live_name] = list(torch_frame.shape)
                print(
                    f"[progress] {live_name}: orig={cam_info.get('shape')} -> tensor={list(torch_frame.shape)}",
                    flush=True,
                )

    # Verify required cameras exist
    has_wrist = any("wrist" in k for k in policy_obs if "image" in k)
    has_overhead = any("overhead" in k for k in policy_obs if "image" in k)
    if not has_wrist or not has_overhead:
        print("__LIVE_JSON_START__")
        print(
            json.dumps(
                {
                    "passed": False,
                    "error": f"Missing cameras: wrist={has_wrist}, overhead={has_overhead}",
                    "camera_mode": camera_mode,
                }
            )
        )
        print("__LIVE_JSON_END__")
        sys.exit(1)

    # Diagnostics before inference
    print(f"[progress] Diagnostics:", flush=True)
    print(f"  policy_obs keys: {list(policy_obs.keys())}", flush=True)
    for k, v in policy_obs.items():
        if hasattr(v, "shape"):
            print(
                f"  {k}: shape={v.shape} dtype={v.dtype} device={v.device} min={v.min().item():.3f} max={v.max().item():.3f} finite={torch.isfinite(v).all().item()}",
                flush=True,
            )
    print(f"  camera_mapping: {cam_map}", flush=True)

    # Read expected inputs from config
    expected = list(cfg.get("input_features", {}).keys())
    print(f"  expected inputs: {expected}", flush=True)

    print("[progress] Running inference...", flush=True)
    import traceback as _tb

    try:
        with torch.no_grad():
            processed_obs = preprocessor(policy_obs)
            normalized_action = policy.select_action(processed_obs)
            action = postprocessor(normalized_action)
    except Exception as e:
        tb = _tb.format_exc()
        print("__LIVE_JSON_START__")
        print(
            json.dumps(
                {
                    "passed": False,
                    "error": str(e),
                    "exception_type": type(e).__name__,
                    "traceback": tb[-3000:],
                    "policy_obs_keys": list(policy_obs.keys()),
                    "expected_inputs": expected,
                    "camera_mode": camera_mode,
                    "motor_commands_sent": 0,
                }
            )
        )
        print("__LIVE_JSON_END__")
        sys.exit(1)

    action = action.cpu().squeeze(0)
    normalized_action = normalized_action.cpu().squeeze(0)
    all_finite = torch.isfinite(action).all().item()
    normalized_all_finite = torch.isfinite(normalized_action).all().item()
    raw_action = action.tolist()
    envelope = apply_saved_safety_envelope(
        JOINT_ORDER, raw_action, state_list, envelope_config
    )
    single_step_preparation = prepare_supervised_single_step(envelope)
    inference_passed = bool(
        all_finite
        and normalized_all_finite
        and action.shape[0] == 6
        and normalized_action.shape[0] == 6
    )

    result = {
        "passed": inference_passed and envelope["passed"],
        "inference_passed": inference_passed,
        "observation_source": "websocket backend",
        "state_shape": list(state_tensor.shape),
        "camera_keys": list(camera_shapes.keys()),
        "camera_shapes": camera_shapes,
        "camera_mapping": cam_map,
        "policy_obs_keys": list(policy_obs.keys()),
        "expected_inputs": expected,
        "action_shape": list(action.shape),
        "action_raw": raw_action,
        "action_bounded": envelope["bounded_action"],
        "action_normalized": normalized_action.tolist(),
        "joint_names": JOINT_NAMES,
        "all_finite": all_finite,
        "safety_envelope": envelope,
        "single_step_preparation": single_step_preparation,
        "device": device,
        "motor_commands_sent": 0,
    }
    print("__LIVE_JSON_START__")
    print(json.dumps(result))
    print("__LIVE_JSON_END__")


if __name__ == "__main__":
    main()

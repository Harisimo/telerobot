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


def emit_live_result(result):
    print("__LIVE_JSON_START__", flush=True)
    print(json.dumps(result, allow_nan=False), flush=True)
    print("__LIVE_JSON_END__", flush=True)


def load_runtime(args):
    ckpt = args.checkpoint.resolve()
    pretrained = ckpt / "pretrained_model"
    if pretrained.is_dir() and (pretrained / "config.json").exists() and (
        pretrained / "model.safetensors"
    ).exists():
        policy_path = pretrained
    elif (ckpt / "config.json").exists() and (ckpt / "model.safetensors").exists():
        policy_path = ckpt
    else:
        raise ValueError("Checkpoint not found")
    with (policy_path / "config.json").open(encoding="utf-8") as file:
        cfg = json.load(file)
    policy_type = cfg.get("type")
    if policy_type not in {"act", "diffusion"}:
        raise ValueError(f"Unsupported policy type: {policy_type}")

    with args.envelope_report.open(encoding="utf-8") as file:
        offline_report = json.load(file)
    expected_stats = (args.dataset / "meta" / "stats.json").resolve()
    report_processor = Path(
        offline_report.get("normalization", {}).get("processor_source", "")
    ).resolve()
    report_stats = Path(
        offline_report.get("normalization", {}).get("dataset_statistics_source", "")
    ).resolve()
    envelope = offline_report.get("safety_envelope_simulation", {})
    if not (
        report_processor == policy_path.resolve()
        and report_stats == expected_stats
        and envelope.get("configuration_valid")
    ):
        raise ValueError(
            "Matching offline safety-envelope report not found; "
            "run Offline Policy Diagnostics first"
        )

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
    expected_cam_shapes = {}
    for key, feature in cfg.get("input_features", {}).items():
        if key.startswith("observation.images.") and len(feature.get("shape", [])) == 3:
            expected_cam_shapes[key.replace("observation.images.", "")] = tuple(
                feature["shape"]
            )
    return {
        "torch": torch,
        "policy": policy,
        "preprocessor": preprocessor,
        "postprocessor": postprocessor,
        "cfg": cfg,
        "device": device,
        "camera_mode": args.camera_mode,
        "explicit_cam_map": json.loads(args.cam_map),
        "expected_cam_shapes": expected_cam_shapes,
        "envelope_config": envelope,
        "start_pose": json.loads(args.start_pose_json),
    }


def evaluate_start_pose(state, start_pose, arm_margin=2.0):
    """Check that inference begins in the recorded episode-start region."""
    if not start_pose:
        return {
            "passed": False,
            "error": "Dataset-derived starting pose is unavailable",
        }
    names = start_pose.get("joint_names")
    target = start_pose.get("target")
    lower = start_pose.get("q05")
    upper = start_pose.get("q95")
    pose_vectors = (names, target, lower, upper)
    if not all(
        isinstance(values, list) and len(values) == 6 for values in pose_vectors
    ):
        return {"passed": False, "error": "Dataset-derived starting pose is invalid"}
    joints = []
    for index, name in enumerate(names):
        current = float(state[index])
        median = float(target[index])
        low = float(lower[index])
        high = float(upper[index])
        margin = arm_margin if index < 5 else 5.0
        matched = low - margin <= current <= high + margin
        joints.append(
            {
                "joint": name,
                "current": current,
                "target": median,
                "recorded_q05": low,
                "recorded_q95": high,
                "margin": margin,
                "matched": matched,
            }
        )
    return {
        "passed": all(joint["matched"] for joint in joints[:5]),
        "method": start_pose.get("method"),
        "episodes": start_pose.get("episode_count"),
        "joints": joints,
    }


def run_one_inference(runtime, reset_policy=True):
    import base64
    import traceback

    import cv2
    import numpy as np

    torch = runtime["torch"]
    print("[progress] Requesting fresh observation from backend...", flush=True)
    obs_data = asyncio.run(get_observation_ws())
    if "error" in obs_data:
        return {"passed": False, "error": obs_data["error"], "motor_commands_sent": 0}
    state_list = build_state_tensor(obs_data)
    if state_list is None:
        return {
            "passed": False,
            "error": "No state",
            "obs_keys": list(obs_data),
            "motor_commands_sent": 0,
        }
    state_tensor = torch.tensor(state_list, dtype=torch.float32)
    start_pose_check = evaluate_start_pose(state_list, runtime["start_pose"])
    if not start_pose_check.get("passed"):
        return {
            "passed": False,
            "inference_passed": False,
            "error": "Robot is outside the dataset-derived starting pose",
            "start_pose_check": start_pose_check,
            "motor_commands_sent": 0,
        }
    policy_obs = {"observation.state": state_tensor}
    cfg = runtime["cfg"]
    expected_cam_keys = [
        key.replace("observation.images.", "")
        for key in cfg.get("input_features", {})
        if key.startswith("observation.images.")
    ]
    cameras_data = obs_data.get("cameras", {})
    live_roles = list(cameras_data)
    cam_map = dict(runtime["explicit_cam_map"])
    for live_name in live_roles:
        if live_name in cam_map:
            continue
        if "right_wrist" in live_name and "wrist" in expected_cam_keys:
            cam_map[live_name] = "wrist"
        elif "overhead" in live_name and "overhead" in expected_cam_keys:
            cam_map[live_name] = "overhead"
        elif live_name in expected_cam_keys:
            cam_map[live_name] = live_name
    cam_map = {
        source: target
        for source, target in cam_map.items()
        if source in live_roles and target in expected_cam_keys
    }
    camera_shapes = {}
    for live_name, cam_info in cameras_data.items():
        target = cam_map.get(live_name)
        if target is None or cam_info.get("encoding") != "jpeg_base64":
            continue
        encoded = cam_info.get("data")
        if not encoded:
            continue
        frame = cv2.imdecode(
            np.frombuffer(base64.b64decode(encoded), dtype=np.uint8),
            cv2.IMREAD_COLOR,
        )
        if frame is None:
            continue
        expected_shape = runtime["expected_cam_shapes"].get(target)
        if expected_shape:
            frame = cv2.resize(frame, (expected_shape[2], expected_shape[1]))
        frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        tensor = torch.from_numpy(frame).float().div(255.0)
        if tensor.shape[-1] == 3:
            tensor = tensor.permute(2, 0, 1)
        policy_obs[f"observation.images.{target}"] = tensor
        camera_shapes[live_name] = list(tensor.shape)
    missing = [
        name
        for name in expected_cam_keys
        if f"observation.images.{name}" not in policy_obs
    ]
    if missing:
        return {
            "passed": False,
            "error": "Missing cameras: " + ", ".join(missing),
            "camera_mode": runtime["camera_mode"],
            "motor_commands_sent": 0,
        }

    expected = list(cfg.get("input_features", {}))
    print("[progress] Running fresh inference...", flush=True)
    try:
        policy = runtime["policy"]
        if reset_policy and hasattr(policy, "reset"):
            policy.reset()
        with torch.no_grad():
            processed = runtime["preprocessor"](policy_obs)
            normalized_action = policy.select_action(processed)
            action = runtime["postprocessor"](normalized_action)
    except Exception as exc:
        return {
            "passed": False,
            "error": str(exc),
            "exception_type": type(exc).__name__,
            "traceback": traceback.format_exc()[-3000:],
            "policy_obs_keys": list(policy_obs),
            "expected_inputs": expected,
            "camera_mode": runtime["camera_mode"],
            "motor_commands_sent": 0,
        }
    action = action.cpu().squeeze(0)
    normalized_action = normalized_action.cpu().squeeze(0)
    all_finite = bool(torch.isfinite(action).all().item())
    normalized_finite = bool(torch.isfinite(normalized_action).all().item())
    raw_action = action.tolist()
    envelope = apply_saved_safety_envelope(
        JOINT_ORDER, raw_action, state_list, runtime["envelope_config"]
    )
    preparation = prepare_supervised_single_step(envelope)
    inference_passed = bool(
        all_finite
        and normalized_finite
        and action.shape[0] == 6
        and normalized_action.shape[0] == 6
    )
    return {
        "passed": inference_passed and envelope["passed"],
        "inference_passed": inference_passed,
        "observation_source": "websocket backend",
        "state_shape": list(state_tensor.shape),
        "camera_keys": list(camera_shapes),
        "camera_shapes": camera_shapes,
        "camera_mapping": cam_map,
        "policy_obs_keys": list(policy_obs),
        "expected_inputs": expected,
        "action_shape": list(action.shape),
        "action_raw": raw_action,
        "action_bounded": envelope["bounded_action"],
        "action_normalized": normalized_action.tolist(),
        "joint_names": JOINT_NAMES,
        "all_finite": all_finite,
        "safety_envelope": envelope,
        "single_step_preparation": preparation,
        "start_pose_check": start_pose_check,
        "device": runtime["device"],
        "motor_commands_sent": 0,
    }


def summarize_action_chunk(results):
    """Summarize a zero-motion sequence of policy actions."""
    if not results:
        return {"passed": False, "error": "No preview actions were produced"}
    joint_rows = []
    first_actionable_step = None
    corrected = 0
    rejected = 0
    for index, joint_name in enumerate(JOINT_ORDER):
        raw_values = []
        bounded_values = []
        safe_deltas = []
        joint_first_actionable = None
        for step, result in enumerate(results, start=1):
            envelope = result["safety_envelope"]
            joint = envelope["joints"][index]
            raw = float(joint["prediction_raw"])
            bounded = joint.get("bounded_target")
            state = float(joint["observed_state"])
            raw_values.append(raw)
            if bounded is not None:
                bounded = float(bounded)
                bounded_values.append(bounded)
                safe_deltas.append(abs(bounded - state))
                threshold = 1.0 if index < 5 else 2.0
                if (
                    joint_first_actionable is None
                    and abs(bounded - state) >= threshold - 1e-6
                ):
                    joint_first_actionable = step
                    first_actionable_step = (
                        step
                        if first_actionable_step is None
                        else min(first_actionable_step, step)
                    )
        max_safe_delta = max(safe_deltas, default=None)
        joint_rows.append(
            {
                "joint": joint_name,
                "raw_min": min(raw_values),
                "raw_max": max(raw_values),
                "bounded_min": min(bounded_values) if bounded_values else None,
                "bounded_max": max(bounded_values) if bounded_values else None,
                "max_safe_delta_from_state": max_safe_delta,
                "first_actionable_step": joint_first_actionable,
            }
        )
    for result in results:
        envelope = result["safety_envelope"]
        corrected += int(envelope.get("corrected_coordinate_count", 0))
        rejected += int(envelope.get("rejected_coordinate_count", 0))
    return {
        "passed": True,
        "preview_only": True,
        "steps": len(results),
        "first_actionable_step": first_actionable_step,
        "corrected_coordinates": corrected,
        "rejected_coordinates": rejected,
        "joints": joint_rows,
        "motor_commands_sent": 0,
    }


def run_action_chunk_preview(runtime, steps):
    """Advance a policy action chunk without creating any motor request."""
    results = []
    for index in range(steps):
        print(f"[progress] Previewing action {index + 1}/{steps}...", flush=True)
        result = run_one_inference(runtime, reset_policy=index == 0)
        if not result.get("inference_passed"):
            return {
                "passed": False,
                "error": result.get("error", "Action preview inference failed"),
                "steps": len(results),
                "motor_commands_sent": 0,
            }
        results.append(result)
    return summarize_action_chunk(results)


def run_persistent_session(infer_once, input_stream=None):
    input_stream = sys.stdin if input_stream is None else input_stream
    print("__MANUAL_STEP_SESSION_READY__", flush=True)
    for line in input_stream:
        try:
            request = json.loads(line)
            if request == {"type": "quit"}:
                return
            if (
                not isinstance(request, dict)
                or set(request) != {"type", "request_id", "reset_policy"}
                or request.get("type") != "infer"
                or not isinstance(request.get("request_id"), str)
                or not isinstance(request.get("reset_policy"), bool)
            ):
                raise ValueError("Invalid manual-step request")
            result = infer_once(request["reset_policy"])
            result["manual_request_id"] = request["request_id"]
        except Exception as exc:
            result = {
                "passed": False,
                "error": str(exc),
                "motor_commands_sent": 0,
            }
        emit_live_result(result)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--envelope-report", type=Path, required=True)
    parser.add_argument("--start-pose-json", type=str, required=True)
    parser.add_argument("--cam-map", type=str, default="{}")
    parser.add_argument(
        "--camera-mode",
        default="direct_wsl",
        choices=["direct_wsl", "windows_bridge"],
    )
    parser.add_argument("--persistent", action="store_true")
    parser.add_argument("--preview-steps", type=int, default=0)
    args = parser.parse_args()
    try:
        print(f"[progress] Camera mode: {args.camera_mode}", flush=True)
        runtime = load_runtime(args)
    except Exception as exc:
        emit_live_result(
            {"passed": False, "error": str(exc), "motor_commands_sent": 0}
        )
        raise SystemExit(1)
    if args.persistent:
        run_persistent_session(
            lambda reset_policy: run_one_inference(
                runtime, reset_policy=reset_policy
            )
        )
        return
    if args.preview_steps:
        if not 1 <= args.preview_steps <= 120:
            emit_live_result(
                {"passed": False, "error": "Preview steps must be between 1 and 120"}
            )
            raise SystemExit(1)
        result = run_action_chunk_preview(runtime, args.preview_steps)
        emit_live_result(result)
        raise SystemExit(0 if result.get("passed") else 1)
    result = run_one_inference(runtime)
    emit_live_result(result)
    raise SystemExit(0 if result.get("passed") else 1)


if __name__ == "__main__":
    main()

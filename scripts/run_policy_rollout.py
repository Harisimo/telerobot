#!/usr/bin/env python3
"""Run a user-started LeRobot policy through TeLeRobot's backend-owned robot."""

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import math
import signal
import sys
import time
import uuid
from pathlib import Path

from backend_client import exchange as _backend_exchange
from backend_client import local_ssl_context

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


JOINT_ORDER = (
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
)
STOP_REQUESTED = False


def _request_stop(_signum=None, _frame=None):
    global STOP_REQUESTED
    STOP_REQUESTED = True


def _signature(secret, payload):
    canonical = json.dumps(
        payload, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def _signed(secret, payload):
    return {**payload, "signature": _signature(secret, payload)}


async def _select_protocol():
    for protocol in ("wss", "ws"):
        try:
            response = await _backend_exchange(
                protocol, {"type": "get_dataset_state"}, timeout=5
            )
            if response.get("type") == "dataset_state":
                return protocol
        except Exception:
            continue
    raise RuntimeError("Could not connect to the TeLeRobot backend")


def _policy_path(checkpoint):
    checkpoint = checkpoint.resolve()
    pretrained = checkpoint / "pretrained_model"
    if (pretrained / "config.json").is_file() and (
        pretrained / "model.safetensors"
    ).is_file():
        return pretrained
    if (checkpoint / "config.json").is_file() and (
        checkpoint / "model.safetensors"
    ).is_file():
        return checkpoint
    raise ValueError("Checkpoint not found")


def _load_runtime(checkpoint, cam_map, task=None):
    from launcher.training_configuration import get_policy_spec

    path = _policy_path(checkpoint)
    with (path / "config.json").open(encoding="utf-8") as file:
        config = json.load(file)
    policy_type = config.get("type") or config.get("policy", {}).get("type")
    spec = get_policy_spec(policy_type)
    if spec.requires_task and not str(task or "").strip():
        raise ValueError("VLA rollout requires a task instruction")
    # Keep the VLA path fail-closed until its chunk inference/buffering timing
    # is verified against the backend's fixed-rate action protocol.
    if not spec.rollout_supported:
        raise ValueError(
            f"Policy rollout is unavailable for {spec.label}; "
            "30 Hz VLA chunk inference is intentionally gated until verified."
        )

    import torch
    from lerobot.policies.factory import get_policy_class, make_pre_post_processors

    print(f"Policy Rollout: loading {policy_type.upper()} checkpoint...", flush=True)
    policy = get_policy_class(policy_type).from_pretrained(str(path))
    policy.eval()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    policy.to(device)
    preprocessor, postprocessor = make_pre_post_processors(
        policy_cfg=policy.config,
        pretrained_path=str(path),
        preprocessor_overrides={"device_processor": {"device": device}},
    )
    expected_shapes = {}
    for key, feature in config.get("input_features", {}).items():
        shape = feature.get("shape", [])
        if key.startswith("observation.images.") and len(shape) == 3:
            expected_shapes[key.removeprefix("observation.images.")] = tuple(shape)
    if not expected_shapes:
        raise ValueError("Checkpoint does not define image inputs")
    return {
        "torch": torch,
        "policy": policy,
        "preprocessor": preprocessor,
        "postprocessor": postprocessor,
        "expected_shapes": expected_shapes,
        "cam_map": dict(cam_map),
        "device": device,
        "policy_type": policy_type,
        "task": str(task or "").strip(),
    }


def _state_from_observation(observation):
    state = observation.get("observation.state")
    if state is None:
        state = [observation.get(key) for key in JOINT_ORDER]
    if (
        not isinstance(state, list)
        or len(state) != len(JOINT_ORDER)
        or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            for value in state
        )
    ):
        raise ValueError("Backend returned an invalid six-joint state")
    return [float(value) for value in state]


def _policy_observation(runtime, observation):
    import cv2
    import numpy as np

    torch = runtime["torch"]
    result = {
        "observation.state": torch.tensor(
            _state_from_observation(observation), dtype=torch.float32
        )
    }
    if runtime.get("task"):
        result["task"] = runtime["task"]
    expected = runtime["expected_shapes"]
    live_cameras = observation.get("cameras", {})
    mapping = dict(runtime["cam_map"])
    for source in live_cameras:
        if source in mapping:
            continue
        if source in expected:
            mapping[source] = source
        elif "right_wrist" in source and "wrist" in expected:
            mapping[source] = "wrist"
        elif "overhead" in source and "overhead" in expected:
            mapping[source] = "overhead"

    for source, camera in live_cameras.items():
        target = mapping.get(source)
        if target not in expected or camera.get("encoding") != "jpeg_base64":
            continue
        encoded = camera.get("data")
        if not encoded:
            continue
        frame = cv2.imdecode(
            np.frombuffer(base64.b64decode(encoded), dtype=np.uint8),
            cv2.IMREAD_COLOR,
        )
        if frame is None:
            continue
        channels, height, width = expected[target]
        if channels != 3:
            raise ValueError(f"Unsupported camera shape for {target}: {expected[target]}")
        frame = cv2.resize(frame, (width, height))
        frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        result[f"observation.images.{target}"] = (
            torch.from_numpy(frame).float().div(255.0).permute(2, 0, 1)
        )
    missing = [
        name
        for name in expected
        if f"observation.images.{name}" not in result
    ]
    if missing:
        raise RuntimeError("Required camera frame unavailable: " + ", ".join(missing))
    return result


def _select_action(runtime, observation):
    torch = runtime["torch"]
    policy_observation = _policy_observation(runtime, observation)
    with torch.no_grad():
        processed = runtime["preprocessor"](policy_observation)
        action = runtime["policy"].select_action(processed)
        if tuple(action.shape) != (1, len(JOINT_ORDER)):
            raise ValueError(
                f"LeRobot select_action returned {tuple(action.shape)}, expected (1, 6)"
            )
        action = runtime["postprocessor"](action)
        if tuple(action.shape) != (1, len(JOINT_ORDER)):
            raise ValueError(
                f"Saved postprocessor returned {tuple(action.shape)}, expected (1, 6)"
            )
        action = action.detach().cpu().squeeze(0)
    if not bool(torch.isfinite(action).all().item()):
        raise ValueError("Policy produced a non-finite action")
    values = [float(value) for value in action.tolist()]
    return dict(zip(JOINT_ORDER, values))


async def _run(args, secret):
    import websockets

    runtime = _load_runtime(args.checkpoint, json.loads(args.cam_map), args.task)
    protocol = await _select_protocol()
    kwargs = {"ping_timeout": 5, "close_timeout": 2}
    if protocol == "wss":
        kwargs["ssl"] = local_ssl_context()

    session_id = uuid.uuid4().hex
    sequence = 0
    period = 1.0 / args.fps
    async with websockets.connect(
        f"{protocol}://127.0.0.1:8080", **kwargs
    ) as websocket:
        start_payload = {
            "type": "start_policy",
            "session_id": session_id,
            "issued_at": time.time(),
        }
        await websocket.send(json.dumps(_signed(secret, start_payload)))
        response = json.loads(await asyncio.wait_for(websocket.recv(), timeout=10))
        if response.get("type") != "policy_started":
            raise RuntimeError(response.get("message", "Backend rejected policy start"))

        runtime["policy"].reset()
        print(
            f"Policy Rollout: RUNNING — {args.fps:g} Hz, {runtime['device'].upper()}, "
            "native saved processors",
            flush=True,
        )
        print("Use Stop Policy or E-STOP to stop motion.", flush=True)
        try:
            while not STOP_REQUESTED:
                started = time.perf_counter()
                await websocket.send(json.dumps({"type": "get_observation"}))
                observation_response = json.loads(
                    await asyncio.wait_for(websocket.recv(), timeout=5)
                )
                observation = observation_response.get("data")
                if not isinstance(observation, dict):
                    raise RuntimeError("Backend observation is unavailable")

                action = _select_action(runtime, observation)
                payload = {
                    "type": "policy_action",
                    "session_id": session_id,
                    "sequence": sequence,
                    "action": action,
                }
                await websocket.send(json.dumps(_signed(secret, payload)))
                acknowledgement = json.loads(
                    await asyncio.wait_for(websocket.recv(), timeout=5)
                )
                if (
                    acknowledgement.get("type") != "policy_action_sent"
                    or acknowledgement.get("session_id") != session_id
                    or acknowledgement.get("sequence") != sequence
                    or acknowledgement.get("motor_commands_sent") != 1
                ):
                    raise RuntimeError(
                        acknowledgement.get("message", "Backend rejected policy action")
                    )
                sequence += 1
                if sequence % max(int(args.fps), 1) == 0:
                    print(f"Policy Rollout: {sequence} actions sent", flush=True)
                delay = period - (time.perf_counter() - started)
                if delay > 0:
                    await asyncio.sleep(delay)
        finally:
            stop_payload = {
                "type": "stop_policy",
                "session_id": session_id,
                "sequence": sequence,
            }
            try:
                await websocket.send(json.dumps(_signed(secret, stop_payload)))
                await asyncio.wait_for(websocket.recv(), timeout=2)
            except Exception:
                pass
    print(f"Policy Rollout: STOPPED — {sequence} actions sent", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("--cam-map", default="{}")
    parser.add_argument("--fps", type=float, default=30.0)
    parser.add_argument("--task", default="")
    args = parser.parse_args()
    if not math.isfinite(args.fps) or not 1 <= args.fps <= 60:
        raise SystemExit("Rollout FPS must be between 1 and 60")
    try:
        authorization = json.loads(sys.stdin.readline())
        secret = authorization.get("action_secret")
        if not isinstance(secret, str) or len(secret) < 32:
            raise ValueError("Backend action authorization is unavailable")
        signal.signal(signal.SIGTERM, _request_stop)
        signal.signal(signal.SIGINT, _request_stop)
        asyncio.run(_run(args, secret))
    except Exception as exc:
        print(f"Policy Rollout: FAILED — {type(exc).__name__}: {exc}", flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()

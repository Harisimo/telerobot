#!/usr/bin/env python3
"""Run offline policy inference on a dataset. No robot hardware."""

import json, sys, time, argparse
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--samples", type=int, default=200)
    args = parser.parse_args()

    ckpt = args.checkpoint.resolve()
    if ckpt.name == "pretrained_model":
        ckpt = ckpt.parent
    ckpt_model = ckpt / "pretrained_model"

    config_path = ckpt_model / "config.json"
    model_path = ckpt_model / "model.safetensors"

    if not config_path.exists():
        sys.exit(1)
    if not model_path.exists():
        sys.exit(1)

    with open(config_path) as f:
        config = json.load(f)

    print(f"[progress] stage=loading_checkpoint", flush=True)

    import torch
    from lerobot.policies.factory import make_pre_post_processors
    from lerobot.policies.diffusion.modeling_diffusion import DiffusionPolicy

    policy = DiffusionPolicy.from_pretrained(str(ckpt_model))
    policy.eval()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    if device == "cuda":
        policy.cuda()
    preprocessor, postprocessor = make_pre_post_processors(
        policy_cfg=policy.config,
        pretrained_path=str(ckpt_model),
        preprocessor_overrides={"device_processor": {"device": device}},
    )

    print(f"[progress] stage=loading_dataset", flush=True)
    from lerobot.datasets.lerobot_dataset import LeRobotDataset

    ds_dir = str(args.dataset)
    ds_repo = args.dataset.name
    # Local datasets: pass dataset dir directly as root
    try:
        dataset = LeRobotDataset(repo_id=ds_repo, root=ds_dir)
    except Exception:
        # Fallback: parent/repo pattern
        try:
            dataset = LeRobotDataset(repo_id=ds_repo, root=str(args.dataset.parent))
        except Exception as e2:
            print(
                json.dumps(
                    {
                        "passed": False,
                        "error": f"Dataset load failed (root={ds_dir}): {e2}",
                    }
                )
            )
            sys.exit(1)

    total_frames = dataset.num_frames
    sample_count = min(args.samples, total_frames)
    step = max(1, total_frames // sample_count)
    indices = list(range(0, total_frames, step))[:sample_count]

    all_finite = True
    outputs = []
    times_list = []
    failures = 0

    for i, idx in enumerate(indices):
        if i % max(1, sample_count // 20) == 0:
            print(
                f"[progress] stage=running checked={i} total={sample_count}", flush=True
            )
        try:
            sample = dataset[int(idx)]
            obs = {}
            for key in sample:
                val = sample[key]
                if isinstance(val, torch.Tensor):
                    if val.dim() >= 3 and "image" in key:
                        obs[key] = val
                    elif key == "observation.state":
                        obs[key] = val

            t0 = time.time()
            policy.reset()
            with torch.no_grad():
                processed_obs = preprocessor(obs)
                normalized_action = policy.select_action(processed_obs)
                action = postprocessor(normalized_action)
            elapsed = time.time() - t0
            times_list.append(elapsed)

            if action is not None:
                action = action.cpu()
                outputs.append(action)
                if not torch.isfinite(action).all():
                    all_finite = False
            else:
                failures += 1
        except Exception as e:
            failures += 1

    outputs_tensor = torch.cat(outputs) if outputs else torch.tensor([])
    avg_time = sum(times_list) / len(times_list) if times_list else 0

    report = {
        "passed": all_finite and failures == 0,
        "samples_checked": sample_count,
        "samples_failed": failures,
        "all_finite": all_finite,
        "output_shape": list(outputs_tensor.shape) if outputs_tensor.numel() else [],
        "output_min": float(outputs_tensor.min()) if outputs_tensor.numel() else None,
        "output_max": float(outputs_tensor.max()) if outputs_tensor.numel() else None,
        "avg_inference_time_s": round(avg_time, 5),
        "policy_type": config.get(
            "type", config.get("policy", {}).get("type", "unknown")
        ),
        "checkpoint_step": config.get("step", "?"),
        "device": device,
    }

    print("__VALIDATION_JSON_START__")
    print(json.dumps(report))
    print("__VALIDATION_JSON_END__")
    sys.exit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()

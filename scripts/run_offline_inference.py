#!/usr/bin/env python3
"""Offline policy inference and saturation diagnostics. No robot hardware."""

import argparse
import json
import math
import sys
import time
from pathlib import Path


DEFAULT_JOINT_NAMES = [
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
]


def percentile(values, quantile):
    values = sorted(float(value) for value in values if math.isfinite(float(value)))
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    position = (len(values) - 1) * quantile
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return values[lower]
    fraction = position - lower
    return values[lower] * (1.0 - fraction) + values[upper] * fraction


def summarize(values):
    finite = [float(value) for value in values if math.isfinite(float(value))]
    if not finite:
        return {"count": 0}
    return {
        "count": len(finite),
        "min": min(finite),
        "q01": percentile(finite, 0.01),
        "q10": percentile(finite, 0.10),
        "q50": percentile(finite, 0.50),
        "q90": percentile(finite, 0.90),
        "q99": percentile(finite, 0.99),
        "max": max(finite),
        "mean": sum(finite) / len(finite),
    }


def _column(rows, index):
    return [row[index] for row in rows if len(row) > index]


def _stats_value(action_stats, field, index):
    values = action_stats.get(field, []) if isinstance(action_stats, dict) else []
    if isinstance(values, list) and len(values) > index:
        try:
            return float(values[index])
        except (TypeError, ValueError):
            return None
    return None


def build_saturation_diagnostics(
    joint_names,
    raw_predictions,
    normalized_predictions,
    recorded_actions,
    observed_states,
    action_stats,
    locations,
    normalization_mode,
):
    """Build pure-Python per-joint diagnostics from sampled inference results."""
    joints = []
    events = []
    event_counts = {}
    arm_hard_hits = 0
    arm_near_hits = 0
    arm_outside_hits = 0
    min_max_mode = "MIN_MAX" in str(normalization_mode).upper()

    for index, name in enumerate(joint_names):
        predictions = _column(raw_predictions, index)
        normalized = _column(normalized_predictions, index)
        recorded = _column(recorded_actions, index)
        states = _column(observed_states, index)
        dataset_min = _stats_value(action_stats, "min", index)
        dataset_max = _stats_value(action_stats, "max", index)
        dataset_range = (
            dataset_max - dataset_min
            if dataset_min is not None and dataset_max is not None
            else None
        )
        near_margin = max(abs(dataset_range or 0.0) * 0.01, 1e-6)
        exact_margin = max(abs(dataset_range or 0.0) * 1e-6, 1e-6)

        raw_near_count = 0
        raw_hard_count = 0
        hard_sample_count = 0
        outside_count = 0
        normalized_hard_count = 0
        dataset_near_count = 0

        for sample_index, prediction in enumerate(predictions):
            raw_near = False
            raw_hard = False
            outside = False
            if dataset_min is not None and dataset_max is not None:
                raw_near = (
                    prediction <= dataset_min + near_margin
                    or prediction >= dataset_max - near_margin
                )
                raw_hard = (
                    prediction <= dataset_min + exact_margin
                    or prediction >= dataset_max - exact_margin
                )
                outside = (
                    prediction < dataset_min - exact_margin
                    or prediction > dataset_max + exact_margin
                )
            normalized_value = (
                normalized[sample_index] if sample_index < len(normalized) else None
            )
            normalized_hard = bool(
                min_max_mode
                and normalized_value is not None
                and abs(normalized_value) >= 0.999
            )
            raw_near_count += int(raw_near)
            raw_hard_count += int(raw_hard)
            outside_count += int(outside)
            normalized_hard_count += int(normalized_hard)

            hard = raw_hard or outside or normalized_hard
            hard_sample_count += int(hard)
            if index < 5 and (raw_near or hard):
                arm_near_hits += int(raw_near)
                arm_hard_hits += int(hard)
                arm_outside_hits += int(outside)
                # A 200-sample diagnostic is small enough to retain every
                # boundary event needed for root-cause analysis. Keep a
                # generous global bound so reports remain predictably sized.
                if len(events) < 250 and event_counts.get(name, 0) < 200:
                    location = locations[sample_index] if sample_index < len(locations) else {}
                    state = states[sample_index] if sample_index < len(states) else None
                    events.append(
                        {
                            **location,
                            "joint": name,
                            "prediction_raw": prediction,
                            "prediction_normalized": normalized_value,
                            "dataset_min": dataset_min,
                            "dataset_max": dataset_max,
                            "observed_state": state,
                            "target_delta": prediction - state if state is not None else None,
                            "near_boundary": raw_near,
                            "hard_saturation": hard,
                            "outside_dataset_range": outside,
                        }
                    )
                    event_counts[name] = event_counts.get(name, 0) + 1

        if dataset_min is not None and dataset_max is not None:
            dataset_near_count = sum(
                1
                for value in recorded
                if value <= dataset_min + near_margin
                or value >= dataset_max - near_margin
            )

        target_deltas = [
            abs(prediction - state)
            for prediction, state in zip(predictions, states)
        ]
        recorded_target_deltas = [
            abs(action - state) for action, state in zip(recorded, states)
        ]
        target_delta_excess = [
            max(0.0, prediction_delta - recorded_delta)
            for prediction_delta, recorded_delta in zip(
                target_deltas, recorded_target_deltas
            )
        ]
        imitation_errors = [
            abs(prediction - action)
            for prediction, action in zip(predictions, recorded)
        ]
        sample_total = max(1, len(predictions))
        joints.append(
            {
                "index": index,
                "name": name,
                "is_arm_joint": index < 5,
                "dataset_full_stats": {
                    field: _stats_value(action_stats, field, index)
                    for field in ("min", "q01", "q10", "q50", "q90", "q99", "max")
                },
                "recorded_samples": summarize(recorded),
                "prediction_raw": summarize(predictions),
                "prediction_normalized": summarize(normalized),
                "absolute_target_delta": summarize(target_deltas),
                "absolute_recorded_target_delta": summarize(recorded_target_deltas),
                "target_delta_excess_over_recording": summarize(target_delta_excess),
                "absolute_imitation_error": summarize(imitation_errors),
                "boundary": {
                    "near_margin_fraction": 0.01,
                    "prediction_near_count": raw_near_count,
                    "prediction_near_rate": raw_near_count / sample_total,
                    "prediction_hard_count": raw_hard_count,
                    "hard_sample_count": hard_sample_count,
                    "normalized_hard_count": normalized_hard_count,
                    "outside_dataset_count": outside_count,
                    "recorded_sample_near_count": dataset_near_count,
                    "recorded_sample_near_rate": dataset_near_count
                    / max(1, len(recorded)),
                },
            }
        )

    return {
        "normalization_mode": normalization_mode,
        "joints": joints,
        "arm_near_boundary_hits": arm_near_hits,
        "arm_hard_saturation_hits": arm_hard_hits,
        "arm_outside_dataset_hits": arm_outside_hits,
        "saturation_gate_passed": arm_hard_hits == 0 and arm_outside_hits == 0,
        "events": events,
    }


def build_safety_envelope_simulation(
    joint_names,
    raw_predictions,
    recorded_actions,
    observed_states,
    action_stats,
    locations,
):
    """Simulate conservative target bounds without authorizing execution."""
    joints = []
    events = []
    corrected_arm_coordinates = 0
    rejected_arm_coordinates = 0
    corrected_arm_samples = set()
    rejected_arm_samples = set()
    arm_corrections = []
    configuration_valid = True

    for index, name in enumerate(joint_names):
        predictions = _column(raw_predictions, index)
        recorded = _column(recorded_actions, index)
        states = _column(observed_states, index)
        dataset_min = _stats_value(action_stats, "min", index)
        dataset_max = _stats_value(action_stats, "max", index)
        recorded_deltas = [
            abs(action - state) for action, state in zip(recorded, states)
        ]
        delta_limit = percentile(recorded_deltas, 0.99)
        joint_valid = bool(
            dataset_min is not None
            and dataset_max is not None
            and dataset_min <= dataset_max
            and delta_limit is not None
            and math.isfinite(delta_limit)
            and delta_limit >= 0.0
        )
        configuration_valid = configuration_valid and joint_valid
        corrected_count = 0
        rejected_count = 0
        corrections = []

        if joint_valid:
            for sample_index, (prediction, state) in enumerate(
                zip(predictions, states)
            ):
                finite = math.isfinite(prediction) and math.isfinite(state)
                allowed_min = max(dataset_min, state - delta_limit)
                allowed_max = min(dataset_max, state + delta_limit)
                feasible = finite and allowed_min <= allowed_max
                corrected = None
                correction = None
                rejected = not feasible
                if feasible:
                    corrected = min(max(prediction, allowed_min), allowed_max)
                    correction = abs(prediction - corrected)
                    corrected_count += int(correction > 1e-6)
                    # A correction larger than the demonstrated p99 target gap
                    # is not silently accepted by the candidate envelope.
                    rejected = correction > delta_limit + 1e-6
                    corrections.append(correction)

                rejected_count += int(rejected)
                if index < 5:
                    if correction is not None and correction > 1e-6:
                        corrected_arm_coordinates += 1
                        corrected_arm_samples.add(sample_index)
                        arm_corrections.append(correction)
                    if rejected:
                        rejected_arm_coordinates += 1
                        rejected_arm_samples.add(sample_index)

                if (rejected or (correction is not None and correction > 1e-6)) and len(events) < 250:
                    location = (
                        locations[sample_index]
                        if sample_index < len(locations)
                        else {}
                    )
                    events.append(
                        {
                            **location,
                            "joint": name,
                            "prediction_raw": prediction,
                            "observed_state": state,
                            "allowed_min": allowed_min,
                            "allowed_max": allowed_max,
                            "corrected_target": corrected,
                            "correction": correction,
                            "rejected": rejected,
                        }
                    )

        joints.append(
            {
                "index": index,
                "name": name,
                "is_arm_joint": index < 5,
                "configuration_valid": joint_valid,
                "dataset_min": dataset_min,
                "dataset_max": dataset_max,
                "sampled_recorded_action_state_delta_q99": delta_limit,
                "correction_reject_threshold": delta_limit,
                "corrected_coordinate_count": corrected_count,
                "rejected_coordinate_count": rejected_count,
                "absolute_correction": summarize(corrections),
            }
        )

    candidate_passed = configuration_valid and rejected_arm_coordinates == 0
    return {
        "simulation_only": True,
        "hardware_accessed": False,
        "execution_authorized": False,
        "strategy": "dataset_range_and_sampled_recorded_delta_q99",
        "configuration_valid": configuration_valid,
        "candidate_gate_passed": candidate_passed,
        "corrected_arm_coordinate_count": corrected_arm_coordinates,
        "corrected_arm_sample_count": len(corrected_arm_samples),
        "rejected_arm_coordinate_count": rejected_arm_coordinates,
        "rejected_arm_sample_count": len(rejected_arm_samples),
        "absolute_arm_correction": summarize(arm_corrections),
        "joints": joints,
        "events": events,
    }


def apply_saved_safety_envelope(
    joint_names, raw_prediction, observed_state, envelope_config
):
    """Apply a previously simulated envelope to one observation, offline only."""
    configs = {
        joint.get("name"): joint for joint in envelope_config.get("joints", [])
    }
    results = []
    bounded_action = []
    corrected_count = 0
    rejected_count = 0
    configuration_valid = bool(envelope_config.get("configuration_valid"))

    if len(raw_prediction) != len(joint_names) or len(observed_state) != len(
        joint_names
    ):
        configuration_valid = False

    for index, name in enumerate(joint_names):
        config = configs.get(name, {})
        prediction = raw_prediction[index] if index < len(raw_prediction) else None
        state = observed_state[index] if index < len(observed_state) else None
        dataset_min = config.get("dataset_min")
        dataset_max = config.get("dataset_max")
        delta_limit = config.get("sampled_recorded_action_state_delta_q99")
        reject_threshold = config.get("correction_reject_threshold")
        valid = bool(
            config.get("configuration_valid")
            and all(
                value is not None and math.isfinite(float(value))
                for value in (
                    prediction,
                    state,
                    dataset_min,
                    dataset_max,
                    delta_limit,
                    reject_threshold,
                )
            )
        )
        corrected = None
        correction = None
        rejected = not valid
        rejection_reason = "invalid_configuration" if rejected else None
        allowed_min = None
        allowed_max = None
        if valid:
            prediction = float(prediction)
            state = float(state)
            dataset_min = float(dataset_min)
            dataset_max = float(dataset_max)
            delta_limit = float(delta_limit)
            reject_threshold = float(reject_threshold)
            allowed_min = max(dataset_min, state - delta_limit)
            allowed_max = min(dataset_max, state + delta_limit)
            if allowed_min <= allowed_max:
                corrected = min(max(prediction, allowed_min), allowed_max)
                correction = abs(prediction - corrected)
                rejected = correction > reject_threshold + 1e-6
                if rejected:
                    rejection_reason = "correction_exceeds_threshold"
            else:
                rejected = True
                rejection_reason = "state_outside_feasible_envelope"
        configuration_valid = configuration_valid and valid
        corrected_count += int(correction is not None and correction > 1e-6)
        rejected_count += int(rejected)
        bounded_action.append(corrected)
        results.append(
            {
                "joint": name,
                "prediction_raw": prediction,
                "observed_state": state,
                "allowed_min": allowed_min,
                "allowed_max": allowed_max,
                "bounded_target": corrected,
                "correction": correction,
                "rejected": rejected,
                "rejection_reason": rejection_reason,
            }
        )

    return {
        "simulation_only": True,
        "hardware_accessed": False,
        "execution_authorized": False,
        "configuration_valid": configuration_valid,
        "passed": configuration_valid and rejected_count == 0,
        "corrected_coordinate_count": corrected_count,
        "rejected_coordinate_count": rejected_count,
        "bounded_action": bounded_action,
        "joints": results,
    }


def prepare_supervised_single_step(
    envelope_result, *, arm_delta_limit=1.0, gripper_delta_limit=2.0
):
    """Prepare, but never authorize, one tightly capped six-joint target."""
    expected_keys = DEFAULT_JOINT_NAMES
    joints_by_name = {
        joint.get("joint"): joint for joint in envelope_result.get("joints", [])
    }
    prepared_joints = []
    command = {}
    issues = []

    if not envelope_result.get("passed"):
        issues.append("safety envelope did not pass")

    for index, name in enumerate(expected_keys):
        joint = joints_by_name.get(name)
        if not joint:
            issues.append(f"missing joint: {name}")
            continue
        state = joint.get("observed_state")
        raw = joint.get("prediction_raw")
        bounded = joint.get("bounded_target")
        allowed_min = joint.get("allowed_min")
        allowed_max = joint.get("allowed_max")
        values = (state, raw, bounded, allowed_min, allowed_max)
        if not all(
            value is not None and math.isfinite(float(value)) for value in values
        ):
            issues.append(f"invalid values for {name}")
            continue

        state = float(state)
        raw = float(raw)
        bounded = float(bounded)
        allowed_min = float(allowed_min)
        allowed_max = float(allowed_max)
        delta_limit = arm_delta_limit if index < 5 else gripper_delta_limit
        desired_delta = bounded - state
        final_delta = min(max(desired_delta, -delta_limit), delta_limit)
        final_target = state + final_delta
        within_envelope = allowed_min - 1e-6 <= final_target <= allowed_max + 1e-6
        if not within_envelope:
            issues.append(f"capped target remains outside envelope for {name}")

        command[name] = final_target
        prepared_joints.append(
            {
                "joint": name,
                "observed_state": state,
                "prediction_raw": raw,
                "envelope_target": bounded,
                "final_target": final_target,
                "final_delta": final_delta,
                "delta_limit": delta_limit,
                "within_envelope": within_envelope,
            }
        )

    exact_keys = list(command) == expected_keys and all(
        key.endswith(".pos") for key in command
    )
    if not exact_keys:
        issues.append("prepared command does not contain exactly six ordered .pos keys")
    ready = not issues and len(prepared_joints) == 6
    return {
        "ready": ready,
        "preparation_only": True,
        "execution_authorized": False,
        "requires_explicit_confirmation": True,
        "arm_delta_limit": arm_delta_limit,
        "gripper_delta_limit": gripper_delta_limit,
        "command": command if ready else None,
        "joints": prepared_joints,
        "issues": issues,
    }


def _tensor_vector(value):
    if value is None:
        return None
    return [float(item) for item in value.detach().cpu().reshape(-1).tolist()]


def _scalar(value):
    try:
        if hasattr(value, "item"):
            return int(value.item())
        return int(value)
    except (TypeError, ValueError):
        return None


def _action_normalization_mode(config):
    mapping = config.get("normalization_mapping", {})
    if isinstance(mapping, dict):
        for key in ("ACTION", "action"):
            if key in mapping:
                return str(mapping[key])
    return "unknown"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--samples", type=int, default=200)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    if args.samples <= 0:
        parser.error("--samples must be positive")

    ckpt = args.checkpoint.resolve()
    if ckpt.name == "pretrained_model":
        ckpt = ckpt.parent
    ckpt_model = ckpt / "pretrained_model"
    config_path = ckpt_model / "config.json"
    model_path = ckpt_model / "model.safetensors"
    if not config_path.exists() or not model_path.exists():
        sys.exit(1)

    with config_path.open(encoding="utf-8") as file:
        config = json.load(file)

    dataset_info_path = args.dataset / "meta" / "info.json"
    dataset_stats_path = args.dataset / "meta" / "stats.json"
    dataset_info = {}
    dataset_stats = {}
    if dataset_info_path.exists():
        with dataset_info_path.open(encoding="utf-8") as file:
            dataset_info = json.load(file)
    if dataset_stats_path.exists():
        with dataset_stats_path.open(encoding="utf-8") as file:
            dataset_stats = json.load(file)

    action_feature = dataset_info.get("features", {}).get("action", {})
    joint_names = action_feature.get("names") or DEFAULT_JOINT_NAMES
    action_dim = int((action_feature.get("shape") or [len(joint_names)])[0])
    joint_names = list(joint_names)[:action_dim]
    if len(joint_names) < action_dim:
        joint_names.extend(f"action_{index}" for index in range(len(joint_names), action_dim))

    print("[progress] stage=loading_checkpoint", flush=True)
    import torch
    from lerobot.policies.factory import get_policy_class, make_pre_post_processors

    policy_type = config.get("type")
    if policy_type not in {"act", "diffusion"}:
        print(json.dumps({"passed": False, "error": f"Unsupported policy type: {policy_type}"}))
        sys.exit(1)

    torch.manual_seed(args.seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(args.seed)

    policy = get_policy_class(policy_type).from_pretrained(str(ckpt_model))
    policy.eval()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    if device == "cuda":
        policy.cuda()
    preprocessor, postprocessor = make_pre_post_processors(
        policy_cfg=policy.config,
        pretrained_path=str(ckpt_model),
        preprocessor_overrides={"device_processor": {"device": device}},
    )

    print("[progress] stage=loading_dataset", flush=True)
    from lerobot.datasets.lerobot_dataset import LeRobotDataset

    ds_dir = str(args.dataset)
    ds_repo = args.dataset.name
    try:
        dataset = LeRobotDataset(repo_id=ds_repo, root=ds_dir)
    except Exception:
        try:
            dataset = LeRobotDataset(repo_id=ds_repo, root=str(args.dataset.parent))
        except Exception as exc:
            print(json.dumps({"passed": False, "error": f"Dataset load failed: {exc}"}))
            sys.exit(1)

    total_frames = dataset.num_frames
    if total_frames <= 0:
        print(json.dumps({"passed": False, "error": "Dataset contains no frames"}))
        sys.exit(1)
    sample_count = min(args.samples, total_frames)
    step = max(1, total_frames // sample_count)
    indices = list(range(0, total_frames, step))[:sample_count]

    raw_predictions = []
    normalized_predictions = []
    recorded_actions = []
    observed_states = []
    locations = []
    times_list = []
    failure_details = []
    all_finite = True

    for sample_number, frame_index in enumerate(indices):
        if sample_number % max(1, sample_count // 20) == 0:
            print(
                f"[progress] stage=running checked={sample_number} total={sample_count}",
                flush=True,
            )
        try:
            sample = dataset[int(frame_index)]
            obs = {
                key: value
                for key, value in sample.items()
                if isinstance(value, torch.Tensor)
                and (key == "observation.state" or (value.dim() >= 3 and "image" in key))
            }
            recorded = _tensor_vector(sample.get("action"))
            state = _tensor_vector(sample.get("observation.state"))
            if recorded is None or state is None:
                raise ValueError("sample is missing action or observation.state")
            if len(recorded) != action_dim or len(state) != action_dim:
                raise ValueError(
                    f"dataset shape mismatch: action={len(recorded)}, state={len(state)}, expected={action_dim}"
                )

            started = time.time()
            policy.reset()
            with torch.no_grad():
                processed_obs = preprocessor(obs)
                normalized_action = policy.select_action(processed_obs)
                action = postprocessor(normalized_action)
            times_list.append(time.time() - started)

            raw = _tensor_vector(action)
            normalized = _tensor_vector(normalized_action)
            if len(raw) != action_dim or len(normalized) != action_dim:
                raise ValueError(
                    f"action shape mismatch: raw={len(raw)}, normalized={len(normalized)}, expected={action_dim}"
                )
            finite = all(math.isfinite(value) for value in raw + normalized)
            all_finite = all_finite and finite
            raw_predictions.append(raw)
            normalized_predictions.append(normalized)
            recorded_actions.append(recorded[:action_dim])
            observed_states.append(state[:action_dim])
            locations.append(
                {
                    "dataset_index": int(frame_index),
                    "episode_index": _scalar(sample.get("episode_index")),
                    "frame_index": _scalar(sample.get("frame_index")),
                }
            )
        except Exception as exc:
            if len(failure_details) < 20:
                failure_details.append(
                    {"dataset_index": int(frame_index), "error": f"{type(exc).__name__}: {exc}"}
                )

    normalization_mode = _action_normalization_mode(config)
    saturation = build_saturation_diagnostics(
        joint_names,
        raw_predictions,
        normalized_predictions,
        recorded_actions,
        observed_states,
        dataset_stats.get("action", {}),
        locations,
        normalization_mode,
    )
    safety_envelope = build_safety_envelope_simulation(
        joint_names,
        raw_predictions,
        recorded_actions,
        observed_states,
        dataset_stats.get("action", {}),
        locations,
    )
    avg_time = sum(times_list) / len(times_list) if times_list else 0.0
    inference_passed = all_finite and not failure_details and len(raw_predictions) == sample_count

    report = {
        "passed": inference_passed,
        "sampled_saturation_gate_passed": inference_passed
        and saturation["saturation_gate_passed"],
        "autonomy_ready": False,
        "autonomy_status": "BLOCKED_PENDING_SHADOW_AND_SUPERVISED_TESTS",
        "samples_requested": args.samples,
        "samples_checked": len(raw_predictions),
        "samples_failed": len(failure_details),
        "failure_details": failure_details,
        "all_finite": all_finite,
        "action_dim": action_dim,
        "output_shape": [len(raw_predictions), action_dim],
        "joint_names": joint_names,
        "avg_inference_time_s": round(avg_time, 5),
        "policy_type": config.get("type", config.get("policy", {}).get("type", "unknown")),
        "checkpoint_step": config.get("step", "?"),
        "device": device,
        "normalization": {
            "action_mode": normalization_mode,
            "processor_source": str(ckpt_model),
            "saved_checkpoint_processors_used": True,
            "dataset_statistics_source": str(dataset_stats_path),
            "dataset_statistics_found": dataset_stats_path.exists(),
            "checkpoint_processor_artifacts": sorted(
                str(path.relative_to(ckpt_model))
                for path in ckpt_model.rglob("*")
                if path.is_file() and "processor" in path.name.lower()
            ),
        },
        "sampling": {
            "dataset_total_frames": total_frames,
            "strategy": "evenly_spaced",
            "diffusion_seed": args.seed,
            "indices": indices,
        },
        "saturation": saturation,
        "safety_envelope_simulation": safety_envelope,
    }

    print(
        "[diagnostic] saturation_gate="
        + ("PASS" if report["sampled_saturation_gate_passed"] else "BLOCKED"),
        flush=True,
    )
    for joint in saturation["joints"]:
        boundary = joint["boundary"]
        delta = joint["absolute_target_delta"]
        recorded_delta = joint["absolute_recorded_target_delta"]
        print(
            f"[diagnostic] {joint['name']}: near={boundary['prediction_near_count']} "
            f"hard={boundary['hard_sample_count']} "
            f"outside={boundary['outside_dataset_count']} "
            f"target_delta_p99={delta.get('q99')} "
            f"recorded_delta_p99={recorded_delta.get('q99')}",
            flush=True,
        )
    print(
        "[diagnostic] safety_envelope_simulation="
        + ("PASS" if safety_envelope["candidate_gate_passed"] else "BLOCKED")
        + f" corrected_arm_coordinates={safety_envelope['corrected_arm_coordinate_count']}"
        + f" rejected_arm_coordinates={safety_envelope['rejected_arm_coordinate_count']}",
        flush=True,
    )

    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        report["report_path"] = str(args.report)
        args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("__VALIDATION_JSON_START__")
    print(json.dumps(report))
    print("__VALIDATION_JSON_END__")
    sys.exit(0 if inference_passed else 1)


if __name__ == "__main__":
    main()

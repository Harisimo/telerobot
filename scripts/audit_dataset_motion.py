#!/usr/bin/env python3
"""Read-only motion-quality audit for a local LeRobot dataset.

This inspects stored numeric data only. It never opens cameras, connects to a
robot, changes the dataset, or sends commands.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any


DEFAULT_ARM_JUMP = 10.0
DEFAULT_GRIPPER_JUMP = 20.0
DEFAULT_ARM_GAP = 10.0
DEFAULT_GRIPPER_GAP = 25.0


def percentile(values: list[float], quantile: float) -> float | None:
    clean = sorted(value for value in values if math.isfinite(value))
    if not clean:
        return None
    position = (len(clean) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return clean[lower]
    weight = position - lower
    return clean[lower] * (1.0 - weight) + clean[upper] * weight


def longest_frozen_run(values: list[list[float]], tolerance: float = 1e-6) -> int:
    return _longest_frozen_segment(values, tolerance)[1]


def _longest_frozen_segment(
    values: list[list[float]], tolerance: float = 1e-6
) -> tuple[int, int]:
    if not values:
        return 0, 0
    longest_start = current_start = 0
    longest = current = 1
    for index, (previous, current_value) in enumerate(zip(values, values[1:]), start=1):
        if all(abs(a - b) <= tolerance for a, b in zip(previous, current_value)):
            current += 1
            if current > longest:
                longest = current
                longest_start = current_start
        else:
            current = 1
            current_start = index
    return longest_start, longest


def _vector_deltas(values: list[list[float]]) -> list[list[float]]:
    return [
        [abs(current[j] - previous[j]) for j in range(len(current))]
        for previous, current in zip(values, values[1:])
    ]


def _load_rows(dataset_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError("pyarrow is required to audit dataset Parquet files") from exc

    info_path = dataset_path / "meta" / "info.json"
    if not info_path.is_file():
        raise RuntimeError(f"Missing dataset metadata: {info_path}")
    info = json.loads(info_path.read_text(encoding="utf-8"))
    parquet_files = sorted((dataset_path / "data").glob("chunk-*/file-*.parquet"))
    if not parquet_files:
        raise RuntimeError(f"No Parquet data files found below {dataset_path / 'data'}")

    columns = [
        "action",
        "observation.state",
        "timestamp",
        "frame_index",
        "episode_index",
        "index",
    ]
    rows: list[dict[str, Any]] = []
    for parquet_path in parquet_files:
        table = pq.read_table(parquet_path, columns=columns).to_pydict()
        for row_index in range(len(table["episode_index"])):
            rows.append({key: table[key][row_index] for key in columns})
    return info, rows


def build_motion_audit(
    info: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    arm_jump_threshold: float = DEFAULT_ARM_JUMP,
    gripper_jump_threshold: float = DEFAULT_GRIPPER_JUMP,
    arm_gap_threshold: float = DEFAULT_ARM_GAP,
    gripper_gap_threshold: float = DEFAULT_GRIPPER_GAP,
) -> dict[str, Any]:
    features = info.get("features", {})
    joint_names = features.get("action", {}).get("names") or []
    if not joint_names:
        raise RuntimeError("Dataset metadata does not define action joint names")
    dimension = len(joint_names)
    if any(len(row["action"]) != dimension for row in rows):
        raise RuntimeError("Action dimensions do not match dataset metadata")
    if any(len(row["observation.state"]) != dimension for row in rows):
        raise RuntimeError("State dimensions do not match dataset metadata")

    fps = float(info.get("fps") or 30.0)
    expected_dt = 1.0 / fps
    actions = [[float(value) for value in row["action"]] for row in rows]
    states = [[float(value) for value in row["observation.state"]] for row in rows]
    finite_failures = sum(
        1
        for action, state in zip(actions, states)
        if not all(math.isfinite(value) for value in action + state)
    )
    global_min = [min(vector[j] for vector in actions) for j in range(dimension)]
    global_max = [max(vector[j] for vector in actions) for j in range(dimension)]
    global_range = [global_max[j] - global_min[j] for j in range(dimension)]
    boundary_margin = [value * 0.01 for value in global_range]

    grouped: dict[int, list[tuple[dict[str, Any], list[float], list[float]]]] = {}
    for row, action, state in zip(rows, actions, states):
        grouped.setdefault(int(row["episode_index"]), []).append((row, action, state))

    episode_starts: list[tuple[int, list[float]]] = []
    for episode_index, items in sorted(grouped.items()):
        first = min(items, key=lambda item: int(item[0]["frame_index"]))
        episode_starts.append((episode_index, first[2]))
    episode_start_states = [state for _episode, state in episode_starts]
    start_target = [
        percentile([state[index] for state in episode_start_states], 0.50)
        for index in range(dimension)
    ]
    start_q05 = [
        percentile([state[index] for state in episode_start_states], 0.05)
        for index in range(dimension)
    ]
    start_q95 = [
        percentile([state[index] for state in episode_start_states], 0.95)
        for index in range(dimension)
    ]
    medoid_index = min(
        range(len(episode_start_states)),
        key=lambda candidate: sum(
            abs(episode_start_states[candidate][index] - start_target[index])
            for index in range(dimension)
        ),
    )
    medoid_target = episode_start_states[medoid_index]
    medoid_episode = episode_starts[medoid_index][0]

    episodes: list[dict[str, Any]] = []
    all_action_deltas: list[list[float]] = []
    all_state_deltas: list[list[float]] = []
    all_gaps: list[list[float]] = []
    boundary_counts = [0] * dimension
    top_events: list[dict[str, Any]] = []

    for episode_index, items in sorted(grouped.items()):
        items.sort(key=lambda item: int(item[0]["frame_index"]))
        ep_rows = [item[0] for item in items]
        ep_actions = [item[1] for item in items]
        ep_states = [item[2] for item in items]
        action_deltas = _vector_deltas(ep_actions)
        state_deltas = _vector_deltas(ep_states)
        gaps = [
            [abs(action[j] - state[j]) for j in range(dimension)]
            for action, state in zip(ep_actions, ep_states)
        ]
        all_action_deltas.extend(action_deltas)
        all_state_deltas.extend(state_deltas)
        all_gaps.extend(gaps)

        near_counts = [0] * dimension
        for frame_offset, action in enumerate(ep_actions):
            for joint_index, value in enumerate(action):
                if global_range[joint_index] > 1e-6 and (
                    value <= global_min[joint_index] + boundary_margin[joint_index]
                    or value >= global_max[joint_index] - boundary_margin[joint_index]
                ):
                    near_counts[joint_index] += 1
                    boundary_counts[joint_index] += 1

        jump_counts = [0] * dimension
        gap_counts = [0] * dimension
        for delta_index, delta in enumerate(action_deltas):
            for joint_index, value in enumerate(delta):
                threshold = gripper_jump_threshold if joint_index == dimension - 1 else arm_jump_threshold
                if value > threshold:
                    jump_counts[joint_index] += 1
                    top_events.append(
                        {
                            "kind": "action_jump",
                            "episode": episode_index,
                            "frame": int(ep_rows[delta_index + 1]["frame_index"]),
                            "joint": joint_names[joint_index],
                            "value": value,
                            "threshold": threshold,
                            "before": ep_actions[delta_index][joint_index],
                            "after": ep_actions[delta_index + 1][joint_index],
                            "state_before": ep_states[delta_index][joint_index],
                            "state_after": ep_states[delta_index + 1][joint_index],
                            "state_delta": abs(
                                ep_states[delta_index + 1][joint_index]
                                - ep_states[delta_index][joint_index]
                            ),
                            "timestamp": float(ep_rows[delta_index + 1]["timestamp"]),
                        }
                    )
        for frame_offset, gap in enumerate(gaps):
            for joint_index, value in enumerate(gap):
                threshold = gripper_gap_threshold if joint_index == dimension - 1 else arm_gap_threshold
                if value > threshold:
                    gap_counts[joint_index] += 1
                    top_events.append(
                        {
                            "kind": "action_state_gap",
                            "episode": episode_index,
                            "frame": int(ep_rows[frame_offset]["frame_index"]),
                            "joint": joint_names[joint_index],
                            "value": value,
                            "threshold": threshold,
                        }
                    )

        frame_discontinuities = sum(
            int(current["frame_index"]) != int(previous["frame_index"]) + 1
            for previous, current in zip(ep_rows, ep_rows[1:])
        )
        timestamp_irregularities = sum(
            abs((float(current["timestamp"]) - float(previous["timestamp"])) - expected_dt)
            > max(expected_dt * 0.25, 1e-4)
            for previous, current in zip(ep_rows, ep_rows[1:])
        )
        flags: list[str] = []
        informational_flags: list[str] = []
        if any(jump_counts[:-1]):
            flags.append("abrupt_arm_action")
        if jump_counts[-1]:
            informational_flags.append("large_gripper_steps")
        if any(gap_counts[:-1]):
            flags.append("large_action_state_gap")
        if gap_counts[-1]:
            informational_flags.append("large_gripper_state_gap")
        if frame_discontinuities:
            flags.append("frame_discontinuity")
        if timestamp_irregularities:
            flags.append("timestamp_irregularity")
        if len(ep_actions) and max(near_counts[:-1], default=0) / len(ep_actions) >= 0.10:
            flags.append("arm_boundary_heavy")
        frozen_start, frozen_length = _longest_frozen_segment(ep_actions)
        if frozen_length / fps >= 5.0:
            informational_flags.append("long_stationary_segment")

        episodes.append(
            {
                "episode": episode_index,
                "frames": len(ep_actions),
                "duration_seconds": len(ep_actions) / fps,
                "flags": flags,
                "informational_flags": informational_flags,
                "boundary_near_counts": dict(zip(joint_names, near_counts)),
                "abrupt_action_counts": dict(zip(joint_names, jump_counts)),
                "large_action_state_gap_counts": dict(zip(joint_names, gap_counts)),
                "longest_identical_action_run_frames": frozen_length,
                "longest_identical_action_run_start_frame": int(
                    ep_rows[frozen_start]["frame_index"]
                ),
                "frame_discontinuities": frame_discontinuities,
                "timestamp_irregularities": timestamp_irregularities,
            }
        )

    joints: dict[str, Any] = {}
    for joint_index, name in enumerate(joint_names):
        action_values = [vector[joint_index] for vector in actions]
        action_delta_values = [vector[joint_index] for vector in all_action_deltas]
        state_delta_values = [vector[joint_index] for vector in all_state_deltas]
        gap_values = [vector[joint_index] for vector in all_gaps]
        joints[name] = {
            "action_min": global_min[joint_index],
            "action_q01": percentile(action_values, 0.01),
            "action_q50": percentile(action_values, 0.50),
            "action_q99": percentile(action_values, 0.99),
            "action_max": global_max[joint_index],
            "near_boundary_frames": boundary_counts[joint_index],
            "near_boundary_rate": boundary_counts[joint_index] / len(actions) if actions else 0.0,
            "action_delta_q99": percentile(action_delta_values, 0.99),
            "action_delta_max": max(action_delta_values, default=0.0),
            "state_delta_q99": percentile(state_delta_values, 0.99),
            "state_delta_max": max(state_delta_values, default=0.0),
            "action_state_gap_q99": percentile(gap_values, 0.99),
            "action_state_gap_max": max(gap_values, default=0.0),
        }

    top_events.sort(key=lambda event: event["value"] / event["threshold"], reverse=True)
    return {
        "schema_version": 1,
        "dataset": {
            "episodes": len(grouped),
            "frames": len(rows),
            "fps": fps,
            "joint_names": joint_names,
        },
        "read_only": True,
        "hardware_accessed": False,
        "finite_failures": finite_failures,
        "inference_start_pose": {
            "method": "median_first_observation_state",
            "episode_count": len(episode_start_states),
            "joint_names": joint_names,
            "target": medoid_target,
            "component_median": start_target,
            "source_episode": medoid_episode,
            "q05": start_q05,
            "q95": start_q95,
        },
        "thresholds": {
            "near_boundary_fraction_of_dataset_range": 0.01,
            "arm_action_jump_per_frame": arm_jump_threshold,
            "gripper_action_jump_per_frame": gripper_jump_threshold,
            "arm_action_state_gap": arm_gap_threshold,
            "gripper_action_state_gap": gripper_gap_threshold,
        },
        "joints": joints,
        "episodes": episodes,
        "representative_events": top_events[:100],
        "episodes_requiring_review": [episode["episode"] for episode in episodes if episode["flags"]],
        "automatic_episode_deletion_recommended": False,
    }


def render_summary(report: dict[str, Any]) -> str:
    dataset = report["dataset"]
    lines = [
        "Dataset motion audit: COMPLETE",
        f"  Episodes: {dataset['episodes']}",
        f"  Frames: {dataset['frames']}",
        f"  Finite failures: {report['finite_failures']}",
        "",
        "Per-joint quality:",
    ]
    for name, metrics in report["joints"].items():
        lines.append(
            f"  {name}: boundary={metrics['near_boundary_rate']:.1%}, "
            f"action delta p99/max={metrics['action_delta_q99']:.3f}/{metrics['action_delta_max']:.3f}, "
            f"action-state gap p99/max={metrics['action_state_gap_q99']:.3f}/{metrics['action_state_gap_max']:.3f}"
        )
    lines.extend(["", "Episode review:"])
    for episode in report["episodes"]:
        flags = ", ".join(episode["flags"]) if episode["flags"] else "none"
        informational = (
            ", ".join(episode["informational_flags"])
            if episode["informational_flags"]
            else "none"
        )
        lines.append(
            f"  Episode {episode['episode']}: {episode['frames']} frames; flags={flags}; "
            f"info={informational}; longest identical action="
            f"{episode['longest_identical_action_run_frames']} frames"
        )
    lines.append("")
    lines.append("No episodes are deleted or automatically excluded by this audit.")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable report between JSON markers.",
    )
    args = parser.parse_args()
    dataset_path = args.dataset.expanduser().resolve()
    info, rows = _load_rows(dataset_path)
    report = build_motion_audit(info, rows)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
        report["report_path"] = str(args.report.resolve())
    if args.json:
        print("__MOTION_AUDIT_JSON_START__")
        print(json.dumps(report))
        print("__MOTION_AUDIT_JSON_END__")
    else:
        print(render_summary(report))
    if args.report:
        print(f"Report: {args.report.resolve()}")
    return 0 if report["finite_failures"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

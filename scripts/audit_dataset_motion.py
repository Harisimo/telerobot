#!/usr/bin/env python3
"""Read-only integrity and starting-pose audit for a local LeRobot dataset.

This reads stored metadata and Parquet columns only. It never opens cameras,
connects to a robot, changes the dataset, or sends commands.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any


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

    columns = ["action", "observation.state", "frame_index", "episode_index"]
    rows: list[dict[str, Any]] = []
    for parquet_path in parquet_files:
        table = pq.read_table(parquet_path, columns=columns).to_pydict()
        for row_index in range(len(table["episode_index"])):
            rows.append({key: table[key][row_index] for key in columns})
    return info, rows


def build_motion_audit(
    info: dict[str, Any], rows: list[dict[str, Any]]
) -> dict[str, Any]:
    joint_names = info.get("features", {}).get("action", {}).get("names") or []
    if not joint_names:
        raise RuntimeError("Dataset metadata does not define action joint names")
    if not rows:
        raise RuntimeError("Dataset contains no recorded frames")

    dimension = len(joint_names)
    actions: list[list[float]] = []
    states: list[list[float]] = []
    for row in rows:
        action = row.get("action")
        state = row.get("observation.state")
        if not isinstance(action, (list, tuple)) or len(action) != dimension:
            raise RuntimeError("Action dimensions do not match dataset metadata")
        if not isinstance(state, (list, tuple)) or len(state) != dimension:
            raise RuntimeError("State dimensions do not match dataset metadata")
        actions.append([float(value) for value in action])
        states.append([float(value) for value in state])

    finite_failures = sum(
        not all(math.isfinite(value) for value in action + state)
        for action, state in zip(actions, states)
    )

    grouped: dict[int, list[tuple[dict[str, Any], list[float]]]] = {}
    for row, state in zip(rows, states):
        grouped.setdefault(int(row["episode_index"]), []).append((row, state))

    episode_starts: list[tuple[int, list[float]]] = []
    for episode_index, items in sorted(grouped.items()):
        first = min(items, key=lambda item: int(item[0]["frame_index"]))
        if all(math.isfinite(value) for value in first[1]):
            episode_starts.append((episode_index, first[1]))

    start_states = [state for _episode, state in episode_starts]
    if start_states:
        component_median = [
            percentile([state[index] for state in start_states], 0.50)
            for index in range(dimension)
        ]
        medoid_index = min(
            range(len(start_states)),
            key=lambda candidate: sum(
                abs(start_states[candidate][index] - component_median[index])
                for index in range(dimension)
            ),
        )
        target = start_states[medoid_index]
        source_episode = episode_starts[medoid_index][0]
    else:
        component_median = []
        target = []
        source_episode = None

    return {
        "schema_version": 2,
        "dataset": {
            "episodes": len(grouped),
            "frames": len(rows),
            "fps": float(info.get("fps") or 0.0),
            "joint_names": joint_names,
        },
        "read_only": True,
        "hardware_accessed": False,
        "finite_failures": int(finite_failures),
        "inference_start_pose": {
            "method": "recorded_medoid_nearest_component_median",
            "episode_count": len(start_states),
            "joint_names": joint_names,
            "target": target,
            "component_median": component_median,
            "source_episode": source_episode,
        },
    }


def render_summary(report: dict[str, Any]) -> str:
    dataset = report["dataset"]
    pose = report["inference_start_pose"]
    return "\n".join(
        [
            "Dataset integrity audit: COMPLETE",
            f"  Episodes: {dataset['episodes']}",
            f"  Frames: {dataset['frames']}",
            f"  Finite failures: {report['finite_failures']}",
            f"  Starting-pose source episode: {pose['source_episode']}",
        ]
    )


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
    info, rows = _load_rows(args.dataset.expanduser().resolve())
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

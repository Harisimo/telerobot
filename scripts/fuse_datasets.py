#!/usr/bin/env python3
"""Fuse local LeRobot datasets using the installed LeRobot implementation.

This helper is intentionally local-only.  It refuses incomplete datasets before
constructing LeRobot objects, so LeRobot cannot fall back to Hub downloads.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import random
import shutil
import sys
from pathlib import Path

# Make direct ``python scripts/fuse_datasets.py`` invocation independent of the
# caller's working directory/PYTHONPATH, matching the standalone validator.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Any missing local metadata must fail instead of triggering a Hub/cache fetch.
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["HF_DATASETS_OFFLINE"] = "1"


def _local_source(path: Path) -> None:
    if not path.is_dir():
        raise RuntimeError(f"dataset does not exist: {path}")
    required = [path / "meta" / "info.json", path / "data"]
    missing = [str(item) for item in required if not item.exists()]
    if missing:
        raise RuntimeError("dataset is incomplete: " + ", ".join(missing))
    if any(item.is_symlink() for item in path.rglob("*")):
        raise RuntimeError(f"dataset contains a symlink: {path}")
    parquet_files = sorted(path.rglob("*.parquet"))
    if not parquet_files:
        raise RuntimeError(f"dataset contains no Parquet files: {path.name}")
    for parquet_file in parquet_files:
        try:
            with parquet_file.open("rb") as stream:
                if stream.seek(0, os.SEEK_END) < 8:
                    valid = False
                else:
                    stream.seek(0)
                    header = stream.read(4)
                    stream.seek(-4, os.SEEK_END)
                    valid = header == b"PAR1" and stream.read(4) == b"PAR1"
        except OSError as exc:
            raise RuntimeError(
                f"dataset '{path.name}' could not read {parquet_file.relative_to(path)}"
            ) from exc
        if not valid:
            raise RuntimeError(
                f"dataset '{path.name}' is damaged: "
                f"{parquet_file.relative_to(path).as_posix()} is not a complete "
                "Parquet file. Remove this dataset from the fusion or restore it "
                "from a backup"
            )


def _tasks(path: Path) -> tuple[str, ...]:
    # Import the project helper lazily; this script is run from the repository
    # root by both native Linux and WSL command builders.
    from launcher.policy_runtime import extract_dataset_tasks

    info = json.loads((path / "meta" / "info.json").read_text(encoding="utf-8"))
    tasks_path = path / "meta" / "tasks.parquet"
    if tasks_path.is_file():
        try:
            import pyarrow.parquet as pq
            table = pq.read_table(tasks_path, columns=["task_index", "task"]).to_pydict()
            indices, raw_tasks = table.get("task_index", []), table.get("task", [])
            if len(indices) != len(raw_tasks) or not indices:
                raise RuntimeError("task table is empty or malformed")
            if sorted(indices) != list(range(len(indices))) or len(set(indices)) != len(indices):
                raise RuntimeError("task table indices are not contiguous")
            ordered = [raw_tasks[index] for index in sorted(range(len(indices)), key=lambda item: indices[item])]
            if any(not isinstance(task, str) or not task.strip() for task in ordered):
                raise RuntimeError("task table contains a blank task")
        except ImportError as exc:
            raise RuntimeError("pyarrow is required for task metadata validation") from exc
    jsonl_path = path / "meta" / "tasks.jsonl"
    if not tasks_path.is_file() and jsonl_path.is_file():
        rows = []
        for line in jsonl_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or type(row.get("task_index")) is not int:
                raise RuntimeError("task JSONL row is malformed")
            task = row.get("task")
            if not isinstance(task, str) or not task.strip():
                raise RuntimeError("task JSONL contains a blank task")
            rows.append((row["task_index"], task.strip()))
        if not rows or sorted(index for index, _task in rows) != list(range(len(rows))):
            raise RuntimeError("task JSONL indices are not contiguous")
    values = extract_dataset_tasks(info, path)
    if not values:
        raise RuntimeError(f"dataset has missing or invalid canonical task metadata: {path.name}")
    # Validate every stored task_index before LeRobot is allowed to aggregate.
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError("pyarrow is required for task association validation") from exc
    data_files = sorted((path / "data").glob("chunk-*/file-*.parquet"))
    if not data_files:
        raise RuntimeError(f"dataset contains no Parquet data: {path.name}")
    expected_frames = info.get("total_frames")
    expected_episodes = info.get("total_episodes")
    frame_count = 0
    episode_indices = set()
    for data_file in data_files:
        table = pq.read_table(data_file, columns=["task_index", "episode_index"])
        task_indices = table.column("task_index").to_pylist()
        raw_episode_indices = table.column("episode_index").to_pylist()
        if not task_indices:
            raise RuntimeError(f"dataset data file is empty: {data_file}")
        if len(task_indices) != len(raw_episode_indices):
            raise RuntimeError(f"dataset data columns have different lengths: {data_file}")
        frame_count += len(task_indices)
        episode_indices.update(raw_episode_indices)
        for task_index in task_indices:
            if type(task_index) is not int or not 0 <= task_index < len(values):
                raise RuntimeError(
                    f"invalid task_index {task_index!r} in {data_file.name}"
                )
    if type(expected_frames) is int and frame_count != expected_frames:
        raise RuntimeError(
            f"dataset frame count is {frame_count}, expected {expected_frames}"
        )
    if type(expected_episodes) is int and episode_indices != set(range(expected_episodes)):
        raise RuntimeError("dataset episode indices do not match metadata")
    return values


def _fingerprint(path: Path) -> tuple[tuple[str, int, int], ...]:
    return tuple(
        (item.relative_to(path).as_posix(), item.stat().st_size, item.stat().st_mtime_ns)
        for item in sorted(path.rglob("*"))
        if item.is_file()
    )


def _task_union(*task_groups) -> list[str]:
    """Order-preserving deduplicated union of source task lists."""
    return list(dict.fromkeys(task for tasks in task_groups for task in tasks))


def _assert_task_union_preserved(source_tasks, output_tasks) -> None:
    """Fail unless the merged task table still covers every source's tasks.

    A merge defect that collapses or deduplicates the task table while
    reindexing ``task_index`` would otherwise pass every count-based check and
    silently turn a multi-source fusion single-task.
    """
    dropped = sorted(set(_task_union(*source_tasks)) - set(output_tasks))
    if dropped:
        raise RuntimeError("fused dataset lost source tasks: " + ", ".join(dropped))


def fuse(sources: list[Path], output: Path, repo_id: str, mode: str, seed: int) -> dict:
    if len(sources) < 2:
        raise RuntimeError("at least two datasets are required")
    sources = [path.resolve() for path in sources]
    output = output.resolve()
    if output.exists():
        raise RuntimeError(f"fusion output already exists: {output}")
    if any(path == output or path in output.parents or output in path.parents for path in sources):
        raise RuntimeError("fusion output overlaps a source dataset")
    for source in sources:
        _local_source(source)
    # Validate source task tables and all stored task references before any
    # LeRobot metadata object can be constructed.
    source_tasks = [_tasks(path) for path in sources]
    before = [_fingerprint(path) for path in sources]

    from lerobot.datasets.aggregate import validate_all_metadata
    from lerobot.datasets.dataset_tools import merge_datasets, split_dataset
    from lerobot.datasets.lerobot_dataset import LeRobotDataset
    from lerobot.datasets.dataset_metadata import LeRobotDatasetMetadata

    metadata = [LeRobotDatasetMetadata(path.name, root=path) for path in sources]
    validate_all_metadata(metadata)
    datasets = [LeRobotDataset(repo_id=path.name, root=path) for path in sources]
    temp_root = output.parent / f".fuse-work-{output.name}"
    if temp_root.exists():
        raise RuntimeError(f"fusion staging path already exists: {temp_root}")
    temp_root.mkdir(parents=True)
    try:
        selected = [ds.num_episodes for ds in datasets]
        if mode == "equalized":
            target = min(selected)
            rng = random.Random(seed)
            subsets = []
            included = []
            for index, (dataset, count) in enumerate(zip(datasets, selected, strict=True)):
                indices = sorted(rng.sample(range(count), target))
                subset = split_dataset(
                    dataset,
                    {"selected": indices},
                    output_dir=temp_root / f"source-{index}",
                )["selected"]
                subsets.append(subset)
                included.append(indices)
            datasets = subsets
        elif mode == "all":
            included = [list(range(count)) for count in selected]
        else:
            raise RuntimeError(f"unsupported fusion mode: {mode}")

        merged = merge_datasets(datasets, output_repo_id=repo_id, output_dir=output)
        # Force the merged metadata object to be opened before publication.
        if int(merged.num_episodes) != sum(len(indices) for indices in included):
            raise RuntimeError("LeRobot merge returned an unexpected episode count")
        # Read the output through the same canonical task/reference checks so
        # an aggregate that accidentally dropped or remapped an association
        # cannot be published.
        output_tasks = _tasks(output)
        # Core requirement: a fused dataset must never silently become
        # single-task, so the merged task table must cover the sources' union.
        _assert_task_union_preserved(source_tasks, output_tasks)
        manifest = {
            "schema_version": 1,
            "version": "1",
            "type": "telerobot_dataset_fusion",
            "fused_dataset": repo_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "sources": [
                {
                    # Qualify with the library category folder: two sources may
                    # share a basename (recorded/alpha vs imported/alpha), and
                    # "alpha, alpha" is ambiguous provenance.  ``path`` keeps
                    # the exact location; ordering remains source-positional.
                    "name": f"{path.parent.name}/{path.name}",
                    "path": str(path),
                    "source_episodes": count,
                    "included_episodes": len(indices),
                    "selected_episode_indices": indices,
                    "tasks": list(tasks),
                }
                for path, count, indices, tasks in zip(sources, selected, included, source_tasks, strict=True)
            ],
            "mode": mode,
            "seed": seed,
            "total_episodes": sum(len(indices) for indices in included),
            "tasks": list(output_tasks),
        }
        (output / "meta" / "telerobot_fusion.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        if any(_fingerprint(path) != expected for path, expected in zip(sources, before, strict=True)):
            raise RuntimeError("source dataset changed during fusion")
        return manifest
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def review(sources: list[Path]) -> dict:
    """Run LeRobot's real metadata compatibility checks without creating output."""
    if len(sources) < 2:
        raise RuntimeError("at least two datasets are required")
    sources = [path.resolve() for path in sources]
    for source in sources:
        _local_source(source)
    source_tasks = [_tasks(path) for path in sources]
    from lerobot.datasets.aggregate import validate_all_metadata
    from lerobot.datasets.dataset_metadata import LeRobotDatasetMetadata

    metadata = [LeRobotDatasetMetadata(path.name, root=path) for path in sources]
    validate_all_metadata(metadata)
    return {
        "compatible": True,
        "sources": [
            {
                # Same category qualification as the fusion manifest so two
                # sources sharing a basename are never rendered identically.
                "name": f"{path.parent.name}/{path.name}",
                "path": str(path),
                "episodes": int(meta.total_episodes),
                "tasks": list(tasks),
                "fps": meta.fps,
                "robot_type": meta.robot_type,
            }
            for path, meta, tasks in zip(sources, metadata, source_tasks, strict=True)
        ],
        "tasks": _task_union(*source_tasks),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", action="append", required=True)
    parser.add_argument("--output")
    parser.add_argument("--repo-id")
    parser.add_argument("--review", action="store_true")
    parser.add_argument("--mode", choices=("all", "equalized"), default="all")
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        if args.review:
            manifest = review([Path(value) for value in args.source])
        elif not args.output or not args.repo_id:
            raise RuntimeError("--output and --repo-id are required for fusion")
        else:
            manifest = fuse(
                [Path(value) for value in args.source],
                Path(args.output),
                args.repo_id,
                args.mode,
                args.seed,
            )
    except Exception as exc:
        print(f"fusion failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1
    print("__DATASET_FUSION_JSON_START__", flush=True)
    print(json.dumps(manifest, ensure_ascii=False), flush=True)
    print("__DATASET_FUSION_JSON_END__", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

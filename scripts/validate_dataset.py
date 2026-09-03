#!/usr/bin/env python3
"""Validate a recorded TeLeRobot/LeRobot dataset for AI training readiness.

Usage:
    python scripts/validate_dataset.py <dataset_path_or_repo_id> [options]

Fusion uses ``--structure-only`` for the publication gate. It checks the
written dataset without decoding every camera frame; use the default mode for
the complete camera-freshness/deep audit.

This is a standalone, read-only validator. It does not modify the dataset, does
not touch LeRobot site-packages, and does not depend on the TeLeRobot runtime.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Enforced before any LeRobot/huggingface import, mirroring
# scripts/fuse_datasets.py: this deep validator backs publication decisions, so
# missing local metadata must fail instead of silently falling back to a Hub or
# cache download of non-local data.
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["HF_DATASETS_OFFLINE"] = "1"

# Ensure stdout can emit Unicode (emoji checkmarks) on Windows cp1252 consoles.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:
    pass

# ---------------------------------------------------------------------------
# Dependency probing
# ---------------------------------------------------------------------------

try:
    import numpy as np
except ImportError:  # pragma: no cover - runtime guard
    print(
        "ERROR: numpy is required but not installed. Install with `pip install numpy`."
    )
    sys.exit(2)

try:
    from lerobot.datasets.lerobot_dataset import LeRobotDataset
except ImportError:  # pragma: no cover - runtime guard
    LeRobotDataset = None  # type: ignore[assignment]

try:
    from lerobot.utils.constants import HF_LEROBOT_HOME
except ImportError:
    try:
        from lerobot.constants import HF_LEROBOT_HOME  # type: ignore[no-redef]
    except ImportError:
        HF_LEROBOT_HOME = Path(
            os.environ.get("HF_LEROBOT_HOME", "~/.cache/huggingface/lerobot")
        ).expanduser()

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ACTION_KEY = "action"
STATE_KEY = "observation.state"
CAMERA_PREFIX = "observation.images."
# ---------------------------------------------------------------------------
# Result containers
# ---------------------------------------------------------------------------


class Issue:
    """A single validation issue."""

    def __init__(self, severity: str, category: str, message: str):
        self.severity = severity  # "error" or "warning"
        self.category = category
        self.message = message

    def to_dict(self) -> Dict[str, Any]:
        return {
            "severity": self.severity,
            "category": self.category,
            "message": self.message,
        }

    def __str__(self) -> str:
        return f"[{self.severity.upper()}] {self.category}: {self.message}"


class ValidationReport:
    """Accumulates issues and tracks pass/fail state."""

    def __init__(self) -> None:
        self.issues: List[Issue] = []
        self.dataset_info: Dict[str, Any] = {}
        # Progress counters for detailed reporting
        self.episodes_checked = 0
        # LeRobot loader frame validation counters
        self.lerobot_frames_ok: int = 0
        self.lerobot_frames_fail: int = 0
        # Strict shape validation against metadata
        self.action_shape_failures = 0
        self.state_shape_failures = 0
        self.image_shape_failures = 0
        self.missing_camera_failures = 0
        # Fail-fast tracking for LeRobot frame validation loop
        self.stopped_early = False
        self.first_failure_frame = None
        # Populated by the deep frame pass.  This is intentionally separate
        # from the validator's pass/fail issues: decoded video can provide
        # useful exact-repeat evidence even when the source camera frame ID
        # was not persisted in the dataset.
        self.camera_cadence: Dict[str, Any] = {}
        # Fusion publication uses a structural pass so it does not decode
        # every camera frame. The normal deep mode remains the explicit
        # camera-freshness audit exposed by the dashboard.
        self.validation_mode = "deep"

    def add(self, issue: Issue) -> None:
        self.issues.append(issue)

    def error(self, category: str, message: str) -> None:
        self.add(Issue("error", category, message))

    def warning(self, category: str, message: str) -> None:
        self.add(Issue("warning", category, message))

    @property
    def has_errors(self) -> bool:
        return any(i.severity == "error" for i in self.issues)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "issues": [i.to_dict() for i in self.issues],
            "dataset_info": self.dataset_info,
            "passed": not self.has_errors,
            "counters": {
                "episodes_checked": self.episodes_checked,
            },
            "status": {
                "warnings": sum(1 for i in self.issues if i.severity == "warning"),
                "errors": sum(1 for i in self.issues if i.severity == "error"),
                "action_shape": "PASS" if self.action_shape_failures == 0 else "FAIL",
                "state_shape": "PASS" if self.state_shape_failures == 0 else "FAIL",
                "image_shapes": "PASS" if self.image_shape_failures == 0 else "FAIL",
                "missing_cameras": self.missing_camera_failures,
            },
            "lerobot_loader_used": getattr(self, "lerobot_loader_used", False),
            "lerobot_frames_ok": self.lerobot_frames_ok,
            "lerobot_frames_fail": self.lerobot_frames_fail,
            "action_finite_ok": getattr(self, "action_finite_ok", None),
            "state_finite_ok": getattr(self, "state_finite_ok", None),
            "stopped_early": self.stopped_early,
            "first_failure_frame": self.first_failure_frame,
            "camera_cadence": self.camera_cadence,
            "validation_mode": self.validation_mode,
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_root(root_override: Optional[str]) -> Path:
    if root_override:
        return Path(root_override).expanduser()
    return Path(HF_LEROBOT_HOME).expanduser()


def _is_local_path(s: str) -> bool:
    """Return True if 's' looks like a local filesystem path (exists on disk)."""
    return os.path.exists(s)


def _load_dataset(repo_id_or_path: str, root: Path) -> Tuple[Any, Optional[str]]:
    """Load a LeRobot dataset.

    Uses the same native LeRobotDataset loader as training.
    """
    # --- Resolve dataset path ---
    if _is_local_path(repo_id_or_path):
        dataset_path = Path(repo_id_or_path).expanduser().resolve()
        if not dataset_path.exists():
            return None, f"Dataset path does not exist: {dataset_path}"
        repo_id = dataset_path.name
    else:
        # LeRobot 0.6.1 stores local datasets directly below
        # HF_LEROBOT_HOME/<repo_id>. Keep the former /local layout as a
        # read-only compatibility fallback for older TeLeRobot recordings.
        lerobot_home = root or Path.home() / ".cache" / "huggingface" / "lerobot"
        canonical_dataset_path = lerobot_home / repo_id_or_path
        legacy_dataset_path = lerobot_home / "local" / repo_id_or_path
        if canonical_dataset_path.exists():
            dataset_path = canonical_dataset_path
            repo_id = repo_id_or_path
        elif legacy_dataset_path.exists():
            dataset_path = legacy_dataset_path
            repo_id = repo_id_or_path
        else:
            dataset_path = None
            repo_id = repo_id_or_path

    if LeRobotDataset is None:
        return None, "lerobot is not installed; cannot load dataset."

    if dataset_path is not None and dataset_path.exists():
        try_root = str(dataset_path)
        try_repo = repo_id
    else:
        try_root = None
        try_repo = repo_id

    try:
        if try_root is None:
            return LeRobotDataset(repo_id=try_repo), None
        return LeRobotDataset(repo_id=try_repo, root=try_root), None
    except Exception as exc:
        return None, f"LeRobotDataset could not load '{repo_id_or_path}': {exc}"


def _iter_camera_keys(features: Dict[str, Any]) -> List[str]:
    return [k for k in features if k.startswith(CAMERA_PREFIX)]


def _camera_name_from_key(key: str) -> str:
    return key[len(CAMERA_PREFIX) :] if key.startswith(CAMERA_PREFIX) else key


def _feature_shape(features: Dict[str, Any], key: str) -> Optional[Tuple[int, ...]]:
    ft = features.get(key)
    if ft is None:
        return None
    shape = ft.get("shape") if isinstance(ft, dict) else None
    if shape is None:
        return None
    return tuple(shape) if isinstance(shape, (list, tuple)) else (int(shape),)


def _scalar_float(value: Any) -> Optional[float]:
    """Convert a scalar tensor/NumPy value to a finite float, if possible."""
    try:
        if hasattr(value, "detach"):
            value = value.detach().cpu()
        if hasattr(value, "item"):
            value = value.item()
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _frame_identity(frame: Any) -> Optional[bytes]:
    """Return an exact decoded-frame identity without retaining the image.

    The validator has already decoded this image for shape/finite checks.  A
    digest lets the cadence pass compare adjacent decoded frames without a
    second video read or an unbounded image buffer.  Shape and dtype are part
    of the digest so equal bytes with different representations do not count
    as equal frames.
    """
    if frame is None:
        return None
    try:
        if hasattr(frame, "detach"):
            frame = frame.detach().cpu().numpy()
        array = np.asarray(frame)
        if array.ndim < 2:
            return None
        digest = hashlib.blake2b(digest_size=16)
        digest.update(repr((array.shape, str(array.dtype))).encode("ascii"))
        digest.update(np.ascontiguousarray(array).tobytes())
        return digest.digest()
    except Exception:  # noqa: BLE001 - cadence evidence is best effort
        return None


class CameraCadenceTracker:
    """Accumulate decoded exact-repeat evidence from the existing frame pass.

    LeRobot stores one row timestamp per recording sample and returns decoded
    camera images, but does not generally persist the source reader's camera
    frame ID.  Consequently this tracker reports *decoded* distinct cadence
    and exact adjacent repeats.  It never treats the metadata/container FPS
    as freshness and explicitly marks source freshness unavailable.
    """

    def __init__(self, camera_keys: Sequence[str]) -> None:
        self._states: Dict[str, Dict[str, Any]] = {
            key: {
                "samples": 0,
                "timestamp_samples": 0,
                "identity_samples": 0,
                "invalid_timestamp": False,
                "invalid_identity": False,
                "episodes": {},
            }
            for key in camera_keys
        }

    def update(
        self,
        camera_key: str,
        *,
        episode_index: Any,
        timestamp: Any,
        frame: Any,
        frame_identity: Optional[bytes] = None,
    ) -> None:
        state = self._states.get(camera_key)
        if state is None:
            return
        state["samples"] += 1
        ts = _scalar_float(timestamp)
        identity = frame_identity if frame_identity is not None else _frame_identity(frame)
        episode = _scalar_float(episode_index)
        if episode is None:
            state["invalid_timestamp"] = True
            state["invalid_identity"] = True
            return
        episode_key = int(episode)
        episode_state = state["episodes"].setdefault(
            episode_key,
            {
                "samples": 0,
                "timestamp_samples": 0,
                "identity_samples": 0,
                "first_timestamp": None,
                "last_timestamp": None,
                "last_identity": None,
                "distinct_frames": 0,
                "duplicate_frames": 0,
            },
        )
        episode_state["samples"] += 1
        if ts is None:
            state["invalid_timestamp"] = True
        else:
            state["timestamp_samples"] += 1
            episode_state["timestamp_samples"] += 1
            if episode_state["first_timestamp"] is None:
                episode_state["first_timestamp"] = ts
            elif episode_state["last_timestamp"] is not None and ts <= episode_state["last_timestamp"]:
                state["invalid_timestamp"] = True
            episode_state["last_timestamp"] = ts
        if identity is None:
            state["invalid_identity"] = True
        else:
            state["identity_samples"] += 1
            episode_state["identity_samples"] += 1
            if episode_state["last_identity"] is None:
                episode_state["distinct_frames"] = 1
            elif identity == episode_state["last_identity"]:
                episode_state["duplicate_frames"] += 1
            else:
                episode_state["distinct_frames"] += 1
            episode_state["last_identity"] = identity

    def report(self, *, complete: bool) -> Dict[str, Any]:
        cameras: Dict[str, Any] = {}
        for key, state in self._states.items():
            samples = int(state["samples"])
            distinct = sum(int(item["distinct_frames"]) for item in state["episodes"].values())
            duplicates = sum(int(item["duplicate_frames"]) for item in state["episodes"].values())
            eligible_transitions = sum(
                max(int(item["samples"]) - 1, 0)
                for item in state["episodes"].values()
            )
            elapsed = 0.0
            measurable_episodes = 0
            for item in state["episodes"].values():
                first = item["first_timestamp"]
                last = item["last_timestamp"]
                if first is not None and last is not None and last > first:
                    elapsed += last - first
                    measurable_episodes += 1
            decoded_fps = (
                (distinct - len(state["episodes"])) / elapsed
                if elapsed > 0 and distinct > len(state["episodes"])
                else None
            )
            available = bool(
                complete
                and samples > 1
                and state["episodes"]
                and not state["invalid_timestamp"]
                and not state["invalid_identity"]
                and state["timestamp_samples"] == samples
                and state["identity_samples"] == samples
                and measurable_episodes == len(state["episodes"])
                and decoded_fps is not None
            )
            reasons = []
            if not complete:
                reasons.append("frame validation stopped before all rows were checked")
            if samples <= 1:
                reasons.append("fewer than two camera samples")
            if state["invalid_timestamp"] or state["timestamp_samples"] != samples:
                reasons.append("recorded timestamps unavailable or invalid")
            if state["invalid_identity"] or state["identity_samples"] != samples:
                reasons.append("decoded frame identity unavailable")
            if measurable_episodes != len(state["episodes"]):
                reasons.append("timestamp span is not measurable")
            if decoded_fps is None and not reasons:
                reasons.append("fewer than two distinct decoded frames")
            cameras[_camera_name_from_key(key)] = {
                "status": "available" if available else "unavailable",
                "samples": samples,
                "distinct_decoded_frames": distinct,
                "eligible_adjacent_transitions": eligible_transitions,
                "exact_adjacent_duplicate_count": duplicates,
                "exact_adjacent_duplicate_percentage": (
                    100.0 * duplicates / eligible_transitions
                    if eligible_transitions
                    else None
                ),
                "decoded_distinct_fps": decoded_fps,
                # This is deliberately a post-encoding metric.  H.264
                # inter-frames can decode identically after quantization even
                # when the source images differ, so it must never be used as
                # a camera/source freshness estimate.
                "decoded_distinct_fps_basis": "post_encoding_decoded_visual_identity",
                "source_freshness_unavailable_reason": (
                    "source camera frame identity was not persisted"
                ),
                "unavailable_reason": "; ".join(dict.fromkeys(reasons)) or None,
            }

        available_metrics = [
            item for item in cameras.values() if item["status"] == "available"
        ]
        aggregate_status = (
            "available"
            if len(available_metrics) == len(cameras) and available_metrics
            else ("partial" if available_metrics else "unavailable")
        )
        return {
            "status": aggregate_status,
            "cameras": cameras,
            "average_decoded_distinct_fps": (
                sum(item["decoded_distinct_fps"] for item in available_metrics)
                / len(available_metrics)
                if available_metrics
                else None
            ),
            "average_exact_adjacent_duplicate_percentage": (
                sum(
                    item["exact_adjacent_duplicate_percentage"]
                    for item in available_metrics
                )
                / len(available_metrics)
                if available_metrics
                else None
            ),
            "cameras_in_average": len(available_metrics),
            "source_freshness_unavailable_reason": (
                "source camera frame identity was not persisted"
            ),
            "decoded_distinct_fps_basis": "post_encoding_decoded_visual_identity",
        }


# ---------------------------------------------------------------------------
# Validation steps
# ---------------------------------------------------------------------------


def validate_structure(dataset: Any, report: ValidationReport) -> None:
    """Check on-disk structure: meta/info.json, parquet files, columns."""
    root_attr = getattr(dataset, "root", None)
    root_path = Path(root_attr) if root_attr is not None else None
    repo_id = getattr(dataset, "repo_id", "<unknown>")

    if root_path is None:
        report.warning(
            "structure", "dataset.root attribute not available; skipping on-disk checks"
        )
        report.dataset_info["repo_id"] = repo_id
        return

    report.dataset_info["repo_id"] = repo_id
    report.dataset_info["root"] = str(root_path)

    info_path = root_path / "meta" / "info.json"
    if not info_path.exists():
        report.error("structure", f"meta/info.json missing at {info_path}")
    else:
        try:
            with open(info_path, "r", encoding="utf-8") as f:
                info = json.load(f)
            report.dataset_info["info"] = {
                "total_frames": info.get("total_frames"),
                "total_episodes": info.get("total_episodes"),
                "fps": info.get("fps"),
            }
        except Exception as exc:  # noqa: BLE001
            report.error("structure", f"meta/info.json is not valid JSON: {exc}")

    data_dir = root_path / "data"
    if not data_dir.exists():
        report.error("structure", f"data/ directory missing at {data_dir}")
    else:
        parquet_files = list(data_dir.rglob("*.parquet"))
        if not parquet_files:
            report.error("structure", "no parquet files found under data/")


def validate_features(dataset: Any, report: ValidationReport) -> None:
    """Check that action / observation.state / camera keys exist in features."""
    features = getattr(dataset, "features", None)
    if features is None:
        report.error("features", "dataset.features is not available")
        return

    if not isinstance(features, dict):
        report.error("features", "dataset.features is not a dict")
        return

    report.dataset_info["features"] = {}

    # action
    if ACTION_KEY not in features:
        report.error("features", f"missing '{ACTION_KEY}' feature")
    else:
        shape = _feature_shape(features, ACTION_KEY)
        report.dataset_info["features"][ACTION_KEY] = {
            "shape": list(shape) if shape else None
        }
        if shape is None:
            report.warning("features", f"'{ACTION_KEY}' has no shape metadata")

    # observation.state
    if STATE_KEY not in features:
        report.error("features", f"missing '{STATE_KEY}' feature")
    else:
        shape = _feature_shape(features, STATE_KEY)
        report.dataset_info["features"][STATE_KEY] = {
            "shape": list(shape) if shape else None
        }
        if shape is None:
            report.warning("features", f"'{STATE_KEY}' has no shape metadata")

    # cameras
    camera_keys = _iter_camera_keys(features)
    if not camera_keys:
        report.warning(
            "features", "no camera image features found (observation.images.*)"
        )
    for ck in camera_keys:
        shape = _feature_shape(features, ck)
        report.dataset_info["features"][ck] = {"shape": list(shape) if shape else None}


def validate_fusion_structure(dataset: Any, report: ValidationReport) -> None:
    """Validate fusion output without decoding camera frames.

    LeRobot's merger and the fusion helper already validate metadata and task
    references. This pass adds cheap publication checks for Parquet footers,
    row counts, and video containers. Full decoded-frame/freshness analysis
    remains available through the explicit deep-validation action.
    """
    root = Path(getattr(dataset, "root", ""))
    expected_frames = (report.dataset_info.get("info") or {}).get("total_frames")
    data_files = sorted((root / "data").rglob("*.parquet"))
    if not data_files:
        report.error("structure", "fusion output contains no Parquet data files")
        return
    try:
        import pyarrow.parquet as pq
    except ImportError:
        report.error("dependency", "pyarrow is required for fusion structure validation")
        return
    rows = 0
    for path in data_files:
        try:
            metadata = pq.read_metadata(path)
            if metadata.num_rows <= 0:
                report.error("parquet", f"empty Parquet data file: {path.name}")
            required_columns = {"action", "observation.state", "episode_index", "task_index"}
            # ParquetSchema.names exposes leaf names for nested/fixed-size
            # list columns (for example ``action.list.element``). Compare
            # against Arrow's top-level schema so normal LeRobot vector
            # columns are not falsely rejected.
            schema = metadata.schema.to_arrow_schema()
            missing = sorted(required_columns - set(schema.names))
            if missing:
                report.error("parquet", f"Parquet schema missing {', '.join(missing)} in {path.name}")
            rows += metadata.num_rows
        except Exception as exc:  # noqa: BLE001
            report.error("parquet", f"cannot read Parquet footer {path.name}: {exc}")
    if type(expected_frames) is int and rows != expected_frames:
        report.error("parquet", f"Parquet rows {rows} do not match metadata total_frames {expected_frames}")

    features = getattr(dataset, "features", {}) or {}
    video_features = [
        key for key, value in features.items()
        if key.startswith(CAMERA_PREFIX) and isinstance(value, dict) and value.get("dtype") == "video"
    ]
    video_root = root / "videos"
    video_files = sorted(video_root.rglob("*.mp4")) if video_root.is_dir() else []
    if video_features and not video_files:
        report.error("video", "video camera features are present but no video files were published")
    if video_files:
        try:
            import av
        except ImportError:
            report.error("dependency", "PyAV is required for fusion video-container validation")
        else:
            for path in video_files:
                if path.stat().st_size <= 0:
                    report.error("video", f"empty video file: {path.name}")
                    continue
                try:
                    with av.open(str(path)) as container:
                        if not container.streams:
                            report.error("video", f"video has no streams: {path.name}")
                except Exception as exc:  # noqa: BLE001
                    report.error("video", f"video container cannot be opened {path.name}: {exc}")




# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def parse_expected_cameras(s: Optional[str]) -> Optional[List[str]]:
    if s is None:
        return None
    cams = [c.strip() for c in s.split(",") if c.strip()]
    return cams or None


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate a TeLeRobot/LeRobot dataset for AI training readiness.",
    )
    parser.add_argument(
        "dataset",
        help="Dataset repo_id (e.g. 'telerobot_data_v2') or local path to the dataset directory.",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="Override LeRobot cache root (default: HF_LEROBOT_HOME).",
    )
    parser.add_argument(
        "--expected-cameras",
        default=None,
        help="Comma-separated list of expected camera image keys (e.g. 'right_wrist,overhead').",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as JSON instead of human-readable text.",
    )
    parser.add_argument(
        "--structure-only",
        action="store_true",
        help="Check metadata, Parquet, and video containers without decoding every frame.",
    )
    return parser


def run_validation(args: argparse.Namespace) -> ValidationReport:
    report = ValidationReport()

    if LeRobotDataset is None:
        report.error("dependency", "lerobot is not installed; cannot load dataset.")
        return report

    root = _resolve_root(args.root)
    print(f"[validate] Reading metadata...", flush=True)
    dataset, load_err = _load_dataset(args.dataset, root)
    if dataset is None:
        report.error("loadability", load_err or "unknown load error")
        return report

    # Loadability summary.
    num_episodes = getattr(dataset, "num_episodes", None)
    num_frames = getattr(dataset, "num_frames", None)
    report.dataset_info["num_episodes"] = num_episodes
    report.dataset_info["num_frames"] = num_frames
    # Carry authoritative canonical tasks through the WSL validator result so
    # Windows hosts without pyarrow can still make training decisions after a
    # deep validation.  Missing task metadata is valid for legacy recordings;
    # references are strict when a task table exists.
    tasks: List[str] = []
    task_associations_valid = True
    try:
        task_file = Path(dataset.root) / "meta" / "tasks.parquet"
        if task_file.is_file():
            import pyarrow.parquet as pq
            task_table = pq.read_table(task_file, columns=["task_index", "task"]).to_pydict()
            pairs = list(zip(task_table.get("task_index", []), task_table.get("task", []), strict=True))
            if not pairs or sorted(index for index, _task in pairs) != list(range(len(pairs))):
                raise ValueError("task metadata indices are invalid")
            tasks = [task for _index, task in sorted(pairs)]
            if any(not isinstance(task, str) or not task.strip() for task in tasks):
                raise ValueError("task metadata contains a blank task")
            for data_file in sorted((Path(dataset.root) / "data").glob("chunk-*/file-*.parquet")):
                for task_index in pq.read_table(data_file, columns=["task_index"]).column("task_index").to_pylist():
                    if type(task_index) is not int or not 0 <= task_index < len(tasks):
                        task_associations_valid = False
                        break
                if not task_associations_valid:
                    break
    except (ImportError, OSError, ValueError, KeyError) as exc:
        task_associations_valid = False
        report.error("tasks", f"canonical task metadata is invalid: {exc}")
    report.dataset_info["tasks"] = tasks
    report.dataset_info["tasks_present"] = bool(tasks)
    report.dataset_info["task_associations_valid"] = task_associations_valid
    if not task_associations_valid and not report.has_errors:
        report.error("tasks", "frame task references are invalid")
    total_episodes = num_episodes or 0
    print(
        f"[validate] Found {total_episodes} episodes, {num_frames or 0} frames",
        flush=True,
    )

    if num_episodes == 0:
        report.error("loadability", "dataset has 0 episodes (empty dataset)")
        # Still run structure/features checks for completeness.
        validate_structure(dataset, report)
        validate_features(dataset, report)
        return report

    # Structure + features.
    validate_structure(dataset, report)
    validate_features(dataset, report)

    if getattr(args, "structure_only", False):
        report.validation_mode = "structure"
        report.episodes_checked = num_episodes or 0
        validate_fusion_structure(dataset, report)
        return report

    # Check if we have a LeRobotDataset (supports frame loading through training path)
    _feats = getattr(dataset, "features", {}) or {}
    _has_cameras = any(k.startswith("observation.images.") for k in _feats)
    has_lerobot_loader = (
        dataset is not None
        and _has_cameras
        and hasattr(dataset, "__getitem__")
        and hasattr(dataset, "num_frames")
    )
    lerobot_camera_keys = (
        [k for k in _feats if k.startswith("observation.images.")]
        if has_lerobot_loader
        else []
    )

    # Determine camera keys from features.
    features = getattr(dataset, "features", {}) or {}
    camera_keys = _iter_camera_keys(features)
    expected_cameras = parse_expected_cameras(args.expected_cameras)

    if not has_lerobot_loader:
        report.error(
            "loadability",
            "dataset does not expose the native LeRobot frame-loading interface",
        )
        return report

    report.episodes_checked = num_episodes or 0
    camera_cadence = CameraCadenceTracker(lerobot_camera_keys)

    print(f"[validate] metadata_validation_complete total={total_episodes}", flush=True)

    # --- LeRobot-based frame validation (dataset-wide, same path training uses) ---
    if lerobot_camera_keys:
        print(
            f"[validate] lerobot_frame_validation_start total_frames={dataset.num_frames}",
            flush=True,
        )

        total_frames = dataset.num_frames
        # Extract expected shapes from metadata
        features = getattr(dataset, "features", {}) or {}
        action_feat = features.get("action", {})
        state_feat = features.get("observation.state", {})
        expected_action_shape = (
            tuple(action_feat.get("shape", [])) if action_feat.get("shape") else None
        )
        expected_state_shape = (
            tuple(state_feat.get("shape", [])) if state_feat.get("shape") else None
        )
        expected_camera_shapes = {}
        for ck in lerobot_camera_keys:
            cam_feat = features.get(ck, {})
            cam_shape = cam_feat.get("shape")
            if cam_shape:
                expected_camera_shapes[ck] = tuple(cam_shape)
        # Check ALL frames — Deep validate must be thorough

        frames_ok = 0
        frames_fail = 0
        frames_checked = 0
        failed_frames = set()
        max_failures = 10  # Fail-fast: stop after this many frame failures
        first_failure_frame = None
        first_failure_error = ""
        stopped_early = False
        # Print progress every 1% of total frames (at most every 100 frames)
        progress_interval = max(1, total_frames // 100)
        if progress_interval > 100:
            progress_interval = 100

        for frame_idx in range(total_frames):
            if frame_idx % progress_interval == 0:
                print(
                    f"[progress] stage=lerobot_frames checked={frames_checked} total={total_frames}",
                    flush=True,
                )
            # Fail-fast: stop if we've seen too many failures
            if len(failed_frames) >= max_failures:
                stopped_early = True
                break
            issue_count_before = len(report.issues)
            try:
                sample = dataset[int(frame_idx)]
                # The image is already decoded for the checks below.  Feed
                # that same object into cadence tracking so validation never
                # opens/decode a video a second time.
                for ck in lerobot_camera_keys:
                    camera_cadence.update(
                        ck,
                        episode_index=sample.get("episode_index"),
                        timestamp=sample.get("timestamp"),
                        frame=sample.get(ck),
                    )
                import torch

                # --- Check action exists and is valid ---
                action = sample.get("action")
                if action is None:
                    report.error(
                        "action_state",
                        f"action missing at frame {frame_idx}",
                    )
                    frames_fail += 1
                    continue
                if not isinstance(action, torch.Tensor):
                    report.error(
                        "action_state",
                        f"action not a tensor at frame {frame_idx}",
                    )
                    frames_fail += 1
                    continue
                if not torch.isfinite(action).all():
                    report.error(
                        "action_state",
                        f"action non-finite at frame {frame_idx}",
                    )
                    frames_fail += 1
                    continue
                action_shape = tuple(action.shape)
                if (
                    expected_action_shape is not None
                    and action_shape != expected_action_shape
                ):
                    report.error(
                        "action_state",
                        f"action shape {action_shape} != expected {expected_action_shape} at frame {frame_idx}",
                    )
                    report.action_shape_failures += 1
                    frames_fail += 1
                    continue
                elif expected_action_shape is None and (
                    len(action_shape) != 1 or action_shape[0] < 1
                ):
                    report.error(
                        "action_state",
                        f"action bad shape {action_shape} at frame {frame_idx}",
                    )
                    report.action_shape_failures += 1
                    frames_fail += 1
                    continue

                # --- Check observation.state exists and is valid ---
                state = sample.get("observation.state")
                if state is None:
                    report.error(
                        "action_state",
                        f"observation.state missing at frame {frame_idx}",
                    )
                    frames_fail += 1
                    continue
                if not isinstance(state, torch.Tensor):
                    report.error(
                        "action_state",
                        f"observation.state not a tensor at frame {frame_idx}",
                    )
                    frames_fail += 1
                    continue
                if not torch.isfinite(state).all():
                    report.error(
                        "action_state",
                        f"observation.state non-finite at frame {frame_idx}",
                    )
                    frames_fail += 1
                    continue
                state_shape = tuple(state.shape)
                if (
                    expected_state_shape is not None
                    and state_shape != expected_state_shape
                ):
                    report.error(
                        "action_state",
                        f"state shape {state_shape} != expected {expected_state_shape} at frame {frame_idx}",
                    )
                    report.state_shape_failures += 1
                    frames_fail += 1
                    continue
                elif expected_state_shape is None and (
                    len(state_shape) != 1 or state_shape[0] < 1
                ):
                    report.error(
                        "action_state",
                        f"state bad shape {state_shape} at frame {frame_idx}",
                    )
                    report.state_shape_failures += 1
                    frames_fail += 1
                    continue

                # --- Check camera images ---
                all_ok = True
                for ck in lerobot_camera_keys:
                    img = sample.get(ck)
                    if img is None:
                        report.error(
                            "video_read",
                            f"camera '{ck}' None at frame {frame_idx}",
                        )
                        report.missing_camera_failures += 1
                        all_ok = False
                        frames_fail += 1
                        continue

                    if not isinstance(img, torch.Tensor):
                        report.error(
                            "video_read",
                            f"camera '{ck}' not a tensor at frame {frame_idx}",
                        )
                        all_ok = False
                        frames_fail += 1
                        continue
                    if not torch.isfinite(img).all():
                        report.error(
                            "video_read",
                            f"camera '{ck}' non-finite at frame {frame_idx}",
                        )
                        all_ok = False
                        frames_fail += 1
                        continue
                    shape = tuple(img.shape)
                    expected = expected_camera_shapes.get(ck)
                    if expected is not None:
                        # Accept both CHW and HWC ordering
                        shape_ok = shape == expected
                        if not shape_ok:
                            # Try reversed (CHW vs HWC)
                            rev_expected = (
                                (expected[-1],) + expected[:-1]
                                if len(expected) == 3
                                else None
                            )
                            if rev_expected and shape == rev_expected:
                                shape_ok = True
                        if not shape_ok:
                            report.error(
                                "video_read",
                                f"camera '{ck}' shape {shape} != expected {expected} at frame {frame_idx}",
                            )
                            report.image_shape_failures += 1
                            all_ok = False
                            frames_fail += 1
                            continue
                    else:
                        # No metadata — fall back to weak check
                        if shape[0] < 1 or (len(shape) > 1 and shape[1] < 1):
                            report.error(
                                "video_read",
                                f"camera '{ck}' bad shape {shape} at frame {frame_idx}",
                            )
                            report.image_shape_failures += 1
                            all_ok = False
                            frames_fail += 1
                            continue
                if all_ok:
                    frames_ok += 1
            except Exception as e:
                report.error(
                    "video_read",
                    f"frame {frame_idx} exception: {e}",
                )
                frames_fail += 1
            finally:
                frames_checked += 1
                if len(report.issues) > issue_count_before:
                    failed_frames.add(frame_idx)
                    if first_failure_frame is None:
                        first_failure_frame = frame_idx
                        first_failure_error = report.issues[issue_count_before].message

        frames_fail = len(failed_frames)
        frames_ok = frames_checked - frames_fail
        # Final progress line
        print(
            f"[progress] stage=lerobot_frames checked={frames_checked} total={total_frames}",
            flush=True,
        )
        if stopped_early:
            print(
                f"[validate] lerobot_fail_fast stopped_after={frames_fail}_failures "
                f"first_failure_frame={first_failure_frame} checked={frames_checked} "
                f"first_error={first_failure_error[:200] if first_failure_error else 'unknown'}",
                flush=True,
            )

        action_finite_ok = not any(
            issue.category == "action_state"
            and issue.message.startswith("action ")
            for issue in report.issues
        )
        state_finite_ok = not any(
            issue.category == "action_state"
            and issue.message.startswith(("observation.state ", "state "))
            for issue in report.issues
        )

        report.lerobot_frames_ok = frames_ok
        report.lerobot_frames_fail = frames_fail
        report.lerobot_loader_used = True
        report.action_finite_ok = action_finite_ok
        report.state_finite_ok = state_finite_ok

        checked = frames_checked
        status = (
            "FAIL_FAST"
            if stopped_early
            else (
                "PASS"
                if frames_fail == 0 and checked == total_frames
                else ("INCOMPLETE" if checked < total_frames else "FAIL")
            )
        )
        report.stopped_early = stopped_early
        report.first_failure_frame = first_failure_frame
        print(
            f"[validate] lerobot_frame_validation_done checked={checked} total={total_frames} "
            f"ok={frames_ok} fail={frames_fail} status={status} "
            f"stopped_early={stopped_early} first_failure_frame={first_failure_frame} "
            f"action_finite={action_finite_ok} state_finite={state_finite_ok}",
            flush=True,
        )

        report.camera_cadence = camera_cadence.report(complete=not stopped_early)
        for camera_name, metric in report.camera_cadence["cameras"].items():
            if metric["status"] != "available":
                report.warning(
                    "camera_cadence",
                    f"camera '{camera_name}' cadence evidence unavailable: "
                    f"{metric['unavailable_reason'] or 'insufficient evidence'}",
                )
        print(
            "[validate] camera_cadence_done "
            f"status={report.camera_cadence['status']} "
            f"cameras={len(report.camera_cadence['cameras'])}",
            flush=True,
        )

    # Camera track completeness across all episodes (only if expected cameras given).
    if expected_cameras is not None and num_episodes:
        present_cameras = {_camera_name_from_key(ck) for ck in camera_keys}
        for ec in expected_cameras:
            if ec not in present_cameras:
                report.error(
                    "camera_track",
                    f"expected camera '{ec}' not present in dataset features",
                )

    return report


def render_human(report: ValidationReport, dataset_id: str) -> str:
    lines: List[str] = []
    info = report.dataset_info

    lines.append(f"Validating dataset: {dataset_id}")
    if info.get("root"):
        lines.append(f"Root: {info['root']}")
    lines.append("")

    if "num_episodes" in info:
        lines.append(
            f"Dataset loaded: {info.get('num_episodes')} episodes, "
            f"{info.get('num_frames')} total frames"
        )
    feats = info.get("features", {})
    feat_parts = []
    for k, v in feats.items():
        shape = v.get("shape")
        shape_str = f" ({','.join(str(s) for s in shape)})" if shape else ""
        feat_parts.append(f"{k}{shape_str}")
    if feat_parts:
        lines.append(f"Features: {', '.join(feat_parts)}")
    lines.append("")

    lines.append(f"Frames checked: {report.lerobot_frames_ok + report.lerobot_frames_fail}")
    lines.append(f"Frame failures: {report.lerobot_frames_fail}")
    lines.append(
        f"Action values finite: {'PASS' if getattr(report, 'action_finite_ok', False) else 'FAIL'}"
    )
    lines.append(
        f"State values finite: {'PASS' if getattr(report, 'state_finite_ok', False) else 'FAIL'}"
    )
    cadence = report.camera_cadence
    if cadence:
        lines.append("")
        lines.append(f"Camera cadence evidence: {cadence.get('status', 'unavailable')}")
        for camera_name, metric in cadence.get("cameras", {}).items():
            decoded_fps = metric.get("decoded_distinct_fps")
            fps_text = f"{decoded_fps:.2f} post-encoding decoded distinct FPS" if decoded_fps is not None else "post-encoding decoded distinct FPS unavailable"
            duplicate_pct = metric.get("exact_adjacent_duplicate_percentage")
            duplicate_text = (
                f"{duplicate_pct:.2f}% exact adjacent duplicates"
                if duplicate_pct is not None
                else "exact duplicate percentage unavailable"
            )
            lines.append(f"  {camera_name}: {fps_text}; {duplicate_text}")
            lines.append(
                "    source freshness: unavailable "
                f"({metric['source_freshness_unavailable_reason']})"
            )
        if cadence.get("average_decoded_distinct_fps") is not None:
            lines.append(
                "  Camera average: "
                f"{cadence['average_decoded_distinct_fps']:.2f} post-encoding decoded distinct FPS; "
                f"{cadence['average_exact_adjacent_duplicate_percentage']:.2f}% exact adjacent duplicates"
            )
    lines.append("")

    if report.has_errors:
        lines.append("RESULT: ISSUES FOUND — dataset is NOT training-ready ❌")
    else:
        lines.append("RESULT: ALL CHECKS PASSED — dataset is training-ready ✅")

    # Append detailed issue list if any.
    if report.issues:
        lines.append("")
        lines.append("Issues:")
        for issue in report.issues:
            lines.append(f"  {issue}")

    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    print(f"[validate] deep_validation_started dataset={args.dataset}", flush=True)
    report = run_validation(args)

    if args.json:
        print("__VALIDATION_JSON_START__", flush=True)
        print(json.dumps(report.to_dict(), indent=2, default=str))
        print("__VALIDATION_JSON_END__", flush=True)
    else:
        print(render_human(report, args.dataset))

    return 1 if report.has_errors else 0


if __name__ == "__main__":
    sys.exit(main())

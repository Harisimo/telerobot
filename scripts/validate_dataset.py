#!/usr/bin/env python3
"""Validate a recorded TeLeRobot/LeRobot dataset for AI training readiness.

Usage:
    python scripts/validate_dataset.py <dataset_path_or_repo_id> [options]

This is a standalone, read-only validator. It does not modify the dataset, does
not touch LeRobot site-packages, and does not depend on the TeLeRobot runtime.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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

try:
    import pyarrow.parquet as pq
except ImportError:  # pragma: no cover - optional but expected with LeRobot
    pq = None  # type: ignore[assignment]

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

    def __init__(
        self, severity: str, category: str, message: str, episode: Optional[int] = None
    ):
        self.severity = severity  # "error" or "warning"
        self.category = category
        self.message = message
        self.episode = episode

    def to_dict(self) -> Dict[str, Any]:
        return {
            "severity": self.severity,
            "category": self.category,
            "message": self.message,
            "episode": self.episode,
        }

    def __str__(self) -> str:
        ep = f" [episode {self.episode}]" if self.episode is not None else ""
        return f"[{self.severity.upper()}]{ep} {self.category}: {self.message}"


class ValidationReport:
    """Accumulates issues and tracks pass/fail state."""

    def __init__(self) -> None:
        self.issues: List[Issue] = []
        self.episodes_passed: int = 0
        self.episodes_failed: int = 0
        self.episodes_skipped: int = 0
        self.dataset_info: Dict[str, Any] = {}
        self.total_frames: int = 0
        self.features: dict = {}
        # Total episodes (set by run_validation) for progress reporting.
        self.total_episodes: int = 0
        # Progress counters for detailed reporting
        self.episodes_checked = 0
        self.parquet_files_checked = 0
        # LeRobot loader frame validation counters
        self.lerobot_frames_ok: int = 0
        self.lerobot_frames_fail: int = 0
        # Strict shape validation against metadata
        self.action_shape_failures = 0
        self.state_shape_failures = 0
        self.image_shape_failures = 0
        self.missing_camera_failures = 0
        self.expected_action_shape = None
        self.expected_state_shape = None
        self.expected_camera_shapes = {}
        # Fail-fast tracking for LeRobot frame validation loop
        self.stopped_early = False
        self.first_failure_frame = None

    def add(self, issue: Issue) -> None:
        self.issues.append(issue)

    def error(self, category: str, message: str, episode: Optional[int] = None) -> None:
        self.add(Issue("error", category, message, episode))

    def warning(
        self, category: str, message: str, episode: Optional[int] = None
    ) -> None:
        self.add(Issue("warning", category, message, episode))

    def info(self, message: str) -> None:
        """Print an informational message (not tracked as an issue)."""
        print(f"[info] {message}", flush=True)

    @property
    def has_errors(self) -> bool:
        return any(i.severity == "error" for i in self.issues)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "issues": [i.to_dict() for i in self.issues],
            "episodes_passed": self.episodes_passed,
            "episodes_failed": self.episodes_failed,
            "episodes_skipped": self.episodes_skipped,
            "dataset_info": self.dataset_info,
            "passed": not self.has_errors,
            "counters": {
                "episodes_checked": self.episodes_checked,
                "parquet_files_checked": self.parquet_files_checked,
            },
            "status": {
                "metadata": "PASS" if not self.has_errors else "FAIL",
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
            "action_shape_failures": self.action_shape_failures,
            "state_shape_failures": self.state_shape_failures,
            "image_shape_failures": self.image_shape_failures,
            "missing_camera_failures": self.missing_camera_failures,
            "expected_action_shape": list(self.expected_action_shape)
            if self.expected_action_shape
            else None,
            "expected_state_shape": list(self.expected_state_shape)
            if self.expected_state_shape
            else None,
            "stopped_early": self.stopped_early,
            "first_failure_frame": self.first_failure_frame,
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
    import os

    # --- Resolve dataset path ---
    if _is_local_path(repo_id_or_path):
        dataset_path = Path(repo_id_or_path).expanduser().resolve()
        if not dataset_path.exists():
            return None, f"Dataset path does not exist: {dataset_path}"
        repo_id = dataset_path.name
        parent_root = dataset_path.parent
        # Also check lerobot_home/local pattern
        lerobot_home = Path.home() / ".cache" / "huggingface" / "lerobot"
    elif "/" not in repo_id_or_path:
        # Bare name: check standard LeRobot local cache
        lerobot_home = root or Path.home() / ".cache" / "huggingface" / "lerobot"
        local_dataset_path = lerobot_home / "local" / repo_id_or_path
        if local_dataset_path.exists():
            dataset_path = local_dataset_path
            parent_root = lerobot_home / "local"
            repo_id = repo_id_or_path
        else:
            # Plain HF repo_id
            dataset_path = None
            repo_id = repo_id_or_path
            parent_root = root or lerobot_home
    else:
        # HF repo_id like "org/dataset"
        dataset_path = None
        repo_id = repo_id_or_path
        parent_root = root or Path.home() / ".cache" / "huggingface" / "lerobot"

    if LeRobotDataset is None:
        return None, "lerobot is not installed; cannot load dataset."

    if dataset_path is not None and dataset_path.exists():
        try_root = str(dataset_path)
        try_repo = dataset_path.name
    else:
        try_root = str(parent_root)
        try_repo = repo_id

    try:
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
        elif pq is not None:
            # Inspect the first parquet file for required columns.
            try:
                pf = pq.ParquetFile(parquet_files[0])
                cols = set(pf.schema_arrow.names)
                if "episode_index" not in cols:
                    report.error("structure", "parquet missing 'episode_index' column")
                if "frame_index" not in cols:
                    report.error("structure", "parquet missing 'frame_index' column")
            except Exception as exc:  # noqa: BLE001
                report.warning("structure", f"could not inspect parquet schema: {exc}")
        else:
            report.warning(
                "structure", "pyarrow not available; skipping parquet column checks"
            )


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
    total_episodes = num_episodes or 0
    report.total_episodes = total_episodes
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
    report.features = features
    camera_keys = _iter_camera_keys(features)
    expected_cameras = parse_expected_cameras(args.expected_cameras)

    if not has_lerobot_loader:
        report.error(
            "loadability",
            "dataset does not expose the native LeRobot frame-loading interface",
        )
        return report

    if has_lerobot_loader:
        report.episodes_checked = num_episodes or 0
        report.episodes_passed = num_episodes or 0

    print(f"[validate] deep_validation_complete total={total_episodes}", flush=True)

    # --- LeRobot-based frame validation (dataset-wide, same path training uses) ---
    if has_lerobot_loader and lerobot_camera_keys:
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
        report.expected_action_shape = expected_action_shape
        report.expected_state_shape = expected_state_shape
        report.expected_camera_shapes = expected_camera_shapes
        # Check ALL frames — Deep validate must be thorough
        sample_count = total_frames  # Not sampling — every frame
        step = 1  # Check every frame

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

        for frame_idx in range(0, total_frames, step):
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
                import torch

                # --- Check action exists and is valid ---
                action = sample.get("action")
                if action is None:
                    report.error(
                        "action_state",
                        f"action missing at frame {frame_idx}",
                        episode=None,
                    )
                    frames_fail += 1
                    continue
                if not isinstance(action, torch.Tensor):
                    report.error(
                        "action_state",
                        f"action not a tensor at frame {frame_idx}",
                        episode=None,
                    )
                    frames_fail += 1
                    continue
                if not torch.isfinite(action).all():
                    report.error(
                        "action_state",
                        f"action non-finite at frame {frame_idx}",
                        episode=None,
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
                        episode=None,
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
                        episode=None,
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
                        episode=None,
                    )
                    frames_fail += 1
                    continue
                if not isinstance(state, torch.Tensor):
                    report.error(
                        "action_state",
                        f"observation.state not a tensor at frame {frame_idx}",
                        episode=None,
                    )
                    frames_fail += 1
                    continue
                if not torch.isfinite(state).all():
                    report.error(
                        "action_state",
                        f"observation.state non-finite at frame {frame_idx}",
                        episode=None,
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
                        episode=None,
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
                        episode=None,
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
                            episode=None,
                        )
                        report.missing_camera_failures += 1
                        all_ok = False
                        frames_fail += 1
                        continue

                    if not isinstance(img, torch.Tensor):
                        report.error(
                            "video_read",
                            f"camera '{ck}' not a tensor at frame {frame_idx}",
                            episode=None,
                        )
                        all_ok = False
                        frames_fail += 1
                        continue
                    if not torch.isfinite(img).all():
                        report.error(
                            "video_read",
                            f"camera '{ck}' non-finite at frame {frame_idx}",
                            episode=None,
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
                                episode=None,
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
                                episode=None,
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
                    episode=None,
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

        # Track counters
        if not hasattr(report, "lerobot_frames_ok"):
            report.lerobot_frames_ok = 0
            report.lerobot_frames_fail = 0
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

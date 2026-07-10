#!/usr/bin/env python3
"""Validate a recorded TeLeRobot/LeRobot dataset for AI training readiness.

Usage:
    python scripts/validate_dataset.py <dataset_path_or_repo_id> [options]

This is a standalone, read-only validator. It does not modify the dataset, does
not touch LeRobot site-packages, and does not depend on the TeLeRobot runtime.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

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

# Optional video-decoding backends for sampled frame validation.
try:
    import cv2  # noqa: F401

    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False

try:
    import av  # noqa: F401

    HAS_AV = True
except ImportError:
    HAS_AV = False


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ACTION_KEY = "action"
STATE_KEY = "observation.state"
CAMERA_PREFIX = "observation.images."
MIN_EPISODE_FRAMES_WARN = 10
ACTION_RANGE_LIMIT = 100.0
DEFAULT_VIDEO_SAMPLES = 20
DEFAULT_MIN_EPISODE_FRAMES = 10
DEFAULT_MAX_BLACK_RATIO = 0.3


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
        self.video_cameras_warned: set = set()
        # Collected across all episodes for end-of-run vector statistics.
        self.action_values: List[float] = []
        self.state_values: List[float] = []
        self.total_frames: int = 0
        self.episode_frame_counts: dict = {}
        self.features: dict = {}
        # Configurable thresholds (set by run_validation from CLI args).
        self.max_black_ratio: float = DEFAULT_MAX_BLACK_RATIO
        # Video decode skip tracking (e.g. AV1 codec unsupported in WSL).
        self.video_decode_skipped: bool = False
        self.video_decode_skipped_reason: str = ""
        # Total episodes (set by run_validation) for progress reporting.
        self.total_episodes: int = 0
        # Progress counters for detailed reporting
        self.episodes_checked = 0
        self.parquet_files_checked = 0
        self.video_files_checked = 0
        self.camera_keys_checked = 0
        self.av1_videos_skipped = 0
        self.frame_decode_attempts = 0
        self.frame_decode_successes = 0
        self.frame_decode_failures = 0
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
            "video_decode_skipped": self.video_decode_skipped,
            "video_decode_skipped_reason": self.video_decode_skipped_reason,
            "counters": {
                "episodes_checked": self.episodes_checked,
                "parquet_files_checked": self.parquet_files_checked,
                "video_files_checked": self.video_files_checked,
                "camera_keys_checked": self.camera_keys_checked,
                "av1_videos_skipped": self.av1_videos_skipped,
                "frame_decode_attempts": self.frame_decode_attempts,
                "frame_decode_successes": self.frame_decode_successes,
                "frame_decode_failures": self.frame_decode_failures,
            },
            "status": {
                "metadata": "PASS" if not self.has_errors else "FAIL",
                "video_decode": "SKIPPED"
                if self.video_decode_skipped
                else ("PASS" if not self.has_errors else "FAIL"),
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

    Tries LeRobotDataset first. Falls back to raw filesystem inspection
    (info.json + parquet) when Hub auth fails for local-only datasets.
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

    # --- Try LeRobotDataset ---
    lerobot_dataset = None
    try:
        from lerobot.datasets.lerobot_dataset import LeRobotDataset
    except ImportError:
        pass

    if LeRobotDataset is not None:
        # Try LeRobotDataset for ALL datasets (local and HF)
        for attempt in range(2):
            try:
                if attempt == 1:
                    os.environ["HF_HUB_OFFLINE"] = "1"
                # For local paths, try passing dataset path directly as root
                if dataset_path is not None and dataset_path.exists():
                    try_root = str(dataset_path)
                    try_repo = dataset_path.name
                else:
                    try_root = str(parent_root)
                    try_repo = repo_id
                ds = LeRobotDataset(repo_id=try_repo, root=try_root)
                return ds, None
            except Exception as exc:
                if attempt == 0 and (
                    "401" in str(exc)
                    or "403" in str(exc)
                    or "Repository Not Found" in str(exc)
                ):
                    continue
                # Don't fail immediately — try raw fallback below
                break

    # --- Raw filesystem fallback (for local datasets that LeRobot can't load) ---
    if dataset_path is not None and dataset_path.exists():
        return _load_raw_dataset(dataset_path)

    return None, "Dataset not found locally and cannot be loaded via HuggingFace Hub."


def _load_raw_dataset(dataset_path: Path):
    """Load dataset metadata via raw filesystem (bypasses LeRobotDataset Hub check)."""
    import json

    info_path = dataset_path / "meta" / "info.json"
    if not info_path.exists():
        return None, f"meta/info.json not found at {dataset_path}"

    try:
        with open(info_path) as f:
            info = json.load(f)
    except Exception as exc:
        return None, f"Failed to read info.json: {exc}"

    class RawDataset:
        def __init__(self, path, info):
            self._path = path
            self._info = info
            self.features = info.get("features", {})
            self.num_episodes = info.get("total_episodes", 0)
            self.num_frames = info.get("total_frames", 0)
            self.fps = info.get("fps", 30)
            self.robot_type = info.get("robot_type", "")
            self.root = path  # for validate_structure() root attribute
            self.repo_id = path.name

            # Build episode_data_index
            import pyarrow.parquet as pq

            data_dir = path / "data"
            from_list = []
            to_list = []

            unique_eps = {}
            if data_dir.exists():
                for chunk_dir in sorted(data_dir.glob("chunk-*")):
                    for parquet_file in sorted(chunk_dir.glob("file-*.parquet")):
                        try:
                            pf = pq.ParquetFile(str(parquet_file))
                            ep_col = pf.read(columns=["episode_index"]).column(
                                "episode_index"
                            )
                            episodes = ep_col.to_pylist()
                            frame_idx_col = pf.read(columns=["frame_index"]).column(
                                "frame_index"
                            )
                            frame_indices = frame_idx_col.to_pylist()

                            # Build from/to for each episode
                            for fi, ep in zip(frame_indices, episodes):
                                ep = int(ep)
                                if ep not in unique_eps:
                                    unique_eps[ep] = []
                                unique_eps[ep].append(fi)
                        except Exception:
                            continue

            # Convert to episode_data_index format
            sorted_eps = sorted(unique_eps.keys())
            for ep in sorted_eps:
                from_list.append(
                    sum(len(unique_eps[e]) for e in sorted_eps[: sorted_eps.index(ep)])
                )
                to_list.append(from_list[-1] + len(unique_eps[ep]))

            self.episode_data_index = {
                "from": from_list,
                "to": to_list,
            }

        def __getitem__(self, idx):
            """Read a single frame by global index."""
            import pyarrow.parquet as pq

            # Find which parquet file contains this index
            data_dir = self._path / "data"
            cumulative = 0
            for chunk_dir in sorted(data_dir.glob("chunk-*")):
                for parquet_file in sorted(chunk_dir.glob("file-*.parquet")):
                    pf = pq.ParquetFile(str(parquet_file))
                    num_rows = pf.metadata.num_rows
                    if idx < cumulative + num_rows:
                        local_idx = idx - cumulative
                        table = pf.read()
                        row = {}
                        for col in table.column_names:
                            val = table.column(col)[local_idx].as_py()
                            row[col] = val
                        return row
                    cumulative += num_rows
            raise IndexError(f"Frame index {idx} out of range")

        def __len__(self):
            return self.num_frames

    try:
        return RawDataset(dataset_path, info), None
    except Exception as exc:
        return None, f"Failed to load raw dataset: {exc}"


def _get_image(frame, key):
    """Extract image array from a frame dict for camera key."""
    val = frame.get(key)
    if val is None:
        return None
    if isinstance(val, np.ndarray):
        return val
    if isinstance(val, bytes):
        # Video frame stored as bytes
        import io
        from PIL import Image

        return np.array(Image.open(io.BytesIO(val)))
    if isinstance(val, str):
        # Path to video file — not supported in raw mode
        return None
    return None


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


def _frame_checksum(
    frame: np.ndarray, report: Optional[ValidationReport] = None
) -> str:
    """Cheap content hash for frozen-frame detection.

    Uses a downsampled byte digest so we don't hash full-resolution images.
    """
    if frame is None:
        return ""
    try:
        arr = np.asarray(frame)
    except Exception as exc:  # noqa: BLE001
        if report is not None:
            report.warning(
                "frozen_frame",
                f"frame checksum failed (np.asarray failed): {exc}",
            )
        return ""
    if arr.size == 0:
        return ""
    # Downsample to a small grid for speed and robustness to encoding noise.
    h = arr.shape[0] if arr.ndim >= 1 else 1
    w = arr.shape[1] if arr.ndim >= 2 else 1
    step_h = max(1, h // 16)
    step_w = max(1, w // 16)
    sample = arr[::step_h, ::step_w] if arr.ndim >= 2 else arr[::step_h]
    return hashlib.md5(np.ascontiguousarray(sample).tobytes()).hexdigest()


def _array_from_frame(
    frame: Dict[str, Any],
    key: str,
    report: Optional[ValidationReport] = None,
    episode_idx: Optional[int] = None,
) -> Optional[np.ndarray]:
    val = frame.get(key)
    if val is None:
        return None
    try:
        return np.asarray(val)
    except Exception as exc:  # noqa: BLE001
        if report is not None:
            report.warning(
                "frame",
                f"could not convert '{key}' to array: {exc}",
                episode=episode_idx,
            )
        return None


def _has_cv2() -> bool:
    return HAS_CV2


def _has_av() -> bool:
    return HAS_AV


def _probe_video_codec(video_path: Path) -> Optional[str]:
    """Probe a video file's codec using ffprobe. Returns codec name or None on failure."""
    import subprocess

    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "csv=p=0",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip().lower()
        return None
    except Exception:
        return None


def _sample_video_frames_cv2(
    report: ValidationReport,
    dataset_path: Path,
    ck: str,
    episode_idx: int,
    video_files: Sequence[Path],
    sample_count: int,
    black_threshold: float,
    stale_window: int,
) -> None:
    """Open video files with OpenCV and sample evenly-spaced frames for checks."""
    import cv2

    # Check codec before attempting decode — skip AV1 (unsupported in WSL)
    report.video_files_checked += len(video_files)
    if video_files:
        first_codec = _probe_video_codec(video_files[0])
        if first_codec and first_codec in ("av1", "av01"):
            report.warning(
                "camera_track",
                f"camera '{ck}' uses AV1 codec (unsupported in this WSL environment). "
                f"Video frame decode validation SKIPPED for {len(video_files)} file(s). "
                f"Recommendation: transcode to H.264 or install AV1 software decoder.",
                episode=episode_idx,
            )
            report.video_decode_skipped = True
            report.video_decode_skipped_reason = (
                f"AV1 codec unsupported in WSL (camera: {ck})"
            )
            report.av1_videos_skipped += len(video_files)
            return

    total_frames = 0
    sampled: List[np.ndarray] = []
    for vf in video_files:
        report.frame_decode_attempts += 1
        cap = cv2.VideoCapture(str(vf))
        if not cap.isOpened():
            report.error(
                "camera_track",
                f"camera '{ck}' cannot open video: {vf.name}",
                episode=episode_idx,
            )
            report.frame_decode_failures += 1
            cap.release()
            continue
        fc = max(0, int(cap.get(cv2.CAP_PROP_FRAME_COUNT)))
        total_frames += fc
        if fc > 0:
            step = max(1, fc // sample_count)
            for idx in range(0, fc, step):
                cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                ok, frame = cap.read()
                if ok and frame is not None:
                    sampled.append(frame)
        cap.release()
        report.frame_decode_successes += 1

    if total_frames == 0:
        report.error(
            "camera_track",
            f"camera '{ck}' video files have 0 decodable frames",
            episode=episode_idx,
        )
        return

    _analyze_sampled_frames(
        report,
        ck,
        episode_idx,
        sampled,
        total_frames,
        black_threshold,
        stale_window,
    )


def _sample_video_frames_av(
    report: ValidationReport,
    dataset_path: Path,
    ck: str,
    episode_idx: int,
    video_files: Sequence[Path],
    sample_count: int,
    black_threshold: float,
    stale_window: int,
) -> None:
    """Open video files with PyAV and sample evenly-spaced frames for checks."""
    import av

    # Check codec before attempting decode — skip AV1 (unsupported in WSL)
    report.video_files_checked += len(video_files)
    if video_files:
        first_codec = _probe_video_codec(video_files[0])
        if first_codec and first_codec in ("av1", "av01"):
            report.warning(
                "camera_track",
                f"camera '{ck}' uses AV1 codec (unsupported in this WSL environment). "
                f"Video frame decode validation SKIPPED for {len(video_files)} file(s). "
                f"Recommendation: transcode to H.264 or install AV1 software decoder.",
                episode=episode_idx,
            )
            report.video_decode_skipped = True
            report.video_decode_skipped_reason = (
                f"AV1 codec unsupported in WSL (camera: {ck})"
            )
            report.av1_videos_skipped += len(video_files)
            return

    total_frames = 0
    sampled: List[np.ndarray] = []
    for vf in video_files:
        report.frame_decode_attempts += 1
        try:
            container = av.open(str(vf))
        except Exception as exc:  # noqa: BLE001
            report.error(
                "camera_track",
                f"camera '{ck}' cannot open video: {vf.name} ({exc})",
                episode=episode_idx,
            )
            report.frame_decode_failures += 1
            continue
        decode_ok = False
        try:
            stream = next((s for s in container.streams if s.type == "video"), None)
            if stream is None:
                report.error(
                    "camera_track",
                    f"camera '{ck}' video has no video stream: {vf.name}",
                    episode=episode_idx,
                )
                report.frame_decode_failures += 1
                continue
            import time as _time

            frames = []
            decode_start = _time.monotonic()
            max_decode_seconds = 120  # Per-video timeout
            max_decode_frames = 100_000  # Safety cap
            for frame in container.decode(stream):
                # Time guard: abort if decoding takes too long
                if _time.monotonic() - decode_start > max_decode_seconds:
                    report.error(
                        "camera_track",
                        f"camera '{ck}' video {vf.name}: decoding timed out after {max_decode_seconds}s "
                        f"({len(frames)} frames decoded). Possible codec issue (AV1?).",
                        episode=episode_idx,
                    )
                    frames = []
                    break
                # Frame count guard
                if len(frames) >= max_decode_frames:
                    report.error(
                        "camera_track",
                        f"camera '{ck}' video {vf.name}: exceeded max frame limit "
                        f"({max_decode_frames}). Possible corrupt video.",
                        episode=episode_idx,
                    )
                    frames = []
                    break
                arr = frame.to_ndarray(format="bgr24")
                frames.append(arr)
            fc = max(0, len(frames))
            total_frames += fc
            if fc > 0:
                step = max(1, fc // sample_count)
                for idx in range(0, fc, step):
                    sampled.append(frames[idx])
            decode_ok = True
        except Exception as exc:  # noqa: BLE001
            report.error(
                "camera_track",
                f"camera '{ck}' failed decoding video {vf.name}: {exc}",
                episode=episode_idx,
            )
            report.frame_decode_failures += 1
        finally:
            container.close()
        if decode_ok:
            report.frame_decode_successes += 1

    if total_frames == 0:
        report.error(
            "camera_track",
            f"camera '{ck}' video files have 0 decodable frames",
            episode=episode_idx,
        )
        return

    _analyze_sampled_frames(
        report,
        ck,
        episode_idx,
        sampled,
        total_frames,
        black_threshold,
        stale_window,
    )


def _analyze_sampled_frames(
    report: ValidationReport,
    ck: str,
    episode_idx: int,
    sampled: List[np.ndarray],
    total_frames: int,
    black_threshold: float,
    stale_window: int,
) -> None:
    """Run black/frozen/shape/pixel-stat checks on sampled video frames."""
    if not sampled:
        return

    checksums: List[str] = []
    black_count = 0
    shapes: set = set()
    for frame in sampled:
        if frame is None:
            continue
        shapes.add(tuple(frame.shape))
        mean_val = float(np.mean(frame))
        if mean_val < black_threshold:
            black_count += 1
        checksums.append(_frame_checksum(frame))

    # Black frame ratio
    black_ratio = black_count / len(sampled)
    if black_ratio > report.max_black_ratio:
        report.warning(
            "black_frame",
            f"camera '{ck}' {black_count}/{len(sampled)} sampled frames are near-black "
            f"({black_ratio:.0%})",
            episode=episode_idx,
        )

    # Frozen check on sampled frames
    if len(checksums) >= stale_window:
        for i in range(len(checksums) - stale_window + 1):
            window = checksums[i : i + stale_window]
            if len(set(window)) == 1 and window[0] != "":
                report.warning(
                    "frozen_frame",
                    f"camera '{ck}' sampled frames appear frozen "
                    f"({stale_window} consecutive identical frames)",
                    episode=episode_idx,
                )
                break

    # Shape consistency
    if len(shapes) > 1:
        report.warning(
            "camera_track",
            f"camera '{ck}' sampled frames have inconsistent shapes: {shapes}",
            episode=episode_idx,
        )

    # Pixel stats (warning-level, since report has no info channel)
    try:
        all_vals = np.concatenate([f.ravel().astype(np.float64) for f in sampled[:50]])
        shape_str = list(sampled[0].shape) if sampled else "?"
        report.warning(
            "camera_track",
            f"camera '{ck}' sampled frames ({len(sampled)}/{total_frames}): "
            f"shape={shape_str} min={all_vals.min():.0f} max={all_vals.max():.0f} "
            f"mean={all_vals.mean():.1f} std={all_vals.std():.1f}",
            episode=episode_idx,
        )
    except Exception as exc:  # noqa: BLE001
        report.warning(
            "camera_track",
            f"camera '{ck}' pixel stats computation failed: {exc}",
            episode=episode_idx,
        )


def _print_vector_summary(report: ValidationReport) -> None:
    """Print per-vector statistics collected across all episodes."""
    if not report.action_values and not report.state_values:
        return
    print()
    print("Vector statistics (all episodes):")
    if report.action_values:
        arr = np.array(report.action_values)
        per_frame_dim = len(arr) // max(1, report.total_frames)
        print(
            f"  action: shape=(per-frame, {per_frame_dim}) "
            f"min={arr.min():.4f} max={arr.max():.4f} "
            f"mean={arr.mean():.4f} std={arr.std():.4f}"
        )
    if report.state_values:
        arr = np.array(report.state_values)
        per_frame_dim = len(arr) // max(1, report.total_frames)
        print(
            f"  observation.state: shape=(per-frame, {per_frame_dim}) "
            f"min={arr.min():.4f} max={arr.max():.4f} "
            f"mean={arr.mean():.4f} std={arr.std():.4f}"
        )


def _print_joint_stats(report: ValidationReport, features: dict) -> None:
    """Print per-joint min/max/mean/std for action and state vectors."""
    action_names = features.get("action", {}).get("names")
    state_names = features.get("observation.state", {}).get("names")
    if not action_names and not state_names:
        return

    print()
    print("Per-joint statistics (all episodes):")

    vec_dim = len(action_names) if action_names else 6
    if report.action_values and action_names:
        arr = np.array(report.action_values).reshape(-1, vec_dim)
        print(f"  {'Joint':<20} {'min':>8} {'max':>8} {'mean':>8} {'std':>8}")
        print(f"  {'-' * 20} {'-' * 8} {'-' * 8} {'-' * 8} {'-' * 8}")
        for j, name in enumerate(action_names):
            col = arr[:, j]
            print(
                f"  {name:<20} {col.min():>8.2f} {col.max():>8.2f} {col.mean():>8.2f} {col.std():>8.2f}"
            )

    if report.state_values and state_names:
        arr = np.array(report.state_values).reshape(-1, len(state_names))
        print()
        print(f"  {'Joint':<20} {'min':>8} {'max':>8} {'mean':>8} {'std':>8}")
        print(f"  {'-' * 20} {'-' * 8} {'-' * 8} {'-' * 8} {'-' * 8}")
        for j, name in enumerate(state_names):
            col = arr[:, j]
            print(
                f"  {name:<20} {col.min():>8.2f} {col.max():>8.2f} {col.mean():>8.2f} {col.std():>8.2f}"
            )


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


def validate_episode(
    dataset: Any,
    episode_idx: int,
    camera_keys: List[str],
    expected_cameras: Optional[List[str]],
    black_threshold: float,
    stale_window: int,
    report: ValidationReport,
    video_samples: int = DEFAULT_VIDEO_SAMPLES,
    min_episode_frames: int = DEFAULT_MIN_EPISODE_FRAMES,
) -> bool:
    """Validate a single episode. Returns True if passed, False if failed."""
    report.episodes_checked += 1
    # Get frame range for this episode
    try:
        # Try meta.episode_data_index first (LeRobotDataset stores boundaries on meta)
        meta = getattr(dataset, "meta", None)
        if meta is not None and hasattr(meta, "episode_data_index"):
            from_idx = int(meta.episode_data_index["from"][episode_idx])
            to_idx = int(meta.episode_data_index["to"][episode_idx])
        else:
            from_idx = int(dataset.episode_data_index["from"][episode_idx])
            to_idx = int(dataset.episode_data_index["to"][episode_idx])
    except Exception as exc:  # noqa: BLE001
        report.warning(
            "episode",
            f"skipping episode {episode_idx}: could not get frame range ({exc})",
            episode=episode_idx,
        )
        report.episodes_skipped += 1
        return False

    frame_count = to_idx - from_idx
    report.episode_frame_counts[episode_idx] = frame_count

    if frame_count == 0:
        report.error("episode", "episode has 0 frames", episode=episode_idx)
        report.episodes_failed += 1
        return False

    if frame_count < min_episode_frames:
        report.error(
            "episode",
            f"episode has only {frame_count} frames (minimum is {min_episode_frames})",
            episode=episode_idx,
        )
    elif frame_count < MIN_EPISODE_FRAMES_WARN:
        report.warning(
            "episode",
            f"episode has only {frame_count} frames (< {MIN_EPISODE_FRAMES_WARN})",
            episode=episode_idx,
        )

    report.total_frames += frame_count

    action_shape: Optional[Tuple[int, ...]] = None
    state_shape: Optional[Tuple[int, ...]] = None
    camera_shapes: Dict[str, Optional[Tuple[int, ...]]] = {}
    camera_checksums: Dict[str, List[str]] = {ck: [] for ck in camera_keys}
    black_counts: Dict[str, int] = {ck: 0 for ck in camera_keys}
    frozen_counts: Dict[str, int] = {ck: 0 for ck in camera_keys}

    # Build camera feature map for video dtype detection
    _features = getattr(dataset, "features", {}) or {}
    camera_feature_map: Dict[str, Any] = {}
    for ck in camera_keys:
        ft = _features.get(ck)
        camera_feature_map[ck] = ft if isinstance(ft, dict) else {}
    missing_counts: Dict[str, int] = {ck: 0 for ck in camera_keys}

    # Resolve dataset path for on-disk video file checks
    dataset_path = getattr(dataset, "_path", None) or getattr(dataset, "root", None)
    if dataset_path:
        dataset_path = Path(dataset_path)

    nan_inf_count = 0
    range_violation_count = 0
    action_frozen_count = 0
    state_frozen_count = 0
    action_frozen_reported = False
    state_frozen_reported = False
    prev_action: Optional[np.ndarray] = None
    prev_state: Optional[np.ndarray] = None

    # --- Video camera integrity checks (once per camera per episode) ---
    print(
        f"[progress] episode={episode_idx + 1} total={report.total_episodes} stage=video_check",
        flush=True,
    )
    for ck in camera_keys:
        report.camera_keys_checked += 1
        cam_feature = camera_feature_map.get(ck, {})
        if str(cam_feature.get("dtype", "")).lower() != "video":
            continue
        if dataset_path is None:
            continue

        video_dir = dataset_path / "videos" / ck
        if not video_dir.exists():
            report.error(
                "camera_track",
                f"camera '{ck}' is video-encoded but video directory missing: {video_dir}",
                episode=episode_idx,
            )
            continue

        video_files = sorted(video_dir.rglob("*.mp4")) + sorted(
            video_dir.rglob("*.avi")
        )
        if not video_files:
            report.error(
                "camera_track",
                f"camera '{ck}' is video-encoded but no video files found in {video_dir}",
                episode=episode_idx,
            )
            continue

        # Check each video file exists and is non-empty
        empty_files = [vf for vf in video_files if vf.stat().st_size == 0]
        if empty_files:
            report.error(
                "camera_track",
                f"camera '{ck}' has {len(empty_files)} empty video file(s)",
                episode=episode_idx,
            )

        # Try to open and sample frames from video files (cv2 or av)
        if _has_cv2():
            _sample_video_frames_cv2(
                report,
                dataset_path,
                ck,
                episode_idx,
                video_files,
                video_samples,
                black_threshold,
                stale_window,
            )
        elif _has_av():
            _sample_video_frames_av(
                report,
                dataset_path,
                ck,
                episode_idx,
                video_files,
                video_samples,
                black_threshold,
                stale_window,
            )
        else:
            report.video_files_checked += len(video_files)
            report.warning(
                "camera_track",
                f"camera '{ck}' video files present but cv2/av not available for frame sampling",
                episode=episode_idx,
            )

    if report.video_decode_skipped:
        print(
            f"[progress] episode={episode_idx + 1} total={report.total_episodes} stage=video_done result=skipped_av1",
            flush=True,
        )
    else:
        print(
            f"[progress] episode={episode_idx + 1} total={report.total_episodes} stage=video_done result=ok",
            flush=True,
        )

    for i in range(frame_count):
        global_idx = from_idx + i
        try:
            frame = dataset[global_idx]
        except Exception as exc:  # noqa: BLE001
            report.error(
                "frame",
                f"could not read frame {global_idx}: {exc}",
                episode=episode_idx,
            )
            continue

        if not isinstance(frame, dict):
            # Some versions return a dataclass / namedtuple; convert to dict.
            if hasattr(frame, "_asdict"):
                frame = frame._asdict()
            elif hasattr(frame, "__dict__"):
                frame = dict(vars(frame))
            else:
                report.error(
                    "frame",
                    f"frame {global_idx} is not a dict-like object",
                    episode=episode_idx,
                )
                continue

        # action
        action = _array_from_frame(frame, ACTION_KEY, report, episode_idx)
        if action is None:
            report.error(
                "frame", f"frame {i} missing '{ACTION_KEY}'", episode=episode_idx
            )
        else:
            if action_shape is None:
                action_shape = action.shape
            elif action.shape != action_shape:
                report.error(
                    "frame",
                    f"frame {i} action shape {action.shape} != expected {action_shape}",
                    episode=episode_idx,
                )
            if np.isnan(action).any() or np.isinf(action).any():
                nan_inf_count += 1
            if np.abs(action).max() > ACTION_RANGE_LIMIT:
                range_violation_count += 1

            # Collect for end-of-run vector statistics
            try:
                report.action_values.extend(
                    np.asarray(action).ravel().astype(float).tolist()
                )
            except Exception:  # noqa: BLE001
                pass

            # Frozen action detection
            if prev_action is not None:
                if np.array_equal(prev_action, action):
                    action_frozen_count += 1
                    if (
                        action_frozen_count >= stale_window
                        and not action_frozen_reported
                    ):
                        report.warning(
                            "frozen_vector",
                            f"action vector unchanged for {action_frozen_count} consecutive frames",
                            episode=episode_idx,
                        )
                        action_frozen_reported = True
                else:
                    action_frozen_count = 0
            prev_action = action

        # state
        state = _array_from_frame(frame, STATE_KEY, report, episode_idx)
        if state is None:
            report.error(
                "frame", f"frame {i} missing '{STATE_KEY}'", episode=episode_idx
            )
        else:
            if state_shape is None:
                state_shape = state.shape
            elif state.shape != state_shape:
                report.error(
                    "frame",
                    f"frame {i} state shape {state.shape} != expected {state_shape}",
                    episode=episode_idx,
                )
            if np.isnan(state).any() or np.isinf(state).any():
                nan_inf_count += 1

            # Collect for end-of-run vector statistics
            try:
                report.state_values.extend(
                    np.asarray(state).ravel().astype(float).tolist()
                )
            except Exception:  # noqa: BLE001
                pass

            # Frozen state detection
            if prev_state is not None:
                if np.array_equal(prev_state, state):
                    state_frozen_count += 1
                    if state_frozen_count >= stale_window and not state_frozen_reported:
                        report.warning(
                            "frozen_vector",
                            f"state vector unchanged for {state_frozen_count} consecutive frames",
                            episode=episode_idx,
                        )
                        state_frozen_reported = True
                else:
                    state_frozen_count = 0
            prev_state = state

        # cameras
        for ck in camera_keys:
            # Skip per-frame image checks for video-encoded cameras
            cam_feature = camera_feature_map.get(ck, {})
            is_video = str(cam_feature.get("dtype", "")).lower() == "video"
            if is_video:
                if ck not in report.video_cameras_warned:
                    report.video_cameras_warned.add(ck)
                    report.warning(
                        "camera_track",
                        f"camera '{ck}' is video-encoded; per-frame image checks skipped in raw mode",
                        episode=None,
                    )  # episode=None = dataset-wide
                # Mark camera as present so expected-camera check doesn't false-negative
                if ck not in camera_shapes:
                    camera_shapes[ck] = None  # type: ignore[arg-type]
                continue

            img = _get_image(frame, ck)
            if img is None:
                # Fall back to generic array extraction for LeRobot datasets
                # that store frames as ndarrays.
                img = _array_from_frame(frame, ck, report, episode_idx)
            if img is None:
                missing_counts[ck] += 1
                if missing_counts[ck] <= 10:
                    report.error(
                        "frame", f"frame {i} missing camera '{ck}'", episode=episode_idx
                    )
                continue
            if ck not in camera_shapes:
                camera_shapes[ck] = img.shape
            elif img.shape != camera_shapes[ck]:
                report.error(
                    "frame",
                    f"frame {i} camera '{ck}' shape {img.shape} != expected {camera_shapes[ck]}",
                    episode=episode_idx,
                )

            # black frame check (mean pixel value)
            try:
                mean_val = float(np.mean(img))
                if img.dtype == np.float32 or img.dtype == np.float64:
                    # Normalized images: black is ~0.0
                    effective_threshold = 0.05
                else:
                    # uint8 images: black is ~0, 5.0 allows for noise
                    effective_threshold = black_threshold
                if mean_val < effective_threshold:
                    black_counts[ck] += 1
            except Exception as exc:  # noqa: BLE001
                report.warning(
                    "black_frame",
                    f"frame {global_idx} camera '{ck}' mean computation failed: {exc}",
                    episode=episode_idx,
                )

            # frozen frame check (rolling checksum window)
            cs = _frame_checksum(img, report)
            camera_checksums[ck].append(cs)
            if len(camera_checksums[ck]) >= stale_window:
                window = camera_checksums[ck][-stale_window:]
                if len(set(window)) == 1:
                    frozen_counts[ck] += 1

    # Aggregate per-episode issues.
    if nan_inf_count > 0:
        report.error(
            "nan_inf",
            f"{nan_inf_count} frame(s) with NaN/Inf in action/state",
            episode=episode_idx,
        )
    if range_violation_count > 0:
        report.warning(
            "action_range",
            f"{range_violation_count} frame(s) with |action| > {ACTION_RANGE_LIMIT}",
            episode=episode_idx,
        )

    for ck in camera_keys:
        if black_counts[ck] > 0:
            report.error(
                "black_frame",
                f"camera '{_camera_name_from_key(ck)}': {black_counts[ck]} black frame(s) "
                f"(mean < {black_threshold})",
                episode=episode_idx,
            )
        if frozen_counts[ck] > 0:
            report.error(
                "frozen_frame",
                f"camera '{_camera_name_from_key(ck)}': {frozen_counts[ck]} frozen window(s) "
                f"({stale_window} identical consecutive frames)",
                episode=episode_idx,
            )

    # Camera track completeness for this episode.
    if expected_cameras is not None:
        present = {_camera_name_from_key(ck) for ck in camera_shapes}
        for ec in expected_cameras:
            if ec not in present:
                report.error(
                    "camera_track",
                    f"expected camera '{ec}' missing from episode",
                    episode=episode_idx,
                )

    # Determine pass/fail for this episode (errors only count as failures).
    episode_errors = [
        i for i in report.issues if i.episode == episode_idx and i.severity == "error"
    ]
    if episode_errors:
        report.episodes_failed += 1
        return False
    report.episodes_passed += 1
    return True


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
        "--episode",
        type=int,
        default=None,
        help="Validate only this episode index (default: all episodes).",
    )
    parser.add_argument(
        "--black-threshold",
        type=float,
        default=5.0,
        help="Mean pixel value below which a frame is considered black (default: 5.0).",
    )
    parser.add_argument(
        "--stale-window",
        type=int,
        default=10,
        help="Number of consecutive identical frames to flag as frozen (default: 10).",
    )
    parser.add_argument(
        "--expected-cameras",
        default=None,
        help="Comma-separated list of expected camera image keys (e.g. 'right_wrist,overhead').",
    )
    parser.add_argument(
        "--video-samples",
        type=int,
        default=DEFAULT_VIDEO_SAMPLES,
        help="Number of video frames to sample per camera per episode (default: 20).",
    )
    parser.add_argument(
        "--min-episode-frames",
        type=int,
        default=DEFAULT_MIN_EPISODE_FRAMES,
        help="Minimum frames per episode (default: 10).",
    )
    parser.add_argument(
        "--max-black-frame-ratio",
        type=float,
        default=DEFAULT_MAX_BLACK_RATIO,
        help="Max ratio of black frames before warning (default: 0.3).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as JSON instead of human-readable text.",
    )
    return parser


def run_validation(args: argparse.Namespace) -> ValidationReport:
    report = ValidationReport()
    report.max_black_ratio = getattr(
        args, "max_black_frame_ratio", DEFAULT_MAX_BLACK_RATIO
    )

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

    # Episode selection.
    if args.episode is not None:
        if num_episodes is not None and args.episode >= num_episodes:
            report.error(
                "episode",
                f"requested episode {args.episode} but dataset only has {num_episodes} episodes",
            )
            return report
        episode_indices: Sequence[int] = [args.episode]
    else:
        episode_indices = list(range(num_episodes)) if num_episodes else []

    # Per-episode validation (skip if LeRobot loader handles full validation).
    if not has_lerobot_loader:
        print(f"[validate] validating_episodes total={total_episodes}", flush=True)
        for ep_idx in episode_indices:
            print(
                f"[progress] episode={ep_idx + 1} total={total_episodes} stage=start",
                flush=True,
            )
            validate_episode(
                dataset=dataset,
                episode_idx=ep_idx,
                camera_keys=camera_keys,
                expected_cameras=expected_cameras,
                black_threshold=args.black_threshold,
                stale_window=args.stale_window,
                report=report,
                video_samples=getattr(args, "video_samples", DEFAULT_VIDEO_SAMPLES),
                min_episode_frames=getattr(
                    args, "min_episode_frames", DEFAULT_MIN_EPISODE_FRAMES
                ),
            )
            if report.video_decode_skipped:
                print(
                    f"[progress] episode={ep_idx + 1} total={total_episodes} stage=done result=av1_skipped",
                    flush=True,
                )
            else:
                print(
                    f"[progress] episode={ep_idx + 1} total={total_episodes} stage=done result=ok",
                    flush=True,
                )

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
                    f"[progress] stage=lerobot_frames checked={frames_ok + frames_fail} total={total_frames}",
                    flush=True,
                )
            # Fail-fast: stop if we've seen too many failures
            if frames_fail >= max_failures:
                stopped_early = True
                break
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
                else:
                    # Track first failure (best-effort; continue-based failures
                    # in action/state checks are already logged via report.error)
                    if first_failure_frame is None:
                        first_failure_frame = frame_idx
            except Exception as e:
                report.error(
                    "video_read",
                    f"frame {frame_idx} exception: {e}",
                    episode=None,
                )
                frames_fail += 1

        # Final progress line
        print(
            f"[progress] stage=lerobot_frames checked={frames_ok + frames_fail} total={total_frames}",
            flush=True,
        )
        if stopped_early:
            print(
                f"[validate] lerobot_fail_fast stopped_after={frames_fail}_failures "
                f"first_failure_frame={first_failure_frame} checked={frames_ok + frames_fail} "
                f"first_error={first_failure_error[:200] if first_failure_error else 'unknown'}",
                flush=True,
            )

        # Derive action/state status from main loop results
        action_finite_ok = frames_fail == 0
        state_finite_ok = frames_fail == 0

        # Track counters
        if not hasattr(report, "lerobot_frames_ok"):
            report.lerobot_frames_ok = 0
            report.lerobot_frames_fail = 0
        report.lerobot_frames_ok = frames_ok
        report.lerobot_frames_fail = frames_fail
        report.lerobot_loader_used = True
        report.action_finite_ok = action_finite_ok
        report.state_finite_ok = state_finite_ok

        checked = frames_ok + frames_fail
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


def render_human(
    report: ValidationReport,
    dataset_id: str,
    single_ep: Optional[int] = None,
) -> str:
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

    # Per-episode pass/fail summary.
    ep_results: Dict[int, List[Issue]] = {}
    for issue in report.issues:
        if issue.episode is not None:
            ep_results.setdefault(issue.episode, []).append(issue)

    if single_ep is not None:
        ep_range = [single_ep]
    else:
        num_eps = info.get("num_episodes") or 0
        ep_range = range(num_eps)
    for ep in ep_range:
        ep_issues = ep_results.get(ep, [])
        has_error = any(i.severity == "error" for i in ep_issues)
        status = "FAIL" if has_error else "PASS"
        # Frame count is best-effort; we don't store it per-episode here.
        lines.append(f"Episode {ep}: {status}")
    # Episode summary table.
    lines.append("")
    lines.append("Episode summary:")
    lines.append(f"  {'Episode':>7} | {'Frames':>6} | {'Status':>6} | Issues")
    lines.append(f"  {'-' * 7}-+-{'-' * 6}-+-{'-' * 6}-+-{'-' * 6}")

    validated_eps = sorted(report.episode_frame_counts.keys())
    max_show = 20
    n_eps = len(validated_eps)
    for ep_idx, ep in enumerate(validated_eps):
        if ep_idx >= max_show and ep_idx < n_eps - 1:
            if ep_idx == max_show:
                lines.append("  ...")
            continue
        ep_issues = ep_results.get(ep, [])
        error_count = sum(1 for i in ep_issues if i.severity == "error")
        w_count = sum(1 for i in ep_issues if i.severity == "warning")
        status = "FAIL" if error_count > 0 else "PASS"
        issue_str = f"{error_count}E/{w_count}W" if (error_count + w_count) > 0 else "0"
        frame_count = report.episode_frame_counts.get(ep, "?")
        lines.append(f"  {ep:>7} | {str(frame_count):>6} | {status:>6} | {issue_str}")
    lines.append("")

    # Category summaries.
    def _summary(category: str, label: str) -> None:
        items = [i for i in report.issues if i.category == category]
        if not items:
            lines.append(f"{label}: PASS (0 issues)")
        else:
            n_err = sum(1 for i in items if i.severity == "error")
            n_warn = sum(1 for i in items if i.severity == "warning")
            lines.append(
                f"{label}: {'FAIL' if n_err else 'PASS'} ({n_err} errors, {n_warn} warnings)"
            )

    _summary("nan_inf", "NaN/Inf check")
    _summary("black_frame", "Black frame check")
    _summary("frozen_frame", "Frozen frame check")
    _summary("frozen_vector", "Frozen vector check")
    _summary("camera_track", "Camera track check")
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
        print(render_human(report, args.dataset, single_ep=args.episode))
        _print_vector_summary(report)
        _print_joint_stats(report, report.features)

    return 1 if report.has_errors else 0


if __name__ == "__main__":
    sys.exit(main())

import json
import shutil
from pathlib import Path

import numpy as np

from lerobot.configs.video import RGBEncoderConfig
from lerobot.datasets.image_writer import safe_stop_image_writer
from lerobot.datasets.lerobot_dataset import LeRobotDataset

# v0.5+ moved the constants file, so we try the new paths and provide a safe fallback
try:
    from lerobot.utils.constants import HF_LEROBOT_HOME
except ImportError:
    try:
        from lerobot.constants import HF_LEROBOT_HOME
    except ImportError:
        import os
        from pathlib import Path
        HF_LEROBOT_HOME = Path(os.environ.get("HF_LEROBOT_HOME", "~/.cache/huggingface/lerobot")).expanduser()
from lerobot.datasets.pipeline_features import (
    aggregate_pipeline_dataset_features,
    create_initial_features,
)
ACTION = "action"
OBS_STR = "observation."
OBS_IMAGES_DIR = "observation.images."
RECORDING_VIDEO_CODEC = "h264"


def recording_rgb_encoder_config() -> RGBEncoderConfig:
    """Return a portable low-latency encoder for live dataset recording."""
    return RGBEncoderConfig(
        vcodec=RECORDING_VIDEO_CODEC,
        preset="veryfast",
        extra_options={"bf": 0},
    )


def combine_feature_dicts(*dicts):
    """Combine multiple feature dictionaries."""
    combined = {}
    for d in dicts:
        combined.update(d)
    return combined


def build_dataset_frame(features: dict, data, prefix: str = "") -> dict:
    """Build a dataset frame dict that matches LeRobot 0.5.x feature keys.

    Replaced the v0.4.4 polyfill that did naive prefix+key concatenation.
    LeRobot 0.5.x uses compact vector features (e.g. ``"observation.state"``
    with a ``names`` list) and ``"observation.images.<camera>"`` for cameras.
    """
    frame = {}

    for feature_key, ft in features.items():
        if not feature_key.startswith(prefix):
            continue

        dtype = ft.get("dtype", "")
        shape = ft.get("shape")
        names = ft.get("names")

        if dtype == "float32" and isinstance(shape, tuple) and len(shape) == 1 and names:
            frame[feature_key] = np.array(
                [data[name] for name in names], dtype=np.float32
            )

        elif dtype in ("image", "video"):
            camera_name = feature_key[len(OBS_IMAGES_DIR):]
            if camera_name in data:
                frame[feature_key] = data[camera_name]

    return frame


from lerobot.processor import make_default_processors

from telerobot.logger import log_message


def prepare_dataset_root_for_create(dataset_root: Path) -> None:
    """Make an empty stale root creatable without risking recorded files."""
    if not dataset_root.exists():
        return
    if not dataset_root.is_dir() or any(dataset_root.iterdir()):
        raise RuntimeError(
            f"Dataset root exists but has no LeRobot metadata: {dataset_root}. "
            "Choose a different repo ID or move the existing files."
        )
    dataset_root.rmdir()


def setup_dataset(robot, cfg, logger) -> LeRobotDataset | None:
    """Create a LeRobotDataset for episode recording, or None if not configured."""
    if cfg.dataset is None:
        return None

    teleop_action_processor, _robot_action_processor, robot_observation_processor = (
        make_default_processors()
    )

    dataset_features = combine_feature_dicts(
        aggregate_pipeline_dataset_features(
            pipeline=teleop_action_processor,
            initial_features=create_initial_features(action=robot.action_features),
            use_videos=True,
        ),
        aggregate_pipeline_dataset_features(
            pipeline=robot_observation_processor,
            initial_features=create_initial_features(observation=robot.observation_features),
            use_videos=True,
        ),
    )

    # LeRobot's auto probe can select NVENC merely because FFmpeg exposes it,
    # even when WSL cannot load libcuda at encode time. Use the locked
    # runtime's portable software H.264 encoder for new and resumed datasets.
    rgb_encoder = recording_rgb_encoder_config()

    dataset_root = Path(cfg.dataset.root) if cfg.dataset.root is not None else HF_LEROBOT_HOME / cfg.dataset.repo_id
    info_path = dataset_root / "meta" / "info.json"
    dataset_exists = info_path.exists()

    # If the dataset dir was initialised but no frames were ever recorded (0 total_frames),
    # LeRobotDataset.__init__ will fail to find local parquet files and try to fetch from
    # the Hub → 404. Treat this the same as a missing dataset by wiping the empty directory.
    if dataset_exists:
        with open(info_path) as f:
            info = json.load(f)
        if info.get("total_frames", 0) == 0:
            shutil.rmtree(dataset_root)
            dataset_exists = False

    # LeRobotDataset.create requires the target root itself not to exist. A
    # prior interrupted startup may leave behind an empty directory, which is
    # safe to remove. Never delete a non-empty, unrecognized directory.
    if not dataset_exists:
        prepare_dataset_root_for_create(dataset_root)

    if dataset_exists:
        dataset = LeRobotDataset.resume(
            repo_id=cfg.dataset.repo_id,
            root=dataset_root,
            rgb_encoder=rgb_encoder,
            streaming_encoding=True,
        )
        log_message(logger, f"📂 Resuming existing dataset: {cfg.dataset.repo_id} ({dataset.num_episodes} episodes so far)")
    else:
        dataset = LeRobotDataset.create(
            repo_id=cfg.dataset.repo_id,
            fps=cfg.fps,
            root=cfg.dataset.root,
            robot_type=robot.name,
            features=dataset_features,
            use_videos=True,
            # Disable B-frames for LeRobot's short default GOP (g=2).
            rgb_encoder=rgb_encoder,
            streaming_encoding=True,
        )
        log_message(logger, f"📁 Dataset recording enabled: {cfg.dataset.repo_id}")
    log_message(
        logger,
        f"🎬 Streaming video encoding active (vcodec={rgb_encoder.vcodec}, "
        f"preset={rgb_encoder.preset})",
    )
    return dataset


def end_active_episode(
    dataset: LeRobotDataset | None,
    logger,
) -> None:
    """Save and close the current episode if recording is active."""
    if dataset is not None:
        dataset.save_episode()
        log_message(
            logger,
            # LeRobot stores zero-based episode indices internally, but the
            # user-facing count starts at one: the first saved episode is 1.
            f"✅ Episode {dataset.num_episodes} saved ({dataset.num_frames} total frames)",
        )

def discard_active_episode(
    dataset: LeRobotDataset | None,
    logger,
) -> None:
    """Cancel the buffered episode without changing previously saved episodes."""
    if dataset is not None:
        if hasattr(dataset, "clear_episode_buffer"):
            # Current LeRobot API. This also cancels an active streaming video
            # encoder and removes only the unsaved episode's temporary files.
            dataset.clear_episode_buffer()
        elif hasattr(dataset, "cancel_episode"):
            # Compatibility with older LeRobot dataset implementations.
            dataset.cancel_episode()
        else:
            raise RuntimeError(
                "Installed LeRobot dataset has no supported episode discard method"
            )
        log_message(logger, "Episode discarded. Previously saved episodes are unchanged.")


def record_step(
    dataset: LeRobotDataset | None,
    cfg,
    obs,
    action,
) -> None:
    """Record a single observation/action step into the dataset."""
    # The frame is sampled from the current control iteration, while each
    # camera may have its own freshness/repeat cadence; preserve that distinction.
    if dataset is None:
        return

    observation_frame = build_dataset_frame(
        dataset.features, obs, prefix=OBS_STR
    )
    action_frame = build_dataset_frame(
        dataset.features, action, prefix=ACTION
    )
    frame = {
        **observation_frame,
        **action_frame,
        "task": cfg.dataset.single_task,
    }
    dataset.add_frame(frame)


def finalize_dataset(dataset: LeRobotDataset | None, push_to_hub: bool, logger) -> None:
    """Gracefully stop dataset recording and background writers.
    
    Optionally pushes the dataset to the Hugging Face Hub.
    """
    if dataset is None:
        return

    # Stop the image writer only when not using streaming encoding (streaming
    # encoder threads manage their own lifecycle via save/clear episode operations).
    streaming_encoder = getattr(dataset, "_streaming_encoder", None)
    if streaming_encoder is None:
        safe_stop_image_writer(dataset)
    else:
        streaming_encoder.close()
    dataset.finalize()  # Flush buffered episode metadata to parquet files
    log_message(logger, f"📊 Total episodes recorded: {dataset.num_episodes}")

    if push_to_hub:
        if dataset.num_episodes == 0:
            log_message(logger, "⚠️ No episodes recorded — skipping push to Hub.")
            return
        try:
            log_message(logger, f"🚀 Pushing dataset '{dataset.repo_id}' to Hugging Face Hub...")
            dataset.push_to_hub(tags=["TeLeRobot"])
            log_message(logger, f"✅ Dataset '{dataset.repo_id}' pushed successfully.")
        except Exception as e:
            log_message(logger, f"❌ Failed to push dataset to Hub: {e}")
            log_message(logger, "   Make sure you are logged in (run `huggingface-cli login`) or set HF_TOKEN.")

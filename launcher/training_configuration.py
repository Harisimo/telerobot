"""Reviewed training UI choices and LeRobot command argument construction."""

TRAINING_POLICIES = {
    "ACT (Recommended)": {"type": "act", "batch_size": 8},
    "Diffusion": {"type": "diffusion", "batch_size": 2},
}
TRAINING_BATCH_SIZES = ("2", "4", "8", "16", "32")
TRAINING_PRESETS = {
    "Quick Test: 200 steps": 200,
    "Short Run: 5,000 steps": 5_000,
    "Full Training: 50,000 steps": 50_000,
    "Extended Training: 100,000 steps": 100_000,
}


def resolve_training_configuration(policy_label, preset_label, batch_size_text=None):
    """Resolve reviewed UI choices into safe LeRobot command values."""
    if policy_label not in TRAINING_POLICIES:
        raise ValueError(f"Unsupported policy: {policy_label}")
    if preset_label not in TRAINING_PRESETS:
        raise ValueError(f"Unsupported training preset: {preset_label}")
    policy = TRAINING_POLICIES[policy_label]
    batch_size_text = (
        str(policy["batch_size"]) if batch_size_text is None else str(batch_size_text)
    )
    if batch_size_text not in TRAINING_BATCH_SIZES:
        raise ValueError(f"Unsupported batch size: {batch_size_text}")
    return policy["type"], TRAINING_PRESETS[preset_label], int(batch_size_text)


def build_lerobot_training_arguments(
    policy_type,
    dataset_path,
    output_dir,
    batch_size,
    steps,
    resume_config_path=None,
):
    """Build fresh or native-resume LeRobot arguments without invoking training."""
    arguments = []
    if resume_config_path:
        arguments.extend(
            [
                f"--config_path={resume_config_path}",
                "--resume=true",
            ]
        )
    else:
        arguments.extend(
            [
                f"--policy.type={policy_type}",
                "--policy.push_to_hub=false",
                f"--dataset.root={dataset_path}",
                "--dataset.repo_id=telerobot_training",
            ]
        )
    arguments.extend(
        [
            f"--output_dir={output_dir}",
            "--wandb.enable=false",
            f"--batch_size={batch_size}",
            f"--steps={steps}",
            f"--save_freq={min(steps, 5_000)}",
            "--log_freq=100",
            "--env_eval_freq=0",
        ]
    )
    return arguments

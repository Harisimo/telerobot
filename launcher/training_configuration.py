"""Central policy catalog and safe LeRobot training argument construction.

The dashboard, training controller, checkpoint inspection, and platform
preflight all consume this catalog. Keeping policy facts here prevents the UI
from silently drifting away from the command that it eventually starts.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import math
from typing import Callable

from .optional_policy_lifecycle import OptionalPolicyTarget


TrainingOverrideValue = str | bool
_TRAINING_OVERRIDE_TYPES = {
    "policy.device": str,
    "policy.dtype": str,
    "policy.compile_model": bool,
    "policy.gradient_checkpointing": bool,
    "policy.freeze_vision_encoder": bool,
    "policy.train_expert_only": bool,
}

_TRAINING_RUNTIME_MODULES = (
    "lerobot", "torch", "datasets", "pandas", "pyarrow", "av",
    "jsonlines", "wandb", "accelerate",
)


# Pi0 and Pi0.5 intentionally share one optional environment.  Keeping one
# immutable target object makes family de-duplication explicit.
_PI_OPTIONAL_ENVIRONMENT = OptionalPolicyTarget(
    family="pi", lerobot_extra="pi",
    health_modules=(
        "transformers", "scipy",
        "lerobot.policies.pi0.modeling_pi0",
        "lerobot.policies.pi05.modeling_pi05",
    ),
)

_MOLMOACT2_OPTIONAL_ENVIRONMENT = OptionalPolicyTarget(
    family="molmoact2", lerobot_extra="molmoact2",
    health_modules=(
        "transformers", "scipy", "peft",
        "lerobot.policies.molmoact2.modeling_molmoact2",
    ),
)


def _serialize_training_override(key: str, value: TrainingOverrideValue) -> str:
    """Validate and serialize one catalog override using LeRobot's CLI syntax."""
    expected_type = _TRAINING_OVERRIDE_TYPES.get(key)
    if expected_type is None:
        raise ValueError(f"Unsupported training override key: {key}")
    if type(value) is not expected_type:
        raise ValueError(f"Unsupported training override value for {key}")
    if isinstance(value, str) and not value:
        raise ValueError(f"Training override value for {key} must not be empty")
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


@dataclass(frozen=True)
class PolicySpec:
    label: str
    type: str
    source: str
    pretrained_id: str | None
    default_batch_size: int
    reference_steps: int
    reference_preset: str
    dependency_group: str
    dependencies: tuple[str, ...]
    requires_task: bool
    device: str
    dtype: str
    warning: str
    rollout_supported: bool
    inference_smoothing_supported: bool = False
    # Internal execution contract; intentionally omitted from the public catalog.
    execution_mode: str = "single"
    execution_queue_capacity: int = 2
    execution_preload_target: int = 1
    execution_max_observation_age: float = 0.25
    training_overrides: tuple[tuple[str, TrainingOverrideValue], ...] = ()
    optional_environment: OptionalPolicyTarget | None = None

    @property
    def default_preset(self) -> str:
        return self.reference_preset

    def __post_init__(self) -> None:
        seen_keys: set[str] = set()
        for key, value in self.training_overrides:
            if key in seen_keys:
                raise ValueError(f"Duplicate training override key: {key}")
            _serialize_training_override(key, value)
            seen_keys.add(key)
        if self.execution_mode not in {"single", "chunk"}:
            raise ValueError("Unsupported policy execution mode")
        if self.execution_queue_capacity < 1:
            raise ValueError("Policy execution queue capacity must be positive")
        if not 1 <= self.execution_preload_target <= self.execution_queue_capacity:
            raise ValueError("Policy execution preload target is outside queue capacity")
        if not math.isfinite(self.execution_max_observation_age) or self.execution_max_observation_age <= 0:
            raise ValueError("Policy execution observation age must be positive")

    def as_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "type": self.type,
            "source": self.source,
            "pretrained_id": self.pretrained_id,
            "default_batch_size": self.default_batch_size,
            "reference_steps": self.reference_steps,
            "reference_preset": self.default_preset,
            "default_preset": self.default_preset,
            "dependency_group": self.dependency_group,
            "dependencies": list(self.dependencies),
            "requires_task": self.requires_task,
            "device": self.device,
            "dtype": self.dtype,
            "warning": self.warning,
            "rollout_supported": self.rollout_supported,
            "inference_smoothing_supported": self.inference_smoothing_supported,
            "addon_family": (
                self.optional_environment.family
                if self.optional_environment is not None else None
            ),
        }


POLICY_REGISTRY: tuple[PolicySpec, ...] = (
    PolicySpec(
        label="ACT", type="act", source="type", pretrained_id=None,
        default_batch_size=8, reference_steps=100_000,
        reference_preset="ACT Reference: 100,000 steps", dependency_group="lerobot[training]",
        dependencies=_TRAINING_RUNTIME_MODULES, requires_task=False, device="cuda or cpu",
        dtype="float32", warning="Standard ACT training; CPU is acceptable for small smoke tests.",
        rollout_supported=True, inference_smoothing_supported=True,
    ),
    PolicySpec(
        label="Diffusion", type="diffusion", source="type", pretrained_id=None,
        default_batch_size=2, reference_steps=50_000,
        reference_preset="Diffusion Reference: 50,000 steps", dependency_group="lerobot[training]",
        dependencies=(*_TRAINING_RUNTIME_MODULES, "diffusers"), requires_task=False, device="cuda or cpu",
        dtype="float32", warning="Higher memory use than ACT; CPU runs are likely slow.",
        rollout_supported=True, inference_smoothing_supported=True,
    ),
    PolicySpec(
        label="SmolVLA", type="smolvla", source="path",
        pretrained_id="lerobot/smolvla_base", default_batch_size=64, reference_steps=20_000,
        reference_preset="SmolVLA Reference: 20,000 steps",
        dependency_group="lerobot[smolvla]",
        dependencies=("lerobot", "torch", "transformers", "num2words", "accelerate"),
        requires_task=True, device="cuda", dtype="float32",
        warning="Requires Transformers/num2words/Accelerate, CUDA, images, and a task instruction. Model weights download on first training start.",
        rollout_supported=False, execution_mode="chunk", execution_queue_capacity=64,
        execution_preload_target=2, training_overrides=(("policy.device", "cuda"),),
        optional_environment=OptionalPolicyTarget(
            family="smolvla", lerobot_extra="smolvla",
            health_modules=(
                "transformers", "num2words", "accelerate",
                "lerobot.policies.smolvla.modeling_smolvla",
            ),
        ),
    ),
    PolicySpec(
        label="Pi0", type="pi0", source="path",
        pretrained_id="lerobot/pi0_base", default_batch_size=32, reference_steps=3_000,
        reference_preset="Pi0 Reference: 3,000 steps",
        dependency_group="lerobot[pi]",
        dependencies=("lerobot", "torch", "transformers", "scipy"),
        requires_task=True, device="cuda", dtype="bfloat16",
        warning="Requires Transformers/SciPy, CUDA, bfloat16 support, images, and a task instruction. Model weights download on first training start.",
        rollout_supported=False, execution_mode="chunk", execution_queue_capacity=64,
        execution_preload_target=2,
        training_overrides=(
            ("policy.device", "cuda"), ("policy.dtype", "bfloat16"),
            ("policy.compile_model", True), ("policy.gradient_checkpointing", True),
            ("policy.freeze_vision_encoder", False), ("policy.train_expert_only", False),
        ),
        optional_environment=_PI_OPTIONAL_ENVIRONMENT,
    ),
    PolicySpec(
        label="Pi0.5", type="pi05", source="path",
        pretrained_id="lerobot/pi05_base", default_batch_size=32, reference_steps=3_000,
        reference_preset="Pi0.5 Reference: 3,000 steps",
        dependency_group="lerobot[pi]",
        dependencies=("lerobot", "torch", "transformers", "scipy"),
        requires_task=True, device="cuda", dtype="bfloat16",
        warning=(
            "Requires a CUDA GPU with substantial VRAM (the documented quickstart "
            "targets an 80 GB GPU), bfloat16, images, and a task instruction. "
            "Pi0.5 uses quantile statistics by default; relative actions are optional "
            "and require recomputed relative statistics when enabled. Its PaliGemma "
            "tokenizer is gated: accept the Google terms and authenticate with Hugging "
            "Face; Gemma weight terms also apply. Model weights download on first "
            "training start. RTC is optional/configured separately, and rollout remains disabled."
        ),
        rollout_supported=False, execution_mode="chunk", execution_queue_capacity=64,
        execution_preload_target=2,
        training_overrides=(
            ("policy.device", "cuda"), ("policy.dtype", "bfloat16"),
            ("policy.compile_model", True), ("policy.gradient_checkpointing", True),
            ("policy.freeze_vision_encoder", False), ("policy.train_expert_only", False),
        ),
        optional_environment=_PI_OPTIONAL_ENVIRONMENT,
    ),
    PolicySpec(
        label="MolmoAct2", type="molmoact2", source="path",
        pretrained_id="lerobot/MolmoAct2-SO100_101-LeRobot", default_batch_size=32,
        reference_steps=10_000,
        reference_preset="MolmoAct2 Reference: 10,000 steps",
        dependency_group="lerobot[molmoact2]",
        dependencies=("lerobot", "torch", "transformers", "scipy", "peft"),
        requires_task=True, device="cuda", dtype="bfloat16",
        warning=(
            "Requires a CUDA GPU and substantial VRAM (about 12 GiB for documented "
            "inference; the released weights are roughly 21.8 GiB), bfloat16, images, "
            "and a task instruction. The SO-100/101 checkpoint expects cam0/cam1 "
            "camera renaming and its baked-in joint-frame calibration convention; "
            "the weights repository has no explicit license tag, so review its terms "
            "before use. Rollout remains disabled pending chunk timing and hardware "
            "validation."
        ),
        rollout_supported=False, execution_mode="chunk", execution_queue_capacity=64,
        execution_preload_target=2,
        training_overrides=(
            # MolmoAct2 names its dtype field ``model_dtype`` (not the
            # generic ``policy.dtype`` used by Pi0), so leave the pinned
            # config default of bfloat16 in place rather than emitting an
            # unconfirmed override.
            ("policy.device", "cuda"),
            ("policy.gradient_checkpointing", True),
        ),
        optional_environment=_MOLMOACT2_OPTIONAL_ENVIRONMENT,
    ),
)

POLICY_BY_LABEL = {spec.label: spec for spec in POLICY_REGISTRY}
POLICY_BY_TYPE = {spec.type: spec for spec in POLICY_REGISTRY}

# Keep the original public mapping shape for callers and older integrations.
TRAINING_POLICIES = {
    spec.label: {
        "type": spec.type,
        "batch_size": spec.default_batch_size,
        "source": spec.source,
        "pretrained_id": spec.pretrained_id,
        "requires_task": spec.requires_task,
        "reference_steps": spec.reference_steps,
        "default_preset": spec.default_preset,
        "dependency_group": spec.dependency_group,
        "device": spec.device,
        "dtype": spec.dtype,
        "warning": spec.warning,
        "rollout_supported": spec.rollout_supported,
    }
    for spec in POLICY_REGISTRY
}

TRAINING_BATCH_SIZES = ("1", "2", "4", "8", "16", "32", "64")
# General presets are policy-independent and always available. The dashboard
# scopes the preset dropdown to GENERAL_TRAINING_PRESETS plus the reference
# preset of the currently selected policy; TRAINING_PRESETS remains the full
# validation set so stored/legacy presets still validate server-side.
GENERAL_TRAINING_PRESETS = {
    "Quick Test: 200 steps": 200,
    "Short Run: 5,000 steps": 5_000,
    "Full Training: 50,000 steps": 50_000,
    "Extended Training: 100,000 steps": 100_000,
}
TRAINING_PRESETS = {
    **GENERAL_TRAINING_PRESETS,
    **{spec.reference_preset: spec.reference_steps for spec in POLICY_REGISTRY},
}


def get_policy_spec(policy: str | PolicySpec) -> PolicySpec:
    """Resolve either a catalog label, LeRobot type, or spec instance."""
    if isinstance(policy, PolicySpec):
        return policy
    # Accept labels emitted by older dashboard versions while keeping the
    # public presentation free of recommendation/pretrained suffixes.
    aliases = {
        "ACT (Recommended)": "ACT",
        "SmolVLA (Pretrained)": "SmolVLA",
        "Pi0 (Pretrained)": "Pi0",
        "Pi0.5 (Pretrained)": "Pi0.5",
    }
    policy = aliases.get(policy, policy)
    if policy in POLICY_BY_LABEL:
        return POLICY_BY_LABEL[policy]
    if policy in POLICY_BY_TYPE:
        return POLICY_BY_TYPE[policy]
    raise ValueError(f"Unsupported policy: {policy}")


def policy_catalog() -> list[dict[str, object]]:
    """Return JSON-safe policy metadata for the launcher snapshot."""
    return [spec.as_dict() for spec in POLICY_REGISTRY]


def optional_policy_targets() -> tuple[OptionalPolicyTarget, ...]:
    """Return reviewed family targets without exposing install details."""
    unique: dict[str, OptionalPolicyTarget] = {}
    for spec in POLICY_REGISTRY:
        if spec.optional_environment is not None:
            unique.setdefault(spec.optional_environment.family, spec.optional_environment)
    return tuple(unique.values())


def policy_environment_family(policy: str | PolicySpec) -> str | None:
    """Resolve optional-environment ownership from catalog metadata."""
    environment = get_policy_spec(policy).optional_environment
    return environment.family if environment is not None else None


def policy_environment_status(
    policy: str | PolicySpec,
    *,
    module_checker: Callable[[str], bool] | None = None,
    cuda_available: bool | None = None,
) -> dict[str, object]:
    """Check local prerequisites without importing models or downloading weights."""
    spec = get_policy_spec(policy)
    checker = module_checker or (lambda name: importlib.util.find_spec(name) is not None)
    missing = [name for name in spec.dependencies if not checker(name)]
    if cuda_available is None:
        try:
            import torch
            cuda_available = bool(torch.cuda.is_available())
        except Exception:
            cuda_available = False
    if spec.device == "cuda" and not cuda_available:
        missing.append("CUDA")
    missing = list(dict.fromkeys(missing))
    if missing:
        message = f"{spec.label} prerequisites missing: {', '.join(missing)}"
    else:
        message = (
            f"{spec.label} prerequisites available; pretrained weights are not "
            "verified here. They can be pre-downloaded at install time or fetched "
            "automatically on first training start."
        )
    return {
        "available": not missing,
        "missing_dependencies": missing,
        "cuda_available": bool(cuda_available),
        "message": message,
        "policy_type": spec.type,
    }


def resolve_training_configuration(policy_label, preset_label, batch_size_text=None, custom_steps=None):
    """Resolve reviewed UI choices into safe LeRobot command values."""
    spec = get_policy_spec(policy_label)
    if preset_label != "Custom" and preset_label not in TRAINING_PRESETS:
        raise ValueError(f"Unsupported training preset: {preset_label}")
    batch_size_text = str(spec.default_batch_size) if batch_size_text is None else str(batch_size_text)
    if batch_size_text not in TRAINING_BATCH_SIZES:
        raise ValueError(f"Unsupported batch size: {batch_size_text}")
    if preset_label == "Custom":
        if isinstance(custom_steps, bool) or not isinstance(custom_steps, int) or custom_steps < 1:
            raise ValueError("Custom training steps must be a positive integer")
        steps = custom_steps
    else:
        steps = TRAINING_PRESETS[preset_label]
    return spec.type, steps, int(batch_size_text)


def build_lerobot_training_arguments(
    policy_type,
    dataset_path,
    output_dir,
    batch_size,
    steps,
    resume_config_path=None,
    *,
    task_instruction: str | None = None,
    tasks_present: bool = False,
    checkpoint_interval: int = 5_000,
):
    """Build fresh or native-resume LeRobot arguments without invoking training."""
    spec = get_policy_spec(policy_type)
    if type(checkpoint_interval) is not int or not 1 <= checkpoint_interval <= 10_000_000:
        raise ValueError("checkpoint_interval_invalid")
    if spec.requires_task and not str(task_instruction or "").strip() and not tasks_present:
        raise ValueError("vla_task_required")
    arguments = []
    if resume_config_path:
        arguments.extend([f"--config_path={resume_config_path}", "--resume=true"])
    else:
        if spec.source == "type":
            arguments.append(f"--policy.type={spec.type}")
        else:
            arguments.append(f"--policy.path={spec.pretrained_id}")
        arguments.extend([
            "--policy.push_to_hub=false",
            f"--dataset.root={dataset_path}",
            "--dataset.repo_id=telerobot_training",
        ])
        arguments.extend(
            f"--{key}={_serialize_training_override(key, value)}"
            for key, value in spec.training_overrides
        )
    arguments.extend([
        f"--output_dir={output_dir}",
        "--wandb.enable=false",
        f"--batch_size={batch_size}",
        f"--steps={steps}",
        f"--save_freq={min(steps, checkpoint_interval)}",
        "--log_freq=100",
        "--env_eval_freq=0",
    ])
    return arguments

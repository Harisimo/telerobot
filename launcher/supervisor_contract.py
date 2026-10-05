"""Authoritative dashboard command catalog and cleanup migration boundary."""

from __future__ import annotations


ACTION_ENDPOINTS = {
    "/api/v1/server/start": "start",
    "/api/v1/server/stop": "stop",
    "/api/v1/cameras/profile": "camera.profile",
    "/api/v1/cameras/profile/restart": "camera.profile.restart",
    "/api/v1/cameras/scan": "camera.scan",
    "/api/v1/cameras/roles": "camera.roles",
    "/api/v1/cameras/assignment/cancel": "camera.assignment.cancel",
    "/api/v1/launcher/toggles": "launcher.toggles",
    "/api/v1/teleop/settings": "teleop.settings",
    "/api/v1/teleop/capture": "teleop.capture",
    "/api/v1/teleop/trace": "teleop.trace",
    "/api/v1/recording/config": "recording.config",
    "/api/v1/datasets/select": "dataset.select",
    "/api/v1/datasets/import-path": "dataset.import_path",
    "/api/v1/validation/deep/start": "validation.deep.start",
    "/api/v1/validation/deep/cancel": "validation.deep.cancel",
    "/api/v1/datasets/fusion/review": "dataset.fusion.review",
    "/api/v1/datasets/fusion/start": "dataset.fusion.start",
    "/api/v1/datasets/fusion/cancel": "dataset.fusion.cancel",
    "/api/v1/training/config": "training.config",
    "/api/v1/training/start": "training.start",
    "/api/v1/training/stop": "training.stop",
    "/api/v1/training/output/open": "training.output.open",
    "/api/v1/checkpoints/select": "checkpoint.select",
    "/api/v1/checkpoints/select-path": "checkpoint.select_path",
    "/api/v1/policy/start": "policy.start",
    "/api/v1/policy/stop": "policy.stop",
    "/api/v1/policy/pose": "policy.pose",
    "/api/v1/policy/config": "policy.config",
    "/api/v1/policy-environments/install": "policy.environment.install",
    "/api/v1/policy-environments/uninstall": "policy.environment.uninstall",
    "/api/v1/server/reset-pose": "server.reset_pose",
    "/api/v1/calibration/import": "calibration.import",
    "/api/v1/calibration/delete": "calibration.delete",
    "/api/v1/health/refresh": "health.refresh",
    "/api/v1/health/repair": "health.repair",
    "/api/v1/health/certificates": "health.certificates",
    "/api/v1/launcher/restart": "launcher.restart",
    "/api/v1/launcher/exit": "launcher.exit",
}


def normalized_command(action: str) -> str:
    return f"server.{action}" if action in {"start", "stop"} else action


ALL_COMMANDS = frozenset(normalized_command(action) for action in ACTION_ENDPOINTS.values())
HEADLESS_CORE_COMMANDS = frozenset({
    "server.start", "server.stop", "camera.scan", "camera.roles",
    "camera.assignment.cancel", "camera.profile", "launcher.toggles",
    "teleop.settings", "teleop.capture", "teleop.trace", "recording.config",
})
PART_2_COMMANDS = frozenset({
    "dataset.select", "dataset.import_path", "validation.deep.start",
    "validation.deep.cancel", "dataset.fusion.review", "dataset.fusion.start",
    "dataset.fusion.cancel",
})
PART_3_COMMANDS = frozenset({
    "training.config", "training.start", "training.stop",
    "training.output.open", "checkpoint.select", "checkpoint.select_path",
    "policy.start", "policy.stop", "policy.pose", "policy.config", "server.reset_pose",
    "policy.environment.install", "policy.environment.uninstall",
    "calibration.import", "calibration.delete", "health.refresh",
    "health.repair", "health.certificates",
})
PART_4_COMMANDS = frozenset({
    "camera.profile.restart", "launcher.restart", "launcher.exit",
})

assert ALL_COMMANDS == (
    HEADLESS_CORE_COMMANDS | PART_2_COMMANDS | PART_3_COMMANDS | PART_4_COMMANDS
)

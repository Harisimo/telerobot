"""Native Linux desired-settings persistence and backend config emission."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, fields
from pathlib import Path

import yaml

from .launcher_settings import LauncherSettings
from .launcher_options import JOINT_MOVEMENT_CLAMP_OPTIONS
from .launcher_settings_repository import launcher_settings_from_document
from .linux_config_writer import (
    LinuxConfiguredCamera,
    build_linux_config_document,
    save_linux_config,
)


_STATE_VERSION = 1


class LinuxLauncherSettingsRepository:
    """Keep desired UI state separate from hardware-resolved config.yaml.

    The dashboard may change desired settings while no devices are connected.
    Only :meth:`write_backend_config` is allowed to combine those settings with
    selected Linux device identities for a backend launch.
    """

    def __init__(
        self,
        config_path: str | Path,
        state_path: str | Path,
    ) -> None:
        self.config_path = Path(config_path)
        self.state_path = Path(state_path)

    def load(self) -> LauncherSettings:
        state = self._read_yaml(self.state_path)
        settings = self._settings_from_state(state)
        if settings is not None:
            return settings

        document = self._read_yaml(self.config_path)
        if isinstance(document, dict):
            return launcher_settings_from_document(document)
        return LauncherSettings(
            dummy_mode=True,
            no_cameras_mode=True,
            recording_enabled=True,
        )

    def save(self, settings: LauncherSettings) -> None:
        if not isinstance(settings, LauncherSettings):
            raise TypeError("settings must be a LauncherSettings value")
        self._atomic_yaml_write(
            self.state_path,
            {"version": _STATE_VERSION, "settings": asdict(settings)},
        )

    def write_backend_config(
        self,
        settings: LauncherSettings,
        *,
        detected_port: str,
        cameras: Sequence[LinuxConfiguredCamera] = (),
    ) -> Path:
        document = build_linux_config_document(
            settings,
            config_path=self.config_path.as_posix(),
            detected_port=detected_port,
            cameras=cameras,
        )
        return save_linux_config(document, self.config_path)

    @staticmethod
    def _read_yaml(path: Path) -> object:
        try:
            return yaml.safe_load(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, yaml.YAMLError):
            return None

    @staticmethod
    def _settings_from_state(document: object) -> LauncherSettings | None:
        if (
            not isinstance(document, dict)
            or document.get("version") != _STATE_VERSION
            or not isinstance(document.get("settings"), dict)
        ):
            return None
        values = document["settings"]
        expected = {item.name for item in fields(LauncherSettings)}
        legacy_expected = expected - {"joint_movement_clamp"}
        if set(values) not in (expected, legacy_expected):
            return None
        defaults = LauncherSettings()
        for name in expected:
            if name not in values:
                continue
            value = values[name]
            default = getattr(defaults, name)
            if name == "joint_movement_clamp":
                if value not in JOINT_MOVEMENT_CLAMP_OPTIONS:
                    return None
                continue
            if isinstance(default, bool):
                valid = isinstance(value, bool)
            elif isinstance(default, int):
                valid = isinstance(value, int) and not isinstance(value, bool)
            else:
                valid = isinstance(value, type(default))
            if not valid:
                return None
        try:
            normalized = dict(values)
            normalized.setdefault("joint_movement_clamp", defaults.joint_movement_clamp)
            return defaults.updated(**normalized)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _atomic_yaml_write(path: Path, document: dict) -> None:
        temporary = path.with_suffix(path.suffix + ".tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            temporary.write_text(
                yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
            )
            temporary.replace(path)
        except Exception:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise

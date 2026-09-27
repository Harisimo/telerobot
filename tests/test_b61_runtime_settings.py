"""B6.1 runtime-settings authority checks at the CLI/controller boundary."""

from types import SimpleNamespace

import pytest

from telerobot.cli import (
    apply_runtime_settings_to_controller,
    merge_runtime_settings_preserving_clamps,
    resolve_startup_runtime_settings,
)


def _cfg(joint="High", ee="High"):
    return SimpleNamespace(
        teleop=SimpleNamespace(
            workspace_scale="1:1 (Normal)",
            gripper_trigger_mode="Press Trigger to Open",
            motion_smoothing="Balanced",
            gripper_speed_mode="Normal",
        ),
        joint_movement_clamp=joint,
        joint_movement_clamp_custom_deg=10.0,
        end_effector_movement_clamp=ee,
        end_effector_movement_clamp_custom_cm=10.0,
        arms={},
    )


def test_persisted_values_are_effective_before_connect():
    effective, source = resolve_startup_runtime_settings(
        {
            # Post-migration explicit values carry the schema marker, so an
            # explicit Off is honored exactly (legacy marker-less Off would
            # migrate to Medium; see test_b62_clamp_schema_migration.py).
            "runtime_settings_schema": 2,
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Close",
            "motion_smoothing": "Smooth",
            "gripper_speed_mode": "Slow",
            "joint_movement_clamp": "Off",
            "joint_movement_clamp_custom_deg": 12.0,
            "end_effector_movement_clamp": "Low",
            "end_effector_movement_clamp_custom_cm": 4.0,
        },
        _cfg(),
    )
    assert source == "persisted"
    assert effective["joint_movement_clamp"] == "Off"
    assert effective["end_effector_movement_clamp"] == "Low"
    assert effective["workspace_scale"] == "2:1 (Delicate)"


def test_missing_and_invalid_values_use_validated_config_fallbacks():
    effective, source = resolve_startup_runtime_settings(
        {"joint_movement_clamp": "not-a-preset", "end_effector_movement_clamp_custom_cm": -1},
        _cfg(joint="High", ee="Medium"),
    )
    assert source == "persisted"
    assert effective["joint_movement_clamp"] == "Medium"
    # The mode itself was not persisted, so the runtime default remains
    # MEDIUM (independent of the robot config); the invalid custom
    # magnitude is independently sanitized.
    assert effective["end_effector_movement_clamp"] == "Medium"
    assert effective["end_effector_movement_clamp_custom_cm"] == 10.0


def test_missing_runtime_clamps_default_medium_even_when_config_is_legacy_off():
    effective, source = resolve_startup_runtime_settings(
        {"workspace_scale": "1:1 (Normal)"},
        _cfg(joint="Off", ee="Off"),
    )
    assert source == "persisted"
    assert effective["joint_movement_clamp"] == "Medium"
    assert effective["end_effector_movement_clamp"] == "Medium"


@pytest.mark.parametrize("mode", ["Off", "Low", "Medium", "High"])
def test_explicit_saved_clamp_mode_is_not_replaced_by_config_or_connect_defaults(mode):
    effective, _ = resolve_startup_runtime_settings(
        {
            # Marker present: post-migration explicit selection, honored exactly.
            "runtime_settings_schema": 2,
            "joint_movement_clamp": mode,
            "end_effector_movement_clamp": mode,
        },
        _cfg(joint="High", ee="High"),
    )
    assert effective["joint_movement_clamp"] == mode
    assert effective["end_effector_movement_clamp"] == mode


def test_controller_apply_keeps_current_tuple_across_connect_boundary():
    class FakeController:
        def __init__(self):
            self.clamps = []
            self.runtime = []

        def update_runtime_clamps(self, **kwargs):
            self.clamps.append(kwargs)
            return True

        def update_runtime_settings(self, **kwargs):
            self.runtime.append(kwargs)
            return True

    settings, _ = resolve_startup_runtime_settings(
        {
            "runtime_settings_schema": 2,
            "joint_movement_clamp": "Off",
            "end_effector_movement_clamp": "Low",
        },
        _cfg(),
    )
    controller = FakeController()
    assert apply_runtime_settings_to_controller(controller, settings, phase="pre-connect")
    assert apply_runtime_settings_to_controller(controller, settings, phase="post-connect")
    assert controller.clamps[0]["joint_movement_clamp"] == "Off"
    assert controller.clamps[1] == controller.clamps[0]
    assert controller.runtime[1] == controller.runtime[0]


def test_partial_vr_update_preserves_persisted_off_and_custom_clamps():
    cfg = _cfg(joint="High", ee="High")
    existing = {
        "runtime_settings_schema": 2,
        "runtime_settings_source": "vr",
        "joint_movement_clamp": "Off",
        "joint_movement_clamp_custom_deg": 17.5,
        "end_effector_movement_clamp": "Custom",
        "end_effector_movement_clamp_custom_cm": 2.5,
    }
    merged = merge_runtime_settings_preserving_clamps(
        {"workspace_scale": "2:1 (Delicate)"}, existing, cfg
    )
    effective, _ = resolve_startup_runtime_settings(merged, cfg)
    assert effective["workspace_scale"] == "2:1 (Delicate)"
    assert effective["joint_movement_clamp"] == "Off"
    assert effective["joint_movement_clamp_custom_deg"] == 17.5
    assert effective["end_effector_movement_clamp"] == "Custom"
    assert effective["end_effector_movement_clamp_custom_cm"] == 2.5

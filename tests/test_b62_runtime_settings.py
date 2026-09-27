"""Focused B6.2 production-boundary regression tests (no hardware)."""

from types import SimpleNamespace

from telerobot.cli import resolve_startup_runtime_settings
from telerobot.controller.controller import Controller
from telerobot.controller.vr_processor import MapVRActionToRobotAction


def _cfg(*, joint="Off", ee="Off"):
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


def _action(pos, rot=(0.0, 0.0, 0.0, 1.0), enabled=True):
    return {
        "enabled": enabled,
        "pos": list(pos),
        "rot": list(rot),
        "joystickX": 0.0,
        "trigger": 0.5,
    }


def test_missing_runtime_clamps_are_medium_and_pivot_key_is_absent():
    settings, _ = resolve_startup_runtime_settings({}, _cfg())
    assert settings["joint_movement_clamp"] == "Medium"
    assert settings["end_effector_movement_clamp"] == "Medium"
    # The abandoned pivot key is never defaulted, never active.
    assert "wrist_pivot_compensation" not in settings


def test_explicit_modes_survive_partial_reconnect_settings():
    from telerobot.cli import merge_runtime_settings_preserving_clamps

    cfg = _cfg(joint="Off", ee="Medium")
    existing = {
        # Marker present: post-migration explicit Off, preserved exactly.
        "runtime_settings_schema": 2,
        "joint_movement_clamp": "Off",
        "end_effector_movement_clamp": "Custom",
        "end_effector_movement_clamp_custom_cm": 3.5,
        # Abandoned pivot key from an old file: dropped gracefully below.
        "wrist_pivot_compensation": "On",
    }
    merged = merge_runtime_settings_preserving_clamps(
        {"workspace_scale": "2:1 (Delicate)"}, existing, cfg
    )
    effective, _ = resolve_startup_runtime_settings(merged, cfg)
    assert effective["joint_movement_clamp"] == "Off"
    assert effective["end_effector_movement_clamp"] == "Custom"
    assert effective["end_effector_movement_clamp_custom_cm"] == 3.5
    # The legacy pivot value rides the merge but never becomes active.
    assert "wrist_pivot_compensation" not in effective


def test_legacy_pivot_runtime_payload_is_ignored_and_never_active():
    """An old runtime-settings/config payload containing pivot keys is
    ignored (never active, no failure) at every core edge, and no pivot
    runtime setting can be applied."""
    from telerobot.cli import (
        apply_runtime_settings_to_controller,
        merge_runtime_settings_preserving_clamps,
    )
    from telerobot.server.websocket_server import WebSocketServer

    legacy_saved = {
        "runtime_settings_schema": 2,
        "workspace_scale": "1:1 (Normal)",
        "wrist_pivot_compensation": "On",
        "joint_movement_clamp": "High",
        "end_effector_movement_clamp": "High",
    }
    effective, _ = resolve_startup_runtime_settings(dict(legacy_saved), _cfg())
    assert "wrist_pivot_compensation" not in effective

    merged = merge_runtime_settings_preserving_clamps(
        {"wrist_pivot_compensation": "On", "natural_wrist_arc": "On"},
        dict(legacy_saved),
        _cfg(),
    )
    assert "wrist_pivot_compensation" not in merged
    effective, _ = resolve_startup_runtime_settings(merged, _cfg())
    assert "wrist_pivot_compensation" not in effective
    assert effective["natural_wrist_arc"] == "On"

    # Controller apply: legacy pivot kwargs are accepted positionally but
    # never become live state.
    class ProbeController(Controller):
        def _build_processors(self):
            pass

        def capture_initial_observations(self):
            pass

        def get_arm_observations(self):
            pass

        def process_vr_observation(self, *_args, **_kwargs):
            pass

        def reset(self):
            pass

    probe = ProbeController.__new__(ProbeController)
    probe._runtime_position_scale = 1.0
    probe._runtime_rotation_scale = 1.0
    probe._runtime_gripper_trigger_mode = "Press Trigger to Open"
    probe._runtime_motion_smoothing = "Off"
    probe._runtime_gripper_speed_scale = 1.0
    probe._runtime_natural_wrist_arc = False
    probe._runtime_control_scheme = "Standard"
    from launcher.control_bindings import standard_control_bindings

    probe._runtime_control_bindings = standard_control_bindings()
    probe.processors = {}
    probe._ee_clamp_observations = {}
    probe._ee_clamp_event_count = 0
    assert probe.update_runtime_settings(
        wrist_pivot_mode="On", wrist_pivot_compensation="On"
    ) is False
    assert not hasattr(probe, "_runtime_wrist_pivot_mode")

    mapper = MapVRActionToRobotAction(motion_smoothing="Off")
    assert mapper.update_runtime_settings(
        wrist_pivot_mode="On",
        wrist_pivot_offset=(0.1, 0.0, 0.0),
        wrist_pivot_hand="right",
        wrist_pivot_compensation="On",
    ) is False
    assert not hasattr(mapper, "wrist_pivot_offset")
    assert not hasattr(mapper, "set_wrist_pivot_state")

    # Builder + transport edges drop the legacy keys without failing.
    from telerobot.controller.vr_processor import build_vr_to_arm_processor

    class _Kinematics:
        def forward_kinematics(self, _q):
            import numpy as _np

            transform = _np.eye(4)
            transform[:3, 3] = (0.14, 0.0, 0.0)
            return transform

    pipeline = build_vr_to_arm_processor(
        motor_names=["shoulder_pan"],
        kinematics_solver=_Kinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        max_ee_step_m=0.05,
        gripper_speed_factor=1.0,
        motion_smoothing="Off",
        wrist_pivot_mode="On",
        wrist_pivot_compensation="On",
    )
    assert len(pipeline.steps) == 5

    server = WebSocketServer(use_ssl=False)
    owner = object()
    server._observation_owner = owner
    assert server._accept_runtime_settings(
        {
            "type": "runtime_settings",
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "wrist_pivot_compensation": "On",
        },
        owner,
    )
    assert "wrist_pivot_compensation" not in server.last_runtime_settings


def test_scale_change_relatches_without_jump():
    mapper = MapVRActionToRobotAction(motion_smoothing="Off")
    mapper.action(_action((0.0, 0.0, 0.0)))
    moved = mapper.action(_action((0.0, 0.2, 0.0)))
    assert moved["target_z"] == 0.2
    assert mapper.update_runtime_settings(position_scale=0.5) is True
    assert mapper._pos_reference is None
    relatched = mapper.action(_action((0.0, 0.2, 0.0)))
    assert relatched["target_z"] == 0.0

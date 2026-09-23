"""Focused B6.2 production-boundary regression tests (no hardware)."""

from types import SimpleNamespace

import numpy as np

from launcher.launcher_settings import LauncherSettings
from launcher.launcher_settings_repository import LauncherSettingsRepository
from telerobot.cli import resolve_startup_runtime_settings
from telerobot.config import load_config
from telerobot.controller.controller import Controller
from telerobot.controller.vr_processor import MapVRActionToRobotAction


def _cfg(*, pivot="Off", joint="Off", ee="Off"):
    return SimpleNamespace(
        teleop=SimpleNamespace(
            workspace_scale="1:1 (Normal)",
            gripper_trigger_mode="Press Trigger to Open",
            motion_smoothing="Balanced",
            gripper_speed_mode="Normal",
            wrist_pivot_compensation=pivot,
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


def test_missing_runtime_clamps_are_high_and_pivot_is_off():
    settings, _ = resolve_startup_runtime_settings({}, _cfg())
    assert settings["joint_movement_clamp"] == "High"
    assert settings["end_effector_movement_clamp"] == "High"
    assert settings["wrist_pivot_compensation"] == "Off"


def test_explicit_modes_and_pivot_survive_partial_reconnect_settings():
    from telerobot.cli import merge_runtime_settings_preserving_clamps

    cfg = _cfg(pivot="On", joint="Off", ee="Medium")
    existing = {
        # Marker present: post-migration explicit Off, preserved exactly.
        "runtime_settings_schema": 2,
        "joint_movement_clamp": "Off",
        "end_effector_movement_clamp": "Custom",
        "end_effector_movement_clamp_custom_cm": 3.5,
        "wrist_pivot_compensation": "On",
    }
    merged = merge_runtime_settings_preserving_clamps(
        {"workspace_scale": "2:1 (Delicate)"}, existing, cfg
    )
    effective, _ = resolve_startup_runtime_settings(merged, cfg)
    assert effective["joint_movement_clamp"] == "Off"
    assert effective["end_effector_movement_clamp"] == "Custom"
    assert effective["end_effector_movement_clamp_custom_cm"] == 3.5
    # Raw "On" input normalizes to the canonical "On" token.
    assert effective["wrist_pivot_compensation"] == "On"


def test_pivot_selection_is_durable_across_launcher_restart(tmp_path):
    # Raw legacy inputs ("On"/True/"Full") must never reach the persisted
    # file: they canonicalize at the LauncherSettings boundary and
    # round-trip as "On".
    for raw in ("On", True, "Full"):
        path = tmp_path / f"config_{str(raw).lower()}.yaml"
        repository = LauncherSettingsRepository(path)
        repository.save(
            LauncherSettings(wrist_pivot_compensation=raw, recording_enabled=False),
            detected_port="dummy",
        )
        text = path.read_text(encoding="utf-8")
        assert 'wrist_pivot_compensation: "On"' in text
        assert 'wrist_pivot_compensation: "Full"' not in text
        assert 'wrist_pivot_compensation: "Roll Only"' not in text
        assert "wrist_pivot_compensation: true" not in text
        restored = repository.load()
        assert restored.wrist_pivot_compensation == "On"
        parsed = load_config(path)
        assert parsed.teleop.wrist_pivot_compensation == "On"
        # The production startup merge consumes the restored teleop value, while
        # a missing runtime-settings key still gets the safe Off default.
        effective, _ = resolve_startup_runtime_settings({}, _cfg(pivot=restored.wrist_pivot_compensation))
        assert effective["wrist_pivot_compensation"] == "On"


def test_webxr_runtime_result_persists_pivot_for_next_supervisor_restart(tmp_path):
    from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor
    from telerobot.cli import write_runtime_settings_result

    class Repository:
        def __init__(self):
            self.value = LauncherSettings(recording_enabled=False)

        def load(self):
            return self.value

        def save(self, value):
            self.value = value

    repository = Repository()
    supervisor = HeadlessBrowserSupervisor(
        config_path=tmp_path / "config.yaml",
        launch_server=lambda *_args: True,
        stop_server=lambda *_args: None,
        settings_repository=repository,
    )
    settings = dict(supervisor._applied_teleop_settings)
    settings["wrist_pivot_compensation"] = "On"
    write_runtime_settings_result(
        settings,
        applied=True,
        source="vr",
        path=supervisor._runtime_settings_result_path,
    )
    supervisor._consume_runtime_settings_result()
    assert repository.value.wrist_pivot_compensation == "On"


def test_mapper_off_is_exact_baseline_and_orientation_is_unchanged():
    baseline = MapVRActionToRobotAction(motion_smoothing="Off")
    compensated = MapVRActionToRobotAction(
        motion_smoothing="Off",
        wrist_pivot_mode="Off",
        wrist_pivot_offset=(0.1, -0.2, 0.3),
    )
    first = _action((0.2, -0.1, 0.4), (0.0, 0.0, 0.0, 1.0))
    baseline.action(first)
    compensated.action(_action((0.2, -0.1, 0.4), (0.0, 0.0, 0.0, 1.0)))
    raw = baseline.action(_action((0.3, -0.2, 0.5), (0.0, 0.0, 0.0, 1.0)))
    same = compensated.action(_action((0.3, -0.2, 0.5), (0.0, 0.0, 0.0, 1.0)))
    assert raw == same


def test_mapper_on_is_baseline_no_live_double_correction():
    # Step 3/5: the live correction runs browser-side on absolute poses, so
    # the backend mapper must treat the incoming relative delta as-is.  ON
    # with a valid offset therefore equals the exact baseline (no live
    # apply_pivot_correction call), and orientation stays on the unchanged
    # rotation path.  Pure-math pivot coverage lives in
    # tests/test_b6_teleop_math.py, which models absolute semantics in NumPy
    # only and does not imply a live backend correction.
    quarter_z = (0.0, 0.0, 2**-0.5, 2**-0.5)
    mapper = MapVRActionToRobotAction(
        motion_smoothing="Off",
        wrist_pivot_mode="On",
        wrist_pivot_offset=(0.1, 0.0, 0.0),
        wrist_pivot_hand="right",
    )
    mapper.action(_action((0.2, 0.0, 0.0)))
    corrected = mapper.action(_action((0.3, -0.1, 0.0), quarter_z))
    baseline = MapVRActionToRobotAction(motion_smoothing="Off")
    baseline.action(_action((0.2, 0.0, 0.0)))
    raw = baseline.action(_action((0.3, -0.1, 0.0), quarter_z))
    assert corrected == raw
    assert (raw["target_x"], raw["target_y"], raw["target_z"]) != (0.0, 0.0, 0.0)
    assert (corrected["target_wx"], corrected["target_wy"], corrected["target_wz"]) == (
        raw["target_wx"], raw["target_wy"], raw["target_wz"]
    )

    invalid = MapVRActionToRobotAction(motion_smoothing="Off")
    invalid.set_wrist_pivot_state("Full", (float("nan"), 0.0, 0.0), hand="right")
    assert invalid.wrist_pivot_offset is None
    invalid.action(_action((0.0, 0.0, 0.0)))
    raw = invalid.action(_action((0.0, 0.2, 0.0)))
    assert raw["target_z"] == 0.2


def test_no_live_pivot_correction_in_mapper_action():
    # Step 3 guard: apply_pivot_correction remains for calibration/math
    # (teleop_math) with no live caller in the mapper action path, so the
    # browser-side absolute-pose correction cannot double-correct.
    import inspect
    import re

    from telerobot.controller import vr_processor as vr_processor_module

    action_source = inspect.getsource(MapVRActionToRobotAction.action)
    assert not re.search(r"apply_pivot_correction\s*\(", action_source)
    assert "apply_pivot_correction" not in vr_processor_module.__dict__


def test_toggle_relatches_without_jump_and_per_hand_missing_calibration_does_not_substitute():
    mapper = MapVRActionToRobotAction(motion_smoothing="Off", wrist_pivot_hand="right")
    mapper.action(_action((0.0, 0.0, 0.0)))
    moved = mapper.action(_action((0.0, 0.2, 0.0)))
    assert moved["target_z"] == 0.2
    mapper.set_wrist_pivot_state("On", (0.05, 0.0, 0.0), hand="right")
    assert mapper.action(_action((0.0, 0.2, 0.0)))["target_z"] == 0.0
    mapper.set_wrist_pivot_state("Off", (0.05, 0.0, 0.0), hand="right")
    assert mapper.action(_action((0.0, 0.2, 0.0)))["target_z"] == 0.0

    # The controller resolves the selected hand only; a left calibration is
    # never silently applied to the right mapper.
    assert Controller._valid_pivot_offset({"offset_m": [0.1, 0.2, 0.3]}) == (0.1, 0.2, 0.3)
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
    probe._wrist_pivot_calibrations = {"left": {"offset_m": [0.1, 0.2, 0.3]}}
    assert probe._pivot_offset_for_hand("right") is None


def test_calibration_change_relatches_only_active_affected_hand():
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
    right = MapVRActionToRobotAction(motion_smoothing="Off", wrist_pivot_hand="right")
    left = MapVRActionToRobotAction(motion_smoothing="Off", wrist_pivot_hand="left")
    probe.processors = {
        "right": SimpleNamespace(steps=[right]),
        "left": SimpleNamespace(steps=[left]),
    }
    probe._ee_clamp_observations = {}
    probe._ee_clamp_event_count = 0
    probe._wrist_pivot_calibrations = {
        "right": {"offset_m": [0.1, 0.0, 0.0]},
        "left": {"offset_m": [0.2, 0.0, 0.0]},
    }
    probe._runtime_wrist_pivot_mode = "Off"
    right.action(_action((0.0, 0.0, 0.0)))
    right.action(_action((0.0, 0.2, 0.0)))
    assert right._pos_reference is not None
    probe.configure_wrist_pivot_calibrations({"right": {"offset_m": [0.3, 0.0, 0.0]}, "left": {"offset_m": [0.2, 0.0, 0.0]}})
    assert right._pos_reference is not None  # Off: no live interruption.

    probe._runtime_wrist_pivot_mode = "On"
    probe.configure_wrist_pivot_calibrations({"right": {"offset_m": [0.4, 0.0, 0.0]}, "left": {"offset_m": [0.5, 0.0, 0.0]}})
    assert right._pos_reference is None  # affected active hand relatches.


def test_scale_change_relatches_without_jump():
    mapper = MapVRActionToRobotAction(motion_smoothing="Off")
    mapper.action(_action((0.0, 0.0, 0.0)))
    moved = mapper.action(_action((0.0, 0.2, 0.0)))
    assert moved["target_z"] == 0.2
    assert mapper.update_runtime_settings(position_scale=0.5) is True
    assert mapper._pos_reference is None
    relatched = mapper.action(_action((0.0, 0.2, 0.0)))
    assert relatched["target_z"] == 0.0

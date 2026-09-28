"""Hardwareless D2 cadence parity checks for deterministic controller inputs."""

from __future__ import annotations

import math
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _scripted_controls(hz: int):
    """Run the same one-second linear pose/rotation and constant roll input."""
    from scipy.spatial.transform import Rotation as SciPyRotation
    from telerobot.controller.vr_processor import EEReferenceRotation, MapVRActionToRobotAction

    holder = EEReferenceRotation()
    holder.rotation = np.eye(3)
    mapper = MapVRActionToRobotAction(
        motion_smoothing="Off",
        position_scale=1.0,
        rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        ee_reference=holder,
    )
    times = [tick / hz for tick in range(hz + 1)]
    outputs = []
    with patch("telerobot.controller.vr_processor.time.time", side_effect=times):
        for t in times:
            pose = np.array((0.02 * t, -0.01 * t, 0.005 * t))
            rotvec = np.array((0.12 * t, -0.08 * t, 0.16 * t))
            quat = SciPyRotation.from_rotvec(rotvec).as_quat()
            outputs.append(
                mapper.action(
                    {
                        "enabled": True,
                        "pos": pose.tolist(),
                        "rot": quat.tolist(),
                        "joystickX": 0.7,
                        "trigger": 0.8,
                    }
                )
            )
    return outputs


def test_ui_frequency_flows_through_config_and_scales_tick_rate_limits():
    import telerobot.config as config_module
    from launcher.config_writer import config_snapshot_from_settings, save_launcher_config
    from launcher.launcher_settings import LauncherSettings

    with tempfile.TemporaryDirectory() as directory:
        loaded_configs = []
        for hz in (30, 60):
            path = Path(directory) / f"config-{hz}.yaml"
            settings = LauncherSettings(
                teleop_frequency=hz,
                dummy_mode=True,
                no_cameras_mode=True,
                recording_enabled=False,
            )
            snapshot = config_snapshot_from_settings(settings, "dummy", ())
            save_launcher_config(snapshot, path)
            raw_yaml = path.read_text(encoding="utf-8")
            assert f"fps: {hz}" in raw_yaml
            with patch.object(
                config_module, "SOFollower", side_effect=lambda robot_config: robot_config
            ):
                disconnected_config, cfg = config_module.load_robot(path)
            loaded_configs.append((disconnected_config, cfg))

    robot_30, cfg_30 = loaded_configs[0]
    robot_60, cfg_60 = loaded_configs[1]
    assert cfg_30.fps == 30
    assert cfg_60.fps == 60
    assert cfg_30.arms["right"].max_ee_step_m == pytest.approx(0.0125)
    assert cfg_60.arms["right"].max_ee_step_m == pytest.approx(0.00625)
    assert cfg_30.arms["right"].gripper_speed_factor == pytest.approx(20.0)
    assert cfg_60.arms["right"].gripper_speed_factor == pytest.approx(10.0)
    assert cfg_30.max_relative_target["shoulder_pan"] == pytest.approx(12.5)
    assert cfg_60.max_relative_target["shoulder_pan"] == pytest.approx(12.5)
    assert cfg_30.max_relative_target["gripper"] == pytest.approx(100.0)
    assert cfg_60.max_relative_target["gripper"] == pytest.approx(100.0)
    assert robot_30.max_relative_target == cfg_30.max_relative_target
    assert robot_60.max_relative_target == cfg_60.max_relative_target


def test_one_second_pose_rotation_thumb_roll_gripper_and_arc_parity():
    from scipy.spatial.transform import Rotation as SciPyRotation
    from telerobot.controller.teleop_math import natural_wrist_arc_position

    outputs_30 = _scripted_controls(30)
    outputs_60 = _scripted_controls(60)
    result_30 = outputs_30[-1]
    result_60 = outputs_60[-1]
    ee_keys = ("target_x", "target_y", "target_z", "target_wx", "target_wy", "target_wz")
    ee_30 = np.array([result_30[key] for key in ee_keys], dtype=float)
    ee_60 = np.array([result_60[key] for key in ee_keys], dtype=float)
    np.testing.assert_allclose(ee_30, (-0.005, -0.02, -0.01, -0.16, -0.12, 0.41), atol=1e-12, rtol=0)
    np.testing.assert_allclose(ee_60, ee_30, atol=1e-12, rtol=0)
    assert result_30["gripper_vel"] == pytest.approx(result_60["gripper_vel"], abs=0.0)
    assert result_30["gripper_vel"] == pytest.approx(0.6)
    assert ee_30[5] == pytest.approx(-0.08 + 0.7 * 0.7)

    rotation_30 = SciPyRotation.from_rotvec(ee_30[3:]).as_matrix()
    rotation_60 = SciPyRotation.from_rotvec(ee_60[3:]).as_matrix()
    np.testing.assert_allclose(rotation_60, rotation_30, atol=1e-12, rtol=0)

    # Compare the full one-second Arc trajectory at common timestamps. The
    # robot FK/IK implementation is deliberately not instantiated.
    pivot = np.array((0.31, -0.12, 0.28))
    local_offset = np.array((0.0, 0.0, 0.09))
    def arc_trajectory(outputs):
        values = []
        for output in outputs:
            rotation_vector = np.array(
                [output[f"target_w{axis}"] for axis in "xyz"], dtype=float
            )
            translation = np.array(
                [output[f"target_{axis}"] for axis in "xyz"], dtype=float
            )
            values.append(
                natural_wrist_arc_position(
                    np.eye(3), rotation_vector, pivot, local_offset,
                    translation_delta_world_m=translation,
                )
            )
        return values

    arc_30 = arc_trajectory(outputs_30)
    arc_60 = arc_trajectory(outputs_60)
    for (position_30, rotation_30), (position_60, rotation_60) in zip(
        arc_30, arc_60[::2]
    ):
        assert np.isfinite(position_30).all() and np.isfinite(rotation_30).all()
        assert np.isfinite(position_60).all() and np.isfinite(rotation_60).all()
        np.testing.assert_allclose(position_60, position_30, atol=1e-12, rtol=0)
        np.testing.assert_allclose(rotation_60, rotation_30, atol=1e-12, rtol=0)


def test_configured_ee_keeps_per_second_bound_while_joints_stay_absolute():
    from telerobot.config import resolve_max_ee_step_m, resolve_max_relative_target

    # EE references are 25 mm per tick at 30 Hz. At 60 Hz they become
    # 12.5 mm per tick, keeping the 750 mm/s bound.
    ee_30 = resolve_max_ee_step_m("High", 10.0, 30)
    ee_60 = resolve_max_ee_step_m("High", 10.0, 60)
    assert ee_30 == pytest.approx(0.025)
    assert ee_60 == pytest.approx(0.0125)
    assert ee_30 * 30 == pytest.approx(ee_60 * 60)

    # Joint caps are absolute per-send limits (vendor
    # ensure_safe_goal_position takes no frequency argument), so High is
    # 25 deg / gripper 100 at both rates.
    joint_30 = resolve_max_relative_target("High", 10.0, 30)
    joint_60 = resolve_max_relative_target("High", 10.0, 60)
    for motor in joint_30:
        expected = 100.0 if motor == "gripper" else 25.0
        assert joint_30[motor] == pytest.approx(expected)
        assert joint_60[motor] == pytest.approx(expected)

    assert (20.0 * 30) == pytest.approx(10.0 * 60)  # gripper velocity factor


def test_pipeline_ik_targets_match_with_fake_kinematics_and_finite_safety():
    """Exercise the real processor stages with deterministic fake FK/IK.

    This is a pipeline contract check only; the affine fake IK does not model
    the SO-101 and makes no claim about hardware response or solver timing.
    """
    pytest.importorskip("lerobot")
    from scipy.spatial.transform import Rotation as SciPyRotation
    from telerobot.controller.vr_processor import build_vr_to_arm_processor

    class FakeKinematics:
        def __init__(self):
            self.robot = self

        def forward_kinematics(self, _q):
            transform = np.eye(4)
            transform[:3, 3] = (0.14, 0.0, 0.0)
            return transform

        def inverse_kinematics(self, q_curr, t_des, orientation_weight=0.01):
            del orientation_weight
            self.target = np.asarray(t_des, dtype=float).copy()
            target = np.asarray(q_curr, dtype=float).copy()
            target[0] = float(t_des[0, 3])
            return target

        def get_T_world_frame(self, name):
            frame = np.eye(4)
            if name == "wrist_link":
                frame[:3, :3] = SciPyRotation.from_euler("y", 90, degrees=True).as_matrix()
            elif name == "gripper_link":
                frame[:3, 3] = (0.0, 0.1, 0.0)
                frame[:3, :3] = SciPyRotation.from_euler("x", 90, degrees=True).as_matrix()
            else:
                raise KeyError(name)
            return frame

    def run(hz):
        from telerobot.config import resolve_max_ee_step_m

        kinematics = FakeKinematics()
        pipeline = build_vr_to_arm_processor(
            motor_names=["shoulder_pan", "gripper"],
            kinematics_solver=kinematics,
            end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
            end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
            max_ee_step_m=resolve_max_ee_step_m("High", 10.0, hz),
            gripper_speed_factor=20.0 * 30.0 / hz,
            motion_smoothing="Off",
            natural_wrist_arc=True,
        )
        outputs = []
        obs = {"shoulder_pan.pos": 0.0, "gripper.pos": 50.0}
        times = [tick / hz for tick in range(hz + 1)]
        with patch("telerobot.controller.vr_processor.time.time", side_effect=times):
            for t in times:
                pose = np.array((0.02 * t, -0.01 * t, 0.005 * t))
                quat = SciPyRotation.from_rotvec((0.12 * t, -0.08 * t, 0.16 * t)).as_quat()
                packet = {
                    "enabled": True,
                    "pos": pose.tolist(),
                    "rot": quat.tolist(),
                    "joystickX": 0.7,
                    "trigger": 0.5 if t == 0 else 0.51,
                }
                result = pipeline((packet, dict(obs)))
                assert math.isfinite(float(result["shoulder_pan.pos"]))
                assert math.isfinite(float(result["gripper.pos"]))
                outputs.append((dict(result), kinematics.target.copy()))
                # Perfect-tracking fake observation, with no robot connection.
                obs["shoulder_pan.pos"] = float(result["shoulder_pan.pos"])
                obs["gripper.pos"] = float(result["gripper.pos"])
        return outputs

    run_30 = run(30)
    run_60 = run(60)
    for (joint_30, target_30), (joint_60, target_60) in zip(run_30, run_60[::2]):
        assert joint_30["shoulder_pan.pos"] == pytest.approx(
            joint_60["shoulder_pan.pos"], abs=1e-12
        )
        assert joint_30["gripper.pos"] == pytest.approx(
            joint_60["gripper.pos"], abs=1e-12
        )
        np.testing.assert_allclose(target_60, target_30, atol=1e-12, rtol=0)
    assert run_30[-1][0]["gripper.pos"] == pytest.approx(62.0, abs=1e-12)


def test_scripted_outputs_contain_no_non_finite_values():
    for hz in (30, 60):
        for action in _scripted_controls(hz):
            for value in action.values():
                if isinstance(value, (int, float)):
                    assert math.isfinite(float(value))

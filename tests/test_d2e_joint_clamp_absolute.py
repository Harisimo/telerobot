"""D2 joint-clamp absoluteness: per-send caps identical at 30 Hz and 60 Hz.

The vendor ``ensure_safe_goal_position`` clamp bounds the instantaneous
desired-vs-measured jump (``sent = present + clip(goal - present, ±cap)``)
fresh on every ``send_action`` and takes no frequency argument, so
``resolve_max_relative_target`` must return the same absolute degree caps
(gripper: 0-100 units) at any control rate. The EE clamp
(``resolve_max_ee_step_m``) keeps its per-tick 30 Hz normalization.

Covers: Low/Medium/High/Custom identity across 30/60 Hz, Custom range
validation, far-target clamping to measured ± cap (real vendor clamp),
in-cap passthrough, negative-direction symmetry, D4C reuse/fallback cap
preservation, unchanged EE fps normalization, and the per-send
``|sent - measured| <= cap`` envelope at both rates.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from telerobot.config import resolve_max_ee_step_m, resolve_max_relative_target

ARM_MOTORS = (
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
)
ALL_MOTORS = ARM_MOTORS + ("gripper",)


def _arm_caps(resolved):
    return {motor: resolved[motor] for motor in ARM_MOTORS}


def test_low_joint_absolute_delta_identical_at_30_and_60():
    low_30 = resolve_max_relative_target("Low", 10.0, 30)
    low_60 = resolve_max_relative_target("Low", 10.0, 60)
    assert set(low_30) == set(ALL_MOTORS)
    assert set(low_60) == set(ALL_MOTORS)
    for motor in ARM_MOTORS:
        assert low_30[motor] == pytest.approx(6.25)
        assert low_60[motor] == pytest.approx(6.25)
    assert low_30["gripper"] == pytest.approx(100.0)
    assert low_60["gripper"] == pytest.approx(100.0)


def test_medium_joint_absolute_delta_identical_at_30_and_60():
    medium_30 = resolve_max_relative_target("Medium", 10.0, 30)
    medium_60 = resolve_max_relative_target("Medium", 10.0, 60)
    for motor in ARM_MOTORS:
        assert medium_30[motor] == pytest.approx(12.5)
        assert medium_60[motor] == pytest.approx(12.5)
    assert medium_30["gripper"] == pytest.approx(100.0)
    assert medium_60["gripper"] == pytest.approx(100.0)


def test_high_joint_absolute_delta_identical_at_30_and_60():
    high_30 = resolve_max_relative_target("High", 10.0, 30)
    high_60 = resolve_max_relative_target("High", 10.0, 60)
    for motor in ARM_MOTORS:
        assert high_30[motor] == pytest.approx(25.0)
        assert high_60[motor] == pytest.approx(25.0)
    assert high_30["gripper"] == pytest.approx(100.0)
    assert high_60["gripper"] == pytest.approx(100.0)


def test_custom_joint_value_used_verbatim_at_30_and_60():
    custom_30 = resolve_max_relative_target("Custom", 10.0, 30)
    custom_60 = resolve_max_relative_target("Custom", 10.0, 60)
    for motor in ARM_MOTORS:
        assert custom_30[motor] == pytest.approx(10.0)
        assert custom_60[motor] == pytest.approx(10.0)
    # A non-default custom value is applied as-is, never reinterpreted.
    odd_30 = resolve_max_relative_target("Custom", 7.5, 30)
    odd_60 = resolve_max_relative_target("Custom", 7.5, 60)
    for motor in ARM_MOTORS:
        assert odd_30[motor] == pytest.approx(7.5)
        assert odd_60[motor] == pytest.approx(7.5)
    assert odd_30 == odd_60


def test_custom_joint_range_validation_rejects_out_of_range():
    for bad in (0.0, 0.05, 100.5, float("nan"), float("inf"), True, "10"):
        with pytest.raises(ValueError):
            resolve_max_relative_target("Custom", bad, 30)
    with pytest.raises(ValueError):
        resolve_max_relative_target("Unsafe", 10.0, 30)
    assert resolve_max_relative_target("Off", 10.0, 30) is None
    assert resolve_max_relative_target("Off", 10.0, 60) is None


def test_far_target_clamps_to_measured_plus_cap_with_vendor_clamp():
    pytest.importorskip("lerobot")
    from lerobot.robots.utils import ensure_safe_goal_position

    for fps in (30, 60):
        caps = resolve_max_relative_target("Medium", 10.0, fps)
        present = {motor: 0.0 for motor in ALL_MOTORS}
        goal = {motor: (90.0 if motor == "gripper" else 45.0) for motor in ALL_MOTORS}
        sent = ensure_safe_goal_position(
            {motor: (goal[motor], present[motor]) for motor in ALL_MOTORS}, caps
        )
        for motor in ARM_MOTORS:
            assert sent[motor] == pytest.approx(12.5)
        assert sent["gripper"] == pytest.approx(90.0)


def test_target_inside_cap_passes_unchanged_with_vendor_clamp():
    pytest.importorskip("lerobot")
    from lerobot.robots.utils import ensure_safe_goal_position

    for fps in (30, 60):
        caps = resolve_max_relative_target("High", 10.0, fps)
        pairs = {motor: (3.0, 1.0) for motor in ALL_MOTORS}
        sent = ensure_safe_goal_position(pairs, caps)
        for motor in ALL_MOTORS:
            assert sent[motor] == pytest.approx(3.0)


def test_negative_direction_clamps_symmetrically_with_vendor_clamp():
    pytest.importorskip("lerobot")
    from lerobot.robots.utils import ensure_safe_goal_position

    for fps in (30, 60):
        caps = resolve_max_relative_target("Medium", 10.0, fps)
        sent = ensure_safe_goal_position(
            {motor: (-45.0, 5.0) for motor in ALL_MOTORS}, caps
        )
        for motor in ARM_MOTORS:
            assert sent[motor] == pytest.approx(5.0 - 12.5)
        # Gripper cap (100 units) exceeds the 50-unit request: unchanged.
        assert sent["gripper"] == pytest.approx(-45.0)


def test_d4c_reuse_and_fallback_do_not_change_the_cap():
    pytest.importorskip("lerobot")
    from lerobot.robots.so_follower import SOFollower
    from lerobot.robots.so_follower.config_so_follower import SOFollowerRobotConfig
    from telerobot.lerobot_present_pos_reuse import install_present_pos_reuse

    class FakeBus:
        is_connected = True

        def __init__(self, present):
            self.present = dict(present)
            self.writes = []

        def sync_read(self, register, *, num_retry):
            assert register == "Present_Position", register
            return dict(self.present)

        def sync_write(self, register, values):
            self.writes.append((register, dict(values)))

    caps_30 = resolve_max_relative_target("High", 10.0, 30)
    caps_60 = resolve_max_relative_target("High", 10.0, 60)
    assert caps_30 == caps_60
    present = {motor: 0.0 for motor in ALL_MOTORS}
    before = dict(caps_60)
    robot = SOFollower.__new__(SOFollower)
    robot.config = SOFollowerRobotConfig(
        port="dummy", cameras={}, max_relative_target=dict(caps_60)
    )
    robot.cameras = {}
    robot.bus = FakeBus(present)
    robot.id = "d2e_test"
    installed = install_present_pos_reuse(robot)
    assert robot.config.max_relative_target == before
    action = {f"{motor}.pos": 45.0 for motor in ALL_MOTORS}
    if installed:
        sent = robot.send_action(action, dict(present))
    else:  # Fail-closed fallback: the plain vendor path still enforces the cap.
        sent = robot.send_action(action)
    for motor in ARM_MOTORS:
        assert sent[f"{motor}.pos"] == pytest.approx(25.0)
    assert robot.config.max_relative_target == before


def test_ee_clamp_fps_normalization_unchanged():
    assert resolve_max_ee_step_m("High", 10.0, 30) == pytest.approx(0.025)
    assert resolve_max_ee_step_m("High", 10.0, 60) == pytest.approx(0.0125)
    assert resolve_max_ee_step_m("High", 10.0, 30) * 30 == pytest.approx(
        resolve_max_ee_step_m("High", 10.0, 60) * 60
    )


def test_single_send_never_exceeds_absolute_30hz_envelope():
    pytest.importorskip("lerobot")
    from lerobot.robots.so_follower import SOFollower
    from lerobot.robots.so_follower.config_so_follower import SOFollowerRobotConfig

    class FakeBus:
        is_connected = True

        def __init__(self, present):
            self.present = dict(present)
            self.writes = []

        def sync_read(self, register, *, num_retry):
            assert register == "Present_Position", register
            return dict(self.present)

        def sync_write(self, register, values):
            self.writes.append((register, dict(values)))

    envelope = resolve_max_relative_target("High", 10.0, 30)
    for fps in (30, 60):
        caps = resolve_max_relative_target("High", 10.0, fps)
        assert caps == envelope
        for measured, desired in ((0.0, 100.0), (100.0, -100.0), (-30.0, 30.0)):
            present = {motor: measured for motor in ALL_MOTORS}
            robot = SOFollower.__new__(SOFollower)
            robot.config = SOFollowerRobotConfig(
                port="dummy", cameras={}, max_relative_target=dict(caps)
            )
            robot.cameras = {}
            robot.bus = FakeBus(present)
            sent = robot.send_action({f"{motor}.pos": desired for motor in ALL_MOTORS})
            for motor in ALL_MOTORS:
                assert abs(sent[f"{motor}.pos"] - measured) <= caps[motor] + 1e-9
                assert abs(sent[f"{motor}.pos"] - measured) <= envelope[motor] + 1e-9

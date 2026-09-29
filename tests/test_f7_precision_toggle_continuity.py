"""F7 precision-toggle continuity permanent tests (no hardware).

Pins the F7 production fix in ``MapVRActionToRobotAction`` (winding-aware
``unwrap_rotation_vector`` rebase + ``_orientation_rebase_active`` linear
adjoint emission) and proves the F-S7P resolution: with the controller
stationary and the smoother settled, a precision toggle is continuous AND
the toggle run matches a no-toggle control run (the 11.33 mm / 1.87 deg
first-tick delta at hold=1 is the ordinary filter convergence step, also
present without a toggle -- the smoother was intentionally left untouched).

Every test drives the REAL production mapper/smoother composition
(``MapVRActionToRobotAction.action`` including its internal
``MotionSmoother.smooth_targets`` call) with a deterministic synthetic
clock (fixed 60 Hz cadence, no sleeps). Orientation assertions use
quaternion/matrix angular distance (scipy ``Rotation.magnitude`` of the
relative rotation), never raw component equality. The EE reference holder
is pinned to identity exactly like
``tests/test_e1_precision_mode.py::_wired_mapper``.
"""

import math
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

try:
    import telerobot.controller.vr_processor as vr_processor_module
    from telerobot.controller.vr_processor import (
        EEReferenceRotation,
        MapVRActionToRobotAction,
    )
except Exception:  # pragma: no cover - exercised by minimal hosts
    vr_processor_module = None
    EEReferenceRotation = None
    MapVRActionToRobotAction = None

try:
    from telerobot.controller.teleop_math import unwrap_rotation_vector
except Exception:  # pragma: no cover - exercised by minimal hosts
    unwrap_rotation_vector = None

try:
    import numpy as np
except Exception:  # pragma: no cover - exercised by minimal hosts
    np = None

try:
    from scipy.spatial.transform import Rotation as SciPyRotation
except Exception:  # pragma: no cover - exercised by minimal hosts
    SciPyRotation = None


# Small synthetic epoch (E1-test style): with T0 ~ 1.7e9 the float ulp is
# ~2.4e-7 s, which leaks into time-based wrist-roll accumulation deltas at
# the 1e-7 level when the grid is built by multiplication; T0 = 100.0 keeps
# every 1/60 s dt bit-consistent so per-tick rate ratios assert exactly.
T0 = 100.0
DT = 1.0 / 60.0

IDENTITY_QUAT = (0.0, 0.0, 0.0, 1.0)

# The F-S7P probe trajectory (matches the scratch harness values): a brisk
# two-frame motion then a stationary hold under the starting flag.
_PROBE_ROT_DEG = 22.918311805232933
_PROBE_P1 = (0.03, 0.01, -0.05)
_PROBE_P2 = (0.05, 0.02, -0.08)


def _axis_quat(axis, degrees):
    axis = np.asarray(axis, dtype=float)
    axis = axis / float(np.linalg.norm(axis))
    half = math.radians(float(degrees)) / 2.0
    return [float(axis[0] * math.sin(half)), float(axis[1] * math.sin(half)),
            float(axis[2] * math.sin(half)), float(math.cos(half))]


def _packet(*, pos=(0.0, 0.0, 0.0), quat=IDENTITY_QUAT, enabled=True,
            joystick_x=0.0, trigger=0.5, precision=False):
    return {
        "enabled": bool(enabled),
        "pos": list(pos),
        "rot": list(quat),
        "joystickX": float(joystick_x),
        "trigger": float(trigger),
        "buttonA": False,
        "buttonB": False,
        "precision": bool(precision),
    }


def _targets(out):
    return tuple(out[key] for key in (
        "target_x", "target_y", "target_z",
        "target_wx", "target_wy", "target_wz",
    ))


def _wired_mapper(preset):
    """Mapper with a stub identity EE reference (F5 spatial-world wiring)."""
    holder = EEReferenceRotation()
    holder.rotation = np.eye(3)
    return MapVRActionToRobotAction(
        position_scale=1.0, rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing=preset, gripper_speed_scale=1.0,
        wrist_roll_speed_scale=1.0, ee_reference=holder)


def _run(mapper, frames):
    """Drive frames (each a packet dict) on a fixed 60 Hz synthetic clock."""
    times = [T0 + DT * (index + 1) for index in range(len(frames))]
    with patch.object(vr_processor_module.time, "time", side_effect=list(times)):
        return [mapper.action(dict(frame)) for frame in frames]


def _angular_distance_deg(a, b):
    """Angle (deg) between Rodrigues(a) and Rodrigues(b) via scipy.

    ``Rotation.magnitude`` is exactly 0.0 for identical inputs (no acos
    trace-form floor), so sub-1e-9 continuity assertions are meaningful.
    """
    relative = (
        SciPyRotation.from_rotvec(np.asarray(b, dtype=float))
        * SciPyRotation.from_rotvec(np.asarray(a, dtype=float)).inv()
    )
    return math.degrees(float(relative.magnitude()))


def _mapped_axis(axis):
    """Production M_pos remap (vr_processor.action): (x,y,z) -> (-z,-x,y)."""
    x, y, z = (float(v) for v in axis)
    axis = np.array([-z, -x, y], dtype=float)
    return axis / float(np.linalg.norm(axis))


def _signed_angle_deg(target_w, axis):
    """Signed held angle of target_w about the production-mapped axis."""
    direction = _mapped_axis(np.asarray(axis, dtype=float))
    return math.degrees(float(np.dot(np.asarray(target_w, dtype=float), direction)))


def _settled_frames(*, direction, hold=60):
    """Engage, brisk motion, stationary hold, mid-hold precision toggle.

    Returns (toggle_frames, control_frames, toggle_index). The control run
    carries the identical pose history with the STARTING precision flag
    throughout (no toggle), so the rebase + smoother path must reproduce it.
    """
    start, toggled = (False, True) if direction == "off-on" else (True, False)
    q1 = _axis_quat((0, 1, 0), _PROBE_ROT_DEG / 2.0)
    q2 = _axis_quat((0, 1, 0), _PROBE_ROT_DEG)
    frames = [
        _packet(pos=(0.0, 0.0, 0.0), quat=IDENTITY_QUAT, precision=start),
        _packet(pos=_PROBE_P1, quat=q1, precision=start),
        _packet(pos=_PROBE_P2, quat=q2, precision=start),
    ]
    frames += [_packet(pos=_PROBE_P2, quat=q2, precision=start)
               for _ in range(max(hold, 1))]
    toggle_index = len(frames)
    frames.append(_packet(pos=_PROBE_P2, quat=q2, precision=toggled))
    frames += [_packet(pos=_PROBE_P2, quat=q2, precision=toggled)
               for _ in range(6)]
    control = [dict(frame, precision=start) for frame in frames]
    return frames, control, toggle_index


def _held_twist_frames(quat, *, direction="off-on"):
    """Latch at identity, rotate to a held quat, toggle at the same pose."""
    start, toggled = (False, True) if direction == "off-on" else (True, False)
    return [
        _packet(quat=IDENTITY_QUAT, precision=start),
        _packet(quat=quat, precision=start),
        _packet(quat=quat, precision=start),
        _packet(quat=quat, precision=toggled),
        _packet(quat=quat, precision=toggled),
    ]


def _neg_quat(quat):
    """Equivalent rotation with the opposite quaternion sign (q -> -q)."""
    return [-float(value) for value in quat]


def _held_twist_frames_signed(quat, *, direction="off-on", signs=(1, 1, 1, 1, 1)):
    """Held-twist frames with per-frame q/-q representation choices.

    ``signs`` multiplies the frame quats (frame 0 is the identity latch,
    frames 1-4 the held quat); the pose history is identical, only the
    quaternion representation sign varies frame to frame.
    """
    start, toggled = (False, True) if direction == "off-on" else (True, False)
    quats = [IDENTITY_QUAT, quat, quat, quat, quat]
    flags = [start, start, start, toggled, toggled]
    frames = []
    for quat_frame, flag, sign in zip(quats, flags, signs):
        signed = list(quat_frame) if sign > 0 else _neg_quat(quat_frame)
        frames.append(_packet(quat=signed, precision=flag))
    return frames


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class BalancedToggleContinuityTests(unittest.TestCase):
    """Cases 1-3: settled-hold Balanced toggles are continuous and match control."""

    def _toggle_vs_control(self, direction):
        frames, control, toggle_index = _settled_frames(direction=direction, hold=60)
        toggled = [_targets(out) for out in _run(_wired_mapper("Balanced"), frames)]
        expected = [_targets(out) for out in _run(_wired_mapper("Balanced"), control)]
        return toggled, expected, toggle_index

    def test_case1_balanced_off_on_position_continuous_and_matches_control(self):
        toggled, expected, toggle_index = self._toggle_vs_control("off-on")
        pre, post = toggled[toggle_index - 1], toggled[toggle_index]
        # Settled boundary delta: ~2.2e-6 mm measured (hold=60); tolerance
        # 1e-7 m keeps ~45x margin.
        pos_delta_m = math.sqrt(sum((a - b) ** 2 for a, b in zip(post[:3], pre[:3])))
        self.assertLessEqual(pos_delta_m, 1e-7)
        # Toggle run reproduces the no-toggle control: position channels
        # bit-exact (rebase is scale-exact, smoother untouched); the
        # gripper intentionally halves under precision and is excluded.
        for tick, (got, want) in enumerate(zip(toggled, expected)):
            self.assertEqual(got[:3], want[:3], f"tick {tick}")
            for channel in range(3, 6):
                self.assertAlmostEqual(got[channel], want[channel], places=12,
                                       msg=f"tick {tick} channel {channel}")

    def test_case2_balanced_off_on_orientation_continuous_and_matches_control(self):
        toggled, expected, toggle_index = self._toggle_vs_control("off-on")
        pre, post = toggled[toggle_index - 1], toggled[toggle_index]
        gap = _angular_distance_deg(pre[3:], post[3:])
        self.assertLessEqual(gap, 1e-6)
        for tick, (got, want) in enumerate(zip(toggled, expected)):
            for channel in range(3, 6):
                self.assertAlmostEqual(got[channel], want[channel], places=12,
                                       msg=f"tick {tick} channel {channel}")

    def test_case3_balanced_on_off_position_and_orientation_continuous(self):
        toggled, expected, toggle_index = self._toggle_vs_control("on-off")
        pre, post = toggled[toggle_index - 1], toggled[toggle_index]
        pos_delta_m = math.sqrt(sum((a - b) ** 2 for a, b in zip(post[:3], pre[:3])))
        self.assertLessEqual(pos_delta_m, 1e-7)
        self.assertLessEqual(_angular_distance_deg(pre[3:], post[3:]), 1e-6)
        for tick, (got, want) in enumerate(zip(toggled, expected)):
            self.assertEqual(got[:3], want[:3], f"tick {tick}")
            for channel in range(3, 6):
                self.assertAlmostEqual(got[channel], want[channel], places=12,
                                       msg=f"tick {tick} channel {channel}")


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class SmoothingOffToggleTests(unittest.TestCase):
    """Case 4: Smoothing Off stays continuous (and unchanged) both directions."""

    def test_case4_smoothing_off_continuous_both_directions(self):
        q2 = _axis_quat((0, 1, 0), _PROBE_ROT_DEG)
        for direction in ("off-on", "on-off"):
            with self.subTest(direction=direction):
                start, toggled = (False, True) if direction == "off-on" else (True, False)
                frames = [
                    _packet(pos=(0.0, 0.0, 0.0), quat=IDENTITY_QUAT, precision=start),
                    _packet(pos=_PROBE_P2, quat=q2, precision=start),
                    _packet(pos=_PROBE_P2, quat=q2, precision=start),
                    _packet(pos=_PROBE_P2, quat=q2, precision=toggled),
                    _packet(pos=_PROBE_P2, quat=q2, precision=toggled),
                ]
                outs = [_targets(out) for out in _run(_wired_mapper("Off"), frames)]
                pre, post = outs[2], outs[3]
                pos_delta_m = math.sqrt(
                    sum((a - b) ** 2 for a, b in zip(post[:3], pre[:3])))
                self.assertEqual(pos_delta_m, 0.0)
                self.assertLessEqual(_angular_distance_deg(pre[3:], post[3:]), 1e-12)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class NoTogglePreservationTests(unittest.TestCase):
    """Cases 5-6: ordinary no-toggle F5 orientation / translation behavior pinned."""

    @unittest.skipUnless(SciPyRotation is not None, "scipy unavailable")
    def test_case5_no_toggle_orientation_matches_f5_oracle_rebase_inactive(self):
        # Independent F5 oracle: raw numpy quaternion algebra + scipy only;
        # production helpers are never used to generate expectations.
        m_pos = np.array(((0.0, 0.0, -1.0), (-1.0, 0.0, 0.0), (0.0, 1.0, 0.0)))

        def oracle(q_ref, q_cur, r_ee):
            r_world = (SciPyRotation.from_quat(np.asarray(q_cur, dtype=float)).as_matrix()
                       @ SciPyRotation.from_quat(np.asarray(q_ref, dtype=float)).as_matrix().T)
            r_local = (np.asarray(r_ee, dtype=float).T
                       @ (m_pos @ r_world @ m_pos.T) @ np.asarray(r_ee, dtype=float))
            return SciPyRotation.from_matrix(r_local).as_rotvec()

        r_f4 = np.array(
            ((-0.9253346864690055, -0.03688213282091439, 0.3773531850877759),
             (-0.02596834721777866, 0.9990853967493228, 0.03397079547236759),
             (-0.37826097202868486, 0.021635116843431973, -0.925446140388022)))
        worst = 0.0
        count = 0
        for r_ee in (np.eye(3), r_f4):
            for ref_deg in (0.0, 30.0, -60.0):
                q_ref = tuple(SciPyRotation.from_euler("Y", ref_deg, degrees=True).as_quat())
                for axis, delta in (((1, 0, 0), 5.0), ((0, 1, 0), -15.0),
                                    ((0, 0, 1), 15.0), ((1, 0, 0), -5.0)):
                    dq = tuple(SciPyRotation.from_rotvec(
                        np.asarray(axis, dtype=float) * math.radians(delta)).as_quat())
                    q_cur = tuple((SciPyRotation.from_quat(np.asarray(q_ref))
                                   * SciPyRotation.from_quat(np.asarray(dq))).as_quat())
                    holder = EEReferenceRotation()
                    mapper = MapVRActionToRobotAction(
                        position_scale=1.0, rotation_scale=1.0,
                        gripper_trigger_mode="Press Trigger to Open",
                        motion_smoothing="Off", gripper_speed_scale=1.0,
                        wrist_roll_speed_scale=1.0, ee_reference=holder)
                    times = [T0 + DT, T0 + 2 * DT]
                    with patch.object(vr_processor_module.time, "time",
                                      side_effect=list(times)):
                        mapper.action(_packet(quat=q_ref))
                        holder.rotation = np.asarray(r_ee, dtype=float)
                        out = mapper.action(_packet(quat=q_cur))
                    got = (out["target_wx"], out["target_wy"], out["target_wz"])
                    gap = _angular_distance_deg(got, oracle(q_ref, q_cur, r_ee))
                    worst = max(worst, gap)
                    self.assertLess(gap, 1e-12)
                    # The linear adjoint path stays inactive without a toggle.
                    self.assertFalse(mapper._orientation_rebase_active)
                    count += 1
        self.assertEqual(count, 2 * 3 * 4)
        self.assertLess(worst, 1e-12)

    def test_case6_no_toggle_translation_pinned(self):
        # Hand-computed permanent mapping: mapped = (-z, -x, y).
        # p0=(0.01,-0.02,0.03) latches at (-0.03,-0.01,-0.02);
        # p1=(0.05,0.01,-0.04) maps to (0.04,-0.05,0.01).
        p0 = (0.01, -0.02, 0.03)
        p1 = (0.05, 0.01, -0.04)
        outs = _run(_wired_mapper("Off"),
                    [_packet(pos=p0), _packet(pos=p1)])
        for got, want in zip(_targets(outs[1])[:3], (0.07, -0.04, 0.03)):
            self.assertAlmostEqual(got, want, places=12)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class ScalingAfterToggleTests(unittest.TestCase):
    """Cases 7-8: post-toggle motion uses the new Precision multiplier."""

    def test_case7_translation_scaling_after_toggle_both_directions(self):
        for direction, scale in (("off-on", 0.5), ("on-off", 1.0)):
            with self.subTest(direction=direction):
                start, toggled = (False, True) if direction == "off-on" else (True, False)
                p0, p1, p2 = (0.0, 0.0, 0.0), (0.02, 0.0, -0.04), (0.04, 0.0, -0.08)
                outs = [_targets(out) for out in _run(
                    _wired_mapper("Off"),
                    [_packet(pos=p0, precision=start),
                     _packet(pos=p1, precision=start),
                     _packet(pos=p1, precision=toggled),
                     _packet(pos=p2, precision=toggled)])]
                for before, after in zip(outs[1], outs[2]):
                    self.assertAlmostEqual(after, before, places=9)
                # Mapped delta is (-dz, -dx, dy): (+0.04, -0.02, 0.0).
                for got, want in zip(
                        (outs[3][i] - outs[2][i] for i in range(3)),
                        (scale * 0.04, scale * -0.02, 0.0)):
                    self.assertAlmostEqual(got, want, places=9)

    def test_case8_orientation_scaling_after_toggle_both_directions(self):
        # Factor relative to the always-starting-scale control run: OFF->ON
        # moves at 0.5x vs a 1.0x control; ON->OFF moves at 1.0x vs a 0.5x
        # control, i.e. a 2.0x relative factor.
        for direction, scale in (("off-on", 0.5), ("on-off", 2.0)):
            with self.subTest(direction=direction):
                start, toggled = (False, True) if direction == "off-on" else (True, False)
                qa = _axis_quat((0, 0, 1), 10.0)
                qb = _axis_quat((0, 0, 1), 15.0)
                outs = [_targets(out) for out in _run(
                    _wired_mapper("Off"),
                    [_packet(quat=IDENTITY_QUAT, precision=start),
                     _packet(quat=qa, precision=start),
                     _packet(quat=qa, precision=toggled),
                     _packet(quat=qb, precision=toggled)])]
                self.assertLessEqual(
                    _angular_distance_deg(outs[1][3:], outs[2][3:]), 1e-9)
                control = [_targets(out) for out in _run(
                    _wired_mapper("Off"),
                    [_packet(quat=IDENTITY_QUAT, precision=start),
                     _packet(quat=qa, precision=start),
                     _packet(quat=qa, precision=start),
                     _packet(quat=qb, precision=start)])]
                got_inc = [outs[3][i] - outs[2][i] for i in range(3, 6)]
                want_inc = [scale * (control[3][i] - control[2][i]) for i in range(3, 6)]
                for got, want in zip(got_inc, want_inc):
                    self.assertAlmostEqual(got, want, places=9)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None and SciPyRotation is not None,
    "LeRobot/scipy runtime unavailable",
)
class LargeAngleToggleTests(unittest.TestCase):
    """Cases 9-13: held twists above the old 90 deg failure threshold."""

    def _assert_twist_continuous(self, quat, axis, held_deg):
        for direction in ("off-on", "on-off"):
            with self.subTest(held_deg=held_deg, direction=direction):
                start_scale = 1.0 if direction == "off-on" else 0.5
                outs = [_targets(out) for out in _run(
                    _wired_mapper("Off"), _held_twist_frames(quat, direction=direction))]
                pre, post = outs[2][3:], outs[3][3:]
                self.assertLessEqual(_angular_distance_deg(pre, post), 1e-9)
                # The held angle survives at the pre-toggle scale (OFF->ON
                # keeps the full held angle; ON->OFF keeps the halved one --
                # the old bug folded +100 to -80 instead).
                self.assertAlmostEqual(
                    _signed_angle_deg(pre, axis), start_scale * held_deg, places=6)
                self.assertAlmostEqual(
                    _signed_angle_deg(post, axis), _signed_angle_deg(pre, axis),
                    places=6)

    def test_case9_held_plus100deg_twist_stays_continuous(self):
        self._assert_twist_continuous(_axis_quat((1, 0, 0), 100.0), (1, 0, 0), 100.0)

    def test_case10_held_minus100deg_twist_stays_continuous(self):
        self._assert_twist_continuous(_axis_quat((1, 0, 0), -100.0), (1, 0, 0), -100.0)

    def test_case11_boundary_angles_89_90_91_both_signs(self):
        for axis in ((1, 0, 0), (0, 1, 0), (0, 0, 1)):
            for held_deg in (89.0, 90.0, 91.0, -89.0, -90.0, -91.0):
                with self.subTest(axis=axis, held_deg=held_deg):
                    self._assert_twist_continuous(
                        _axis_quat(axis, held_deg), axis, held_deg)

    def test_case12_large_angles_120_150_both_signs_and_directions(self):
        for axis in ((1, 0, 0), (0, 1, 0), (0, 0, 1)):
            for held_deg in (120.0, 150.0, -120.0, -150.0):
                with self.subTest(axis=axis, held_deg=held_deg):
                    self._assert_twist_continuous(
                        _axis_quat(axis, held_deg), axis, held_deg)

    def test_case13_compound_orientation_above_old_threshold(self):
        axis = (1.0, 1.0, 1.0)
        # Compound (1,1,1) at 95-110 deg plus the -90 deg tie-break case that
        # used to flip to +90 deg under the principal-rotvec rebase.
        for held_deg in (95.0, 100.0, 110.0, -90.0, -100.0):
            with self.subTest(held_deg=held_deg):
                self._assert_twist_continuous(
                    _axis_quat(axis, held_deg), axis, held_deg)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class WristRollToggleTests(unittest.TestCase):
    """Cases 14-15: wrist-roll accumulation across the toggle."""

    def test_case14_roll_offset_preserved_across_toggle(self):
        for joystick_x in (0.8, -0.8):
            with self.subTest(joystick_x=joystick_x):
                mapper = _wired_mapper("Off")
                frames = [_packet(joystick_x=joystick_x)]
                frames += [_packet(joystick_x=joystick_x) for _ in range(4)]
                frames.append(_packet(joystick_x=0.0, precision=True))
                frames.append(_packet(joystick_x=0.0, precision=True))
                outs = [_targets(out) for out in _run(mapper, frames)]
                # No jump in target_wz at the boundary; the full 6-vector is
                # exactly preserved (offset already accumulated, stick now
                # centered so nothing new integrates).
                self.assertEqual(outs[5], outs[4])
                self.assertNotEqual(mapper._wrist_roll_offset, 0.0)
                self.assertEqual(outs[5][5], mapper._wrist_roll_offset)

    def test_case15_roll_rate_uses_new_multiplier(self):
        mapper = _wired_mapper("Off")
        frames = [_packet(joystick_x=0.8) for _ in range(3)]
        frames += [_packet(joystick_x=0.8, precision=True) for _ in range(3)]
        frames += [_packet(joystick_x=0.8) for _ in range(2)]
        outs = [_targets(out) for out in _run(mapper, frames)]
        rate_off = outs[2][5] - outs[1][5]
        self.assertGreater(abs(rate_off), 0.0)
        # Post-toggle ticks accumulate at exactly half rate ...
        self.assertAlmostEqual((outs[4][5] - outs[3][5]) / rate_off, 0.5, places=12)
        self.assertAlmostEqual((outs[5][5] - outs[4][5]) / rate_off, 0.5, places=12)
        # ... and toggling back restores the full rate (places=9: this
        # delta starts at the ON->OFF toggle frame itself, whose rebased
        # bulk orientation emission carries a few ulps of roundtrip noise).
        self.assertAlmostEqual((outs[7][5] - outs[6][5]) / rate_off, 1.0, places=9)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None and SciPyRotation is not None,
    "LeRobot/scipy runtime unavailable",
)
class ArcParityToggleTests(unittest.TestCase):
    """Case 16: Natural Arc Off/On orientation parity + toggle continuity."""

    class _Kinematics:
        def __init__(self):
            self.seen_targets = []

        @property
        def robot(self):
            class _Robot:
                @staticmethod
                def get_T_world_frame(name):
                    if name == "wrist_link":
                        frame = np.eye(4)
                        frame[:3, :3] = (
                            SciPyRotation.from_euler("X", 90, degrees=True).as_matrix()
                        )
                        return frame
                    if name == "gripper_link":
                        frame = np.eye(4)
                        frame[:3, 3] = (0.1, 0.0, 0.0)
                        return frame
                    raise KeyError(name)

            return _Robot()

        def forward_kinematics(self, _q):
            transform = np.eye(4)
            transform[:3, 3] = (0.14, 0.0, 0.0)
            return transform

        def inverse_kinematics(self, q_curr, t_des, orientation_weight=0.01):
            del orientation_weight
            self.seen_targets.append(np.asarray(t_des, dtype=float))
            return np.zeros_like(np.asarray(q_curr, dtype=float))

    def _run_pipeline(self, natural):
        from telerobot.controller.vr_processor import build_vr_to_arm_processor

        kinematics = self._Kinematics()
        pipeline = build_vr_to_arm_processor(
            motor_names=["shoulder_pan", "gripper"],
            kinematics_solver=kinematics,
            end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
            end_effector_bounds={"min": [-2.0, -2.0, -2.0], "max": [2.0, 2.0, 2.0]},
            max_ee_step_m=1.0,
            gripper_speed_factor=1.0,
            motion_smoothing="Off",
            natural_wrist_arc=natural,
        )
        observation = {"shoulder_pan.pos": 0.0, "gripper.pos": 50.0}
        q10 = _axis_quat((1, 0, 0), 10.0)
        frames = [
            _packet(pos=(0.1, 0.2, 0.3), quat=IDENTITY_QUAT),
            _packet(pos=(0.1, 0.2, 0.3), quat=q10),
            _packet(pos=(0.1, 0.2, 0.3), quat=q10, precision=True),
            _packet(pos=(0.1, 0.2, 0.3),
                    quat=_axis_quat((0, 1, 0), 10.0), precision=True),
        ]
        times = [T0 + DT * (index + 1) for index in range(len(frames))]
        with patch.object(vr_processor_module.time, "time", side_effect=list(times)):
            for frame in frames:
                pipeline((dict(frame), dict(observation)))
        return kinematics.seen_targets

    def test_case16_arc_orientation_parity_and_toggle_continuity(self):
        off_targets = self._run_pipeline(False)
        on_targets = self._run_pipeline(True)
        self.assertEqual(len(off_targets), 4)
        self.assertEqual(len(on_targets), 4)
        for off, on in zip(off_targets, on_targets):
            # Identical rotational input -> identical orientation behavior.
            gap = _angular_distance_deg(
                SciPyRotation.from_matrix(off[:3, :3]).as_rotvec(),
                SciPyRotation.from_matrix(on[:3, :3]).as_rotvec())
            self.assertLessEqual(gap, 1e-12)
        # The arc path is live (not vacuously equal): a rotation frame swings
        # the pivot-centered position while the fixed-TCP path holds it.
        self.assertGreater(
            float(np.linalg.norm(off_targets[1][:3, 3] - on_targets[1][:3, 3])), 1e-6)
        # Precision toggle continuity holds in both modes.
        for targets in (off_targets, on_targets):
            jump = _angular_distance_deg(
                SciPyRotation.from_matrix(targets[1][:3, :3]).as_rotvec(),
                SciPyRotation.from_matrix(targets[2][:3, :3]).as_rotvec())
            self.assertLessEqual(jump, 1e-9)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class ReleaseDisengageToggleTests(unittest.TestCase):
    """Case 17: release/re-engage zero-jump; disengaged toggles only re-arm."""

    def test_case17_release_reengage_and_disengaged_toggle(self):
        mapper = _wired_mapper("Off")
        q_moved = _axis_quat((0, 1, 0), 20.0)
        outs = _run(mapper, [
            _packet(pos=(0.0, 0.0, 0.0), quat=IDENTITY_QUAT),
            _packet(pos=(0.02, 0.0, -0.04), quat=q_moved),
        ])
        self.assertNotEqual(_targets(outs[1])[:3], (0.0, 0.0, 0.0))
        # Release clears/re-bases state.
        (released,) = _run(mapper, [_packet(enabled=False)])
        self.assertEqual(_targets(released), (0.0,) * 6)
        self.assertIsNone(mapper._pos_reference)
        self.assertIsNone(mapper._quat_reference)
        self.assertIsNone(mapper._unwrapped_world_rotvec)
        self.assertFalse(mapper._orientation_rebase_active)
        # Toggling while disengaged produces no motion; it only changes the
        # flag the next latch re-anchors under.
        (idle,) = _run(mapper, [_packet(enabled=False, precision=True)])
        self.assertEqual(_targets(idle), (0.0,) * 6)
        self.assertTrue(mapper._precision_active)
        # Re-engage starts from a zero delta under the new flag.
        (relatched,) = _run(mapper, [
            _packet(pos=(5.0, 5.0, 5.0), quat=q_moved, precision=True)])
        self.assertEqual(_targets(relatched), (0.0,) * 6)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None, "LeRobot processor runtime unavailable"
)
class F6StaleSanitizationRegressionTests(unittest.TestCase):
    """Case 18: F6 stale-input sanitization still freezes incremental inputs."""

    def test_case18_sanitize_still_freezes_roll_and_gripper(self):
        sanitize = vr_processor_module.sanitize_stale_controller_observation
        frame = {
            "action": "none",
            "sequence": 9,
            "left": dict(_packet(joystick_x=0.8, trigger=1.0)),
            "right": dict(_packet(joystick_x=0.8, trigger=1.0)),
        }
        before = {side: dict(packet) for side, packet in frame.items()
                  if isinstance(packet, dict)}
        held = sanitize(frame)
        for side in ("left", "right"):
            self.assertEqual(held[side]["joystickX"], 0.0)
            self.assertEqual(held[side]["trigger"], 0.5)
            for key in ("pos", "rot", "enabled", "precision"):
                self.assertEqual(held[side][key], before[side][key])
        # The retained frame is never mutated.
        for side in ("left", "right"):
            self.assertEqual(frame[side], before[side])

    def test_case18_stale_tick_holds_targets_with_zero_integration(self):
        sanitize = vr_processor_module.sanitize_stale_controller_observation
        mapper = _wired_mapper("Off")
        times = [T0 + DT, T0 + 2 * DT, T0 + 3 * DT]
        with patch.object(vr_processor_module.time, "time", side_effect=list(times)):
            fresh = mapper.action(_packet(joystick_x=0.8, trigger=1.0))
            self.assertGreater(fresh["gripper_vel"], 0.0)
            frozen = _targets(fresh)
            retained = {"sequence": 7, "action": "none",
                        "left": dict(_packet(joystick_x=0.8, trigger=1.0)),
                        "right": dict(_packet(joystick_x=0.8, trigger=1.0))}
            stale = dict(sanitize(retained)["right"])
            # A stale re-consume adds zero roll/gripper integration and holds
            # the Cartesian/orientation targets constant.
            first = mapper.action(dict(stale))
            second = mapper.action(dict(stale))
            self.assertEqual(first["gripper_vel"], 0.0)
            self.assertEqual(_targets(first)[5], _targets(second)[5])
            for got, want in zip(_targets(first)[:5], frozen[:5]):
                self.assertAlmostEqual(got, want, places=12)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None and SciPyRotation is not None,
    "LeRobot/scipy runtime unavailable",
)
class OldPrincipalRebaseNegativeTests(unittest.TestCase):
    """Negative pin: the OLD principal-rotvec rebase flips +100 deg to -80 deg."""

    def test_old_principal_rebase_would_flip_100deg(self):
        held = _axis_quat((1, 0, 0), 100.0)
        outs = [_targets(out) for out in _run(
            _wired_mapper("Off"), _held_twist_frames(held, direction="off-on"))]
        production_post = np.asarray(outs[3][3:])
        # Production keeps the held twist (case 9 pins jump ~0); the signed
        # angle stays +100 deg.
        self.assertAlmostEqual(
            _signed_angle_deg(production_post, (1, 0, 0)), 100.0, places=6)
        # Local reconstruction of the RETIRED formula: scale the PRINCIPAL
        # world rotvec by ratio = old/new = 1.0/0.5 = 2, fold back to the
        # principal branch (the old Log), then emit at the new 0.5 scale.
        # 2 x 100 deg = 200 deg folds to -160 deg; halved -> -80 deg.
        m_pos = np.array(((0.0, 0.0, -1.0), (-1.0, 0.0, 0.0), (0.0, 1.0, 0.0)))
        world_principal = SciPyRotation.from_quat(
            np.asarray(held, dtype=float)).as_rotvec()
        folded = SciPyRotation.from_rotvec(2.0 * (m_pos @ world_principal)).as_rotvec()
        old_emission = 0.5 * folded
        self.assertAlmostEqual(
            _signed_angle_deg(old_emission, (1, 0, 0)), -80.0, places=6)
        # The old formula lands exactly 180 deg from the production output.
        self.assertAlmostEqual(
            _angular_distance_deg(old_emission, production_post), 180.0, places=6)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None and SciPyRotation is not None,
    "LeRobot/scipy runtime unavailable",
)
class QuaternionSignInvarianceTests(unittest.TestCase):
    """Case 19 (review item J): q vs -q representation invariance.

    Held twists above 90 deg (pure 100 deg + compound (1,1,1) 100 deg) are
    driven with sign-variant quaternion histories (all-held-negated,
    negated latch, alternating frame-to-frame flips, exact toggle-boundary
    flip). The pose history is identical; only the q/-q representation
    varies. Observed on this host: every sign-variant run matches the
    all-positive-sign run BIT-FOR-BIT (tuples compare equal, max abs diff
    0.0), because relative-quaternion canonicalization makes the unwrap
    input sign-independent; the test pins that with assertEqual.
    """

    def test_case19_quaternion_sign_invariance_held_twist(self):
        patterns = {
            "all-held-negated": (1, -1, -1, -1, -1),
            "negated-latch": (-1, -1, -1, -1, -1),
            # Frame-to-frame flips while the flag is constant (1->2 pre
            # toggle, 3->4 post toggle) plus a flip across the boundary.
            "alternating": (1, 1, -1, 1, -1),
            # Identical pose; the sign flips exactly on the toggle frame.
            "toggle-boundary-flip": (1, 1, 1, -1, -1),
        }
        for axis, held_deg in (((1, 0, 0), 100.0), ((1, 1, 1), 100.0)):
            quat = _axis_quat(axis, held_deg)
            for direction in ("off-on", "on-off"):
                with self.subTest(axis=axis, held_deg=held_deg,
                                  direction=direction, pattern="baseline"):
                    baseline = [_targets(out) for out in _run(
                        _wired_mapper("Off"),
                        _held_twist_frames_signed(quat, direction=direction))]
                    gap = _angular_distance_deg(baseline[2][3:], baseline[3][3:])
                    self.assertLessEqual(gap, 1e-9)
                for name, signs in patterns.items():
                    with self.subTest(axis=axis, held_deg=held_deg,
                                      direction=direction, pattern=name):
                        variant = [_targets(out) for out in _run(
                            _wired_mapper("Off"),
                            _held_twist_frames_signed(
                                quat, direction=direction, signs=signs))]
                        pre, post = variant[2][3:], variant[3][3:]
                        # (a) toggle boundary stays continuous.
                        self.assertLessEqual(
                            _angular_distance_deg(pre, post), 1e-9)
                        # (b) sign-independent: bit-for-bit match of the
                        # all-positive-sign run (max abs diff 0.0 measured).
                        self.assertEqual(len(variant), len(baseline))
                        for tick, (got, want) in enumerate(
                                zip(variant, baseline)):
                            self.assertEqual(
                                got, want,
                                f"tick {tick} pattern {name}: not bit-exact")
                        self.assertLessEqual(
                            _angular_distance_deg(post, baseline[3][3:]),
                            1e-9)


@unittest.skipUnless(
    MapVRActionToRobotAction is not None and SciPyRotation is not None,
    "LeRobot/scipy runtime unavailable",
)
class NearPiBoundarySweepTests(unittest.TestCase):
    """Case 20 (review item K): near-pi held-twist boundary sweep.

    Held twists at 170/175/179/exactly-180 deg (plus negatives where the
    representation is unique, i.e. all but -180 which duplicates +180)
    around pure axes and compound (1,1,1), both toggle directions.
    Boundary gap must be <=1e-9 deg everywhere; the signed held angle is
    pinned where unique. At exactly 180 deg only continuity plus |angle|
    is asserted: the principal-axis sign is ambiguous and the production
    canonical tie-break picks it deterministically (no production change).

    Measured on this host (deg): pure-axis OFF->ON gaps exactly 0.0;
    pure-axis ON->OFF gaps 1.9e-14 (179 deg) .. 3.2e-14 (175 deg);
    compound gaps <=2.7e-13 (179 deg OFF->ON worst). Exactly-180 gaps
    are 0.0 (pure, both directions; compound ON->OFF) .. 2.6e-14
    (compound OFF->ON). Compound exactly-180 emits -180 (OFF->ON) /
    -90 (ON->OFF) where +180/+90 was requested: sign ambiguity, rotation
    identical (continuity gap ~0). Pure-axis exactly-180 preserves +180/+90.
    """

    def test_case20_near_pi_boundary_sweep(self):
        axes = ((1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 1))
        held_degs = (170.0, 175.0, 179.0, 180.0, -170.0, -175.0, -179.0)
        for axis in axes:
            for held_deg in held_degs:
                for direction in ("off-on", "on-off"):
                    with self.subTest(axis=axis, held_deg=held_deg,
                                      direction=direction):
                        quat = _axis_quat(axis, held_deg)
                        outs = [_targets(out) for out in _run(
                            _wired_mapper("Off"),
                            _held_twist_frames(quat, direction=direction))]
                        pre, post = outs[2][3:], outs[3][3:]
                        self.assertLessEqual(
                            _angular_distance_deg(pre, post), 1e-9)
                        start_scale = 1.0 if direction == "off-on" else 0.5
                        if abs(held_deg) < 180.0:
                            self.assertAlmostEqual(
                                _signed_angle_deg(pre, axis),
                                start_scale * held_deg, places=6)
                            self.assertAlmostEqual(
                                _signed_angle_deg(post, axis),
                                _signed_angle_deg(pre, axis), places=6)
                        else:
                            # Exactly 180: assert continuity (above) plus the
                            # unsigned magnitude; never the sign. Compound
                            # (1,1,1) deterministically yields -180/-90 here.
                            self.assertAlmostEqual(
                                abs(_signed_angle_deg(pre, axis)),
                                abs(start_scale * held_deg), places=6)
                            self.assertAlmostEqual(
                                abs(_signed_angle_deg(post, axis)),
                                abs(_signed_angle_deg(pre, axis)), places=6)


@unittest.skipUnless(
    unwrap_rotation_vector is not None and SciPyRotation is not None
    and np is not None,
    "teleop_math/scipy runtime unavailable",
)
class UnwrapRotationVectorDirectTests(unittest.TestCase):
    """Case 21: direct unwrap_rotation_vector unit coverage."""

    def test_case21_unwrap_rotation_vector_branches_and_invariance(self):
        two_pi = 2.0 * math.pi
        x_axis = np.array((1.0, 0.0, 0.0))

        with self.subTest(property="wound-neighbor-selection"):
            # A previously wound track (170 deg + one full turn) keeps its
            # branch instead of snapping back to the principal value.
            principal = math.radians(170.0) * x_axis
            previous = principal + two_pi * x_axis
            got = unwrap_rotation_vector(principal, previous)
            for got_v, want_v in zip(got, principal + two_pi * x_axis):
                self.assertAlmostEqual(got_v, want_v, places=12)

        with self.subTest(property="fold-continuation"):
            # A 350 deg previous track folds to a -10 deg principal rotvec;
            # unwrap must continue at ~350 deg (same rotation, near prev).
            previous = math.radians(350.0) * x_axis
            principal = np.asarray(SciPyRotation.from_rotvec(previous).as_rotvec())
            self.assertAlmostEqual(
                math.degrees(float(np.linalg.norm(principal))), 10.0, places=6)
            got = unwrap_rotation_vector(principal, previous)
            self.assertLessEqual(
                _angular_distance_deg(got, previous), 1e-9)
            for got_v, want_v in zip(got, previous):
                self.assertAlmostEqual(got_v, want_v, places=9)

        with self.subTest(property="exact-pi-tie-break-deterministic"):
            principal = math.pi * x_axis
            first = unwrap_rotation_vector(principal, np.zeros(3))
            second = unwrap_rotation_vector(principal, np.zeros(3))
            for got_v, want_v in zip(first, (math.pi, 0.0, 0.0)):
                self.assertAlmostEqual(got_v, want_v, places=15)
            for got_v, want_v in zip(second, first):
                self.assertEqual(got_v, want_v)
            # The central (k_star) candidate wins ties: -pi input with a
            # zero previous stays on its own -pi branch ...
            neg = unwrap_rotation_vector(-principal, np.zeros(3))
            for got_v, want_v in zip(neg, (-math.pi, 0.0, 0.0)):
                self.assertAlmostEqual(got_v, want_v, places=15)
            # ... which is the SAME rotation (measured 1.4e-14 deg here).
            self.assertLessEqual(_angular_distance_deg(first, neg), 1e-9)

        with self.subTest(property="negation-invariance-at-pi"):
            # +pi*a and -pi*a are the same rotation; from the same previous
            # the unwrap must emit the same rotation (measured 0.0 deg from
            # a +170 deg previous, 1.4e-14 deg from zero).
            for previous in (np.zeros(3), math.radians(170.0) * x_axis):
                pos = unwrap_rotation_vector(math.pi * x_axis, previous)
                neg = unwrap_rotation_vector(-math.pi * x_axis, previous)
                self.assertLessEqual(
                    _angular_distance_deg(pos, neg), 1e-9)

        with self.subTest(property="near-pi-neighbor-stays"):
            for held_deg, prev_deg in ((179.0, 170.0), (-179.0, -170.0)):
                principal = math.radians(held_deg) * x_axis
                previous = math.radians(prev_deg) * x_axis
                got = unwrap_rotation_vector(principal, previous)
                for got_v, want_v in zip(got, principal):
                    self.assertAlmostEqual(got_v, want_v, places=12)

        with self.subTest(property="zero-vector"):
            zero = np.zeros(3)
            got = unwrap_rotation_vector(zero, np.zeros(3))
            for got_v in got:
                self.assertEqual(got_v, 0.0)
            # Zero principal near a wound previous snaps to the nearest 2π
            # multiple along the previous direction (measured exact here).
            wound = unwrap_rotation_vector(zero, two_pi * x_axis)
            for got_v, want_v in zip(wound, two_pi * x_axis):
                self.assertAlmostEqual(got_v, want_v, places=12)
            # A small previous track rounds to k=0 (returns zero).
            small = unwrap_rotation_vector(zero, 0.5 * x_axis)
            for got_v in small:
                self.assertEqual(got_v, 0.0)

        with self.subTest(property="none-passthrough"):
            principal = math.radians(170.0) * x_axis
            got = unwrap_rotation_vector(principal, None)
            for got_v, want_v in zip(got, principal):
                self.assertEqual(got_v, want_v)


if __name__ == "__main__":
    unittest.main()
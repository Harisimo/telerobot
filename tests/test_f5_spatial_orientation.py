"""F5 permanent spatial-world orientation regression tests (no hardware).

Pins the single permanent orientation path in
``telerobot.controller.vr_processor``::

    q_w = q_cur (x) q_ref^-1          (world/spatial controller delta)
      -> M_pos remap (-w_z, -w_x, +w_y)
      -> conjugation rotvec(R_ee_ref^T @ Rodrigues(w_mapped) @ R_ee_ref)
      -> x effective_rotation_scale
      -> existing wrist-roll add + existing smoothing

Public surface under test (see ``vr_processor.py``):

* ``EEReferenceRotation`` holder (``.rotation``: latched 3x3 or None),
  wired once via constructor injection in ``build_vr_to_arm_processor``.
* ``MapVRActionToRobotAction.ee_reference_rotation()`` binding reader and
  the ``_quat_reference`` wire-quaternion latch attribute.
* ``EEReferenceAndDelta.publish_ee_reference()`` publisher (called after
  the base step latches, on every return path).

Every expectation below comes from the independent test-side oracle
(:func:`oracle_target_w`, scipy ``Rotation`` + raw numpy quaternion
algebra only). Production helpers are never used to generate expectations.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

pytest.importorskip("scipy", reason="F5 oracle needs scipy")
from scipy.spatial.transform import Rotation as SciPyRotation  # noqa: E402

import telerobot.controller.vr_processor as vr_processor_module  # noqa: E402
from telerobot.controller.vr_processor import (  # noqa: E402
    EEReferenceAndDelta,
    EEReferenceRotation,
    MapVRActionToRobotAction,
)


# ---------------------------------------------------------------------------
# Independent oracle (test-side math only).
# ---------------------------------------------------------------------------

# Physical position remap M_pos as a matrix: source (x, y, z) -> (-z, -x, +y).
M_POS = np.array(
    ((0.0, 0.0, -1.0), (-1.0, 0.0, 0.0), (0.0, 1.0, 0.0)), dtype=float
)


def _q_conjugate(quat):
    quat = np.asarray(quat, dtype=float)
    return np.array((-quat[0], -quat[1], -quat[2], quat[3]), dtype=float)


def _q_multiply(first, second):
    """Hamilton product for [x, y, z, w] quats; applies ``second`` first."""
    x1, y1, z1, w1 = (float(v) for v in first)
    x2, y2, z2, w2 = (float(v) for v in second)
    return np.array(
        (
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
            w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
        ),
        dtype=float,
    )


def oracle_target_w(q_ref, q_cur, r_ee_ref):
    """Independent expectation for the mapper bulk rotation (scale 1.0).

    R_world = R_cur @ R_ref.T; R_world_robot = B @ R_world @ B.T with
    B = M_pos; R_local = R_ee_ref.T @ R_world_robot @ R_ee_ref; the result
    is Rotation.from_matrix(R_local).as_rotvec(). Quaternion composition
    uses raw numpy algebra above, never production helpers.
    """
    r_cur = SciPyRotation.from_quat(np.asarray(q_cur, dtype=float)).as_matrix()
    r_ref = SciPyRotation.from_quat(np.asarray(q_ref, dtype=float)).as_matrix()
    r_world = r_cur @ r_ref.T
    r_world_robot = M_POS @ r_world @ M_POS.T
    r_ee = np.asarray(r_ee_ref, dtype=float)
    r_local = r_ee.T @ r_world_robot @ r_ee
    return SciPyRotation.from_matrix(r_local).as_rotvec()


def oracle_angle(a, b):
    """Angular distance (rad) between two rotation vectors, via scipy.

    Uses the skew-symmetric asin form (2*asin(|vee(S)|/2) with
    S = Ra @ Rb.T - Rb @ Ra.T), which stays accurate for near-identical
    rotations where the acos trace form degenerates to ~1e-8 noise.
    """
    r_a = SciPyRotation.from_rotvec(np.asarray(a, dtype=float)).as_matrix()
    r_b = SciPyRotation.from_rotvec(np.asarray(b, dtype=float)).as_matrix()
    skew = r_a @ r_b.T - r_b @ r_a.T
    vee = np.array(
        [
            skew[2, 1] - skew[1, 2],
            skew[0, 2] - skew[2, 0],
            skew[1, 0] - skew[0, 1],
        ]
    )
    return float(2.0 * math.asin(min(1.0, float(np.linalg.norm(vee)) / 2.0)))


# ---------------------------------------------------------------------------
# Production driver (production pipeline ordering).
# ---------------------------------------------------------------------------


def _make_mapper(holder):
    return MapVRActionToRobotAction(
        position_scale=1.0,
        rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing="Off",
        gripper_speed_scale=1.0,
        wrist_roll_speed_scale=1.0,
        ee_reference=holder,
    )


def _packet(*, pos, quat, enabled=True, joystick_x=0.0, trigger=0.5,
            precision=False):
    # None passes through so safety tests exercise the production guards.
    return {
        "enabled": bool(enabled),
        "pos": None if pos is None else [float(v) for v in pos],
        "rot": None if quat is None else [float(v) for v in quat],
        "joystickX": float(joystick_x),
        "trigger": None if trigger is None else float(trigger),
        "buttonA": False,
        "buttonB": False,
        "precision": bool(precision),
    }


def _targets(out):
    return tuple(
        out[key]
        for key in (
            "target_x", "target_y", "target_z",
            "target_wx", "target_wy", "target_wz",
        )
    )


def _engage(mapper, holder, r_ee_ref, q_ref, *, pos=(0.0, 0.0, 0.0),
            now=10.0, precision=False):
    """Latch frame; the EE reference publishes after the mapper runs."""
    with patch.object(vr_processor_module.time, "time", return_value=float(now)):
        latched = mapper.action(
            _packet(pos=pos, quat=q_ref, precision=precision)
        )
    holder.rotation = np.asarray(r_ee_ref, dtype=float)
    return latched


def _step(mapper, q_cur, *, pos=(0.0, 0.0, 0.0), now=10.1, **kwargs):
    with patch.object(vr_processor_module.time, "time", return_value=float(now)):
        return mapper.action(_packet(pos=pos, quat=q_cur, **kwargs))


# ---------------------------------------------------------------------------
# Shared constants.
# ---------------------------------------------------------------------------

IDENTITY_QUAT = (0.0, 0.0, 0.0, 1.0)

# F4 latch EE reference shared by every fixture case below: reconstructed
# from FK at latch sample 400 (see fixtures provenance comment).
R_F4 = np.array(
    (
        (-0.9253346864690055, -0.03688213282091439, 0.3773531850877759),
        (-0.02596834721777866, 0.9990853967493228, 0.03397079547236759),
        (-0.37826097202868486, 0.021635116843431973, -0.925446140388022),
    ),
    dtype=float,
)

Q_FIX_REF = (
    -0.07604258501527925, -0.057531392743711475,
    0.09188563819359749, 0.9911935702005528,
)


def _axis_quat(axis, degrees):
    axis = np.asarray(axis, dtype=float)
    axis = axis / float(np.linalg.norm(axis))
    return tuple(
        SciPyRotation.from_rotvec(axis * math.radians(degrees)).as_quat()
    )


# ---------------------------------------------------------------------------
# Synthetic basis matrix.
# ---------------------------------------------------------------------------

# Controller reference orientations: identity, yaw (about source +Y) +-30 /
# +-60, pitch (about source +X) +30, combined Ry(30) @ Rx(20) (scipy applies
# the right factor first, i.e. R_y @ R_x).
_SYNTHETIC_REFS = {
    "identity": IDENTITY_QUAT,
    "yaw+30": _axis_quat((0, 1, 0), 30.0),
    "yaw-30": _axis_quat((0, 1, 0), -30.0),
    "yaw+60": _axis_quat((0, 1, 0), 60.0),
    "yaw-60": _axis_quat((0, 1, 0), -60.0),
    "pitch+30": _axis_quat((1, 0, 0), 30.0),
    "Ry30_Rx20": tuple(
        (
            SciPyRotation.from_euler("Y", 30, degrees=True)
            * SciPyRotation.from_euler("X", 20, degrees=True)
        ).as_quat()
    ),
}

# Body-frame relative deltas: q_cur = q_ref (x) dq, +-5 / +-15 about X/Y/Z.
_SYNTHETIC_DELTAS = {
    f"d{axis_name}{angle:+d}": _axis_quat(axis, float(angle))
    for axis_name, axis in (("X", (1, 0, 0)), ("Y", (0, 1, 0)), ("Z", (0, 0, 1)))
    for angle in (+5, -5, +15, -15)
}


def test_synthetic_basis_matches_oracle():
    worst_ang = 0.0
    worst_comp = 0.0
    count = 0
    for ee_label, r_ee in (("identity", np.eye(3)), ("R_F4", R_F4)):
        for ref_label, q_ref in _SYNTHETIC_REFS.items():
            for delta_label, dq in _SYNTHETIC_DELTAS.items():
                # Scratch body-composition convention: q_cur = q_ref (x) dq,
                # i.e. scipy applies the right factor first.
                q_cur = tuple(
                    (
                        SciPyRotation.from_quat(np.asarray(q_ref, dtype=float))
                        * SciPyRotation.from_quat(np.asarray(dq, dtype=float))
                    ).as_quat()
                )
                holder = EEReferenceRotation()
                mapper = _make_mapper(holder)
                _engage(mapper, holder, r_ee, q_ref)
                got = _targets(_step(mapper, q_cur))[3:]
                expected = oracle_target_w(q_ref, q_cur, r_ee)
                worst_ang = max(worst_ang, oracle_angle(got, expected))
                worst_comp = max(
                    worst_comp,
                    max(abs(g - e) for g, e in zip(got, expected)),
                )
                count += 1
                assert oracle_angle(got, expected) < 1e-12, (
                    f"{ee_label}/{ref_label}/{delta_label}: "
                    f"got={got} expected={expected}"
                )
    assert count == 2 * 7 * 12
    assert worst_ang < 1e-12
    assert worst_comp < 1e-12


def test_physical_axis_mapping_pinned_under_identity_ee_reference():
    """Source +X -> robot -Y, +Y -> +Z, +Z -> -X (catches M_rot regression)."""
    five_deg = math.radians(5.0)
    cases = [
        ("X", (five_deg, 0.0, 0.0), (0.0, -five_deg, 0.0)),
        ("Y", (0.0, five_deg, 0.0), (0.0, 0.0, five_deg)),
        ("Z", (0.0, 0.0, five_deg), (-five_deg, 0.0, 0.0)),
    ]
    axis_index = {"X": 0, "Y": 1, "Z": 2}
    for axis_name, _world_ignored, pinned in cases:
        dq = _axis_quat(
            (1.0 if axis_name == "X" else 0.0,
             1.0 if axis_name == "Y" else 0.0,
             1.0 if axis_name == "Z" else 0.0),
            5.0,
        )
        holder = EEReferenceRotation()
        mapper = _make_mapper(holder)
        _engage(mapper, holder, np.eye(3), IDENTITY_QUAT)
        got = _targets(_step(mapper, dq))[3:]
        for component, pin in zip(got, pinned):
            assert component == pytest.approx(pin, abs=1e-9)
        # The pinned axis dominates; cross-axis leakage is numerical only.
        dominant = max(range(3), key=lambda i: abs(got[i]))
        assert dominant == axis_index[
            "Y" if axis_name == "X" else ("Z" if axis_name == "Y" else "X")
        ]
        assert max(abs(got[i]) for i in range(3) if i != dominant) < 1e-9


# ---------------------------------------------------------------------------
# Real fixtures (F4/T1 CASE A/B/C/D) with provenance.
# ---------------------------------------------------------------------------

# Provenance: F4 fixtures f4_fixtures.json CASE1_sweep_left (A),
# CASE2_sweep_right (B), CASE3_nod_nonidentity (C),
# CASE4_clutch_relatch_zero_delta (D); capture
# captures/quest_motion_20260928_141743 (W run); latch sample 400; physical
# W_pos session date 2026-09-28. Quaternion wire order [x, y, z, w].
_FIXTURES = {
    "A": {
        "sample_ids": (5587, 5588, 5589, 5590, 5591, 5592),
        "q_cur": (
            (0.17696473950958866, -0.5867287541150036, 0.06830932345071716, 0.7872526191729464),
            (0.1749732877482248, -0.5952761443253938, 0.07360742777052506, 0.7807769253433896),
            (0.17323099708958178, -0.6009664015044179, 0.07250421326437101, 0.776899958147183),
            (0.17132022138868436, -0.6061764631611414, 0.07281121438480764, 0.7732386464168686),
            (0.16922012134904266, -0.6111182120514975, 0.07495543488831607, 0.7695977937925105),
            (0.16771863181785604, -0.6142573002336718, 0.07885059971025005, 0.767033905753925),
        ),
    },
    "B": {
        "sample_ids": (1563, 1564, 1565, 1566, 1567, 1568),
        "q_cur": (
            (-0.18841320536597675, 0.60844362562546, 0.08256670548173739, 0.7664721505869314),
            (-0.18875198243689847, 0.6095906744481827, 0.08380118949752574, 0.7653425764915671),
            (-0.18940543533051077, 0.6107387070040567, 0.08454982585177617, 0.764182661268042),
            (-0.1907711772211949, 0.6115620328215371, 0.08453709705231982, 0.7631852443377002),
            (-0.1931546119805562, 0.6127686484710717, 0.0864400946839603, 0.7614026460110347),
            (-0.1931207509083213, 0.6129209014750829, 0.08901210449793823, 0.7609922400106494),
        ),
    },
    "C": {
        "sample_ids": (460, 461, 462, 463, 464, 465),
        "q_cur": (
            (0.11726756915354368, -0.05476412696802216, 0.08690070761495103, 0.987773999778426),
            (0.11992569745654214, -0.05565894155315908, 0.08582990263606231, 0.9874984238611361),
            (0.12667224676599975, -0.0557146380008159, 0.08575111620907205, 0.986659397705505),
            (0.1296171610349189, -0.05541096128384896, 0.08626717058838201, 0.9862489504245481),
            (0.13198152385888712, -0.05534461342464396, 0.08641602763544168, 0.9859260222209744),
            (0.13362064438996152, -0.05582375045887413, 0.08659413927209564, 0.9856625626050945),
        ),
    },
    "D": {
        "sample_ids": (400,),
        "q_cur": (
            (-0.07604258501527925, -0.057531392743711475, 0.09188563819359749, 0.9911935702005528),
        ),
    },
}


def test_real_fixtures_match_oracle():
    worst_ang = 0.0
    for label, case in _FIXTURES.items():
        holder = EEReferenceRotation()
        mapper = _make_mapper(holder)
        _engage(mapper, holder, R_F4, Q_FIX_REF)
        for sample_id, q_cur in zip(case["sample_ids"], case["q_cur"]):
            got = _targets(_step(mapper, q_cur))[3:]
            expected = oracle_target_w(Q_FIX_REF, q_cur, R_F4)
            gap = oracle_angle(got, expected)
            worst_ang = max(worst_ang, gap)
            assert gap < 1e-12, f"fixture {label} sample {sample_id}"
    assert worst_ang < 1e-12


def test_latch_frame_emits_zero_delta():
    holder = EEReferenceRotation()
    mapper = _make_mapper(holder)
    latched = _engage(mapper, holder, R_F4, Q_FIX_REF)
    assert max(abs(v) for v in _targets(latched)) < 1e-12
    # Clutch re-latch at the reference (CASE D) is a zero delta as well.
    relatch = _step(mapper, Q_FIX_REF)
    assert max(abs(v) for v in _targets(relatch)[3:]) < 1e-12


# ---------------------------------------------------------------------------
# Negative controls: retired OLD-P / OLD-L formulas must differ meaningfully.
# ---------------------------------------------------------------------------

# OLD-P (committed pre-F5 head mapping): absolute source rotvecs remapped by
# (-ry, -rx, -rz), delta taken against the latch frame.
M_P = np.array(
    ((0.0, -1.0, 0.0), (-1.0, 0.0, 0.0), (0.0, 0.0, -1.0)), dtype=float
)


def old_p_target_w(q_ref, q_cur):
    delta = SciPyRotation.from_quat(np.asarray(q_cur, dtype=float)).as_rotvec() - \
        SciPyRotation.from_quat(np.asarray(q_ref, dtype=float)).as_rotvec()
    return M_P @ delta


def old_l_target_w(q_ref, q_cur):
    """OLD-L_pos: M_pos remap of the reference-local delta q_ref^-1 (x) q_cur."""
    q_local = _q_multiply(_q_conjugate(q_ref), q_cur)
    w_local = SciPyRotation.from_quat(np.asarray(q_local, dtype=float)).as_rotvec()
    return M_POS @ w_local


def test_negative_controls_differ_meaningfully_on_sweeps():
    # Measured F4 separations on these frames: A: P-vs-W ~60deg, L-vs-W
    # ~124deg; B: P-vs-W ~80deg, L-vs-W ~155deg. Thresholds far below the
    # measured values still dwarf any numerical tolerance.
    for label in ("A", "B"):
        case = _FIXTURES[label]
        q_cur = case["q_cur"][0]
        w_correct = oracle_target_w(Q_FIX_REF, q_cur, R_F4)
        assert oracle_angle(w_correct, old_p_target_w(Q_FIX_REF, q_cur)) >= math.radians(30.0)
        assert oracle_angle(w_correct, old_l_target_w(Q_FIX_REF, q_cur)) >= math.radians(60.0)


# ---------------------------------------------------------------------------
# Preservation.
# ---------------------------------------------------------------------------


def test_translation_invariant_to_orientation_math():
    # Hand-computed: mapped = (-z, -x, y); p0=(0.01,-0.02,0.03) latches at
    # (-0.03,-0.01,-0.02); p1=(0.05,0.01,-0.04) maps to (0.04,-0.05,0.01).
    p0 = (0.01, -0.02, 0.03)
    p1 = (0.05, 0.01, -0.04)
    expected_xyz = (0.07, -0.04, 0.03)
    orientations = [
        IDENTITY_QUAT,
        _axis_quat((1, 0, 0), 30.0),
        _axis_quat((0, 1, 0), -45.0),
        _axis_quat((0, 0, 1), 15.0),
    ]
    for q_cur in orientations:
        holder = EEReferenceRotation()
        mapper = _make_mapper(holder)
        _engage(mapper, holder, R_F4, Q_FIX_REF, pos=p0)
        got = _targets(_step(mapper, q_cur, pos=p1))
        for got_v, exp_v in zip(got[:3], expected_xyz):
            assert got_v == pytest.approx(exp_v, abs=1e-12)


def test_precision_on_is_exactly_half_off():
    holder_off = EEReferenceRotation()
    holder_on = EEReferenceRotation()
    mapper_off = _make_mapper(holder_off)
    mapper_on = _make_mapper(holder_on)
    quats = [Q_FIX_REF] + [_FIXTURES["A"]["q_cur"][i] for i in range(4)]
    outs_off, outs_on = [], []
    for index, quat in enumerate(quats):
        if index == 0:
            outs_off.append(
                _engage(mapper_off, holder_off, R_F4, quat, now=20.0)
            )
            outs_on.append(
                _engage(
                    mapper_on, holder_on, R_F4, quat, now=20.0,
                    precision=True,
                )
            )
        else:
            outs_off.append(_step(mapper_off, quat, now=20.0 + 0.1 * index))
            outs_on.append(
                _step(mapper_on, quat, now=20.0 + 0.1 * index, precision=True)
            )
    for off, on in zip(outs_off[1:], outs_on[1:]):
        for off_v, on_v in zip(_targets(off), _targets(on)):
            assert on_v == 0.5 * off_v


def test_mid_grab_precision_toggle_is_continuous():
    holder = EEReferenceRotation()
    mapper = _make_mapper(holder)
    quats = [Q_FIX_REF] + list(_FIXTURES["A"]["q_cur"][:4])
    _engage(mapper, holder, R_F4, quats[0], now=30.0)
    before = _targets(_step(mapper, quats[2], now=30.1))
    toggled = _targets(_step(mapper, quats[2], now=30.2, precision=True))
    for before_v, toggled_v in zip(before, toggled):
        assert toggled_v == pytest.approx(before_v, abs=5e-13)


def test_wrist_roll_adds_to_wz_only():
    def run(joystick_x):
        holder = EEReferenceRotation()
        mapper = _make_mapper(holder)
        outs = []
        _engage(mapper, holder, R_F4, Q_FIX_REF, now=40.0)
        for frame in range(1, 3):
            with patch.object(
                vr_processor_module.time, "time",
                return_value=40.0 + 0.02 * frame,
            ):
                outs.append(
                    mapper.action(
                        _packet(
                            pos=(0.0, 0.0, 0.0),
                            quat=_axis_quat((1, 0, 0), 5.0),
                            joystick_x=joystick_x,
                        )
                    )
                )
        return [_targets(out) for out in outs]

    still = run(0.0)
    rolled = run(1.0)
    # Full stick at 0.7 rad/s over dt=0.02 s deposits exactly 0.014 rad/frame.
    assert rolled[0][5] - still[0][5] == pytest.approx(0.014, abs=1e-12)
    assert rolled[1][5] - rolled[0][5] == pytest.approx(0.014, abs=1e-12)
    assert rolled[1][5] - still[1][5] == pytest.approx(0.028, abs=1e-12)
    assert rolled[1][3] == still[1][3]
    assert rolled[1][4] == still[1][4]


def test_release_relatch_and_reset_emit_zero_delta():
    holder = EEReferenceRotation()
    mapper = _make_mapper(holder)
    _engage(mapper, holder, R_F4, Q_FIX_REF, now=50.0)
    _step(mapper, _FIXTURES["A"]["q_cur"][0], pos=(0.01, 0.0, 0.0), now=50.1)
    released = _step(mapper, Q_FIX_REF, enabled=False, now=50.2)
    assert _targets(released) == (0.0,) * 6
    assert mapper._pos_reference is None
    assert mapper._quat_reference is None
    relatched = _engage(
        mapper, holder, R_F4, Q_FIX_REF, pos=(0.05, 0.0, 0.0), now=50.3
    )
    assert max(abs(v) for v in _targets(relatched)) < 1e-12
    mapper.reset_input_state()
    assert mapper._pos_reference is None
    assert mapper._quat_reference is None
    holder.rotation = None
    assert mapper.ee_reference_rotation() is None


def test_unwired_mapper_holds_orientation():
    mapper = MapVRActionToRobotAction(motion_smoothing="Off", ee_reference=None)
    with patch.object(vr_processor_module.time, "time", return_value=60.0):
        mapper.action(_packet(pos=(0.0, 0.0, 0.0), quat=Q_FIX_REF))
    with patch.object(vr_processor_module.time, "time", return_value=60.1):
        out = mapper.action(
            _packet(
                pos=(0.01, 0.0, 0.0), quat=_FIXTURES["A"]["q_cur"][0]
            )
        )
    assert (out["target_wx"], out["target_wy"], out["target_wz"]) == (0.0, 0.0, 0.0)
    # Translation still flows while unwired: orientation hold is isolated.
    # pos (0.01,0,0) maps to (-0,-0.01,0) == (0,-0.01,0).
    assert out["target_x"] == 0.0
    assert out["target_y"] == pytest.approx(-0.01)
    assert out["target_z"] == 0.0


def test_ee_reference_publish_contract():
    step = EEReferenceAndDelta(
        kinematics=_IdleKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        motor_names=["shoulder_pan"],
        natural_wrist_arc=False,
        ee_reference=EEReferenceRotation(),
    )
    pose = np.eye(4)
    pose[:3, :3] = R_F4
    step.reference_ee_pose = pose
    step.publish_ee_reference()
    np.testing.assert_array_equal(step.ee_reference.rotation, R_F4)
    step.reference_ee_pose = None
    step.publish_ee_reference()
    assert step.ee_reference.rotation is None
    step.reference_ee_pose = np.full((4, 4), np.nan)
    step.publish_ee_reference()
    assert step.ee_reference.rotation is None


class _IdleKinematics:
    class robot:
        pass

    def forward_kinematics(self, _q):
        return np.eye(4)


class _ArcKinematics:
    """Fake FK/IK recording commanded targets (b64 e2e pattern)."""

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


def _build_arc_pipeline(natural):
    from telerobot.controller.vr_processor import build_vr_to_arm_processor

    kinematics = _ArcKinematics()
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
    return kinematics, pipeline


def test_standard_vs_natural_arc_orientation_target_parity():
    observation = {"shoulder_pan.pos": 0.0, "gripper.pos": 50.0}
    on_kin, on_pipe = _build_arc_pipeline(True)
    off_kin, off_pipe = _build_arc_pipeline(False)
    frames = [
        _packet(pos=(0.1, 0.2, 0.3), quat=IDENTITY_QUAT),
        _packet(pos=(0.1, 0.2, 0.3), quat=_axis_quat((1, 0, 0), 10.0)),
        _packet(pos=(0.1, 0.2, 0.3), quat=_axis_quat((0, 1, 0), 10.0)),
    ]
    for packet in frames:
        on_pipe((dict(packet), dict(observation)))
        off_pipe((dict(packet), dict(observation)))
    assert len(on_kin.seen_targets) == 3
    assert len(off_kin.seen_targets) == 3
    for on_target, off_target in zip(on_kin.seen_targets, off_kin.seen_targets):
        np.testing.assert_allclose(
            on_target[:3, :3], off_target[:3, :3], atol=0.0, rtol=0.0
        )
    # The arc path is live (not vacuously equal): a rotation frame swings
    # the pivot-centered position target while the fixed-TCP path holds it.
    assert float(
        np.linalg.norm(
            on_kin.seen_targets[1][:3, 3] - off_kin.seen_targets[1][:3, 3]
        )
    ) > 1e-6
    np.testing.assert_allclose(
        off_kin.seen_targets[1][:3, 3], (0.14, 0.0, 0.0), atol=1e-9
    )


def test_controller_input_safety_unaffected():
    holder = EEReferenceRotation()
    mapper = _make_mapper(holder)
    with pytest.raises(ValueError):
        mapper.action(_packet(pos=None, quat=IDENTITY_QUAT))
    with pytest.raises(ValueError):
        mapper.action(_packet(pos=(0.0, 0.0, 0.0), quat=None))
    with patch.object(vr_processor_module.time, "time", return_value=70.0):
        neutral = mapper.action(
            _packet(pos=(0.0, 0.0, 0.0), quat=IDENTITY_QUAT, trigger=None)
        )
    assert neutral["gripper_vel"] == 0.0
    # A missing precision flag means OFF.
    implicit = _packet(pos=(0.0, 0.0, 0.0), quat=IDENTITY_QUAT)
    del implicit["precision"]
    with patch.object(vr_processor_module.time, "time", return_value=70.1):
        out_implicit = MapVRActionToRobotAction(
            motion_smoothing="Off", ee_reference=EEReferenceRotation()
        ).action(implicit)
    assert out_implicit["target_wx"] == 0.0

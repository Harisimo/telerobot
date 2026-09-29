#!/usr/bin/env python3
"""Hardwareless teleop simulation / capture-replay developer tool (F5.1-A1).

Drives the REAL production control math - never a second implementation - for
synthetic scenarios and real capture replay. No physics, no rendering, no
servo dynamics, no collision: it validates kinematics/mapping/replay logic
only. Physical hardware remains final acceptance.

Production classes used (all imported, never reimplemented):

* ``MapVRActionToRobotAction`` - latch/action semantics + spatial-world
  orientation mapping (mapping-only mode and inside the IK pipeline).
* ``EEReferenceRotation`` - shared latched EE reference holder. Mapping-only
  mode publishes the scenario ``R_ee_ref`` exactly like the production EE
  stage does after it latches; IK mode wires it via the real pipeline.
* ``EEReferenceAndDelta`` - production EE reference stage (IK mode, driven
  via ``build_vr_to_arm_processor``, not imported directly).
* ``SORobotKinematics`` / ``build_kinematics`` - production placo FK/IK
  (IK mode only; mapping-only mode never imports them).
* ``build_vr_to_arm_processor`` - the full production pipeline
  (mapper -> EE reference/arc -> safety clamp -> gripper -> IK) for IK mode.

Latch semantics come from the production mapper itself: latch on the
``enabled`` rising edge (first enabled frame / after release), release
clears, re-engage re-latches with a zero delta on the latch frame.

Determinism: every run drives the mapper with a synthetic fixed clock
(``t0`` + ``i * dt`` with ``dt = 1/60`` s, patched over ``time.time``), so
wrist-roll accumulation and the OneEuro smoother see identical timestamps on
every run. ``--smoothing Off`` is exactly repeatable; ``Balanced`` is
deterministic under the fixed clock but matches live wall-clock runs only
approximately (documented replay-time approximation, same for replay).

Repo conventions followed: ``src`` is prepended to ``sys.path`` (as in
``tests/``), ``argparse`` CLI, research-script style pipeline driving
(``pipeline((packet, observation))``, ``ee_observer`` for the safety stage).

Usage (run from the repo root, WSL venv for IK)::

    PYTHONPATH=src <wsl-venv-python> \\
        scripts/dev/teleop_sim.py --scenario pure-translation
    PYTHONPATH=src <wsl-venv-python> \\
        scripts/dev/teleop_sim.py replay --capture captures/<name> [--trace <path>]

``<wsl-venv-python>`` is the WSL venv python with the full stack
(e.g. ``~/telerobot-venv-0.6/bin/python``); substitute your own machine path.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = str(PROJECT_ROOT / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

try:
    from scipy.spatial.transform import Rotation as SciPyRotation
except ImportError:  # pragma: no cover - environment error path
    SciPyRotation = None  # type: ignore[assignment]

WSL_VENV_HINT = (
    "WSL venv with lerobot 0.6.1 + placo + scipy: "
    "PYTHONPATH=src <wsl-venv-python> "
    "scripts/dev/teleop_sim.py --help"
)

# ---------------------------------------------------------------------------
# Production imports (real classes only; clear error paths, never silent skip)
# ---------------------------------------------------------------------------

_PROD = {}


def _require_scipy():
    if SciPyRotation is None:
        raise SystemExit(
            "ERROR: scipy is required to build synthetic orientations. " + WSL_VENV_HINT
        )


def require_mapper():
    """Import the real production mapper stages (needs lerobot + scipy)."""
    if "mapper" in _PROD:
        return _PROD["mapper"]
    _require_scipy()
    try:
        from telerobot.controller import vr_processor as vr_module
        from telerobot.controller.vr_processor import (
            EEReferenceRotation,
            MapVRActionToRobotAction,
        )
    except ImportError as exc:
        raise SystemExit(
            "ERROR: cannot import the production control math "
            f"(telerobot.controller.vr_processor): {exc}\n"
            "This tool drives the REAL mapper, so it must run where lerobot "
            "is installed:\n  " + WSL_VENV_HINT
        )
    _PROD["mapper"] = (vr_module, EEReferenceRotation, MapVRActionToRobotAction)
    return _PROD["mapper"]


def require_ik_stack():
    """Import the real production IK stack (needs placo via lerobot)."""
    require_mapper()
    if "ik" in _PROD:
        return _PROD["ik"]
    try:
        from telerobot.controller.kinematics import SORobotKinematics, build_kinematics
        from telerobot.controller.vr_processor import build_vr_to_arm_processor
    except ImportError as exc:
        raise SystemExit(
            "ERROR: --with-ik needs the production IK stack (placo through "
            f"lerobot), which is not importable here: {exc}\n"
            "Re-run inside the WSL venv (mapping-only mode works without "
            "placo):\n  " + WSL_VENV_HINT
        )
    _PROD["ik"] = (SORobotKinematics, build_kinematics,
                   build_vr_to_arm_processor)
    return _PROD["ik"]


def require_teleop_math():
    try:
        from telerobot.controller import teleop_math as tm
    except ImportError as exc:
        raise SystemExit(
            "ERROR: cannot import production teleop_math: "
            f"{exc}\n  " + WSL_VENV_HINT
        )
    return tm


# ---------------------------------------------------------------------------
# Shared constants (values copied from tests/test_f5_spatial_orientation.py
# so the tool and the tests agree; provenance below carries no personal paths)
# ---------------------------------------------------------------------------

IDENTITY_QUAT = (0.0, 0.0, 0.0, 1.0)

# F4 latch EE reference: reconstructed from FK at latch sample 400 of capture
# quest_motion_20260928_141743 (W run, physical session date 2026-09-28).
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

FIXTURES = {
    "A": {
        "provenance": {
            "capture": "quest_motion_20260928_141743",
            "session_date": "2026-09-28",
            "case": "CASE1_sweep_left",
            "sample_ids": (5587, 5588, 5589, 5590, 5591, 5592),
        },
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
        "provenance": {
            "capture": "quest_motion_20260928_141743",
            "session_date": "2026-09-28",
            "case": "CASE2_sweep_right",
            "sample_ids": (1563, 1564, 1565, 1566, 1567, 1568),
        },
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
        "provenance": {
            "capture": "quest_motion_20260928_141743",
            "session_date": "2026-09-28",
            "case": "CASE3_nod_nonidentity",
            "sample_ids": (460, 461, 462, 463, 464, 465),
        },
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
        "provenance": {
            "capture": "quest_motion_20260928_141743",
            "session_date": "2026-09-28",
            "case": "CASE4_clutch_relatch_zero_delta",
            "sample_ids": (400,),
        },
        "q_cur": (
            (-0.07604258501527925, -0.057531392743711475, 0.09188563819359749, 0.9911935702005528),
        ),
    },
}

EE_REFS = {"F4": R_F4, "identity": np.eye(3)}

# Deterministic synthetic clock: fixed 60 Hz cadence, t0 arbitrary but fixed.
T0 = 1_700_000_000.0
DT = 1.0 / 60.0

# IK-mode fixed synthetic seed (degrees, 6 joints incl. gripper): the
# repo-research "forward" config, a known-good reachable pose.
IK_SEED_DEG = [0.0, math.degrees(-0.45), math.degrees(0.80),
               math.degrees(-0.35), 0.0, 0.0]
MOTORS_6 = ("shoulder_pan", "shoulder_lift", "elbow_flex",
            "wrist_flex", "wrist_roll", "gripper")

# IK-mode Cartesian config mirrors the W capture metadata
# (captures/quest_motion_20260928_141743/metadata.json, arms.right).
IK_STEP_SIZES = {"x": 0.8, "y": 0.8, "z": 0.8}
IK_BOUNDS = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
IK_MAX_STEP_M = 0.0125
IK_GRIPPER_SPEED = 10.0
# Documented default arm type for build_kinematics (scenario IK mode, and
# replay IK when the capture metadata carries no arms.<name>.type).
DEFAULT_ARM_TYPE = "so100"

SCENARIO_NAMES = (
    "pure-translation", "basis-rotations", "nod", "yaw", "roll",
    "sweep-left", "sweep-right", "relatch", "precision", "fixtures",
    "stale-input",
)


# ---------------------------------------------------------------------------
# Small math helpers (scenario generation + reporting only; control math
# always goes through the production classes / production teleop_math)
# ---------------------------------------------------------------------------

def _axis_quat(axis, degrees):
    axis = np.asarray(axis, dtype=float)
    axis = axis / float(np.linalg.norm(axis))
    return tuple(SciPyRotation.from_rotvec(axis * math.radians(degrees)).as_quat())


def _compose(first, second):
    """Body-frame composition q = first (x) second (scipy applies right first)."""
    return tuple(
        (SciPyRotation.from_quat(np.asarray(first, dtype=float))
         * SciPyRotation.from_quat(np.asarray(second, dtype=float))).as_quat()
    )


def _quat_to_matrix(quat):
    return SciPyRotation.from_quat(np.asarray(quat, dtype=float)).as_matrix()


def _rotvec_to_matrix(rotvec):
    return SciPyRotation.from_rotvec(np.asarray(rotvec, dtype=float)).as_matrix()


def _matrix_to_rotvec(matrix):
    return SciPyRotation.from_matrix(np.asarray(matrix, dtype=float)).as_rotvec()


def _angular_diff_rad(a, b):
    """Angle (rad) between two rotation vectors via the skew-asin form."""
    ra = SciPyRotation.from_rotvec(np.asarray(a, dtype=float)).as_matrix()
    rb = SciPyRotation.from_rotvec(np.asarray(b, dtype=float)).as_matrix()
    skew = ra @ rb.T - rb @ ra.T
    vee = np.array([skew[2, 1] - skew[1, 2],
                    skew[0, 2] - skew[2, 0],
                    skew[1, 0] - skew[0, 1]])
    return float(2.0 * math.asin(min(1.0, float(np.linalg.norm(vee)) / 2.0)))


def _quantiles(values):
    v = np.asarray(sorted(values), dtype=float)
    if v.size == 0:
        return {"n": 0}
    return {"n": int(v.size), "median": float(np.median(v)),
            "p90": float(v[min(v.size - 1, int(math.ceil(0.9 * v.size)) - 1)]),
            "max": float(v[-1]), "min": float(v[0])}


SYNTHETIC_REFS = {
    "identity": IDENTITY_QUAT,
    "yaw+30": _axis_quat((0, 1, 0), 30.0) if SciPyRotation else None,
    "yaw-30": _axis_quat((0, 1, 0), -30.0) if SciPyRotation else None,
    "yaw+60": _axis_quat((0, 1, 0), 60.0) if SciPyRotation else None,
    "yaw-60": _axis_quat((0, 1, 0), -60.0) if SciPyRotation else None,
    "pitch+30": _axis_quat((1, 0, 0), 30.0) if SciPyRotation else None,
}


def _synthetic_refs():
    refs = dict(SYNTHETIC_REFS)
    refs["Ry30_Rx20"] = tuple(
        (SciPyRotation.from_euler("Y", 30, degrees=True)
         * SciPyRotation.from_euler("X", 20, degrees=True)).as_quat()
    )
    return refs


def _synthetic_deltas():
    return {
        f"d{axis_name}{angle:+d}": _axis_quat(axis, float(angle))
        for axis_name, axis in (("X", (1, 0, 0)), ("Y", (0, 1, 0)), ("Z", (0, 0, 1)))
        for angle in (+5, -5, +15, -15)
    }


# ---------------------------------------------------------------------------
# Scenario definitions: engagements of (q_ref, ee_ref_label, frames).
# Frame = dict(pos, quat, enabled, precision, joystickX, trigger).
# ---------------------------------------------------------------------------

def _frame(pos, quat, enabled=True, precision=False, joystickX=0.0, trigger=0.5,
           stale=False):
    return {"pos": [float(v) for v in pos],
            "quat": [float(v) for v in quat],
            "enabled": bool(enabled), "precision": bool(precision),
            "joystickX": float(joystickX), "trigger": float(trigger),
            "stale": bool(stale)}


def build_scenario(name, incidental_deg=5.0):
    """Return a list of engagements: {label, q_ref, ee_ref, frames}."""
    _require_scipy()
    P = (0.02, -0.01, 0.03)
    engagements = []
    if name == "pure-translation":
        # Fixed identity quaternion: orientation delta must stay exactly zero.
        for axis, moves in (("X", [(0.02, 0, 0), (0.05, 0, 0)]),
                            ("Y", [(0, 0.03, 0), (0, -0.04, 0)]),
                            ("Z", [(0, 0, 0.04), (0, 0, -0.02)])):
            frames = [_frame((0, 0, 0), IDENTITY_QUAT)]
            frames += [_frame(m, IDENTITY_QUAT) for m in moves]
            engagements.append({"label": f"translate-{axis}", "q_ref": IDENTITY_QUAT,
                                "ee_ref": "F4", "frames": frames})
    elif name == "basis-rotations":
        # Full F5 synthetic basis: every non-identity reference x every
        # body-frame delta, under both the F4 and identity EE references.
        for ee_label in ("F4", "identity"):
            for ref_label, q_ref in _synthetic_refs().items():
                frames = [_frame(P, q_ref)]
                for dq in _synthetic_deltas().values():
                    frames.append(_frame(P, _compose(q_ref, dq)))
                engagements.append({"label": f"basis/{ee_label}/{ref_label}",
                                    "q_ref": q_ref, "ee_ref": ee_label,
                                    "frames": frames})
    elif name == "nod":
        # Pitch about controller X at a neutral and a yawed reference.
        for ref_label, q_ref in (("neutral", IDENTITY_QUAT),
                                 ("yawed", _axis_quat((0, 1, 0), 30.0))):
            frames = [_frame(P, q_ref)]
            for deg in (5, 10, 15, 10, 5, 0, -10):
                frames.append(_frame(P, _compose(q_ref, _axis_quat((1, 0, 0), deg))))
            engagements.append({"label": f"nod/{ref_label}", "q_ref": q_ref,
                                "ee_ref": "F4", "frames": frames})
    elif name == "yaw":
        q_ref = IDENTITY_QUAT
        frames = [_frame(P, q_ref)]
        for deg in (5, 10, 15, 10, 5, 0, -5, -10, -15, -10, -5, 0):
            frames.append(_frame(P, _compose(q_ref, _axis_quat((0, 1, 0), deg))))
        engagements.append({"label": "yaw/left-right", "q_ref": q_ref,
                            "ee_ref": "F4", "frames": frames})
    elif name == "roll":
        q_ref = IDENTITY_QUAT
        frames = [_frame(P, q_ref)]
        for deg in (5, 10, 15, 20, 15, 10, 5, 0):
            frames.append(_frame(P, _compose(q_ref, _axis_quat((0, 0, 1), deg))))
        engagements.append({"label": "roll-like", "q_ref": q_ref,
                            "ee_ref": "F4", "frames": frames})
    elif name in ("sweep-left", "sweep-right"):
        # Elbow-centered synthetic sweep: lateral arc + main yaw ramp with a
        # configurable incidental roll ramp (--incidental-deg). The geometry
        # is illustrative; the real W sweep cases live in `fixtures`.
        sign = +1.0 if name == "sweep-left" else -1.0
        q_ref = IDENTITY_QUAT
        frames = []
        n = 12
        for i in range(n):
            s = i / (n - 1)
            pos = (sign * (0.06 - 0.12 * s), -0.01 + 0.02 * s,
                   0.03 + 0.015 * math.sin(math.pi * s))
            yaw = _axis_quat((0, 1, 0), sign * 30.0 * s)
            inc = _axis_quat((0, 0, 1), float(incidental_deg) * s)
            frames.append(_frame(pos, _compose(q_ref, _compose(yaw, inc))))
        engagements.append({"label": f"{name}/inc={float(incidental_deg):.1f}deg",
                            "q_ref": None, "ee_ref": "F4", "frames": frames})
    elif name == "relatch":
        # Clutch sequence: engage -> move -> release (controller moves while
        # released) -> re-engage (zero delta at latch) -> move.
        q_a = IDENTITY_QUAT
        q_b = _axis_quat((0, 1, 0), 20.0)
        q_elsewhere = _axis_quat((1, 0, 0), -35.0)
        frames = [
            _frame((0, 0, 0), q_a),
            _frame((0.03, 0, 0), _compose(q_a, _axis_quat((0, 0, 1), 8.0))),
            _frame((0.05, 0.01, 0), q_b),
            _frame((0.09, 0.05, -0.02), q_elsewhere, enabled=False),
            _frame((0.10, 0.06, -0.02), q_elsewhere, enabled=False),
            _frame((0.10, 0.06, -0.02), q_elsewhere),  # relatch: zero delta
            _frame((0.12, 0.06, -0.02), _compose(q_elsewhere,
                                                 _axis_quat((0, 1, 0), 6.0))),
        ]
        engagements.append({"label": "clutch/relatch", "q_ref": None,
                            "ee_ref": "F4", "frames": frames})
    elif name == "precision":
        # Same motion twice: precision OFF then ON. Axis unchanged, magnitude
        # scales by exactly 0.5 (production PRECISION_MULTIPLIER).
        dq = _axis_quat((0, 0, 1), 10.0)
        q_ref = Q_FIX_REF
        for pun, tag in ((False, "off"), (True, "on")):
            frames = [_frame(P, q_ref, precision=pun)]
            for q_cur in (_compose(q_ref, dq),
                          _compose(q_ref, _axis_quat((1, 0, 0), 6.0))):
                frames.append(_frame((P[0] + 0.02, P[1], P[2]), q_cur,
                                     precision=pun))
            engagements.append({"label": f"precision/{tag}", "q_ref": q_ref,
                                "ee_ref": "F4", "frames": frames})
    elif name == "fixtures":
        # Real physically-accepted W capture cases (quaternion wire order
        # [x, y, z, w]); pos holds still so the orientation path is isolated.
        for tag in ("A", "B", "C"):
            case = FIXTURES[tag]
            frames = [_frame(P, Q_FIX_REF)]
            frames += [_frame(P, q) for q in case["q_cur"]]
            engagements.append({"label": f"fixture-{tag}/{case['provenance']['case']}",
                                "q_ref": Q_FIX_REF, "ee_ref": "F4",
                                "frames": frames,
                                "provenance": case["provenance"]})
        engagements.append({"label": "fixture-D/clutch_relatch_zero_delta",
                            "q_ref": Q_FIX_REF, "ee_ref": "F4",
                            "frames": [_frame(P, Q_FIX_REF)],
                            "provenance": FIXTURES["D"]["provenance"]})
    elif name == "stale-input":
        # F6 control-loop freshness gate: a fresh nonzero roll/gripper
        # command, then repeated re-consumes of the SAME retained frame
        # routed through the production
        # ``sanitize_stale_controller_observation`` helper (exactly like
        # cli.py gates on ``input_metadata["fresh"] is False``), then a
        # fresh recovery frame. Stale frames carry the identical command
        # values -- that is the point: the loop re-consumes the retained
        # frame -- and only the ``stale`` flag routes them through the
        # sanitizer. Two fresh frames open the engagement (latch + one
        # nonzero increment step) so the console shows fresh increments
        # vs zero stale increments. This models the control-loop gate,
        # NOT a network: no drops, duplication, delay, or timeout model.
        q_ref = IDENTITY_QUAT
        frames = [
            _frame(P, q_ref, joystickX=0.8, trigger=1.0),
            _frame(P, q_ref, joystickX=0.8, trigger=1.0),
        ]
        frames += [_frame(P, q_ref, joystickX=0.8, trigger=1.0, stale=True)
                   for _ in range(6)]
        frames.append(_frame((P[0] + 0.02, P[1], P[2]), q_ref,
                             joystickX=0.0, trigger=0.5))
        engagements.append({"label": "stale-input/hold-then-recover",
                            "q_ref": q_ref, "ee_ref": "F4", "frames": frames,
                            "freshness_gate": True})
    else:
        raise SystemExit(f"ERROR: unknown scenario {name!r}. "
                         f"Choose from: {', '.join(SCENARIO_NAMES)}")
    return engagements


# ---------------------------------------------------------------------------
# Mapping-only runner (works without placo)
# ---------------------------------------------------------------------------

class SyntheticClock:
    def __init__(self, t0=T0, dt=DT):
        self.t = float(t0)
        self.dt = float(dt)

    def now(self):
        return self.t

    def tick(self):
        self.t += self.dt


def _packet_from_frame(frame):
    # The ``stale`` flag is routing metadata for the freshness gate below,
    # never a wire field: the packet carries the raw retained command.
    return {"enabled": frame["enabled"],
            "pos": list(frame["pos"]), "rot": list(frame["quat"]),
            "joystickX": frame["joystickX"], "trigger": frame["trigger"],
            "buttonA": False, "buttonB": False,
            "precision": frame["precision"]}


def _apply_freshness_gate(vr_module, packet):
    """Route a retained-frame re-consume through the production sanitizer.

    This is the SAME helper cli.py applies when ``input_metadata["fresh"]
    is False`` (``sanitize_stale_controller_observation``), fed with a
    two-sided retained frame. Fresh frames pass through untouched.
    """
    sanitize = getattr(vr_module, "sanitize_stale_controller_observation", None)
    if sanitize is None:
        raise SystemExit(
            "ERROR: the production stale-input helper "
            "(sanitize_stale_controller_observation) is not importable. "
            + WSL_VENV_HINT
        )
    retained = {"sequence": 7, "action": "none",
                "left": dict(packet), "right": dict(packet)}
    return dict(sanitize(retained)["right"])


def run_mapping(engagements, smoothing="Off"):
    """Drive the REAL production mapper; returns per-engagement frame rows."""
    vr_module, EEReferenceRotation, MapVRActionToRobotAction = require_mapper()
    tm = require_teleop_math()
    clock = SyntheticClock()
    results = []
    with patch.object(vr_module.time, "time", clock.now):
        for eng in engagements:
            holder = EEReferenceRotation()
            mapper = MapVRActionToRobotAction(
                position_scale=1.0, rotation_scale=1.0,
                gripper_trigger_mode="Press Trigger to Open",
                motion_smoothing=smoothing, gripper_speed_scale=1.0,
                wrist_roll_speed_scale=1.0, ee_reference=holder)
            rows = []
            prev_enabled = False
            for i, frame in enumerate(eng["frames"]):
                clock.tick()
                pkt = _packet_from_frame(frame)
                stale = bool(frame.get("stale", False))
                if stale:
                    pkt = _apply_freshness_gate(vr_module, pkt)
                out = mapper.action(pkt)
                latched = bool(frame["enabled"] and not prev_enabled)
                if frame["enabled"]:
                    if latched:
                        # Production EE stage publishes its freshly latched
                        # reference AFTER the base step runs; mirror that
                        # ordering here (latch frame delta is zero anyway).
                        holder.rotation = np.asarray(
                            EE_REFS[eng["ee_ref"]], dtype=float)
                    w_world = tm.quaternion_to_rotation_vector(
                        tm.quaternion_multiply(
                            tuple(float(v) for v in frame["quat"]),
                            tm.quaternion_conjugate(mapper._quat_reference)
                            if mapper._quat_reference is not None else
                            (0.0, 0.0, 0.0, 1.0)))
                    w_world = [float(v) for v in np.asarray(w_world, dtype=float)]
                else:
                    # Production publishes None while released; mirror it.
                    holder.rotation = None
                    w_world = [0.0, 0.0, 0.0]
                rows.append({
                    "frame": i, "t": clock.t, "enabled": frame["enabled"],
                    "latched": latched,
                    **({"stale": stale} if eng.get("freshness_gate") else {}),
                    "controller_delta_world": w_world,
                    "target_x": float(out["target_x"]),
                    "target_y": float(out["target_y"]),
                    "target_z": float(out["target_z"]),
                    "target_wx": float(out["target_wx"]),
                    "target_wy": float(out["target_wy"]),
                    "target_wz": float(out["target_wz"]),
                    "gripper_vel": float(out["gripper_vel"]),
                })
                prev_enabled = bool(frame["enabled"])
            results.append({"label": eng["label"], "ee_ref": eng["ee_ref"],
                            "frames": rows,
                            **({"provenance": eng["provenance"]}
                               if "provenance" in eng else {}),
                            **({"freshness_gate": True}
                               if eng.get("freshness_gate") else {})})
    return results


# ---------------------------------------------------------------------------
# IK-mode runner (full production pipeline; needs placo + lerobot)
# ---------------------------------------------------------------------------

def run_ik(engagements, smoothing="Off"):
    """Drive the REAL production pipeline; open-loop, one QP step per frame."""
    _, build_kinematics, build_vr_to_arm_processor = require_ik_stack()
    vr_module, _, _ = require_mapper()
    clock = SyntheticClock()
    try:
        kinematics = build_kinematics(DEFAULT_ARM_TYPE, list(MOTORS_6))
    except Exception as exc:
        raise SystemExit(
            "ERROR: --with-ik cannot build the production kinematics "
            f"(SORobotKinematics needs placo through lerobot): {exc}\n"
            "Re-run inside the WSL venv (mapping-only mode works without "
            "placo):\n  " + WSL_VENV_HINT
        ) from exc
    seen = {}

    def observer(phase, action):
        seen[phase] = {k: float(v) for k, v in dict(action).items()
                       if isinstance(k, str) and k.startswith("ee.")}

    pipeline = build_vr_to_arm_processor(
        motor_names=list(MOTORS_6), kinematics_solver=kinematics,
        end_effector_step_sizes=dict(IK_STEP_SIZES),
        end_effector_bounds={"min": list(IK_BOUNDS["min"]),
                             "max": list(IK_BOUNDS["max"])},
        max_ee_step_m=IK_MAX_STEP_M, gripper_speed_factor=IK_GRIPPER_SPEED,
        position_scale=1.0, rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing=smoothing, ee_observer=observer)
    ee_stage = pipeline.steps[1]
    out_engs = []
    with patch.object(vr_module.time, "time", clock.now):
        for eng in engagements:
            seed = {m + ".pos": IK_SEED_DEG[j] for j, m in enumerate(MOTORS_6)}
            rows = []
            for i, frame in enumerate(eng["frames"]):
                clock.tick()
                seen.clear()
                pkt = _packet_from_frame(frame)
                if frame.get("stale", False):
                    pkt = _apply_freshness_gate(vr_module, pkt)
                out = pipeline((pkt, dict(seed)))
                q_sol = [float(out.get(m + ".pos", seed[m + ".pos"]))
                         for m in MOTORS_6]
                ref = getattr(ee_stage, "reference_ee_pose", None)
                des_pos = des_rot = None
                ee_clamped = ee_clamp_m = None
                if "before" in seen and "after" in seen:
                    before = np.array([seen["before"][k]
                                       for k in ("ee.x", "ee.y", "ee.z")])
                    after = np.array([seen["after"][k]
                                      for k in ("ee.x", "ee.y", "ee.z")])
                    ee_clamp_m = float(np.linalg.norm(after - before))
                    ee_clamped = bool(ee_clamp_m > 1e-9)
                    if ref is not None:
                        # Production EEReferenceAndDelta writes ee.wx/wy/wz as
                        # the ABSOLUTE desired orientation rotvec
                        # (R_desired = R_ref @ Rodrigues(target_w), stored via
                        # Rotation.from_matrix(desired).as_rotvec()), verified
                        # against the installed lerobot source; orientation
                        # passes the safety stage untouched, position clamped.
                        ref = np.asarray(ref, dtype=float)
                        w_after = np.array([seen["after"][k]
                                            for k in ("ee.wx", "ee.wy", "ee.wz")])
                        des_pos = [float(v) for v in after]
                        des_rot = _rotvec_to_matrix(w_after).tolist()
                fk_pos = fk_rot = pos_err_mm = ori_err_deg = None
                try:
                    # Production FK takes degrees for every joint name the
                    # kinematics was built with (arm + gripper here).
                    t_fk = np.asarray(kinematics.forward_kinematics(
                        [float(v) for v in q_sol]), dtype=float)
                    fk_pos = [float(v) for v in t_fk[:3, 3]]
                    fk_rot = t_fk[:3, :3].tolist()
                    if des_pos is not None:
                        pos_err_mm = float(np.linalg.norm(
                            np.asarray(fk_pos) - np.asarray(des_pos)) * 1000.0)
                        ori_err_deg = math.degrees(_angular_diff_rad(
                            _matrix_to_rotvec(np.asarray(fk_rot).T
                                              @ np.asarray(des_rot)),
                            (0.0, 0.0, 0.0)))
                except Exception:
                    pass
                rows.append({
                    "frame": i, "t": clock.t, "enabled": frame["enabled"],
                    "q_sol_deg": [float(v) for v in q_sol],
                    "desired_ee_pos_m": des_pos, "desired_ee_rot": des_rot,
                    "fk_pos_m": fk_pos, "fk_rot": fk_rot,
                    "pos_err_mm": pos_err_mm, "ori_err_deg": ori_err_deg,
                    "ee_clamped": ee_clamped, "ee_clamp_m": ee_clamp_m,
                })
            out_engs.append({"label": eng["label"], "ee_ref": eng["ee_ref"],
                             "frames": rows})
    return out_engs, {"bounds_m": IK_BOUNDS, "max_ee_step_m": IK_MAX_STEP_M,
                      "step_sizes_m": IK_STEP_SIZES,
                      "seed_deg": list(IK_SEED_DEG), "open_loop": True}


# ---------------------------------------------------------------------------
# Human-readable summaries
# ---------------------------------------------------------------------------

def _fmt_vec(values, unit=""):
    return "(" + ", ".join(f"{float(v):+.6f}" for v in values) + f"){unit}"


def summarize_mapping(results):
    lines = []
    for eng in results:
        rows = eng["frames"]
        live = [r for r in rows if r["enabled"]]
        latch = [r for r in rows if r["latched"]]
        max_w = max([math.sqrt(sum(v * v for v in r["controller_delta_world"]))
                     for r in live] or [0.0])
        max_t = max([math.sqrt(r["target_wx"] ** 2 + r["target_wy"] ** 2
                               + r["target_wz"] ** 2) for r in live] or [0.0])
        lines.append(f"  [{eng['label']}] frames={len(rows)} "
                     f"enabled={len(live)} ee_ref={eng['ee_ref']} "
                     f"max|ctrl_delta|={math.degrees(max_w):.3f}deg "
                     f"max|target_w|={math.degrees(max_t):.3f}deg")
        for r in latch:
            lines.append(
                f"    latch f{r['frame']}: target_xyz="
                f"{_fmt_vec((r['target_x'], r['target_y'], r['target_z']))} "
                f"target_w={_fmt_vec((r['target_wx'], r['target_wy'], r['target_wz']))}")
        if live:
            last = live[-1]
            lines.append(
                f"    final f{last['frame']}: ctrl_delta="
                f"{_fmt_vec(last['controller_delta_world'])}rad "
                f"({_fmt_vec([math.degrees(v) for v in last['controller_delta_world']], 'deg')})")
            lines.append(
                f"    final f{last['frame']}: target_xyz="
                f"{_fmt_vec((last['target_x'], last['target_y'], last['target_z']))} "
                f"target_w={_fmt_vec((last['target_wx'], last['target_wy'], last['target_wz']))}rad")
    return "\n".join(lines)


def summarize_stale_input(results):
    """Per-frame freshness report for the F6 stale-input scenario.

    Shows fresh increments vs zero stale increments: every stale row must
    repeat the frozen ``target_wz``/``gripper_vel`` while absolute targets
    hold, and the recovery row resumes fresh behavior.
    """
    lines = []
    for eng in results:
        rows = eng["frames"]
        lines.append(f"  [{eng['label']}] frames={len(rows)} "
                     f"ee_ref={eng['ee_ref']} (control-loop freshness gate, "
                     f"not a network model)")
        for r in rows:
            tag = "stale" if r.get("stale") else "fresh"
            lines.append(
                f"    f{r['frame']} {tag}: "
                f"gripper_vel={float(r['gripper_vel']):+.4f} "
                f"target_wz={float(r['target_wz']):+.6f}rad "
                f"target_xyz={_fmt_vec((r['target_x'], r['target_y'], r['target_z']))}")
    return "\n".join(lines)


def ik_residual_stats(ik_results):
    pos, ori = [], []
    for eng in ik_results:
        for r in eng["frames"]:
            if r["enabled"] and r["pos_err_mm"] is not None:
                pos.append(r["pos_err_mm"])
                ori.append(r["ori_err_deg"])
    return {"pos_err_mm": _quantiles(pos), "ori_err_deg": _quantiles(ori)}


def summarize_ik(ik_results, ik_meta):
    stats = ik_residual_stats(ik_results)
    lines = [f"  IK config: bounds={ik_meta['bounds_m']} "
             f"max_step={ik_meta['max_ee_step_m']}m "
             f"open_loop={ik_meta['open_loop']}"]
    for eng in ik_results:
        rows = [r for r in eng["frames"] if r["enabled"]]
        n_clamped = sum(1 for r in rows if r["ee_clamped"])
        lines.append(f"  [{eng['label']}] frames={len(rows)} "
                     f"ee_clamped={n_clamped}")
        if rows:
            last = rows[-1]
            lines.append(f"    final f{last['frame']}: q_sol_deg="
                         f"{_fmt_vec(last['q_sol_deg'], 'deg')}")
            if last["desired_ee_pos_m"] is not None:
                lines.append(
                    f"    final f{last['frame']}: desired_ee="
                    f"{_fmt_vec(last['desired_ee_pos_m'], 'm')} fk="
                    f"{_fmt_vec(last['fk_pos_m'], 'm')} "
                    f"pos_err={last['pos_err_mm']:.3f}mm "
                    f"ori_err={last['ori_err_deg']:.3f}deg "
                    f"clamped={last['ee_clamped']}")
    p, o = stats["pos_err_mm"], stats["ori_err_deg"]
    if p.get("n"):
        lines.append(f"  residual stats over {p['n']} engaged frames: "
                     f"pos_err_mm median={p['median']:.3f} p90={p['p90']:.3f} "
                     f"max={p['max']:.3f} | ori_err_deg median={o['median']:.4f} "
                     f"p90={o['p90']:.4f} max={o['max']:.4f}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Capture replay (F4 schema: metadata.json + samples.jsonl)
# ---------------------------------------------------------------------------

def load_capture(capture_dir):
    capture_dir = Path(capture_dir)
    meta = json.loads((capture_dir / "metadata.json").read_text(encoding="utf-8"))
    motors = list(meta.get("motor_names")
                  or meta.get("capture", {}).get("motor_names")
                  or list(MOTORS_6))
    teleop = meta.get("teleop", {}) or meta.get("capture", {}).get("teleop", {})
    default_smoothing = str(teleop.get("motion_smoothing", "Off"))
    arm_cfg = meta.get("capture", {}).get("arms", {}).get("right", {})
    arm_type = str(arm_cfg.get("type") or DEFAULT_ARM_TYPE)
    bounds = arm_cfg.get("end_effector_bounds", IK_BOUNDS)
    if isinstance(bounds, dict):
        ee_bounds = {"min": list(bounds["min"]), "max": list(bounds["max"])}
    else:
        ee_bounds = {"min": list(IK_BOUNDS["min"]), "max": list(IK_BOUNDS["max"])}
    steps = arm_cfg.get("end_effector_step_sizes", IK_STEP_SIZES)
    step_sizes = {k: float(steps[k]) for k in ("x", "y", "z")} if isinstance(
        steps, dict) else dict(IK_STEP_SIZES)
    max_step = float(arm_cfg.get("max_ee_step_m", IK_MAX_STEP_M))
    gripper_speed = float(arm_cfg.get("gripper_speed_factor", IK_GRIPPER_SPEED))
    results = []
    with open(capture_dir / "samples.jsonl", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get("kind") != "result":
                continue
            cob = dict(rec.get("controller_observation", {}))
            rob = dict(rec.get("robot_observation", {}))
            results.append({"sequence": rec.get("sequence"),
                            "sample_id": rec.get("sample_id"),
                            "controller": cob, "robot": rob})
    results.sort(key=lambda r: (r["sequence"] if r["sequence"] is not None else -1))
    return {"metadata": meta, "motors": motors,
            "default_smoothing": default_smoothing,
            "arm_type": arm_type,
            "ee_bounds": ee_bounds, "step_sizes": step_sizes,
            "max_step": max_step, "gripper_speed": gripper_speed,
            "frames": results}


def run_replay_mapping(cap, smoothing):
    """Replay capture packets through the REAL production mapper."""
    vr_module, EEReferenceRotation, MapVRActionToRobotAction = require_mapper()
    clock = SyntheticClock()
    holder = EEReferenceRotation()
    mapper = MapVRActionToRobotAction(
        position_scale=1.0, rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing=smoothing, gripper_speed_scale=1.0,
        wrist_roll_speed_scale=1.0, ee_reference=holder)
    # Replay-time approximation: the live run latched EE references from FK
    # at each engagement, while this mapping-only path pins the holder to the
    # F4 latch reference (reconstructed from FK at latch sample 400). Any
    # live engagement latched at a different arm pose conjugates through a
    # slightly different reference, which shows up as a small systematic term
    # in --trace comparisons. Use --with-ik for the full production pipeline,
    # where the EE stage latches from FK exactly like live. See
    # docs/TELEOP_SIMULATION.md.
    holder.rotation = np.asarray(R_F4, dtype=float)
    rows = []
    engagements = 0
    prev_enabled = False
    with patch.object(vr_module.time, "time", clock.now):
        for rec in cap["frames"]:
            clock.tick()
            cob = rec["controller"]
            pkt = {"enabled": bool(cob.get("enabled", False)),
                   "pos": [float(v) for v in cob.get("pos", (0, 0, 0))],
                   "rot": [float(v) for v in cob.get("rot", IDENTITY_QUAT)],
                   "joystickX": float(cob.get("joystickX", 0.0)),
                   "trigger": float(cob.get("trigger", 0.5)),
                   "buttonA": False, "buttonB": False,
                   "precision": bool(cob.get("precision", False))}
            out = mapper.action(pkt)
            if pkt["enabled"] and not prev_enabled:
                engagements += 1
            rows.append({"sequence": rec["sequence"], "sample_id": rec["sample_id"],
                         "t": clock.t, "enabled": pkt["enabled"],
                         "latched": bool(pkt["enabled"] and not prev_enabled),
                         "target_x": float(out["target_x"]),
                         "target_y": float(out["target_y"]),
                         "target_z": float(out["target_z"]),
                         "target_wx": float(out["target_wx"]),
                         "target_wy": float(out["target_wy"]),
                         "target_wz": float(out["target_wz"])})
            prev_enabled = pkt["enabled"]
    return rows, engagements


def run_replay_ik(cap, smoothing):
    """Replay capture packets through the FULL production pipeline.

    Open-loop: each frame's observation is the capture's measured
    ``robot_observation`` (degrees), i.e. exactly the joint state the live
    controller saw, so the EE stage latches from FK exactly like live and a
    single production QP step runs from the measured seed.
    """
    _, build_kinematics, build_vr_to_arm_processor = require_ik_stack()
    vr_module, _, _ = require_mapper()
    clock = SyntheticClock()
    motors = list(cap["motors"])
    try:
        kinematics = build_kinematics(str(cap.get("arm_type") or DEFAULT_ARM_TYPE),
                                      motors)
    except Exception as exc:
        raise SystemExit(
            "ERROR: replay --with-ik cannot build the production kinematics "
            f"(SORobotKinematics needs placo through lerobot): {exc}\n"
            "Re-run inside the WSL venv (mapping-only replay works without "
            "placo):\n  " + WSL_VENV_HINT
        ) from exc
    seen = {}

    def observer(phase, action):
        seen[phase] = {k: float(v) for k, v in dict(action).items()
                       if isinstance(k, str) and k.startswith("ee.")}

    pipeline = build_vr_to_arm_processor(
        motor_names=motors, kinematics_solver=kinematics,
        end_effector_step_sizes=dict(cap["step_sizes"]),
        end_effector_bounds={"min": list(cap["ee_bounds"]["min"]),
                             "max": list(cap["ee_bounds"]["max"])},
        max_ee_step_m=cap["max_step"],
        gripper_speed_factor=cap["gripper_speed"],
        position_scale=1.0, rotation_scale=1.0,
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing=smoothing, ee_observer=observer)
    rows = []
    with patch.object(vr_module.time, "time", clock.now):
        for rec in cap["frames"]:
            clock.tick()
            seen.clear()
            cob = rec["controller"]
            pkt = {"enabled": bool(cob.get("enabled", False)),
                   "pos": [float(v) for v in cob.get("pos", (0, 0, 0))],
                   "rot": [float(v) for v in cob.get("rot", IDENTITY_QUAT)],
                   "joystickX": float(cob.get("joystickX", 0.0)),
                   "trigger": float(cob.get("trigger", 0.5)),
                   "buttonA": False, "buttonB": False,
                   "precision": bool(cob.get("precision", False))}
            obs = {m + ".pos": float(rec["robot"].get(m + ".pos", 0.0))
                   for m in motors}
            out = pipeline((pkt, obs))
            q_sol = [float(out.get(m + ".pos", obs[m + ".pos"])) for m in motors]
            des_pos = des_rot = ee_clamped = ee_clamp_m = None
            if "before" in seen and "after" in seen:
                before = np.array([seen["before"][k]
                                   for k in ("ee.x", "ee.y", "ee.z")])
                after = np.array([seen["after"][k]
                                  for k in ("ee.x", "ee.y", "ee.z")])
                ee_clamp_m = float(np.linalg.norm(after - before))
                ee_clamped = bool(ee_clamp_m > 1e-9)
                w_after = np.array([seen["after"][k]
                                    for k in ("ee.wx", "ee.wy", "ee.wz")])
                des_pos = [float(v) for v in after]
                des_rot = _rotvec_to_matrix(w_after).tolist()
            fk_pos = fk_rot = pos_err_mm = ori_err_deg = None
            try:
                t_fk = np.asarray(kinematics.forward_kinematics(
                    [float(v) for v in q_sol]), dtype=float)
                fk_pos = [float(v) for v in t_fk[:3, 3]]
                fk_rot = t_fk[:3, :3].tolist()
                if des_pos is not None:
                    pos_err_mm = float(np.linalg.norm(
                        np.asarray(fk_pos) - np.asarray(des_pos)) * 1000.0)
                    ori_err_deg = math.degrees(_angular_diff_rad(
                        _matrix_to_rotvec(np.asarray(fk_rot).T
                                          @ np.asarray(des_rot)),
                        (0.0, 0.0, 0.0)))
            except Exception:
                pass
            rows.append({"sequence": rec["sequence"],
                         "sample_id": rec["sample_id"], "t": clock.t,
                         "enabled": pkt["enabled"],
                         "q_sol_deg": [float(v) for v in q_sol],
                         "desired_ee_pos_m": des_pos, "desired_ee_rot": des_rot,
                         "fk_pos_m": fk_pos, "fk_rot": fk_rot,
                         "pos_err_mm": pos_err_mm, "ori_err_deg": ori_err_deg,
                         "ee_clamped": ee_clamped, "ee_clamp_m": ee_clamp_m})
    pos = [r["pos_err_mm"] for r in rows
           if r["enabled"] and r["pos_err_mm"] is not None]
    ori = [r["ori_err_deg"] for r in rows
           if r["enabled"] and r["ori_err_deg"] is not None]
    n_clamped = sum(1 for r in rows if r["enabled"] and r["ee_clamped"])
    return rows, {"pos_err_mm": _quantiles(pos), "ori_err_deg": _quantiles(ori),
                  "n_ee_clamped": n_clamped,
                  "bounds_m": cap["ee_bounds"], "max_ee_step_m": cap["max_step"],
                  "open_loop": True, "observation": "measured robot_observation"}


def load_trace_compare(trace_path):
    """Index control_tick.controller_rotation_delta by sequence."""
    data = json.loads(Path(trace_path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        events = data.get("records", data.get("events", []))
    else:
        events = data
    table = {}
    for ev in events:
        if not isinstance(ev, dict) or ev.get("kind") != "control_tick":
            continue
        arc = ev.get("arc_gain", {})
        delta = arc.get("controller_rotation_delta")
        if delta is None or ev.get("sequence") is None:
            continue
        table[int(ev["sequence"])] = [float(v) for v in delta]
    return table


def compare_trace(rows, table):
    diffs = []
    for r in rows:
        if not r["enabled"] or r["sequence"] is None:
            continue
        ref = table.get(int(r["sequence"]))
        if ref is None:
            continue
        got = (r["target_wx"], r["target_wy"], r["target_wz"])
        diff_deg = math.degrees(_angular_diff_rad(got, ref))
        diffs.append({"sequence": int(r["sequence"]), "diff_deg": diff_deg,
                      "tool_w": list(got), "trace_w": list(ref)})
    diffs.sort(key=lambda d: d["sequence"])
    vals = [d["diff_deg"] for d in diffs]
    stats = _quantiles(vals)
    worst = sorted(diffs, key=lambda d: d["diff_deg"], reverse=True)[:5]
    return {"n_compared": len(diffs), "diff_deg": stats, "worst": worst}


# ---------------------------------------------------------------------------
# Visualization (matplotlib only if importable; tool runs without it)
# ---------------------------------------------------------------------------

def make_plot(plot_path, engagements, ik_results=None):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from mpl_toolkits.mplot3d import Axes3D  # noqa: F401
    except ImportError:
        print("plotting unavailable: matplotlib is not importable; "
              "continuing without --plot output.")
        return False
    fig = plt.figure(figsize=(9, 7))
    ax = fig.add_subplot(111, projection="3d")

    def triad(origin, rot, scale, colors=("r", "g", "b")):
        origin = np.asarray(origin, dtype=float)
        for i in range(3):
            tip = origin + np.asarray(rot, dtype=float)[:, i] * scale
            ax.plot([origin[0], tip[0]], [origin[1], tip[1]],
                    [origin[2], tip[2]], color=colors[i], linewidth=1.5)

    for eng in engagements:
        pts = np.array([f["pos"] for f in eng["frames"]])
        ax.plot(pts[:, 0], pts[:, 1], pts[:, 2], "o-",
                markersize=3, label=f"controller:{eng['label']}")
        for idx in (0, len(eng["frames"]) - 1):
            f = eng["frames"][idx]
            triad(f["pos"], _quat_to_matrix(f["quat"]), 0.02)
    if ik_results:
        for eng in ik_results:
            des = [r["desired_ee_pos_m"] for r in eng["frames"]
                   if r["desired_ee_pos_m"] is not None]
            fk = [r["fk_pos_m"] for r in eng["frames"]
                  if r["fk_pos_m"] is not None]
            if des:
                pts = np.array(des)
                ax.plot(pts[:, 0], pts[:, 1], pts[:, 2], "s-",
                        markersize=3, label=f"desired-EE:{eng['label']}")
                triad(des[-1], np.asarray(eng["frames"][-1]["desired_ee_rot"]),
                      0.03)
            if fk:
                pts = np.array(fk)
                ax.plot(pts[:, 0], pts[:, 1], pts[:, 2], "^-",
                        markersize=3, label=f"FK-EE:{eng['label']}")
    ax.set_xlabel("x (m)")
    ax.set_ylabel("y (m)")
    ax.set_zlabel("z (m)")
    ax.legend(fontsize="small")
    fig.tight_layout()
    Path(plot_path).parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(plot_path, dpi=120)
    plt.close(fig)
    print(f"plot written to {plot_path}")
    return True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        description="Hardwareless teleop simulation/replay: drives the REAL "
                    "production control math (MapVRActionToRobotAction + "
                    "EEReferenceRotation + EEReferenceAndDelta, and for IK "
                    "the production SORobotKinematics/pipeline) for synthetic "
                    "scenarios and capture replay. No physics, no rendering.")
    parser.add_argument("--scenario", choices=list(SCENARIO_NAMES),
                        help="synthetic scenario to run (default mode)")
    parser.add_argument("--with-ik", action="store_true",
                        help="also drive the full production pipeline "
                             "(needs placo + lerobot; else a clear error)")
    parser.add_argument("--json", dest="json_path", default=None,
                        help="write the run report (stable schema) to this path")
    parser.add_argument("--plot", default=None,
                        help="write a static 3D matplotlib plot to this PNG path")
    parser.add_argument("--smoothing", choices=("Off", "Balanced"), default=None,
                        help="mapper smoothing preset (scenarios default Off; "
                             "replay defaults to the capture metadata value)")
    parser.add_argument("--incidental-deg", type=float, default=5.0,
                        help="incidental roll (deg) for sweep-left/sweep-right")
    parser.add_argument("--full", action="store_true",
                        help="include per-frame rows in replay --json "
                             "(default: summary + worst frames)")
    sub = parser.add_subparsers(dest="command")
    replay = sub.add_parser("replay", help="replay a capture dir")
    replay.add_argument("--capture", required=True,
                        help="capture dir with metadata.json + samples.jsonl")
    replay.add_argument("--trace", default=None,
                        help="teleop trace JSON for controller_rotation_delta "
                             "comparison (control_tick.arc_gain)")
    replay.add_argument("--with-ik", action="store_true",
                        help="also solve production IK per replay frame")
    replay.add_argument("--json", dest="json_path", default=None)
    replay.add_argument("--plot", default=None)
    replay.add_argument("--smoothing", choices=("Off", "Balanced"), default=None)
    replay.add_argument("--full", action="store_true")
    return parser


def write_json(path, payload):
    if not path:
        return
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    print(f"JSON report written to {out}")


def run_scenario_mode(args):
    smoothing = args.smoothing or "Off"
    engagements = build_scenario(args.scenario,
                                 incidental_deg=args.incidental_deg)
    print(f"== scenario {args.scenario} "
          f"(smoothing={smoothing}, with_ik={args.with_ik}) ==")
    print(f"deterministic clock: t0={T0} dt={DT}s; "
          f"latch on `enabled` rising edge; release clears.")
    mapping = run_mapping(engagements, smoothing=smoothing)
    print("-- mapping (REAL MapVRActionToRobotAction + EEReferenceRotation) --")
    print(summarize_mapping(mapping))
    if args.scenario == "stale-input":
        print("-- freshness gate (SAME sanitize_stale_controller_observation "
              "as cli.py) --")
        print(summarize_stale_input(mapping))
    ik_results = ik_meta = None
    if args.with_ik:
        ik_results, ik_meta = run_ik(engagements, smoothing=smoothing)
        print("-- IK (REAL production pipeline + SORobotKinematics) --")
        print(summarize_ik(ik_results, ik_meta))
    if args.plot:
        make_plot(args.plot, engagements, ik_results)
    payload = {"tool": "teleop_sim", "schema_version": 1, "mode": "scenario",
               "scenario": args.scenario, "smoothing": smoothing,
               "with_ik": bool(args.with_ik),
               "incidental_deg": float(args.incidental_deg),
               "deterministic_clock": {"t0": T0, "dt": DT},
               "mapping": mapping}
    if ik_results is not None:
        payload["ik"] = {"meta": ik_meta, "engagements": ik_results,
                         "residual_stats": ik_residual_stats(ik_results)}
    write_json(args.json_path, payload)


def run_replay_mode(args):
    cap = load_capture(args.capture)
    smoothing = args.smoothing or cap["default_smoothing"]
    n = len(cap["frames"])
    n_enabled = sum(1 for r in cap["frames"]
                    if r["controller"].get("enabled", False))
    print(f"== replay {args.capture} ==")
    print(f"frames={n} enabled={n_enabled} "
          f"smoothing={smoothing} (capture default={cap['default_smoothing']}) "
          f"with_ik={args.with_ik}")
    print("replay-time approximations: fixed 1/60s synthetic clock (live ran "
          "on wall clock, so Balanced-smoothing outputs and wrist-roll dt "
          "accumulation may differ slightly); latch/release reconstructed by "
          "feeding packets sequentially through the production mapper, which "
          "owns the rising-edge latch.")
    rows, engagements = run_replay_mapping(cap, smoothing)
    latched = sum(1 for r in rows if r["latched"])
    print(f"engagements (rising edges)={engagements} latched_frames={latched}")
    live = [r for r in rows if r["enabled"]]
    if live:
        max_w = max(math.sqrt(r["target_wx"] ** 2 + r["target_wy"] ** 2
                              + r["target_wz"] ** 2) for r in live)
        print(f"enabled={len(live)} max|target_w|={math.degrees(max_w):.3f}deg "
              f"first_seq={live[0]['sequence']} last_seq={live[-1]['sequence']}")
        first, last = live[0], live[-1]
        print(f"  first target_w={_fmt_vec((first['target_wx'], first['target_wy'], first['target_wz']))}rad "
              f"last target_w={_fmt_vec((last['target_wx'], last['target_wy'], last['target_wz']))}rad")
    trace_report = None
    if args.trace:
        table = load_trace_compare(args.trace)
        trace_report = compare_trace(rows, table)
        s = trace_report["diff_deg"]
        print(f"-- trace compare vs {args.trace} "
              f"(control_tick.controller_rotation_delta, engaged frames) --")
        print(f"n_compared={trace_report['n_compared']} diff_deg: "
              + (f"median={s['median']:.4f} p90={s['p90']:.4f} "
                 f"max={s['max']:.4f} min={s['min']:.4f}"
                 if s.get("n") else "no overlapping engaged sequences"))
        for w in trace_report["worst"]:
            print(f"  outlier seq={w['sequence']}: diff={w['diff_deg']:.4f}deg "
                  f"tool={_fmt_vec(w['tool_w'])} trace={_fmt_vec(w['trace_w'])}")
    ik_rows = ik_stats = None
    if args.with_ik:
        ik_rows, ik_stats = run_replay_ik(cap, smoothing)
        p, o = ik_stats["pos_err_mm"], ik_stats["ori_err_deg"]
        print("-- IK replay (REAL production pipeline, measured observations) --")
        print(f"  engaged frames with residuals: {p.get('n', 0)} "
              f"ee_clamped={ik_stats['n_ee_clamped']}")
        if p.get("n"):
            print(f"  pos_err_mm median={p['median']:.3f} p90={p['p90']:.3f} "
                  f"max={p['max']:.3f} | ori_err_deg median={o['median']:.4f} "
                  f"p90={o['p90']:.4f} max={o['max']:.4f}")
    if args.plot:
        step = max(1, len(cap["frames"]) // 200)
        sampled = []
        for rec in cap["frames"][::step]:
            cob = rec["controller"]
            sampled.append({
                "pos": [float(v) for v in cob.get("pos", (0, 0, 0))],
                "quat": [float(v) for v in cob.get("rot", IDENTITY_QUAT)],
            })
        make_plot(args.plot, [{"label": "replay/controller",
                               "frames": sampled}])
    payload = {"tool": "teleop_sim", "schema_version": 1, "mode": "replay",
               "capture": str(args.capture), "smoothing": smoothing,
               "capture_default_smoothing": cap["default_smoothing"],
               "with_ik": bool(args.with_ik),
               "deterministic_clock": {"t0": T0, "dt": DT},
               "n_frames": n, "n_enabled": n_enabled,
               "engagements": engagements,
               "trace_compare": trace_report,
               "worst_frames": (trace_report or {}).get("worst", []),
               "ik_replay": ({"stats": ik_stats} if ik_stats is not None else None)}
    if args.full:
        payload["frames"] = rows
        if ik_rows is not None:
            payload["ik_frames"] = ik_rows
    else:
        payload["frames"] = "omitted (pass --full to include all rows)"
    write_json(args.json_path, payload)


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "replay":
        run_replay_mode(args)
    elif args.scenario:
        run_scenario_mode(args)
    else:
        build_parser().print_help()
        raise SystemExit(2)


if __name__ == "__main__":
    main()

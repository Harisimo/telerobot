"""F6 stale-input safety: stale ticks hold absolute inputs, freeze incremental ones.

Drives the REAL production path (WebSocketServer retention metadata ->
``sanitize_stale_controller_observation`` -> production
``MapVRActionToRobotAction``): a fresh nonzero trigger/roll frame behaves
exactly as before, while re-consumed (fresh=False) frames before the 0.3 s
timeout add zero gripper and zero wrist-roll integration and hold the
Cartesian/orientation targets constant.

T1 probe settings pinned here: full-scale trigger (``trigger=1.0`` in the
``Press Trigger to Open`` mode) commands ``gripper_vel == +1.0`` per tick,
and full-ish roll (``joystickX=0.8``) accumulates
``0.8 * 0.7 / 30 == 0.0186667`` rad per 30 Hz tick. The negative old-bug
regression (``test_old_bug_would_still_integrate_without_sanitizer``) pins
both the old (raw) and new (sanitized) behavior permanently.
"""

from __future__ import annotations

import copy
import math
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

vr_processor = pytest.importorskip(
    "telerobot.controller.vr_processor",
    reason="F6 stale-hold tests need the production mapper (lerobot)",
)
websocket_server_mod = pytest.importorskip(
    "telerobot.server.websocket_server",
    reason="F6 stale-hold tests need the production input server",
)

sanitize = vr_processor.sanitize_stale_controller_observation
WebSocketServer = websocket_server_mod.WebSocketServer
TIMEOUT = websocket_server_mod.CONTROLLER_INPUT_TIMEOUT_SECONDS

# T1 probe constants: trigger=1.0 (Press Trigger to Open) -> +1.0 velocity
# per tick; joystickX=0.8 through the 0.15 deadzone at the 0.7 rad/s base
# rate over a 1/30 s control tick -> 0.8 * 0.7 / 30 rad per tick.
FRESH_GRIPPER_VEL = 1.0
ROLL_JOYSTICK = 0.8
ROLL_RATE = 0.7
CONTROL_DT = 1.0 / 30.0
ROLL_PER_TICK = ROLL_JOYSTICK * ROLL_RATE * CONTROL_DT
N_OLD_BUG_TICKS = 10


class FakeClock:
    def __init__(self, value=10.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def _packet(*, enabled=True, joystick_x=0.8, trigger=1.0):
    return {
        "pos": [0.02, -0.01, 0.03],
        "rot": [0.0, 0.0, 0.0, 1.0],
        "joystickX": joystick_x,
        "trigger": trigger,
        "enabled": enabled,
        "precision": False,
    }


def _frame(sequence, **kwargs):
    pkt = _packet(**kwargs)
    return {
        "action": "none",
        "sequence": sequence,
        "left": dict(pkt),
        "right": dict(pkt),
    }


def _mapper():
    import numpy as np

    holder = vr_processor.EEReferenceRotation()
    holder.rotation = np.eye(3)
    return vr_processor.MapVRActionToRobotAction(
        motion_smoothing="Off", ee_reference=holder
    )


def test_sanitize_zeroes_only_incremental_inputs():
    frame = _frame(3, enabled=True, joystick_x=0.8, trigger=1.0)
    before = copy.deepcopy(frame)
    held = sanitize(frame)
    # Incremental inputs neutralized on both sides ...
    assert held["left"]["joystickX"] == 0.0
    assert held["right"]["joystickX"] == 0.0
    assert held["left"]["trigger"] == 0.5
    assert held["right"]["trigger"] == 0.5
    # ... absolute inputs and routing keys preserved ...
    for side in ("left", "right"):
        for key in ("pos", "rot", "enabled", "precision"):
            assert held[side][key] == before[side][key]
    assert held["sequence"] == 3
    assert held["action"] == "none"
    # ... and the retained frame is never mutated.
    assert frame == before


def test_sanitize_keeps_malformed_packets_malformed():
    frame = _frame(4)
    del frame["left"]["trigger"]
    held = sanitize(frame)
    assert "trigger" not in held["left"]
    assert held["right"]["trigger"] == 0.5


def _drive_stale_hold(
    frame=None, *, stale_ticks=10, server_step=1.0 / 30.0, mapper_dt=1.0 / 30.0,
    side="right",
):
    """Fresh frame then re-consumed retained frame; returns mapper outputs.

    The server clock advances ``server_step`` per tick (small steps keep all
    re-consumes inside the 0.3 s timeout as fresh=False); the mapper clock
    advances ``mapper_dt`` per tick (the 30 Hz control cadence).
    Each entry is ``(fresh, output, roll_offset)``.
    """
    if frame is None:
        frame = _frame(7)
    server_clock = FakeClock()
    server = WebSocketServer(use_ssl=False, monotonic_clock=server_clock)
    owner = object()
    assert server._store_controller_observation(frame, owner)
    mapper = _mapper()
    outputs = []
    t = [1_700_000_000.0]
    with patch.object(vr_processor.time, "time", lambda: t[0]):
        for _ in range(1 + stale_ticks):
            vr_obs = server.get_fresh_observation()
            meta = server.get_last_consumed_input_metadata()
            assert vr_obs is not None
            control_obs = (
                sanitize(vr_obs) if meta["fresh"] is False else vr_obs
            )
            t[0] += mapper_dt
            out = mapper.action(copy.deepcopy(control_obs[side]))
            outputs.append((bool(meta["fresh"]), out, mapper._wrist_roll_offset))
            server_clock.advance(server_step)
    return outputs, server, mapper


def test_fresh_gripper_integration_unchanged():
    """(1) A fresh full-scale trigger commands exactly +1.0, as before."""
    outputs, _, _ = _drive_stale_hold(_frame(7), stale_ticks=0)
    assert outputs[0][0] is True
    assert outputs[0][1]["gripper_vel"] == pytest.approx(FRESH_GRIPPER_VEL)
    # Neutral trigger is exactly zero velocity; released trigger is -1.0.
    for trigger, expected in ((0.5, 0.0), (0.0, -1.0)):
        fresh, _, _ = _drive_stale_hold(
            _frame(21, trigger=trigger, joystick_x=0.0), stale_ticks=0
        )
        assert fresh[0][0] is True
        assert fresh[0][1]["gripper_vel"] == pytest.approx(expected)


def test_stale_gripper_command_does_not_repeatedly_integrate():
    """(2) Every stale tick commands exactly 0.0 gripper velocity."""
    outputs, _, _ = _drive_stale_hold(_frame(7), stale_ticks=8)
    stale = outputs[1:]
    assert all(fresh is False for fresh, _, _ in stale)
    assert [out["gripper_vel"] for _, out, _ in stale] == pytest.approx(
        [0.0] * len(stale)
    )


def test_fresh_wrist_roll_unchanged():
    """(3) A fresh nonzero roll takes exactly one ROLL_PER_TICK step."""
    server_clock = FakeClock()
    server = WebSocketServer(use_ssl=False, monotonic_clock=server_clock)
    owner = object()
    assert server._store_controller_observation(_frame(7), owner)
    mapper = _mapper()
    t = [1_700_000_000.0]
    with patch.object(vr_processor.time, "time", lambda: t[0]):
        vr_obs = server.get_fresh_observation()
        assert server.get_last_consumed_input_metadata()["fresh"] is True
        t[0] += CONTROL_DT
        mapper.action(copy.deepcopy(vr_obs["right"]))
        assert mapper._wrist_roll_offset == pytest.approx(0.0)  # latch: zero
        server_clock.advance(CONTROL_DT)
        # A second FRESH frame (new sequence) steps exactly once.
        assert server._store_controller_observation(_frame(8), owner)
        vr_obs = server.get_fresh_observation()
        assert server.get_last_consumed_input_metadata()["fresh"] is True
        t[0] += CONTROL_DT
        out = mapper.action(copy.deepcopy(vr_obs["right"]))
        assert mapper._wrist_roll_offset == pytest.approx(ROLL_PER_TICK)
        assert out["target_wz"] == pytest.approx(ROLL_PER_TICK)


def test_stale_wrist_roll_does_not_repeatedly_integrate():
    """(4) Stale ticks add exactly 0.0 additional roll accumulation."""
    outputs, _, _ = _drive_stale_hold(_frame(7), stale_ticks=8)
    roll_offsets = [roll for _, _, roll in outputs[1:]]
    assert roll_offsets == pytest.approx([roll_offsets[0]] * len(roll_offsets))
    assert roll_offsets[0] == pytest.approx(0.0)


def test_cartesian_position_target_holds_safely_during_stale():
    """(5) Absolute Cartesian targets hold bit-constant across stale ticks."""
    outputs, _, _ = _drive_stale_hold(_frame(7), stale_ticks=8)
    fresh_out = outputs[0][1]
    for _, out, _ in outputs[1:]:
        assert (out["target_x"], out["target_y"], out["target_z"]) == pytest.approx(
            (fresh_out["target_x"], fresh_out["target_y"], fresh_out["target_z"])
        )


def test_f5_world_orientation_target_holds_without_relatch():
    """(6) Stale ticks hold orientation with no re-latch and no new behavior.

    The retained quaternion keeps holding exactly as today (zero delta at
    the identity latch); the mapper's latched references are untouched, so
    no stale tick can re-anchor the F5 spatial-world path.
    """
    outputs, _, mapper = _drive_stale_hold(_frame(7), stale_ticks=8)
    fresh_out = outputs[0][1]
    for _, out, _ in outputs[1:]:
        assert (out["target_wx"], out["target_wy"], out["target_wz"]) == pytest.approx(
            (
                fresh_out["target_wx"],
                fresh_out["target_wy"],
                fresh_out["target_wz"],
            )
        )
        assert (out["target_wx"], out["target_wy"], out["target_wz"]) == pytest.approx(
            (0.0, 0.0, 0.0)
        )
    assert mapper._quat_reference == (0.0, 0.0, 0.0, 1.0)
    assert mapper._pos_reference is not None


def test_fresh_before_timeout_recovery_clean():
    """(7) A fresh frame arriving mid-stale-window resumes exact behavior."""
    server_clock = FakeClock()
    server = WebSocketServer(use_ssl=False, monotonic_clock=server_clock)
    owner = object()
    assert server._store_controller_observation(_frame(7), owner)
    mapper = _mapper()
    t = [1_700_000_000.0]
    with patch.object(vr_processor.time, "time", lambda: t[0]):
        vr_obs = server.get_fresh_observation()
        t[0] += CONTROL_DT
        mapper.action(copy.deepcopy(vr_obs["right"]))
        server_clock.advance(CONTROL_DT)
        # Three stale ticks inside the timeout window.
        for _ in range(3):
            vr_obs = server.get_fresh_observation()
            assert server.get_last_consumed_input_metadata()["fresh"] is False
            t[0] += CONTROL_DT
            mapper.action(copy.deepcopy(sanitize(vr_obs)["right"]))
            server_clock.advance(CONTROL_DT)
        # Fresh recovery frame: new sequence, released trigger, moved pose.
        recovery = _frame(8, joystick_x=0.0, trigger=0.0)
        recovery["right"]["pos"] = [0.05, 0.01, -0.02]
        recovery["left"]["pos"] = [0.05, 0.01, -0.02]
        assert server._store_controller_observation(recovery, owner)
        vr_obs = server.get_fresh_observation()
        meta = server.get_last_consumed_input_metadata()
        assert meta["fresh"] is True
        assert meta["sequence"] == 8
        t[0] += CONTROL_DT
        out = mapper.action(copy.deepcopy(vr_obs["right"]))
        # Exact fresh behavior resumes: released trigger -> -1.0, moved
        # pose -> nonzero Cartesian delta (no latch jump: same engagement).
        assert out["gripper_vel"] == pytest.approx(-1.0)
        assert math.hypot(out["target_x"], out["target_y"], out["target_z"]) > 1e-9


def test_timeout_rearm_path_clean():
    """(8) Past the 0.3 s timeout the frame expires and re-arm is neutral.

    The fix never touches this path: expiry, the loss transition, the rearm
    gate, and neutral recovery behave exactly as before.
    """
    server_clock = FakeClock()
    server = WebSocketServer(use_ssl=False, monotonic_clock=server_clock)
    owner = object()
    assert server._store_controller_observation(_frame(7), owner)
    assert server.get_fresh_observation() is not None
    assert server.get_last_consumed_input_metadata()["fresh"] is True
    server_clock.advance(TIMEOUT + 0.05)
    assert server.get_fresh_observation() is None
    assert server.consume_input_loss_transition() is True
    assert server._teleop_rearm_required is True
    # A non-neutral frame is rejected while re-arm is required ...
    assert server._store_controller_observation(_frame(8), owner) is False
    # ... while a neutral frame re-arms and reads back fresh.
    neutral = _frame(9, enabled=False, joystick_x=0.0, trigger=0.5)
    assert server._store_controller_observation(neutral, owner) is True
    assert server.get_fresh_observation() is not None
    assert server.get_last_consumed_input_metadata()["fresh"] is True


def test_stale_ticks_freeze_gripper_and_wrist_roll():
    # 8 stale ticks at 30 Hz = 0.267 s, inside the 0.3 s timeout window.
    outputs, _, _ = _drive_stale_hold(stale_ticks=8)
    assert outputs[0][0] is True
    fresh_out = outputs[0][1]
    # Fresh behavior exactly as before: full-scale gripper + first roll step.
    assert fresh_out["gripper_vel"] == pytest.approx(1.0)
    stale = outputs[1:]
    assert all(fresh is False for fresh, _, _ in stale)
    # Zero additional integration on every stale tick ...
    assert [out["gripper_vel"] for _, out, _ in stale] == pytest.approx(
        [0.0] * len(stale)
    )
    roll_offsets = [roll for _, _, roll in stale]
    assert roll_offsets == pytest.approx([roll_offsets[0]] * len(stale))
    assert roll_offsets[0] == pytest.approx(0.0)
    # ... while absolute Cartesian/orientation targets hold constant.
    for _, out, _ in stale:
        assert (out["target_x"], out["target_y"], out["target_z"]) == pytest.approx(
            (fresh_out["target_x"], fresh_out["target_y"], fresh_out["target_z"])
        )
        assert (out["target_wx"], out["target_wy"], out["target_wz"]) == pytest.approx(
            (0.0, 0.0, 0.0)
        )


def test_stale_roll_cannot_keep_controller_engaged():
    """(9) Grip release is not prevented by a stale roll: enabled=false with
    roll>0 disengages on the stale tick (the sanitizer zeroes the roll that
    used to hold ``control_enabled`` true via the ``enabled or roll`` path).
    """
    import numpy as np

    server_clock = FakeClock()
    server = WebSocketServer(use_ssl=False, monotonic_clock=server_clock)
    owner = object()
    frame = _frame(9, enabled=False, joystick_x=0.8, trigger=0.5)
    assert server._store_controller_observation(frame, owner)
    holder = vr_processor.EEReferenceRotation()
    holder.rotation = np.eye(3)
    mapper = vr_processor.MapVRActionToRobotAction(
        motion_smoothing="Off", ee_reference=holder
    )
    t = [1_700_000_000.0]
    with patch.object(vr_processor.time, "time", lambda: t[0]):
        vr_obs = server.get_fresh_observation()
        t[0] += 1.0 / 30.0
        mapper.action(copy.deepcopy(vr_obs["right"]))
        assert mapper._enabled_prev is True  # fresh roll engages (unchanged)
        server_clock.advance(1.0 / 30.0)
        vr_obs = server.get_fresh_observation()
        assert server.get_last_consumed_input_metadata()["fresh"] is False
        t[0] += 1.0 / 30.0
        mapper.action(copy.deepcopy(sanitize(vr_obs)["right"]))
        assert mapper._enabled_prev is False  # stale roll must not engage


def test_stale_command_cannot_resurrect_after_fresh_zero():
    """(10) After a fresh zero-input frame, stale ticks stay at zero."""
    server_clock = FakeClock()
    server = WebSocketServer(use_ssl=False, monotonic_clock=server_clock)
    owner = object()
    assert server._store_controller_observation(_frame(7), owner)
    mapper = _mapper()
    t = [1_700_000_000.0]
    with patch.object(vr_processor.time, "time", lambda: t[0]):
        vr_obs = server.get_fresh_observation()
        t[0] += CONTROL_DT
        mapper.action(copy.deepcopy(vr_obs["right"]))
        server_clock.advance(CONTROL_DT)
        # Fresh zero-input frame on the same engagement (no re-latch).
        zero = _frame(8, joystick_x=0.0, trigger=0.5)
        assert server._store_controller_observation(zero, owner)
        vr_obs = server.get_fresh_observation()
        assert server.get_last_consumed_input_metadata()["fresh"] is True
        t[0] += CONTROL_DT
        out = mapper.action(copy.deepcopy(vr_obs["right"]))
        assert out["gripper_vel"] == pytest.approx(0.0)
        frozen_roll = mapper._wrist_roll_offset
        server_clock.advance(CONTROL_DT)
        # Stale re-consumes of the zero frame add exactly nothing.
        for _ in range(3):
            vr_obs = server.get_fresh_observation()
            assert server.get_last_consumed_input_metadata()["fresh"] is False
            t[0] += CONTROL_DT
            out = mapper.action(copy.deepcopy(sanitize(vr_obs)["right"]))
            assert out["gripper_vel"] == pytest.approx(0.0)
            assert mapper._wrist_roll_offset == pytest.approx(frozen_roll)
            server_clock.advance(CONTROL_DT)


def test_multi_side_semantics_per_packet_freshness():
    """(11) Both sides share one frame sequence, so freshness is per-packet.

    A FRESH frame is never frozen because of the other side (both sides keep
    their own nonzero commands); a STALE frame sanitizes BOTH sides (there
    is no per-side freshness to split on). The Bi path
    (``BiController.process_vr_observation``) fans the same frame out to both
    side pipelines after one atomic validation, so driving each side's
    production mapper here covers it; constructing a full BiController would
    need robot hardware/cfg and adds no signal beyond this observation-layer
    pin. Freshness gating itself lives in ``cli.py`` (``fresh is False``),
    which is packet-wide by construction.
    """
    frame = _frame(3, enabled=True, joystick_x=0.8, trigger=1.0)
    # Fresh path: the CLI passes the frame through untouched, so asymmetric
    # commands survive per side (left nonzero roll, right neutral).
    frame["right"]["joystickX"] = 0.0
    frame["right"]["trigger"] = 0.5
    mappers = {"left": _mapper(), "right": _mapper()}
    t = [1_700_000_000.0]
    with patch.object(vr_processor.time, "time", lambda: t[0]):
        t[0] += CONTROL_DT
        out_left = mappers["left"].action(copy.deepcopy(frame["left"]))
        out_right = mappers["right"].action(copy.deepcopy(frame["right"]))
        # The nonzero side is NOT frozen by the neutral side ...
        assert out_left["gripper_vel"] == pytest.approx(1.0)
        assert out_right["gripper_vel"] == pytest.approx(0.0)
        t[0] += CONTROL_DT
        out_left = mappers["left"].action(copy.deepcopy(frame["left"]))
        assert mappers["left"]._wrist_roll_offset == pytest.approx(ROLL_PER_TICK)
        # ... and the stale path freezes BOTH sides at once.
        held = sanitize(frame)
        t[0] += CONTROL_DT
        for side in ("left", "right"):
            out = mappers[side].action(copy.deepcopy(held[side]))
            assert out["gripper_vel"] == pytest.approx(0.0)
        assert mappers["left"]._wrist_roll_offset == pytest.approx(ROLL_PER_TICK)
        assert mappers["right"]._wrist_roll_offset == pytest.approx(0.0)
    # Sanitized values stay inside the controller validation contract, so a
    # stale-held frame can never trip a spurious release/rearm.
    assert WebSocketServer._controller_packets(held) is not None


def test_telemetry_coherent_counters_and_raw_bytes_untouched():
    """(12) Counters track the fix 1:1; raw bytes stay byte-identical.

    ``accepted`` counts the one stored frame, ``no_fresh`` counts every
    stale re-consume (exactly the ticks the CLI sanitizes), ``skipped``
    counts sequence gaps, and the retained ``last_observation`` is
    byte-identical to what was stored (capture/Teleop Trace/telemetry read
    the raw frame; only the control copy is sanitized).
    """
    server_clock = FakeClock()
    server = WebSocketServer(use_ssl=False, monotonic_clock=server_clock)
    owner = object()
    frame = _frame(7)
    assert server._store_controller_observation(frame, owner)
    assert server.get_input_counters()["accepted"] == 1
    assert server.get_fresh_observation() is not None
    assert server.get_last_consumed_input_metadata()["fresh"] is True
    for _ in range(3):
        server_clock.advance(CONTROL_DT)
        assert server.get_fresh_observation() is not None
        assert server.get_last_consumed_input_metadata()["fresh"] is False
    counters = server.get_input_counters()
    assert counters["accepted"] == 1
    assert counters["no_fresh"] == 3
    # Raw retained bytes untouched by any sanitization ...
    assert server.last_observation == frame
    held = sanitize(server.last_observation)
    assert held is not server.last_observation
    assert server.last_observation == frame
    for side in ("left", "right"):
        for key, value in frame[side].items():
            if key in ("joystickX", "trigger"):
                continue
            assert held[side][key] == value
    # ... and a re-sent sequence is rejected without touching ``accepted``.
    assert server._store_controller_observation(_frame(7), owner) is False
    counters = server.get_input_counters()
    assert counters["duplicate_or_stale"] == 1
    assert counters["accepted"] == 1
    # A sequence gap is accounted as skipped.
    assert server._store_controller_observation(_frame(10), owner) is True
    assert server.get_input_counters()["skipped"] == 2


def test_old_bug_would_still_integrate_without_sanitizer():
    """Negative old-bug regression: raw re-consumes integrate, sanitized do not.

    Feeds N=10 stale re-consumes down the OLD path (raw retained frame, no
    sanitizer) and the NEW path (production sanitizer). The old path keeps
    commanding +1.0 gripper velocity every tick and accumulates
    10 * ROLL_PER_TICK of wrist roll; the new path commands exactly 0.0 and
    accumulates exactly 0.0 additional roll. The server clock is held nearly
    still so all 10 re-consumes stay fresh=False inside the timeout window;
    only the mapper clock advances at the 30 Hz control cadence.
    """
    import numpy as np

    raw_frame = _frame(7)

    def drive(*, use_sanitizer):
        server_clock = FakeClock()
        server = WebSocketServer(use_ssl=False, monotonic_clock=server_clock)
        owner = object()
        assert server._store_controller_observation(copy.deepcopy(raw_frame), owner)
        holder = vr_processor.EEReferenceRotation()
        holder.rotation = np.eye(3)
        mapper = vr_processor.MapVRActionToRobotAction(
            motion_smoothing="Off", ee_reference=holder
        )
        gripper_vels = []
        t = [1_700_000_000.0]
        with patch.object(vr_processor.time, "time", lambda: t[0]):
            vr_obs = server.get_fresh_observation()
            assert server.get_last_consumed_input_metadata()["fresh"] is True
            t[0] += CONTROL_DT
            mapper.action(copy.deepcopy(vr_obs["right"]))
            for _ in range(N_OLD_BUG_TICKS):
                server_clock.advance(0.001)
                vr_obs = server.get_fresh_observation()
                assert server.get_last_consumed_input_metadata()["fresh"] is False
                control = sanitize(vr_obs) if use_sanitizer else vr_obs
                t[0] += CONTROL_DT
                out = mapper.action(copy.deepcopy(control["right"]))
                gripper_vels.append(float(out["gripper_vel"]))
        return gripper_vels, float(mapper._wrist_roll_offset)

    old_vels, old_roll = drive(use_sanitizer=False)
    new_vels, new_roll = drive(use_sanitizer=True)
    # OLD behavior (what the bug did): full gripper drive every stale tick
    # and a full ROLL_PER_TICK of roll accumulation every stale tick.
    assert old_vels == pytest.approx([FRESH_GRIPPER_VEL] * N_OLD_BUG_TICKS)
    assert old_roll == pytest.approx(N_OLD_BUG_TICKS * ROLL_PER_TICK)
    # NEW behavior (the fix): exactly zero on every stale tick.
    assert new_vels == pytest.approx([0.0] * N_OLD_BUG_TICKS)
    assert new_roll == pytest.approx(0.0)

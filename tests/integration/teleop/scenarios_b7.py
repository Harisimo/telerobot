"""B7 scenario pack ported from the disposable ``test_b7_integration_backend``.

Covers: Standard frozen behavior; Alternative digital gripper; Custom
trigger-engage clutch + digital gripper/roll + invalid fallback;
scheme/mapping transitions; reconnect/continuity; two-client ownership;
no-suspension release/rearm; runtime settings apply/reject; gripper-state
simulation; real-socket loopback; seeded randomized long run.

Placeholders documented for the later browser/supervisor tasks:
``b7_browser_smoke`` and ``b7_supervisor_takeover`` do nothing here -- the
real-browser component is a follow-up and leaves this seam intentionally.
"""

from __future__ import annotations

import math
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tests.integration.teleop import invariants as INV  # noqa: E402
from tests.integration.teleop.no_hardware import self_test as guard_self_test  # noqa: E402
from tests.integration.teleop.resolver import (  # noqa: E402
    invalid_custom_bindings,
    unknown_id_bindings,
    valid_trigger_clutch_bindings,
)
from tests.integration.teleop.scenarios import Violation, scenario  # noqa: E402

try:  # noqa: E402
    from telerobot.control_bindings import (
        alternative_control_bindings,
        effective_control_config,
        standard_control_bindings,
    )
    from telerobot.server.websocket_server import CONTROLLER_INPUT_TIMEOUT_SECONDS
except Exception:
    alternative_control_bindings = None
    effective_control_config = None
    standard_control_bindings = None
    CONTROLLER_INPUT_TIMEOUT_SECONDS = 0.3

GRIP_ZERO_EPS = 1e-6
ARM_HOLD_DEG = 1.0
ARM_MOVED_DEG = 0.5

# Production hold semantics modelled by the soak's fresh-engage rule.
# - MapVRActionToRobotAction.action
#   (src/telerobot/controller/vr_processor.py): ``control_enabled = enabled
#   or abs(deadzone(joystickX)) > 0`` with ``_deadzone`` threshold 0.15, i.e.
#   a deflected thumbstick drives the wrist "even when grip is not held".
#   Only control-enabled frames latch a new EE command.
# - LeRobot EEReferenceAndDelta.action
#   (lerobot .../robots/so_follower/robot_kinematic_processor.py): disabled
#   frames re-emit ``_command_when_disabled`` ("keep sending the same command
#   to avoid drift"), so joints keep converging toward the last enabled
#   command instead of freezing in place.  The re-emit is a bitwise copy, so
#   the latched command is bit-identical across disabled frames while no new
#   input takes effect.
# - EEReferenceAndDelta.reset (same file), reached via
#   Controller.release_teleop_input on every continuity loss / reset /
#   effective-mapping change / socket handoff, clears the
#   latched disabled command, so post-release disabled frames freeze exactly.
# The soak therefore tracks the production latch object itself: disabled
# frames before a fresh engage must re-emit the identical latch (any change
# means new input took effect) with decaying servo steps inside a bounded
# travel/frame budget; quiescence and any release return to exact hold.
ROLL_ENABLE_DEADZONE = 0.15
HOLD_SETTLE_FRAMES = 30
HOLD_QUIESCE_EPS_DEG = 1e-6
HOLD_STEP_EPS_DEG = 0.1
HOLD_TRAVEL_CAP_DEG = 15.0


def prod_control_enabled(out):
    """Mirror of production's per-frame control gate (see comment above)."""
    try:
        joy = abs(float(out.get("packet_joystickX", 0.0)))
    except (TypeError, ValueError):
        joy = 0.0
    return bool(out.get("packet_enabled")) or joy >= ROLL_ENABLE_DEADZONE


class DisabledSettleModel:
    """Harness model of production's disabled-frame hold (see comment above).

    Tracks the production EE-stage latch (read-only) across dispatched
    frames: control-enabled frames re-latch (motion allowed); disabled
    frames while ``need_rise`` is armed must re-emit the identical latch
    with decaying servo steps inside a bounded budget; quiescence or any
    production release returns to exact hold.
    """

    def __init__(self, stack):
        self.stack = stack
        self.latch = None
        self.left = 0
        self.prev_delta = 0.0
        self.travel = 0.0
        self.first_settle = True

    def sync_release(self):
        """Forget the allowance: production cleared its latch on release."""
        self.latch = None
        self.left = 0
        self.prev_delta = 0.0
        self.travel = 0.0
        self.first_settle = True

    def _read_latch(self):
        try:
            steps = getattr(self.stack.controller.processor, "steps", [])
        except Exception:
            return None
        for step in steps:
            if type(step).__name__ == "EEReferenceAndDelta":
                return getattr(step, "_command_when_disabled", None)
        return None

    @staticmethod
    def _key(latch):
        try:
            return bytes(latch.tobytes())
        except Exception:
            return None

    def check(self, *, out, prev_cmd, new_cmd, need_rise):
        """Check one dispatched frame; returns a list of violations."""
        stack = self.stack
        if prod_control_enabled(out):
            self.latch = self._key(self._read_latch())
            self.left = HOLD_SETTLE_FRAMES
            self.prev_delta = stack.max_pos_delta(new_cmd, prev_cmd)
            self.travel = 0.0
            self.first_settle = True
            return []
        delta = stack.max_pos_delta(new_cmd, prev_cmd)
        if not need_rise:
            self.latch = self._key(self._read_latch())
            self.left = HOLD_SETTLE_FRAMES
            self.prev_delta = delta
            self.travel = 0.0
            self.first_settle = True
            return []
        if self.latch is None or self.left <= 0:
            if delta >= ARM_HOLD_DEG:
                return [f"held input moved without fresh engage "
                        f"(pos_delta={delta:.3f})"]
            return []
        if self._key(self._read_latch()) != self.latch:
            return ["disabled frame changed the latched production EE command "
                    "(new input took effect without fresh engage)"]
        if delta < HOLD_QUIESCE_EPS_DEG:
            self.sync_release()
            return []
        if self.first_settle:
            # The first settling frame completes the excursion's in-flight
            # servo step toward the now-fixed latch; decay is enforced from
            # the second frame on (latch identity + travel cap still apply).
            self.first_settle = False
        elif delta > self.prev_delta + HOLD_STEP_EPS_DEG:
            return [f"disabled servo step grew ({self.prev_delta:.3f} -> "
                    f"{delta:.3f}); diverging from latched production command"]
        self.prev_delta = delta
        self.travel += delta
        if self.travel > HOLD_TRAVEL_CAP_DEG:
            return [f"disabled settling travel exceeded cap "
                    f"({self.travel:.3f} deg)"]
        self.left -= 1
        return []


def _require_bindings(ctx):
    if alternative_control_bindings is None or effective_control_config is None:
        ctx.fail("backend deps unavailable (skipped upstream)")


@scenario("b7_no_hardware_selftest", fast=True, description="guard trips on serial/SO-Follower")
def b7_no_hardware_selftest(ctx):
    results = guard_self_test()
    return {"guard": results}


@scenario("b7_standard", fast=True, description="Standard engage/release/gripper/roll/reset")
def b7_standard(ctx):
    _require_bindings(ctx)
    stack = ctx.stack
    base = [0.0, 0.0, 0.0]
    ctx.pump(ctx.neutral(), pos=base)
    ctx.check(ctx.stack.pump_log[-1]["outcome"] == "dispatched", "neutral handshake must dispatch")
    held = stack.robot.log[-1]

    mark = len(stack.robot.log)
    ctx.pump(ctx.press(), pos=base)
    out = ctx.pump(ctx.press(), pos=[0.02, 0.0, 0.0])
    ctx.check(out["outcome"] == "dispatched", "engage must dispatch")
    moved = stack.robot.log[-1]
    latch = stack.robot.log[mark]
    ctx.assert_moved(latch, moved, "engage delta must move arm")

    before = dict(stack.robot.log[-1])
    ctx.pump(ctx.neutral(), pos=[0.02, 0.0, 0.0])
    after = stack.robot.log[-1]
    ctx.assert_hold(before, after, "released frames must hold")
    ctx.check(abs(after["gripper.pos"] - before["gripper.pos"]) < 1e-6, "release must freeze gripper")

    for mode, sign in (("Press Trigger to Open", 1.0), ("Press Trigger to Close", -1.0)):
        accepted, changed, acked, _ = ctx.set_settings(gripper_trigger_mode=mode)
        ctx.check(accepted and acked, f"settings apply rejected for {mode}")
        ctx.engage(pos=base)
        ctx.pump({"grip": True, "trigger": 0.5, "buttonA": False, "buttonB": False, "joystickX": 0.0}, pos=base)
        pre = dict(stack.robot.log[-1])
        ctx.pump({"grip": True, "trigger": 1.0, "buttonA": False, "buttonB": False, "joystickX": 0.0}, pos=base)
        post = stack.robot.log[-1]
        delta = stack.grip_delta(pre, post)
        ctx.check(abs(delta) > GRIP_ZERO_EPS, f"{mode}: full press must move gripper")
        ctx.check(math.copysign(1.0, delta) == sign, f"{mode}: wrong gripper direction")
        full_step = abs(delta)
        ctx.pump({"grip": True, "trigger": 0.5, "buttonA": False, "buttonB": False, "joystickX": 0.0}, pos=base)
        pre_half = dict(stack.robot.log[-1])
        ctx.pump({"grip": True, "trigger": 0.75, "buttonA": False, "buttonB": False, "joystickX": 0.0}, pos=base)
        half_step = abs(stack.grip_delta(pre_half, stack.robot.log[-1]))
        ctx.check(half_step > GRIP_ZERO_EPS, "half press must move gripper")
        ctx.check(abs(half_step - full_step / 2.0) < full_step * 0.35, "analog linearity violated")
        ctx.pump(ctx.neutral(), pos=base)

    accepted, changed, acked, _ = ctx.set_settings(gripper_trigger_mode="Press Trigger to Open")
    ctx.check(accepted and acked, "settings apply rejected")
    ctx.engage(pos=base)
    ctx.pump({"grip": True, "trigger": 0.5, "buttonA": False, "buttonB": False, "joystickX": 0.0}, pos=base)
    pre = dict(stack.robot.log[-1])
    for _ in range(10):
        ctx.pump({"grip": True, "trigger": 0.5, "buttonA": False, "buttonB": False, "joystickX": 1.0}, pos=base)
    post = stack.robot.log[-1]
    roll_delta = float(post["wrist_roll.pos"]) - float(pre["wrist_roll.pos"])
    ctx.check(abs(roll_delta) > 1e-4, "sustained +X roll must move wrist_roll")
    ctx.check(roll_delta < 0.0, "positive stick must roll monotonically")
    ctx.pump(ctx.neutral(), pos=base)

    out = ctx.pump(ctx.press(), pos=base, action="reset")
    ctx.check(out["outcome"] == "reset_seen", "reset pulse must be observed")
    ctx.check(len(stack.reset_observed) == 1, "reset must be recorded once")
    # The pump runs the real bounded soft_reset trajectory (production
    # VR-loop parity): the pulse must converge to the connect-time start
    # pose within the backend 2.0 verification tolerance.
    obs = stack.robot.get_observation()
    ctx.check(
        stack.max_arm_delta(obs, stack.controller.initial_obs) <= 2.0,
        "reset pulse must converge to the connect-time start pose",
    )
    ctx.pump(ctx.neutral(), pos=base)
    ctx.engage(pos=base)
    mark = len(stack.robot.log)
    ctx.pump(ctx.press(), pos=[0.03, 0.0, 0.0])
    ctx.check(len(stack.robot.log) > mark, "post-reset engage must move")
    return {"ok": True}


@scenario("b7_trigger_clutch", fast=True, description="Custom trigger clutch pins gripper, gates arm")
def b7_trigger_clutch(ctx):
    _require_bindings(ctx)
    stack = ctx.stack
    ctx.pump(ctx.neutral(), pos=[0.0, 0.0, 0.0])
    accepted, changed, acked, outcome = ctx.set_settings(
        control_scheme="Custom", control_bindings=valid_trigger_clutch_bindings())
    ctx.check(accepted and acked and outcome["changed"], "clutch config must apply")
    physical_released = {"grip": False, "trigger": 0.0, "buttonA": False, "buttonB": False, "joystickX": 0.0}
    ctx.pump(physical_released, pos=[0.0, 0.0, 0.0])
    gripper_cmds = []
    arm_travel = 0.0
    pre = None
    for i in range(1, 7):
        physical = {"grip": False, "trigger": 1.0, "buttonA": False, "buttonB": False, "joystickX": 0.0}
        out = ctx.pump(physical, pos=[0.004 * i, 0.0, 0.0])
        ctx.check(out["outcome"] == "dispatched", "clutch frame must dispatch")
        ctx.check(abs(out["packet_trigger"] - 0.5) < 1e-9, "clutch must pin packet trigger at 0.5")
        ctx.check(out["packet_enabled"], "full trigger press must engage the clutch")
        cmd = stack.robot.log[-1]
        gripper_cmds.append(cmd["gripper.pos"])
        if pre is not None:
            arm_travel = max(arm_travel, stack.max_arm_delta(cmd, pre))
        pre = dict(cmd)
        violations = INV.check_all("trigger_as_clutch_keeps_gripper_neutral",
                                   clutch_pinned=True, grip_delta=0.0)
        ctx.check(not violations, "clutch invariant broken")
    for first, second in zip(gripper_cmds, gripper_cmds[1:]):
        ctx.check(abs(second - first) < GRIP_ZERO_EPS, "trigger-clutch: gripper must never move")
    ctx.check(arm_travel > 0.05, "arm must move while clutch engaged")
    before = dict(stack.robot.log[-1])
    for i in range(3):
        out = ctx.pump(physical_released, pos=[0.05 + 0.01 * i, 0.0, 0.0])
        ctx.check(out["outcome"] == "dispatched", "release frame must dispatch")
        ctx.check(not out["packet_enabled"], "released clutch must read disabled")
    after = stack.robot.log[-1]
    ctx.assert_hold(before, after, "released clutch must hold")
    return {"ok": True}


@scenario("b7_alternative_digital", fast=True, description="Alternative stick-Y gripper + speed scale + face roll")
def b7_alternative_digital(ctx):
    """E1 Alternative: thumbstick Y drives the analog gripper (up = open,
    down = close), A/B roll the wrist in opposite directions, thumbstick X
    is free, and the gripper speed scale applies to the stick demand."""
    _require_bindings(ctx)
    stack = ctx.stack
    normal_step = None
    for speed_mode in ("Normal", "Slow", "Fast"):
        ctx.pump(ctx.neutral(), pos=[0.0, 0.0, 0.0])
        accepted, changed, acked, _ = ctx.set_settings(
            control_scheme="Alternative", control_bindings=alternative_control_bindings(),
            gripper_speed_mode=speed_mode)
        ctx.check(accepted and acked, f"{speed_mode}: apply rejected")
        # Physical-regression gap (Quest 3 Alternative grip clutch): the
        # engage itself must report enabled AND move the arm, not just feed
        # the gripper/roll steps below.
        engage_out = ctx.engage(pos=[0.0, 0.0, 0.0])
        ctx.check(engage_out["outcome"] == "dispatched", f"{speed_mode}: engage frame must dispatch")
        ctx.check(engage_out["packet_enabled"] is True,
                  f"{speed_mode}: Alternative grip press must enable the packet")
        pressed = {"grip": True, "trigger": 0.5, "buttonA": False, "buttonB": False,
                   "joystickX": 0.0, "joystickY": 0.0}
        pre_move = dict(stack.robot.log[-1])
        move_out = ctx.pump(pressed, pos=[0.02, 0.0, 0.0])
        ctx.check(move_out["outcome"] == "dispatched", f"{speed_mode}: engage move must dispatch")
        ctx.check(move_out["packet_enabled"] is True,
                  f"{speed_mode}: held Alternative grip must stay enabled")
        ctx.assert_moved(pre_move, stack.robot.log[-1],
                         f"{speed_mode}: Alternative grip engage + move must move the arm")
        ctx.pump(pressed, pos=[0.0, 0.0, 0.0])

        def roll_delta(physical, settle=1, frames=4):
            # Sustained holds: the first frame after an input change can
            # carry a latch/IK transient, so one settle frame is discarded
            # and direction is measured over the following steady frames
            # (the same sustained methodology as the Standard roll check).
            for _ in range(settle):
                out = ctx.pump(physical, pos=[0.0, 0.0, 0.0])
                ctx.check(out["outcome"] == "dispatched", "roll step must dispatch")
            pre = dict(stack.robot.log[-1])
            for _ in range(frames):
                out = ctx.pump(physical, pos=[0.0, 0.0, 0.0])
                ctx.check(out["outcome"] == "dispatched", "roll step must dispatch")
            post = stack.robot.log[-1]
            return float(post["wrist_roll.pos"]) - float(pre["wrist_roll.pos"])

        left = roll_delta(dict(pressed, buttonB=True))
        ctx.check(left > 0.01, "sustained B must roll the wrist left")
        right = roll_delta(dict(pressed, buttonA=True))
        ctx.check(right < -0.01, "sustained A must roll the wrist right")
        # Cancel/hold frames inherit the prior slew's convergence tail, so
        # they drain first; the measured window must then hold still.
        both = roll_delta(dict(pressed, buttonA=True, buttonB=True), settle=4)
        ctx.check(abs(both) < 0.01, "A+B must cancel roll")
        neither = roll_delta(pressed, settle=4)
        ctx.check(abs(neither) < 0.01, "released faces must not roll")

        def step(physical):
            pre = dict(stack.robot.log[-1])
            out = ctx.pump(physical, pos=[0.0, 0.0, 0.0])
            ctx.check(out["outcome"] == "dispatched", "stick step must dispatch")
            return stack.grip_delta(pre, stack.robot.log[-1])

        open_delta = step(dict(pressed, joystickY=-1.0))
        ctx.check(open_delta > GRIP_ZERO_EPS, "stick up must open the gripper")
        close_delta = step(dict(pressed, joystickY=1.0))
        ctx.check(close_delta < -GRIP_ZERO_EPS, "stick down must close the gripper")
        center = step(dict(pressed, joystickY=0.0))
        ctx.check(abs(center) < GRIP_ZERO_EPS, "centered stick must be neutral")
        expected_ratio = {"Normal": 1.0, "Slow": 0.5, "Fast": 1.5}[speed_mode]
        if speed_mode == "Normal":
            normal_step = abs(open_delta)
        else:
            ctx.check(abs(abs(open_delta) - normal_step * expected_ratio) < normal_step * 0.35,
                      f"{speed_mode} ({expected_ratio}) must scale stick gripper velocity")
    return {"ok": True}


@scenario("b7_alternative_flip", fast=True, description="Alternative stick gripper flips with trigger mode")
def b7_alternative_flip(ctx):
    """E1 Alternative: the stick-Y wire value is mode-independent (up still
    synthesizes 1.0) while the backend gripper direction follows
    gripper_trigger_mode."""
    _require_bindings(ctx)
    ctx.pump(ctx.neutral(), pos=[0.0, 0.0, 0.0])
    ctx.set_settings(control_scheme="Alternative", control_bindings=alternative_control_bindings(),
                     gripper_trigger_mode="Press Trigger to Open")
    ctx.engage(pos=[0.0, 0.0, 0.0])
    up = {"grip": True, "trigger": 0.5, "buttonA": False, "buttonB": False,
          "joystickX": 0.0, "joystickY": -1.0}
    ctx.pump(up, pos=[0.0, 0.0, 0.0])
    ctx.check(ctx.stack.pump_log[-1]["packet_trigger"] == 1.0, "Stick-up must synth 1.0 under Open")
    pre = dict(ctx.stack.robot.log[-1])
    ctx.pump(up, pos=[0.0, 0.0, 0.0])
    ctx.check(ctx.stack.grip_delta(pre, ctx.stack.robot.log[-1]) > GRIP_ZERO_EPS,
              "stick-up must open under Open-mode")
    ctx.set_settings(control_scheme="Alternative", control_bindings=alternative_control_bindings(),
                     gripper_trigger_mode="Press Trigger to Close")
    ctx.pump(up, pos=[0.0, 0.0, 0.0])
    ctx.check(ctx.stack.pump_log[-1]["packet_trigger"] == 1.0, "Stick-up still synths 1.0 under Close")
    pre = dict(ctx.stack.robot.log[-1])
    ctx.pump(up, pos=[0.0, 0.0, 0.0])
    ctx.check(ctx.stack.grip_delta(pre, ctx.stack.robot.log[-1]) < -GRIP_ZERO_EPS,
              "stick-up must close under Close-mode")
    return {"ok": True}


@scenario("b7_scheme_change", fast=True, description="scheme changes release exactly once + hold")
def b7_scheme_change(ctx):
    _require_bindings(ctx)
    stack = ctx.stack
    base = [0.0, 0.0, 0.0]
    ctx.engage(pos=base)
    ctx.pump(ctx.press(), pos=[0.02, 0.0, 0.0])
    transitions = [
        {"control_scheme": "Alternative", "control_bindings": alternative_control_bindings()},
        {"control_scheme": "Standard", "control_bindings": standard_control_bindings()},
        {"control_scheme": "Custom", "control_bindings": valid_trigger_clutch_bindings()},
        {"control_scheme": "Custom", "control_bindings": invalid_custom_bindings()},
    ]
    for item in transitions:
        releases_before = stack.release_count
        mark = len(stack.robot.log)
        accepted, changed, acked, _ = ctx.set_settings(**item)
        ctx.check(accepted and acked, f"scheme apply rejected: {item['control_scheme']}")
        violations = INV.check_all("mapping_change_alone_causes_no_motion",
                                   log_before=mark, log_after=len(stack.robot.log))
        ctx.check(not violations, "scheme apply emitted motion")
        # Effective no-op (invalid Custom from Standard) releases nothing;
        # real effective changes release exactly once.
        if stack.release_count != releases_before:
            ctx.check(stack.release_count - releases_before == 1, "effective change must release exactly once")
        pre = dict(stack.robot.log[-1])
        out = ctx.pump(ctx.press(), pos=[0.04, 0.0, 0.0])
        if out["outcome"] == "dispatched":
            post = stack.robot.log[-1]
            ctx.assert_hold(pre, post, "held input after mapping change must not move")
    return {"ok": True}


@scenario("b7_draft_noop", fast=True, description="draft-only change releases nothing")
def b7_draft_noop(ctx):
    _require_bindings(ctx)
    stack = ctx.stack
    ctx.engage(pos=[0.0, 0.0, 0.0])
    releases_before = stack.release_count
    mark = len(stack.robot.log)
    accepted, changed, acked, outcome = ctx.set_settings(
        control_scheme="Standard", control_bindings=alternative_control_bindings())
    ctx.check(accepted and acked, "draft apply rejected")
    ctx.check(not outcome["changed"], "Standard must ignore the bindings draft")
    ctx.check(stack.release_count == releases_before, "draft-only edit must release nothing")
    ctx.check(len(stack.robot.log) == mark, "draft-only edit must emit nothing")
    return {"ok": True}


@scenario("b7_invalid_fallback", fast=True, description="invalid Custom falls back to Standard")
def b7_invalid_fallback(ctx):
    _require_bindings(ctx)
    stack = ctx.stack
    ctx.engage(pos=[0.0, 0.0, 0.0])
    for invalid in (invalid_custom_bindings(), unknown_id_bindings()):
        mark = len(stack.robot.log)
        accepted, changed, acked, _ = ctx.set_settings(control_scheme="Custom", control_bindings=dict(invalid))
        ctx.check(accepted and acked, "invalid drafts are storable/transportable")
        resolved = effective_control_config(
            stack.controller._runtime_control_scheme, stack.controller._runtime_control_bindings)
        violations = INV.check_all("invalid_custom_full_standard_fallback",
                                   effective_scheme=resolved[0], effective_bindings=resolved[1],
                                   standard_bindings=standard_control_bindings())
        ctx.check(not violations, "invalid Custom must fall back to Standard")
        ctx.check(len(stack.robot.log) == mark, "apply must emit no motion")
    return {"ok": True}


@scenario("b7_continuity", fast=True, description="close requires rearm; held input cannot move")
def b7_continuity(ctx):
    stack = ctx.stack
    base = [0.0, 0.0, 0.0]
    ctx.engage(pos=base)
    ctx.pump(ctx.press(), pos=[0.02, 0.0, 0.0])
    ctx.check(ctx.socket_loss("A"), "socket close must report release")
    mark = len(stack.robot.log)
    out = ctx.pump(None, owner="B",
                   direct_packet={"enabled": True, "pos": [0.5, 0.0, 0.0],
                                  "rot": [0.0, 0.0, 0.0, 1.0], "joystickX": 0.0, "trigger": 0.5})
    ctx.check(out["outcome"] == "rejected", "non-neutral frame after close must reject")
    ctx.check(len(stack.robot.log) == mark, "rejected frame must not move")
    out = ctx.pump(None, owner="B",
                   direct_packet={"enabled": False, "pos": [0.5, 0.0, 0.0],
                                  "rot": [0.0, 0.0, 0.0, 1.0], "joystickX": 0.0, "trigger": 0.5})
    ctx.check(out["outcome"] == "loss", "first fetch must consume the loss transition")
    out = ctx.pump(None, owner="B",
                   direct_packet={"enabled": False, "pos": [0.5, 0.0, 0.0],
                                  "rot": [0.0, 0.0, 0.0, 1.0], "joystickX": 0.0, "trigger": 0.5})
    ctx.check(out["outcome"] == "dispatched", "neutral rearm must dispatch")
    stack.resolver.require_fresh_engage = True
    stack.resolver.engaged = False
    pre = dict(stack.robot.log[-1])
    out = ctx.pump(ctx.press(), owner="B", pos=[0.5, 0.0, 0.0])
    ctx.check(out["outcome"] == "dispatched", "held frame dispatches disabled")
    ctx.check(not out["packet_enabled"], "held input must stay disabled")
    ctx.assert_hold(pre, stack.robot.log[-1], "held input must not move")
    ctx.pump(ctx.neutral(), owner="B", pos=[0.5, 0.0, 0.0])
    ctx.pump(ctx.press(), owner="B", pos=[0.5, 0.0, 0.0])
    pre = dict(stack.robot.log[-1])
    ctx.pump(ctx.press(), owner="B", pos=[0.52, 0.0, 0.0])
    ctx.assert_moved(pre, stack.robot.log[-1], "fresh engage must move")
    return {"ok": True}


@scenario("b7_two_client", fast=True, description="owner drives; non-owner rejected; handoff needs neutral")
def b7_two_client(ctx):
    stack = ctx.stack
    base = [0.0, 0.0, 0.0]
    ctx.pump(ctx.neutral(), owner="A", pos=base)
    ctx.pump(ctx.press(), owner="A", pos=base)
    mark = len(stack.robot.log)
    ctx.pump(ctx.press(), owner="A", pos=[0.02, 0.0, 0.0])
    ctx.check(len(stack.robot.log) > mark, "owner A must drive")
    mark = len(stack.robot.log)
    out = ctx.pump(ctx.press(), owner="B", pos=[0.05, 0.0, 0.0])
    violations = INV.check_all("non_owner_cannot_control_robot", outcome=out["outcome"],
                               log_grew=len(stack.robot.log) != mark)
    ctx.check(not violations, "non-owner B must be rejected without motion")
    b_settings = dict(stack.runtime_packet("B", gripper_trigger_mode="Press Trigger to Close"))
    ctx.check(not stack.server._accept_runtime_settings(b_settings, stack.owner("B")),
              "non-owner settings must be rejected")
    ctx.check(ctx.socket_loss("A"), "A disconnect must release")
    mark = len(stack.robot.log)
    out = ctx.pump(ctx.press(), owner="B", pos=[0.05, 0.0, 0.0])
    ctx.check(out["outcome"] == "rejected", "held enable on B must not move until fresh engage")
    ctx.pump(ctx.neutral(), owner="B", pos=[0.05, 0.0, 0.0])
    ctx.pump(ctx.press(), owner="B", pos=[0.05, 0.0, 0.0])
    pre = dict(stack.robot.log[-1])
    ctx.pump(ctx.press(), owner="B", pos=[0.07, 0.0, 0.0])
    ctx.assert_moved(pre, stack.robot.log[-1], "B must drive after neutral handoff")
    mark = len(stack.robot.log)
    out = ctx.pump(None, owner="A",
                   direct_packet={"enabled": True, "pos": [0.9, 0.0, 0.0],
                                  "rot": [0.0, 0.0, 0.0, 1.0], "joystickX": 0.0, "trigger": 0.5})
    ctx.check(out["outcome"] == "rejected" and len(stack.robot.log) == mark, "stale A frames rejected")
    return {"ok": True}


@scenario("b7_no_suspension", fast=True,
           description="no suspension gate: engage flows, loss releases + rearms cleanly")
def b7_no_suspension(ctx):
    """Arc-era successor of the retired calibration-suspension scenario.

    The server suspension plumbing is removed from production (the mapping
    editor suspends page-locally instead, with no backend protocol), so the
    backend must never suppress engaged frames: engage dispatches and moves,
    a socket loss releases, a neutral rearm dispatches and holds, and a
    fresh engage moves again.
    """
    stack = ctx.stack
    base = [0.0, 0.0, 0.0]
    ctx.check(not hasattr(stack.server, "_set_calibration_suspension"),
              "server must not expose a calibration-suspension entry point")
    ctx.check(not hasattr(stack.server, "_calibration_suspension_sockets"),
              "server must not track calibration-suspension sockets")
    ctx.engage(pos=base)
    out = ctx.pump(ctx.press(), pos=[0.02, 0.0, 0.0])
    ctx.check(out["outcome"] == "dispatched", "engaged frame must dispatch (never suspended)")
    ctx.check(out["outcome"] != "suspended", "pump must not report a suspension outcome")
    ctx.assert_moved(stack.robot.log[-2], stack.robot.log[-1], "engaged frame must move")
    pre = dict(stack.robot.log[-1])
    ctx.check(ctx.socket_loss("A"), "socket close must report release")
    out = ctx.pump(None, owner="A",
                   direct_packet={"enabled": True, "pos": [0.06, 0.0, 0.0],
                                  "rot": [0.0, 0.0, 0.0, 1.0], "joystickX": 0.0, "trigger": 0.5})
    ctx.check(out["outcome"] == "rejected", "held enable after loss must not move until rearm")
    out = ctx.pump(None, owner="A",
                   direct_packet={"enabled": False, "pos": [0.06, 0.0, 0.0],
                                  "rot": [0.0, 0.0, 0.0, 1.0], "joystickX": 0.0, "trigger": 0.5})
    ctx.check(out["outcome"] in ("loss", "dispatched"), "neutral rearm must be accepted")
    if out["outcome"] == "loss":
        out = ctx.pump(ctx.neutral(), owner="A", pos=[0.06, 0.0, 0.0])
        ctx.check(out["outcome"] == "dispatched", "neutral rearm must dispatch")
    ctx.assert_hold(pre, stack.robot.log[-1], "rearm must hold pose")
    ctx.pump(ctx.neutral(), owner="A", pos=[0.06, 0.0, 0.0])
    ctx.pump(ctx.press(), owner="A", pos=[0.06, 0.0, 0.0])
    pre = dict(stack.robot.log[-1])
    ctx.pump(ctx.press(), owner="A", pos=[0.08, 0.0, 0.0])
    ctx.assert_moved(pre, stack.robot.log[-1], "fresh engage after rearm must move")
    return {"ok": True}


@scenario("b7_gripper_sim", fast=True, description="gripper positions, directions, clipping")
def b7_gripper_sim(ctx):
    _require_bindings(ctx)
    stack = ctx.stack
    base = [0.0, 0.0, 0.0]
    ctx.check(abs(stack.robot.gripper_sim - 50.0) < 1e-9, "gripper sim must start at 50")

    def engage():
        ctx.pump(ctx.neutral(), pos=base)
        ctx.pump(ctx.press(), pos=base)
        ctx.pump({"grip": True, "trigger": 0.5, "buttonA": False, "buttonB": False, "joystickX": 0.0}, pos=base)

    engage()
    for target in (0.0, 25.0, 50.0, 75.0, 100.0):
        for _ in range(400):
            if abs(stack.robot.gripper_sim - target) < 2.0:
                break
            err = target - stack.robot.gripper_sim
            trigger = min(1.0, max(0.0, 0.5 + err * 0.02))
            out = ctx.pump({"grip": True, "trigger": trigger, "buttonA": False,
                            "buttonB": False, "joystickX": 0.0}, pos=base)
            ctx.check(out["outcome"] == "dispatched", "gripper drive must dispatch")
        ctx.check(abs(stack.robot.gripper_sim - target) < 4.0, f"gripper sim must reach ~{target}")
    for _ in range(120):
        ctx.pump({"grip": True, "trigger": 1.0, "buttonA": False, "buttonB": False, "joystickX": 0.0}, pos=base)
    ctx.check(stack.robot.gripper_sim <= 100.0, "gripper sim clipped at 100")
    for _ in range(240):
        ctx.pump({"grip": True, "trigger": 0.0, "buttonA": False, "buttonB": False, "joystickX": 0.0}, pos=base)
    ctx.check(stack.robot.gripper_sim >= 0.0, "gripper sim clipped at 0")
    return {"ok": True}


@scenario("b7_malformed_input", fast=True, description="malformed physical input fails neutral")
def b7_malformed_input(ctx):
    stack = ctx.stack
    ctx.pump(ctx.neutral(), pos=[0.0, 0.0, 0.0])
    for bad in ({"grip": "yes", "trigger": "full", "buttonA": 1, "buttonB": None, "joystickX": "left"},
                {"grip": False, "trigger": float("nan"), "buttonA": False, "buttonB": False, "joystickX": float("inf")},
                {"grip": False, "trigger": 9.0, "buttonA": False, "buttonB": False, "joystickX": -9.0}):
        out = ctx.pump(dict(bad), pos=[0.0, 0.0, 0.0])
        ctx.check(out["outcome"] == "dispatched", "malformed frame still dispatches neutrally")
        violations = INV.check_all("malformed_physical_input_fails_neutral",
                                   packet_enabled=out.get("packet_enabled"),
                                   packet_trigger=out.get("packet_trigger"),
                                   packet_joystickX=out.get("packet_joystickX"))
        ctx.check(not violations, f"malformed input must fail neutral: {bad}")
    return {"ok": True}


@scenario("b7_real_socket", fast=True, description="real TCP loopback handshake + engage")
def b7_real_socket(ctx):
    import asyncio as _asyncio
    import json as _json

    try:
        import websockets  # noqa: F401
        from websockets.asyncio.server import serve as _serve
        from websockets.asyncio.client import connect as _connect
    except ImportError:
        ctx.fail("websockets unavailable (skipped upstream)")

    from unittest import mock as _mock

    from telerobot.controller import vr_processor as _vr  # noqa: E402
    from telerobot.controller.controller import SingleController as _SC  # noqa: E402
    from telerobot.server.websocket_server import WebSocketServer as _WSS  # noqa: E402

    from tests.integration.teleop.backend_stack import FakeClock, FakeFrameTime, arm_cfg, teleop_cfg  # noqa: E402
    from tests.integration.teleop.fake_robot import FakeRobotActionSink as _Sink  # noqa: E402

    async def _run():
        server_clock = FakeClock()
        server = _WSS(use_ssl=False, monotonic_clock=server_clock)
        robot = _Sink()
        cfg = __import__("types").SimpleNamespace(
            arms={"right": arm_cfg()}, teleop=teleop_cfg(),
            joint_movement_clamp="Off", end_effector_movement_clamp="Off")
        controller = _SC(robot, cfg)
        frame_time = FakeFrameTime()
        keeper = _mock.patch.object(_vr.time, "time", new=frame_time)
        keeper.start()
        try:
            def packet(enabled, pos, trigger=0.5, joystickX=0.0):
                return {"enabled": enabled, "pos": list(pos), "rot": [0.0, 0.0, 0.0, 1.0],
                        "joystickX": joystickX, "trigger": trigger}

            frames = [
                {"action": "none", "left": packet(False, [0, 0, 0]), "right": packet(False, [0, 0, 0]), "sequence": 1},
                {"action": "none", "left": packet(True, [0, 0, 0]), "right": packet(True, [0, 0, 0]), "sequence": 2},
                {"action": "none", "left": packet(True, [0.02, 0, 0]), "right": packet(True, [0.02, 0, 0]), "sequence": 3},
            ]
            async with _serve(server.on_observation_received, "127.0.0.1", 0) as ws_server:
                port = ws_server.sockets[0].getsockname()[1]

                async def tick():
                    await _asyncio.sleep(0.05)
                    server_clock.advance(1.0 / 30.0)
                    frame_time.advance(1.0 / 30.0)
                    vr_obs = server.get_fresh_observation()
                    if server.consume_input_loss_transition():
                        vr_obs = None
                        controller.release_teleop_input()
                    if vr_obs is not None:
                        controller.process_vr_observation(
                            {"right": vr_obs["right"], "left": vr_obs["left"]})

                async with _connect(f"ws://127.0.0.1:{port}") as client:
                    for item in frames:
                        await client.send(_json.dumps(item))
                        await tick()
                await tick()
            return list(robot.log)
        finally:
            keeper.stop()

    actions = _asyncio.run(_run())
    ctx.check(len(actions) >= 2, "socket handshake + engage must dispatch")
    travel = max(abs(float(actions[-1][k]) - float(actions[0][k]))
                 for k in ("shoulder_pan.pos", "shoulder_lift.pos", "elbow_flex.pos",
                           "wrist_flex.pos", "wrist_roll.pos"))
    ctx.check(travel > ARM_MOVED_DEG, "engaged socket delta must move the arm")
    return {"ok": True, "actions": len(actions)}


@scenario("b7_roll_settle_hold", fast=True,
          description="roll-latched settle converges without fresh engage")
def b7_roll_settle_hold(ctx):
    """Regression for the soak false-violation class (seed 20260917 frame
    82365, ``held input moved without fresh engage`` with pos_delta=1.2596 on
    the centering frame; seed 4242 frame 282187, same signature).

    A thumbstick excursion while ``need_rise`` is armed latches a production
    EE command (control-enabled via roll, even with the packet disengaged);
    the following centered frames legitimately servo toward that identical
    latch.  The pre-fix exact-hold model raised on the centering frame; the
    fixed :class:`DisabledSettleModel` allows the bounded convergence and
    returns to exact hold after quiescence and after any release.
    """
    _require_bindings(ctx)
    stack = ctx.stack
    model = DisabledSettleModel(stack)
    need_rise = True
    base = [0.0, 0.0, 0.0]
    ctx.pump(ctx.neutral(), pos=base)
    accepted, changed, acked, _ = ctx.set_settings(
        control_scheme="Alternative",
        control_bindings=alternative_control_bindings())
    ctx.check(accepted and acked, "alternative apply rejected")
    # Sculpt out to an extended pose so the later unwind is measurable.
    ctx.pump(ctx.neutral(), pos=base)
    ctx.pump(ctx.press(), pos=base)
    far = [0.45, -0.25, 0.0]
    for i in range(1, 11):
        frac = i / 10.0
        ctx.pump(ctx.press(), pos=[far[0] * frac, far[1] * frac, 0.0])
    # Arm need_rise exactly like the soak: socket loss + neutral rearm.
    model.sync_release()
    ctx.check(ctx.socket_loss("A"), "socket close must report release")
    out = ctx.pump(ctx.neutral(), pos=list(far))
    ctx.check(out["outcome"] == "loss",
              "first fetch must consume the loss transition")
    out = ctx.pump(ctx.neutral(), pos=list(far))
    ctx.check(out["outcome"] == "dispatched" and not out["packet_enabled"],
              "neutral rearm must dispatch disabled")
    last = dict(stack.robot.log[-1])

    def drive(physical, pos):
        """Pump one dispatched frame through the shared fresh-engage model."""
        nonlocal last
        out = ctx.pump(dict(physical), pos=list(pos))
        ctx.check(out["outcome"] == "dispatched",
                  f"frame must dispatch ({out.get('outcome')})")
        violations = model.check(out=out, prev_cmd=last,
                                 new_cmd=stack.robot.log[-1],
                                 need_rise=need_rise)
        ctx.check(not violations, f"fresh-engage model tripped: {violations}")
        delta = stack.max_pos_delta(stack.robot.log[-1], last)
        last = dict(stack.robot.log[-1])
        return out, delta

    def cold(roll=None):
        physical = {"grip": False, "trigger": 0.5, "buttonA": False,
                    "buttonB": False, "joystickX": 0.0, "joystickY": 0.0}
        # E1.4 Alternative swap: A (face_primary) rolls right, B rolls left,
        # so the labels below drive the opposite buttons from before.
        if roll == "left":
            physical["buttonB"] = True
        elif roll == "right":
            physical["buttonA"] = True
        return physical

    # Roll whip with simultaneous hand drift so the arm lags the swinging
    # wrist target (mirrors the soak excursion that preceded frame 82365).
    # E1 Alternative rolls on the face buttons (thumbstick X is free), so
    # the whip drives digital roll.
    hand = list(far)
    for roll in ["left"] * 4 + ["right"] * 2 + ["left"] * 2:
        hand[0] = round(hand[0] + 0.01, 4)
        hand[1] = round(hand[1] - 0.005, 4)
        out, _ = drive(cold(roll), hand)
        ctx.check(not out["packet_enabled"],
                  "released grip must stay disengaged through the whip")
    # Center the stick: bounded servo convergence, no fresh engage.
    peak = 0.0
    for _ in range(12):
        out, delta = drive(cold(), hand)
        ctx.check(not out["packet_enabled"],
                  "centered stick must stay disengaged")
        peak = max(peak, delta)
    ctx.check(peak >= ARM_HOLD_DEG,
              f"settle must be non-vacuous (peak={peak:.3f}); "
              "otherwise this scenario cannot discriminate the pre-fix "
              "exact-hold rule that raised on the soak centering frame")
    # Drain to quiescence; exact hold resumes afterwards (moved hand included).
    for _ in range(HOLD_SETTLE_FRAMES):
        if model.latch is None:
            break
        drive(cold(), hand)
    ctx.check(model.latch is None, "settle must reach quiescence")
    hand[0] = round(hand[0] + 0.02, 4)
    _, delta = drive(cold(), hand)
    ctx.check(delta < ARM_HOLD_DEG,
              f"quiescent disabled frame must hold (delta={delta:.3f})")
    # A release returns to exact hold even with a moved hand.
    model.sync_release()
    ctx.check(ctx.socket_loss("A"), "socket close must report release")
    out = ctx.pump(ctx.neutral(), pos=list(hand))
    ctx.check(out["outcome"] == "loss",
              "first fetch must consume the loss transition")
    last = dict(stack.robot.log[-1])
    hand[0] = round(hand[0] + 0.02, 4)
    _, delta = drive(ctx.neutral(), hand)
    ctx.check(delta < ARM_HOLD_DEG,
              f"post-release disabled frame must hold (delta={delta:.3f})")
    # A genuine fresh engage still moves.
    ctx.pump(ctx.neutral(), pos=list(hand))
    last = dict(stack.robot.log[-1])
    ctx.pump(ctx.press(), pos=list(hand))
    out = ctx.pump(ctx.press(), pos=[hand[0] + 0.03, hand[1], 0.0])
    ctx.check(out["packet_enabled"], "fresh grip engage must enable")
    ctx.assert_moved(last, stack.robot.log[-1], "fresh engage must move")
    return {"ok": True, "settle_peak": round(peak, 4)}


@scenario("b7_long_run", fast=False, description="seeded randomized long run (soak)")
def b7_long_run(ctx):
    import random as _random

    _require_bindings(ctx)
    stack = ctx.stack
    seed = int(getattr(ctx, "seed", 20260917))
    target_frames = int(getattr(ctx, "frames_target", 6000) or 6000)
    rng = _random.Random(seed)
    started_wall = time.monotonic()
    hand = [0.0, 0.0, 0.0]
    physical = dict(ctx.neutral())
    owner_name = "A"
    stats = {"dispatched": 0, "rejected": 0, "loss": 0, "releases": 0,
             "engages": 0, "scheme_changes": 0,
             "handoffs": 0, "resets": 0, "invalid_drafts": 0,
             "rise": 0, "fall": 0}
    # Per-owner frame sequences: the server tracks sequence per connection,
    # so each owner's counter restarts independently (an ownership handoff
    # must not be checked as one global stream).
    seq_by_owner = {}
    need_rise = True
    was_eng = False
    release_count_at_dispatch = stack.release_count
    last_cmd = None
    settle = DisabledSettleModel(stack)

    def check_motion(out, context):
        nonlocal last_cmd, release_count_at_dispatch
        cmd = stack.robot.log[-1]
        released = stack.release_count != release_count_at_dispatch
        if released:
            # Production ran release_teleop_input (continuity loss / reset /
            # effective-mapping change / socket handoff), which
            # resets the EE stage latch (EEReferenceAndDelta.reset clears
            # _command_when_disabled), so any convergence allowance ends here.
            settle.sync_release()
            release_count_at_dispatch = stack.release_count
        if last_cmd is None:
            last_cmd = dict(cmd)
            if not released:
                violations = settle.check(out=out, prev_cmd=last_cmd,
                                          new_cmd=cmd, need_rise=need_rise)
                if violations:
                    raise Violation(f"{context}: {violations[0]}",
                                    context={"frame": context})
            return
        pos_delta = stack.max_pos_delta(cmd, last_cmd)
        grip_d = stack.grip_delta(last_cmd, cmd)
        effective = stack.resolver.effective
        if effective[1].get("trigger") == "engage":
            violations = INV.check_all("trigger_as_clutch_keeps_gripper_neutral",
                                       clutch_pinned=True, grip_delta=grip_d)
            if violations:
                raise Violation(f"{context}: {violations[0]}", context={"frame": context})
        if released:
            if pos_delta >= ARM_HOLD_DEG:
                raise Violation(f"{context}: post-release dispatch must relatch-hold",
                                context={"frame": context})
        else:
            violations = settle.check(out=out, prev_cmd=last_cmd, new_cmd=cmd,
                                      need_rise=need_rise)
            if violations:
                raise Violation(f"{context}: {violations[0]}", context={"frame": context})
        bindings = effective[1]
        hold = stack.resolver.gripper_hold
        if hold is not None:
            violations = INV.check_all("no_stale_gripper_command",
                                       packet_trigger=out["packet_trigger"],
                                       gripper_hold_value=hold["value"])
            if violations:
                raise Violation(f"{context}: {violations[0]}", context={"frame": context})
        elif not stack.resolver._inputs_for_action("gripper_analog"):
            digital_grip = any(
                stack.resolver._digital_active(entry, physical)
                for entry in (stack.resolver._inputs_for_action("gripper_open")
                              + stack.resolver._inputs_for_action("gripper_close")))
            if not digital_grip:
                violations = INV.check_all("no_stale_gripper_command",
                                           packet_trigger=out["packet_trigger"],
                                           gripper_hold_value=None)
                if violations:
                    raise Violation(f"{context}: {violations[0]}", context={"frame": context})
        digital_roll = any(
            stack.resolver._digital_active(entry, physical)
            for entry in (stack.resolver._inputs_for_action("wrist_roll_left")
                          + stack.resolver._inputs_for_action("wrist_roll_right")))
        if (not digital_roll
                and bindings.get("thumbstick_x") != "wrist_roll_analog"
                and bindings.get("thumbstick_y") != "wrist_roll_analog"):
            violations = INV.check_all("no_stale_wrist_roll_command",
                                       packet_joystickX=out["packet_joystickX"])
            if violations:
                raise Violation(f"{context}: {violations[0]}", context={"frame": context})
        last_cmd = dict(cmd)

    def note_enabled(enabled):
        nonlocal need_rise, was_eng
        if enabled and not was_eng:
            stats["rise"] += 1
            stats["engages"] += 1
            need_rise = False
        elif not enabled and was_eng:
            stats["fall"] += 1
        was_eng = enabled

    def note_event_drop():
        nonlocal was_eng
        if was_eng:
            stats["fall"] += 1
        was_eng = False

    def do_motion(pump_action="none"):
        nonlocal need_rise, was_eng, last_cmd
        out = ctx.pump(dict(physical), owner=owner_name, pos=list(hand), action=pump_action)
        seq_by_owner.setdefault(owner_name, []).append(stack._seq.get(owner_name, 0))
        if out["outcome"] == "dispatched":
            stats["dispatched"] += 1
            note_enabled(bool(out.get("packet_enabled")))
            if len(stack.robot.log):
                check_motion(out, f"frame {frame}")
        elif out["outcome"] in ("rejected", "no_fresh", "controller_rejected"):
            stats["rejected"] += 1
        elif out["outcome"] == "loss":
            stats["loss"] += 1
            stats["releases"] += 1
            note_event_drop()
            need_rise = True
            if stack.robot.log:
                last_cmd = dict(stack.robot.log[-1])
        elif out["outcome"] == "reset_seen":
            stats["resets"] += 1
            stats["releases"] += 1
            note_event_drop()
            if stack.robot.log:
                last_cmd = dict(stack.robot.log[-1])
        return out

    def ensure_claim():
        owner = stack.owner(owner_name)
        for _ in range(3):
            if (stack.server._observation_owner is owner and not stack.server._input_loss_pending):
                break
            physical.update(stack.neutral_claim_physical())
            do_motion()

    frame = 0
    while frame < target_frames:
        frame += 1
        roll = rng.random()
        if roll < 0.55:
            if rng.random() < 0.10:
                physical["grip"] = not physical["grip"]
            if rng.random() < 0.30:
                physical["trigger"] = round(rng.uniform(0.0, 1.0), 3)
            if rng.random() < 0.15:
                physical["joystickX"] = round(rng.uniform(-1.0, 1.0), 3)
            if rng.random() < 0.10:
                physical["buttonA"] = not physical["buttonA"]
            if rng.random() < 0.10:
                physical["buttonB"] = not physical["buttonB"]
            if rng.random() < 0.50:
                hand[0] = round(hand[0] + rng.uniform(-0.01, 0.01), 4)
                hand[1] = round(hand[1] + rng.uniform(-0.005, 0.005), 4)
            pump_action = "reset" if rng.random() < 0.004 else "none"
            out = do_motion(pump_action)
            if out["outcome"] == "reset_seen":
                obs = stack.robot.get_observation()
                if stack.max_arm_delta(obs, stack.controller.initial_obs) > 2.0:
                    raise Violation(f"frame {frame}: reset did not converge to start pose",
                                    context={"frame": frame})
        elif roll < 0.65:
            _pumps_before = stack.logical_frames
            ensure_claim()
            _apply_mark = len(stack.robot.log)
            choice = rng.random()
            if choice < 0.3:
                item = {"control_scheme": "Standard", "control_bindings": standard_control_bindings()}
            elif choice < 0.5:
                item = {"control_scheme": "Alternative", "control_bindings": alternative_control_bindings()}
            elif choice < 0.7:
                item = {"control_scheme": "Custom", "control_bindings": valid_trigger_clutch_bindings()}
            else:
                item = {"control_scheme": "Custom", "control_bindings": invalid_custom_bindings()}
                stats["invalid_drafts"] += 1
            accepted, changed, acked, outcome = stack.apply_runtime(owner_name, **item)
            if not (accepted and acked):
                raise Violation(f"frame {frame}: settings apply rejected",
                                context={"frame": frame})
            stats["scheme_changes"] += 1
            if len(stack.robot.log) != _apply_mark:
                raise Violation(f"frame {frame}: scheme apply emitted motion",
                                context={"frame": frame})
            if outcome["changed"]:
                stats["releases"] += 1
                need_rise = True
                note_event_drop()
            if stack.logical_frames == _pumps_before:
                stack.logical_frames += 1
        elif roll < 0.72:
            # Retired calibration slot: the server suspension plumbing is
            # removed from production, so this event now exercises the same
            # release + neutral-rearm machinery through a continuity loss
            # (socket close, neutral rearm, fresh-engage requirement), which
            # is the supported backend path for suspend/resume.
            ctx.socket_loss(owner_name)
            stats["loss"] += 1
            stats["releases"] += 1
            need_rise = True
            note_event_drop()
            physical.update(stack.neutral_claim_physical())
            out = do_motion()
            if out["outcome"] not in ("loss", "dispatched", "rejected",
                                      "no_fresh", "controller_rejected"):
                raise Violation(f"frame {frame}: unexpected rearm outcome {out['outcome']!r}",
                                context={"frame": frame})
        elif roll < 0.80:
            ctx.socket_loss(owner_name)
            stats["loss"] += 1
            stats["releases"] += 1
            need_rise = True
            note_event_drop()
            if rng.random() < 0.5:
                physical.update(stack.neutral_claim_physical())
                out = do_motion()
                if out["outcome"] == "loss":
                    stats["loss"] += 1
            else:
                before = len(stack.robot.log)
                out = stack.pump(dict(physical), owner_name=owner_name, pos=list(hand))
                if out["outcome"] == "dispatched":
                    if out.get("packet_enabled", True):
                        raise Violation(f"frame {frame}: held input moved without rearm",
                                        context={"frame": frame})
                    check_motion(out, f"frame {frame}")
                    note_enabled(bool(out.get("packet_enabled")))
                elif len(stack.robot.log) != before:
                    raise Violation(f"frame {frame}: rejected frame moved", context={"frame": frame})
        elif roll < 0.86:
            ctx.socket_loss(owner_name)
            stats["loss"] += 1
            stats["releases"] += 1
            owner_name = "B" if owner_name == "A" else "A"
            stats["handoffs"] += 1
            physical = dict(stack.neutral_claim_physical())
            need_rise = True
            note_event_drop()
            stack.logical_frames += 1
        else:
            stack.server_clock.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS + 0.05)
            stack.frame_time.advance(CONTROLLER_INPUT_TIMEOUT_SECONDS + 0.05)
            vr_obs = stack.server.get_fresh_observation()
            if vr_obs is not None:
                raise Violation(f"frame {frame}: stale observation after timeout",
                                context={"frame": frame})
            if stack.server.consume_input_loss_transition():
                stack.controller.release_teleop_input()
                stats["loss"] += 1
                stats["releases"] += 1
            need_rise = True
            note_event_drop()
            if stack.robot.log:
                last_cmd = dict(stack.robot.log[-1])
            stack.logical_frames += 1
        if not (0.0 <= stack.robot.gripper_sim <= 100.0):
            raise Violation(f"frame {frame}: gripper sim out of range", context={"frame": frame})

    duration_s = time.monotonic() - started_wall
    violations = INV.check_all("no_duplicate_engage_rising_edge", rises=stats["rise"], falls=stats["fall"])
    if violations:
        raise Violation(violations[0], context={"stats": stats})
    for side, stream in seq_by_owner.items():
        violations = INV.check_all("sequence_numbers_monotonic", sequences=stream)
        if violations:
            raise Violation(f"owner {side}: {violations[0]}", context={"stats": stats})
    return {"seed": seed, "frames": stack.logical_frames, "duration_s": duration_s, **stats}


@scenario("b7_browser_smoke", fast=False, description="PLACEHOLDER for the later real-browser task")
def b7_browser_smoke(ctx):
    """Placeholder: real-browser automation is a follow-up task (clean seam)."""
    return {"placeholder": True, "note": "real-browser component is a follow-up; not run here"}


@scenario("b7_supervisor_takeover", fast=False, description="PLACEHOLDER for the later supervisor/HIL task")
def b7_supervisor_takeover(ctx):
    """Placeholder: supervisor/HIL takeover is a later task (seam only)."""
    return {"placeholder": True, "note": "HIL takeover (fake policy, takeover events) is a later task"}


def run_scenario(name, stack, *, seed=0, frames=0):
    """Run one registered scenario against an existing stack."""
    from tests.integration.teleop.scenarios import SCENARIO_REGISTRY, ScenarioContext

    func = SCENARIO_REGISTRY[name]
    ctx = ScenarioContext(stack, name=name, seed=seed)
    ctx.seed = seed
    ctx.frames_target = int(frames or 0)
    return func(ctx)

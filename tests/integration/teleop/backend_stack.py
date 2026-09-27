"""Real backend stack assembly for the hardwareless teleop harness.

Real: ``WebSocketServer(use_ssl=False)``, ``SingleController`` (with the
real ``build_vr_to_arm_processor`` + ``build_kinematics`` pipeline),
``effective_control_config`` resolution.

Fake: :class:`FakeRobotActionSink`, :class:`BrowserResolverMirror`,
logic clocks (accelerated) or wall-clock pacing (realtime 30 Hz mode for
later browser integration).

Faithful minimum of the real teleop loop (``src/telerobot/cli.py``):
``last_runtime_settings`` -> ``controller.update_runtime_settings`` ->
``server.acknowledge_runtime_settings`` -> ``get_fresh_observation`` ->
``consume_input_loss_transition`` -> ``controller.release_teleop_input``
-> ``controller.process_vr_observation`` (one robot action) -> result
writer.  SHORTCUTS (documented): shared-file sync
(``runtime_settings.yaml`` read/write) and the result-file writer are
skipped; clamp updates are not exercised (clamps stay ``Off``); dataset /
capture / camera / telemetry / haptic paths are skipped; loop-rate
duplicate dispatch of an unchanged frame is elided.  The reset pulse runs
the REAL ``controller.soft_reset`` trajectory back to the connect-time
start pose (mirroring production's VR-loop reset closure) with accelerated
timing (``duration_s=0.06, steps=3``) so the suite stays fast; the
trajectory shape and fail-closed semantics are unchanged.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tests.integration.teleop import no_hardware  # noqa: E402
from tests.integration.teleop.fake_robot import (  # noqa: E402
    ARM_JOINT_KEYS,
    ARM_POS_KEYS,
    FakeRobotActionSink,
)
from tests.integration.teleop.resolver import BrowserResolverMirror  # noqa: E402

try:  # noqa: E402
    from telerobot.config import (
        gripper_speed_scale_for_mode,
        normalize_gripper_speed_mode,
        normalize_wrist_roll_speed_mode,
        wrist_roll_speed_scale_for_mode,
    )
    from telerobot.control_bindings import (
        effective_control_config,
        normalize_control_bindings,
        normalize_control_scheme,
        standard_control_bindings,
    )
    from telerobot.controller.controller import SingleController  # noqa: E402
    from telerobot.controller import vr_processor as _vr_processor_module  # noqa: E402
    from telerobot.server.websocket_server import (  # noqa: E402
        CONTROLLER_INPUT_TIMEOUT_SECONDS,
        WebSocketServer,
    )
except Exception:
    effective_control_config = None
    normalize_control_bindings = None
    normalize_control_scheme = None
    standard_control_bindings = None

    def _fallback_gripper_scale(mode):
        return {"Slow": 0.625, "Normal": 1.25, "Fast": 1.875}.get(mode, 1.25)

    def _fallback_normalize_gripper(mode):
        return mode if mode in ("Slow", "Normal", "Fast") else "Normal"

    def _fallback_normalize_wrist(mode):
        return mode if mode in ("Slow", "Normal", "Fast") else "Normal"

    def _fallback_wrist_scale(mode):
        return {"Slow": 1.125, "Normal": 1.5, "Fast": 1.875}.get(
            _fallback_normalize_wrist(mode), 1.5
        )

    gripper_speed_scale_for_mode = _fallback_gripper_scale
    normalize_gripper_speed_mode = _fallback_normalize_gripper
    normalize_wrist_roll_speed_mode = _fallback_normalize_wrist
    wrist_roll_speed_scale_for_mode = _fallback_wrist_scale
    SingleController = None
    _vr_processor_module = None
    CONTROLLER_INPUT_TIMEOUT_SECONDS = 0.3
    WebSocketServer = None

STEP_SIZES = {"x": 0.8, "y": 0.8, "z": 0.8}
EE_BOUNDS = {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]}
MAX_EE_STEP_M = 0.02
GRIPPER_SPEED_FACTOR = 20.0
FRAME_DT = 1.0 / 30.0


class FakeClock:
    """Manual monotonic clock for the server observation window."""

    def __init__(self, value=1000.0):
        self.value = float(value)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += float(seconds)


class FakeFrameTime:
    """Manual ``time.time()`` replacement for the vr_processor roll clock."""

    def __init__(self, value=5000.0):
        self.value = float(value)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += float(seconds)


def arm_cfg():
    return SimpleNamespace(
        type="so101",
        regularization=1e-3,
        end_effector_step_sizes=dict(STEP_SIZES),
        end_effector_bounds={"min": list(EE_BOUNDS["min"]), "max": list(EE_BOUNDS["max"])},
        max_ee_step_m=MAX_EE_STEP_M,
        gripper_speed_factor=GRIPPER_SPEED_FACTOR,
    )


def teleop_cfg(gripper_trigger_mode="Press Trigger to Open", motion_smoothing="Off"):
    return SimpleNamespace(
        position_scale=1.0,
        rotation_scale=1.0,
        gripper_trigger_mode=gripper_trigger_mode,
        motion_smoothing=motion_smoothing,
    )


def position_scales(workspace_scale):
    mode = (workspace_scale or "").lower()
    if mode.startswith("2:1") or "delicate" in mode:
        return 0.5, 0.5
    return 1.0, 1.0


class TeleopStack:
    """Owns server + controller + robot + resolver + clocks for one run."""

    def __init__(self, gripper_trigger_mode="Press Trigger to Open", realtime=False):
        no_hardware.assert_no_hardware_active()
        if WebSocketServer is None or SingleController is None:
            raise RuntimeError("backend stack deps unavailable (lerobot/torch/placo)")
        self.server_clock = FakeClock()
        self.frame_time = FakeFrameTime()
        self.server = WebSocketServer(use_ssl=False, monotonic_clock=self.server_clock)
        self.robot = FakeRobotActionSink(immediate_follow=True)
        cfg = SimpleNamespace(
            arms={"right": arm_cfg()},
            teleop=teleop_cfg(gripper_trigger_mode),
            joint_movement_clamp="Off",
            end_effector_movement_clamp="Off",
        )
        self.controller = SingleController(self.robot, cfg)
        # Mirror production connect ordering (cli captures the start pose
        # right after connect): the reset target is the connect-time pose.
        self.controller.capture_initial_observations()
        self.resolver = BrowserResolverMirror(
            "Standard", standard_control_bindings(),
            gripper_trigger_mode=gripper_trigger_mode,
        )
        self.release_count = 0
        original_release = self.controller.release_teleop_input

        def counted_release(*args, **kwargs):
            self.release_count += 1
            self.robot.record_release(reason="controller_release")
            return original_release(*args, **kwargs)

        self.controller.release_teleop_input = counted_release
        self.owners = {}
        self._seq = {}
        self.logical_frames = 0
        self.pump_log = []
        self.reset_observed = []
        self.action_seen = []
        self.event_log = []
        self._time_patch = None
        self.realtime = bool(realtime)

    # -- clock patching -------------------------------------------------
    def start_time_patch(self):
        self._time_patch = mock.patch.object(
            _vr_processor_module.time, "time", new=self.frame_time
        )
        self._time_patch.start()

    def stop_time_patch(self):
        if self._time_patch is not None:
            self._time_patch.stop()
            self._time_patch = None

    def _tick(self, seconds=FRAME_DT):
        if self.realtime:
            time.sleep(seconds)
        self.server_clock.advance(seconds)
        self.frame_time.advance(seconds)

    # -- owners / sequences ---------------------------------------------
    def owner(self, name="A"):
        if name not in self.owners:
            self.owners[name] = object()
            self._seq[name] = 0
        return self.owners[name]

    def next_seq(self, name="A"):
        self._seq[name] += 1
        return self._seq[name]

    def neutral_claim_physical(self):
        return self.resolver.release_physical()

    # -- runtime settings (mirrors cli apply + ack path) -----------------
    def runtime_packet(self, owner_name="A", **overrides):
        packet = {
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": self.resolver.gripper_trigger_mode,
            "motion_smoothing": "Off",
            "gripper_speed_mode": "Normal",
            "wrist_roll_speed_mode": "Normal",
            "control_scheme": self.resolver.scheme,
            "control_bindings": dict(self.resolver.bindings),
        }
        packet.update(overrides)
        return packet

    def apply_runtime(self, owner_name="A", **overrides):
        owner = self.owner(owner_name)
        settings = self.runtime_packet(owner_name, **overrides)
        before = dict(self.server.last_runtime_settings or {})
        accepted = self.server._accept_runtime_settings(settings, owner)
        if not accepted:
            return False, False, False, {"changed": False, "forced_release": False}
        effective = self.server.last_runtime_settings
        if effective is None:
            raise AssertionError(
                "apply_runtime requires a claimed owner "
                "(pump a neutral frame first; mirrors production ordering)"
            )
        position_scale, rotation_scale = position_scales(effective.get("workspace_scale"))
        speed_mode = normalize_gripper_speed_mode(effective.get("gripper_speed_mode", "Normal"))
        wrist_mode = normalize_wrist_roll_speed_mode(
            effective.get("wrist_roll_speed_mode", "Normal")
        )
        resolver_outcome = self.resolver.set_config(
            effective.get("control_scheme", "Standard"),
            effective.get("control_bindings"),
            effective.get("gripper_trigger_mode", "Press Trigger to Open"),
        )
        changed = self.controller.update_runtime_settings(
            position_scale=position_scale,
            rotation_scale=rotation_scale,
            gripper_trigger_mode=effective.get("gripper_trigger_mode", "Press Trigger to Open"),
            motion_smoothing=effective.get("motion_smoothing", "Off"),
            gripper_speed_scale=gripper_speed_scale_for_mode(speed_mode),
            gripper_speed_mode=speed_mode,
            wrist_roll_speed_scale=wrist_roll_speed_scale_for_mode(wrist_mode),
            wrist_roll_speed_mode=wrist_mode,
            control_scheme=normalize_control_scheme(effective.get("control_scheme", "Standard")),
            control_bindings=(
                normalize_control_bindings(effective.get("control_bindings"))
                or standard_control_bindings()
            ),
        )
        acked = self.server.acknowledge_runtime_settings(
            websocket=owner,
            applied=True,
            expected_settings=settings,
            reason=None,
        )
        self.robot.record_settings(before=before, after=dict(effective), changed=changed)
        self.event_log.append({"type": "runtime_apply", "owner": owner_name, "settings": dict(settings)})
        return accepted, changed, acked, resolver_outcome

    # -- frame pump (mirrors cli._fetch_controller_input + dispatch) -----
    def pump(self, physical, *, owner_name="A", pos=None, rot=None,
             action="none", seq=None, direct_packet=None):
        """Pump one logical 1/30 s frame; returns an outcome dict."""
        self._tick()
        self.logical_frames += 1
        owner = self.owner(owner_name)
        if seq is None:
            seq = self.next_seq(owner_name)
        if direct_packet is not None:
            packet = dict(direct_packet)
        else:
            sampled = self.resolver.sample(physical or {})
            packet = {
                "enabled": bool(sampled["enabled"]),
                "pos": [float(value) for value in (pos if pos is not None else [0.0, 0.0, 0.0])],
                "rot": [float(value) for value in (rot if rot is not None else [0.0, 0.0, 0.0, 1.0])],
                "joystickX": float(sampled["joystickX"]),
                "trigger": float(sampled["trigger"]),
                "precision": bool(sampled.get("precision", False)),
            }
            self.pump_log.append({"sampled": sampled})
        frame = {"action": action, "left": dict(packet), "right": dict(packet), "sequence": seq}
        log_len_before = len(self.robot.log)
        stored = self.server._store_controller_observation(frame, owner)
        if not stored:
            outcome = {"outcome": "rejected", "log_len": len(self.robot.log)}
            self.pump_log.append(outcome)
            return outcome
        vr_obs = self.server.get_fresh_observation()
        if self.server.consume_input_loss_transition():
            vr_obs = None
            self.controller.release_teleop_input()
            outcome = {"outcome": "loss", "log_len": len(self.robot.log)}
            self.pump_log.append(outcome)
            return outcome
        if vr_obs is None:
            outcome = {"outcome": "no_fresh", "log_len": len(self.robot.log)}
            self.pump_log.append(outcome)
            return outcome
        action_str = vr_obs.get("action", "none")
        if action_str not in (None, "none"):
            self.action_seen.append(action_str)
        if action_str == "reset":
            self.reset_observed.append({"sequence": vr_obs.get("sequence"), "owner": owner_name})
            self.robot.record_reset(sequence=vr_obs.get("sequence"), owner=owner_name)
            self.server.begin_reset_suppression()
            try:
                # Faithful to production (cli VR-loop reset closure): the
                # reset pulse runs the bounded soft_reset trajectory back
                # to the connect-time start pose. Accelerated timing keeps
                # the suite fast; fail-closed semantics are unchanged.
                self.controller.soft_reset(duration_s=0.06, steps=3)
            finally:
                self.server.end_reset_suppression()
            self.controller.release_teleop_input()
            outcome = {"outcome": "reset_seen", "log_len": len(self.robot.log)}
            self.pump_log.append(outcome)
            return outcome
        self.robot.set_context(
            owner=owner_name, source="teleop_loop",
            packet_enabled=bool(packet["enabled"]),
            packet_trigger=float(packet["trigger"]),
            packet_joystickX=float(packet["joystickX"]),
        )
        result = self.controller.process_vr_observation(
            {"right": vr_obs["right"], "left": vr_obs["left"]}
        )
        if result is None:
            outcome = {"outcome": "controller_rejected", "log_len": len(self.robot.log)}
        else:
            outcome = {
                "outcome": "dispatched",
                "log_len": len(self.robot.log),
                "packet_enabled": bool(packet["enabled"]),
                "packet_trigger": float(packet["trigger"]),
                "packet_joystickX": float(packet["joystickX"]),
                "owner": owner_name,
            }
        self.pump_log.append(outcome)
        return outcome

    # -- disconnect helpers ----------------------------------------------
    def socket_close(self, owner_name="A", intentional=False):
        self._tick()
        return self.server._release_controller_input(self.owner(owner_name), intentional=intentional)

    # -- stream helpers ---------------------------------------------------
    def new_actions(self, log_len_before):
        return self.robot.log[log_len_before:]

    def max_arm_delta(self, first, second):
        return max(abs(float(first[key]) - float(second[key])) for key in ARM_JOINT_KEYS)

    def max_pos_delta(self, first, second):
        return max(abs(float(first[key]) - float(second[key])) for key in ARM_POS_KEYS)

    def grip_delta(self, first, second):
        return float(second["gripper.pos"]) - float(first["gripper.pos"])

    def snapshot(self):
        """Compact reproduction snapshot for artifact bundles."""
        return {
            "logical_frames": self.logical_frames,
            "owners": sorted(self.owners),
            "observation_owner": next(
                (name for name, token in self.owners.items()
                 if self.server._observation_owner is token), None),
            "rearm_required": bool(self.server._teleop_rearm_required),
            "loss_pending": bool(self.server._input_loss_pending),
            "release_count": self.release_count,
            "resolver": {
                "scheme": self.resolver.scheme,
                "bindings": dict(self.resolver.bindings),
                "gripper_trigger_mode": self.resolver.gripper_trigger_mode,
                "engaged": self.resolver.engaged,
            },
            "effective_settings": dict(self.server.last_runtime_settings or {}),
            "robot_commands": len(self.robot.log),
            "gripper_sim": self.robot.gripper_sim,
        }


@contextmanager
def guarded_stack(**kwargs):
    """Create a :class:`TeleopStack` with the guard + logic clock engaged."""
    with no_hardware.guard():
        stack = TeleopStack(**kwargs)
        stack.start_time_patch()
        try:
            yield stack
        finally:
            stack.stop_time_patch()


class _SendFaultWrapper:
    """Wrap a websocket connection's send path for fault injection.

    Faults are applied WITHOUT modifying production logic: only the
    outbound send path is wrapped.  ``faults`` keys: ``drop_acks`` (prob),
    ``delay_acks_s`` (seconds), ``duplicate_acks`` (extra copies),
    ``duplicate_state`` (bool: repeat runtime_settings_state broadcasts).
    """

    def __init__(self, connection, faults, rng, event_log):
        self._conn = connection
        self._faults = dict(faults or {})
        self._rng = rng
        self._event_log = event_log

    def __getattr__(self, name):
        return getattr(self._conn, name)

    async def send(self, message):
        try:
            parsed = json.loads(message) if isinstance(message, str) else {}
        except Exception:
            parsed = {}
        msg_type = parsed.get("type", "") if isinstance(parsed, dict) else ""
        is_ack = "runtime_settings" in msg_type or "ack" in msg_type
        if is_ack and self._rng.random() < float(self._faults.get("drop_acks", 0.0)):
            self._event_log.append({"fault": "drop_ack", "type": msg_type})
            return
        delay = float(self._faults.get("delay_acks_s", 0.0)) if is_ack else 0.0
        if delay > 0:
            await asyncio.sleep(delay)
        await self._conn.send(message)
        copies = 0
        if is_ack:
            copies = int(self._faults.get("duplicate_acks", 0))
        elif msg_type == "runtime_settings_state" and self._faults.get("duplicate_state"):
            copies = 1
        for _ in range(copies):
            self._event_log.append({"fault": "duplicate_send", "type": msg_type})
            await self._conn.send(message)


async def run_server(*, port=0, event_log_path=None, faults=None, seed=0, on_server=None):
    """Serve the REAL WebSocketServer for later browser-harness use.

    Returns ``(server, bound_port)`` for the ``websockets`` server object.
    Every connection's send path is wrapped with :class:`_SendFaultWrapper`
    so fault injection never touches production logic.  Events append as
    JSONL to ``event_log_path`` when given.

    ``on_server`` (optional async callable) is awaited with the inner
    ``WebSocketServer`` before the socket starts serving, so harness code
    (e.g. the real-browser pump loop) can attach logging wrappers and
    background tasks to the SAME server the socket feeds.  Production
    logic is untouched.
    """
    import random as _random

    from websockets.asyncio.server import serve as _serve

    no_hardware.assert_no_hardware_active()
    real_server = WebSocketServer(use_ssl=False)
    rng = _random.Random(seed)
    faults = dict(faults or {})
    events = []
    if on_server is not None:
        await on_server(real_server)

    async def _handler(connection):
        wrapper = _SendFaultWrapper(connection, faults, rng, events)
        try:
            await real_server.on_observation_received(wrapper)
        finally:
            if event_log_path:
                with open(event_log_path, "a", encoding="utf-8") as handle:
                    for entry in events:
                        handle.write(json.dumps(entry) + "\n")
                events.clear()

    ws_server = await _serve(_handler, "127.0.0.1", port)
    bound = ws_server.sockets[0].getsockname()[1]
    return ws_server, bound

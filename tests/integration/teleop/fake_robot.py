"""Hardware-free robot sink for the teleop harness.

``FakeRobotActionSink`` exposes exactly what the controllers need
(``motor_names`` / ``get_observation`` / ``send_action``) and records every
outbound action with its packet context.  It NEVER touches a serial port:
constructing it is sufficient for ``SingleController``.
"""

from __future__ import annotations

import itertools
import time

MOTOR_NAMES = [
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
    "gripper",
]
JOINT_KEYS = [f"{name}.pos" for name in MOTOR_NAMES]
ARM_JOINT_KEYS = [key for key in JOINT_KEYS if not key.startswith("gripper")]
# Position-path joints: everything except the trigger-driven gripper and the
# stick-driven wrist_roll (same split as the seed harness).
ARM_POS_KEYS = [key for key in ARM_JOINT_KEYS if key != "wrist_roll.pos"]

# Gripper 0..100 position model: tracks commanded gripper.pos 1:1 (same start
# and [0, 100] clip as the real GripperVelocityToJoint stage).  Direction and
# per-frame velocity semantics only -- no torque/contact/physics claims.
GRIP_SIM_GAIN = 1.0


class FakeRobotActionSink:
    """Records sends, perfect-tracks observations, models gripper 0..100.

    Each :meth:`send_action` appends to :attr:`log` (plain action dicts, kept
    for seed-harness compatibility) and to :attr:`records` (rich dicts with
    timestamp, sequence, action, packet fields, owner, source).

    ``immediate_follow`` (default True) snaps the measured joint state to the
    last command (perfect tracking).  Set False for open-loop record-only
    tests where the observation stays frozen.
    """

    def __init__(self, *, immediate_follow=True):
        self.motor_names = list(MOTOR_NAMES)
        self.immediate_follow = bool(immediate_follow)
        self._obs = {key: 0.0 for key in JOINT_KEYS}
        self._obs["gripper.pos"] = 50.0
        self.log = []
        self.records = []
        self.releases = []
        self.resets = []
        self.settings_transitions = []
        self.gripper_sim = 50.0
        self._prev_gripper_cmd = 50.0
        self._first_send = True
        self._seq = itertools.count(1)
        self._pending_context = {}

    # -- context ------------------------------------------------------
    def set_context(self, *, owner=None, source=None, packet_enabled=None,
                    packet_trigger=None, packet_joystickX=None):
        """Stage packet context attached to the next :meth:`send_action`."""
        self._pending_context = {
            "owner": owner,
            "source": source,
            "packet_enabled": packet_enabled,
            "packet_trigger": packet_trigger,
            "packet_joystickX": packet_joystickX,
        }

    # -- controller interface -----------------------------------------
    def get_observation(self):
        return dict(self._obs)

    def send_action(self, action):
        action = {key: float(action[key]) for key in JOINT_KEYS}
        gripper_cmd = action["gripper.pos"]
        if self._first_send:
            self._first_send = False
        else:
            self.gripper_sim = min(
                100.0,
                max(0.0, self.gripper_sim + (gripper_cmd - self._prev_gripper_cmd) * GRIP_SIM_GAIN),
            )
        self._prev_gripper_cmd = gripper_cmd
        if self.immediate_follow:
            self._obs = dict(action)
        ctx = dict(self._pending_context)
        self._pending_context = {}
        record = {
            "timestamp": time.monotonic(),
            "sequence": next(self._seq),
            "action": dict(action),
            "packet_enabled": ctx.get("packet_enabled"),
            "packet_trigger": ctx.get("packet_trigger"),
            "packet_joystickX": ctx.get("packet_joystickX"),
            "owner": ctx.get("owner"),
            "source": ctx.get("source"),
        }
        self.records.append(record)
        self.log.append(dict(action))
        return dict(action)

    # -- lifecycle records --------------------------------------------
    def record_release(self, *, reason=None, owner=None):
        self.releases.append({"timestamp": time.monotonic(), "reason": reason, "owner": owner})

    def record_reset(self, *, sequence=None, owner=None):
        self.resets.append({"timestamp": time.monotonic(), "sequence": sequence, "owner": owner})

    def record_settings(self, *, before=None, after=None, changed=None):
        self.settings_transitions.append(
            {"timestamp": time.monotonic(), "before": before, "after": after, "changed": changed}
        )

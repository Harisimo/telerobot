"""Lightweight scenario API: plain Python callables, no custom DSL.

A scenario is ``def my_scenario(ctx) -> dict`` where ``ctx`` is a
:class:`ScenarioContext` exposing controller actions, pose movement,
UI/settings changes, socket loss, backend restart, ownership transitions,
waits, and assertions.  Register with :func:`scenario` so
``--scenario <name>`` works.
"""

from __future__ import annotations

SCENARIO_REGISTRY = {}
SCENARIO_META = {}


def scenario(name, *, fast=True, description=""):
    def _decorator(func):
        SCENARIO_REGISTRY[name] = func
        SCENARIO_META[name] = {"fast": bool(fast), "description": description}
        return func

    return _decorator


def list_scenarios(*, fast_only=False):
    names = sorted(SCENARIO_REGISTRY)
    if fast_only:
        names = [name for name in names if SCENARIO_META[name]["fast"]]
    return names


ARM_HOLD_DEG = 1.0
ARM_MOVED_DEG = 0.5
GRIP_ZERO_EPS = 1e-6


class Violation(Exception):
    """Raised by :meth:`ScenarioContext.fail` with reproduction data."""

    def __init__(self, message, *, context=None):
        super().__init__(message)
        self.repro = dict(context or {})


class ScenarioContext:
    """Small handle passed to every scenario callable."""

    def __init__(self, stack, *, name="", seed=0):
        self.stack = stack
        self.name = name
        self.seed = seed
        self.frames = 0
        self.events = []

    # -- physical inputs ---------------------------------------------
    def neutral(self):
        return {"grip": False, "trigger": 0.5, "buttonA": False,
                "buttonB": False, "joystickX": 0.0}

    def press(self):
        return {"grip": True, "trigger": 0.5, "buttonA": False,
                "buttonB": False, "joystickX": 0.0}

    def engage(self, owner="A", pos=None):
        self.pump(self.neutral(), owner=owner, pos=pos)
        return self.pump(self.press(), owner=owner, pos=pos)

    # -- primitives ----------------------------------------------------
    def pump(self, physical, *, owner="A", pos=None, rot=None, action="none", direct_packet=None):
        out = self.stack.pump(physical, owner_name=owner, pos=pos, rot=rot,
                              action=action, direct_packet=direct_packet)
        self.frames += 1
        self.events.append({"kind": "pump", "owner": owner, "outcome": out.get("outcome")})
        return out

    def move_pose(self, physical, *, owner="A", pos=None, action="none"):
        return self.pump(physical, owner=owner, pos=pos, action=action)

    def set_settings(self, owner="A", **overrides):
        result = self.stack.apply_runtime(owner, **overrides)
        self.events.append({"kind": "settings", "owner": owner, "overrides": dict(overrides)})
        return result

    def socket_loss(self, owner="A", *, intentional=False):
        released = self.stack.socket_close(owner, intentional=intentional)
        self.stack.controller.release_teleop_input()
        self.events.append({"kind": "socket_loss", "owner": owner})
        return released

    def backend_restart(self):
        """Simulate a backend restart boundary (release + rearm required)."""
        self.stack.controller.release_teleop_input()
        self.events.append({"kind": "backend_restart"})
        return True

    def transfer_ownership(self, from_owner, to_owner):
        self.socket_loss(from_owner)
        self.events.append({"kind": "ownership_transfer", "from": from_owner, "to": to_owner})
        return to_owner

    def wait_frames(self, count, *, owner="A", physical=None, pos=None):
        last = None
        for _ in range(int(count)):
            last = self.pump(dict(physical or self.neutral()), owner=owner, pos=pos)
        return last

    # -- assertions ------------------------------------------------------
    def check(self, condition, message, **repro):
        if not condition:
            raise Violation(message, context={
                "scenario": self.name, "seed": self.seed, "frames": self.frames,
                **repro})

    def assert_hold(self, first, second, message="motion while held"):
        delta = self.stack.max_arm_delta(second, first)
        self.check(delta < ARM_HOLD_DEG, f"{message} (delta={delta:.3f})")

    def assert_moved(self, first, second, message="expected motion"):
        delta = self.stack.max_arm_delta(second, first)
        self.check(delta > ARM_MOVED_DEG, f"{message} (delta={delta:.3f})")

    def fail(self, message, **repro):
        raise Violation(message, context={
            "scenario": self.name, "seed": self.seed, "frames": self.frames,
            **repro})

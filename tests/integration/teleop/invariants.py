"""Centralized reusable invariant checks with a registry.

Each check returns a list of violation strings (empty = pass).  The runner
reports the FIRST violation with reproduction data (frame, scenario, seed,
ownership state, packet fields).  Future stages add checks via
:func:`register`.
"""

from __future__ import annotations

INVARIANTS = {}


def register(name):
    def _decorator(func):
        INVARIANTS[name] = func
        return func

    return _decorator


GRIP_ZERO_EPS = 1e-6
ARM_HOLD_DEG = 1.0


@register("no_motion_without_ownership")
def no_motion_without_ownership(*, stored, owner_match, log_grew):
    if not stored and log_grew:
        return ["motion recorded from a rejected (non-owner) frame"]
    if stored is False and owner_match is False and log_grew:
        return ["non-owner frame moved the robot"]
    return []


@register("no_motion_without_valid_fresh_engage")
def no_motion_without_valid_fresh_engage(*, packet_enabled, pos_delta, stick_deflected):
    if not packet_enabled and not stick_deflected and pos_delta >= ARM_HOLD_DEG:
        return [f"motion without a valid fresh Engage (pos_delta={pos_delta:.3f})"]
    return []


@register("continuity_loss_requires_release_rearm")
def continuity_loss_requires_release_rearm(*, loss_consumed, released, rearmed_before_move):
    if loss_consumed and not released:
        return ["continuity loss did not release teleop input"]
    if loss_consumed and released and rearmed_before_move is False:
        return ["motion resumed after loss without a neutral rearm"]
    return []


@register("mapping_change_alone_causes_no_motion")
def mapping_change_alone_causes_no_motion(*, log_before, log_after):
    if log_after != log_before:
        return ["mapping change alone emitted a robot action"]
    return []


@register("calibration_suppresses_teleop_actions")
def calibration_suppresses_teleop_actions(*, suspended, log_grew):
    if suspended and log_grew:
        return ["teleop action emitted while calibration owns the session"]
    return []


@register("trigger_as_clutch_keeps_gripper_neutral")
def trigger_as_clutch_keeps_gripper_neutral(*, clutch_pinned, grip_delta):
    if clutch_pinned and abs(grip_delta) > GRIP_ZERO_EPS:
        return [f"trigger-clutch moved the gripper (delta={grip_delta:.6f})"]
    return []


@register("invalid_custom_full_standard_fallback")
def invalid_custom_full_standard_fallback(*, effective_scheme, effective_bindings, standard_bindings):
    if effective_scheme != "Standard" or dict(effective_bindings) != dict(standard_bindings):
        return ["invalid Custom draft did not fall back to the whole Standard preset"]
    return []


@register("no_stale_gripper_command")
def no_stale_gripper_command(*, packet_trigger, gripper_hold_value):
    if gripper_hold_value is not None:
        if abs(float(packet_trigger) - float(gripper_hold_value)) > 1e-9:
            return ["gripper-hold snapshot mismatch (stale gripper command)"]
        return []
    if abs(float(packet_trigger) - 0.5) > 1e-9:
        return ["stale digital gripper output (expected neutral 0.5)"]
    return []


@register("no_stale_wrist_roll_command")
def no_stale_wrist_roll_command(*, packet_joystickX):
    if abs(float(packet_joystickX)) > 1e-9:
        return ["stale digital roll output (expected 0.0)"]
    return []


@register("no_duplicate_engage_rising_edge")
def no_duplicate_engage_rising_edge(*, rises, falls):
    if rises > falls + 1:
        return [f"duplicate Engage rising edge without a fall (rises={rises} falls={falls})"]
    return []


@register("sequence_numbers_monotonic")
def sequence_numbers_monotonic(*, sequences):
    for first, second in zip(sequences, sequences[1:]):
        if second <= first:
            return [f"sequence numbers not monotonic ({first} -> {second})"]
    return []


@register("malformed_physical_input_fails_neutral")
def malformed_physical_input_fails_neutral(*, packet_enabled, packet_trigger, packet_joystickX):
    if packet_enabled:
        return ["malformed physical input engaged the robot (must fail neutral)"]
    try:
        trigger = float(packet_trigger)
        roll = float(packet_joystickX)
    except (TypeError, ValueError):
        return ["malformed packet fields are not numeric-neutral"]
    if abs(trigger - 0.5) > 1e-9 or abs(roll) > 1e-9:
        return ["malformed physical input did not synthesize neutral packet fields"]
    return []


@register("non_owner_cannot_control_robot")
def non_owner_cannot_control_robot(*, outcome, log_grew):
    if outcome != "rejected":
        return [f"non-owner frame not rejected (outcome={outcome})"]
    if log_grew:
        return ["non-owner frame grew the robot log"]
    return []


def check_all(name, **kwargs):
    """Run one registered check by name; returns a list of violations."""
    func = INVARIANTS.get(name)
    if func is None:
        raise KeyError(f"unknown invariant: {name}")
    return list(func(**kwargs))


def list_invariants():
    return sorted(INVARIANTS)

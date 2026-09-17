"""Focused B6.5 tests for the 2-state wrist-pivot mode (no hardware).

Final contract: canonical tokens are "Off" / "On" (default "Off"; On is the
B6.2 Full math). Tolerant readers normalize aliases (``True``/``"On"``/
``"Full"`` map to ``"On"``; ``False``/``"Off"``/``"Roll Only"``/missing/
invalid fall back to ``"Off"``). Strict edges accept the canonical tokens
plus the known aliases (including the stale ``"Roll Only"``/``"Full"``) but
reject unknown tokens. The canonical rule **Arc On implies pivot Off** is
enforced at load/construct/validate/merge/apply/persist; turning Arc back
Off leaves the pivot Off (no auto re-enable). Browser-side pivot math is JS
and is tested elsewhere (b62 browser suites); these tests cover only the
Python settings stack and mapper state behavior.
"""

import itertools
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor
from launcher.launcher_options import normalize_wrist_pivot_mode as launcher_normalize
from launcher.launcher_settings import LauncherSettings
from launcher.launcher_settings_repository import (
    LauncherSettingsRepository,
    launcher_settings_from_document,
)
from launcher.teleop_settings_contract import is_valid_teleop_settings_payload
from telerobot.cli import (
    apply_runtime_settings_to_controller,
    merge_runtime_settings_preserving_clamps,
    resolve_startup_runtime_settings,
)
from telerobot.config import (
    TeleopConfig,
    load_config,
    normalize_wrist_pivot_mode as config_normalize,
)
from telerobot.controller.controller import Controller
from telerobot.controller.vr_processor import (
    MapVRActionToRobotAction,
    build_vr_to_arm_processor,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
OFFSET = (0.05, -0.02, 0.01)

PIVOT_ON_ALIASES = (True, "On", "on", "Full", "full", "true", "True")
PIVOT_OFF_ALIASES = (False, "Off", "off", "Roll Only", "roll only", "false", "False")


def _cfg(**overrides):
    teleop = SimpleNamespace(
        workspace_scale="1:1 (Normal)",
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing="Balanced",
        gripper_speed_mode="Normal",
        wrist_pivot_compensation="Off",
        natural_wrist_arc="Off",
    )
    for key, value in overrides.items():
        setattr(teleop, key, value)
    return SimpleNamespace(
        teleop=teleop,
        joint_movement_clamp="High",
        joint_movement_clamp_custom_deg=10.0,
        end_effector_movement_clamp="High",
        end_effector_movement_clamp_custom_cm=10.0,
        arms={},
    )


def _action(pos, rot=(0.0, 0.0, 0.0, 1.0), enabled=True):
    return {
        "enabled": enabled,
        "pos": list(pos),
        "rot": list(rot),
        "joystickX": 0.0,
        "trigger": 0.5,
    }


class _ProbeController(Controller):
    def _build_processors(self):
        pass

    def capture_initial_observations(self):
        pass

    def get_arm_observations(self):
        pass

    def process_vr_observation(self, *_args, **_kwargs):
        pass

    def reset(self):
        pass


def _make_probe(mapper):
    probe = _ProbeController.__new__(_ProbeController)
    probe.robot = Mock()
    probe.processors = {"right": SimpleNamespace(steps=[mapper])}
    probe._runtime_position_scale = 1.0
    probe._runtime_rotation_scale = 1.0
    probe._runtime_gripper_trigger_mode = "Press Trigger to Open"
    probe._runtime_motion_smoothing = "Off"
    probe._runtime_gripper_speed_scale = 1.0
    probe._runtime_wrist_pivot_mode = "Off"
    probe._runtime_natural_wrist_arc = False
    probe._wrist_pivot_calibrations = {}
    probe._ee_clamp_observations = {}
    probe._ee_clamp_event_count = 0
    releases = []
    original_release = probe.release_teleop_input

    def counted_release():
        releases.append(True)
        original_release()

    probe.release_teleop_input = counted_release
    return probe, releases


def _latched_probe():
    """Return a (probe, mapper, releases) triple latched at a reference pose."""
    mapper = MapVRActionToRobotAction(motion_smoothing="Off", wrist_pivot_hand="right")
    mapper.action(_action((0.0, 0.0, 0.0)))
    mapper.action(_action((0.0, 0.2, 0.0)))
    assert mapper._pos_reference is not None
    probe, releases = _make_probe(mapper)
    return probe, mapper, releases


class _FakeKinematics:
    def forward_kinematics(self, _q):
        transform = np.eye(4)
        transform[:3, 3] = (0.14, 0.0, 0.0)
        return transform


class _RecordingController:
    """Minimal apply sink: records the pair the CLI forwards at reconnect."""

    def __init__(self):
        self.forwarded = None

    def update_runtime_clamps(self, **kwargs):
        return False

    def update_runtime_settings(self, **kwargs):
        self.forwarded = dict(kwargs)
        return True


def _build_pipeline(**overrides):
    kwargs = dict(
        motor_names=["shoulder_pan"],
        kinematics_solver=_FakeKinematics(),
        end_effector_step_sizes={"x": 1.0, "y": 1.0, "z": 1.0},
        end_effector_bounds={"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        max_ee_step_m=0.05,
        gripper_speed_factor=1.0,
        motion_smoothing="Off",
    )
    kwargs.update(overrides)
    return build_vr_to_arm_processor(**kwargs)


def _write_minimal_config(path, teleop_block):
    path.write_text(
        "robot:\n"
        "  id: test_bot\n"
        "  fps: 30\n"
        "cameras: {}\n"
        "arms:\n"
        "  right:\n"
        "    type: so101_follower\n"
        "    port: dummy\n"
        "teleop:\n" + teleop_block,
        encoding="utf-8",
    )


def _base_contract_payload(**overrides):
    payload = {
        "workspace_scale": "1:1 (Normal)",
        "gripper_trigger_mode": "Press Trigger to Open",
        "motion_smoothing": "Balanced",
        "gripper_speed_mode": "Normal",
        "wrist_pivot_compensation": "Off",
        "natural_wrist_arc": "Off",
        "teleop_frequency": 30,
    }
    payload.update(overrides)
    return payload


def _stopped_owner_apply(payload):
    """Apply a dashboard payload through the stopped-supervisor owner helper.

    Returns the (status, persisted_changes) pair; the backend is idle so the
    change stages through the durable stopped path (persist + applied).
    """
    owner = object.__new__(HeadlessBrowserSupervisor)
    owner._settings = LauncherSettings(recording_enabled=False)
    owner.backend = SimpleNamespace(
        lifecycle=SimpleNamespace(snapshot=lambda: {"status": "idle"})
    )
    captured = {}

    def _persist(**changes):
        captured.update(changes)
        owner._settings = owner._settings.updated(**changes)

    owner._persist_settings = _persist
    owner._runtime_telemetry = SimpleNamespace(control_target_hz=30)
    owner._runtime_settings_pending = None
    owner._runtime_settings_generation = 0
    owner._applied_teleop_settings = {}
    result = HeadlessBrowserSupervisor._set_teleop_settings(owner, payload)
    return result, captured


# 1. Off with a valid offset is byte-identical to the baseline.
def test_off_with_valid_offset_is_byte_identical_baseline():
    baseline = MapVRActionToRobotAction(motion_smoothing="Off")
    off = MapVRActionToRobotAction(
        motion_smoothing="Off",
        wrist_pivot_mode="Off",
        wrist_pivot_offset=OFFSET,
        wrist_pivot_hand="right",
    )
    assert off.wrist_pivot_mode == "Off"
    quarter_z = (0.0, 0.0, 2**-0.5, 2**-0.5)
    baseline.action(_action((0.2, -0.1, 0.4)))
    off.action(_action((0.2, -0.1, 0.4)))
    raw = baseline.action(_action((0.3, -0.2, 0.5), quarter_z))
    same = off.action(_action((0.3, -0.2, 0.5), quarter_z))
    assert raw == same
    assert (raw["target_wx"], raw["target_wy"], raw["target_wz"]) == (
        same["target_wx"], same["target_wy"], same["target_wz"]
    )


# 2. On carries the legacy Full (B6.2 math) behavior and state.
def test_on_carries_legacy_full_behavior_and_state():
    via_alias = MapVRActionToRobotAction(motion_smoothing="Off")
    via_alias.update_runtime_settings(wrist_pivot_compensation=True)
    assert via_alias.wrist_pivot_mode == "On"

    via_token = MapVRActionToRobotAction(motion_smoothing="Off")
    via_token.set_wrist_pivot_state("On", OFFSET, hand="right")
    via_alias.set_wrist_pivot_state("Full", OFFSET, hand="right")
    assert via_alias.wrist_pivot_mode == via_token.wrist_pivot_mode == "On"
    assert (via_alias.wrist_pivot_mode, via_alias.wrist_pivot_offset, via_alias.wrist_pivot_hand) == (
        via_token.wrist_pivot_mode, via_token.wrist_pivot_offset, via_token.wrist_pivot_hand,
    )

    assert _build_pipeline(wrist_pivot_compensation=True).steps[0].wrist_pivot_mode == "On"
    assert _build_pipeline(wrist_pivot_mode="Full").steps[0].wrist_pivot_mode == "On"
    assert _build_pipeline(wrist_pivot_mode="On").steps[0].wrist_pivot_mode == "On"

    assert launcher_settings_from_document(
        {"teleop": {"wrist_pivot_compensation": "On"}}
    ).wrist_pivot_compensation == "On"
    assert launcher_settings_from_document(
        {"teleop": {"wrist_pivot_compensation": True}}
    ).wrist_pivot_compensation == "On"
    assert launcher_settings_from_document(
        {"teleop": {"wrist_pivot_compensation": "Full"}}
    ).wrist_pivot_compensation == "On"
    assert is_valid_teleop_settings_payload(_base_contract_payload(wrist_pivot_compensation="On"))
    assert config_normalize("Full") == launcher_normalize(True) == "On"


# 3. On aliases normalize to On across config load, repository, runtime
# resolve, and the mapper setter; Off aliases (incl. stale "Roll Only" and
# missing) normalize to Off.
def test_aliases_agree_across_config_repository_runtime_and_mapper(tmp_path):
    for raw in PIVOT_ON_ALIASES:
        document = {"wrist_pivot_compensation": raw}
        assert launcher_settings_from_document({"teleop": dict(document)}).wrist_pivot_compensation == "On", raw
        effective, _ = resolve_startup_runtime_settings(
            {"runtime_settings_schema": 2, **document}, _cfg()
        )
        assert effective["wrist_pivot_compensation"] == "On", raw
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper.set_wrist_pivot_state(raw, OFFSET, hand="right")
        assert mapper.wrist_pivot_mode == "On", raw

    for raw in PIVOT_OFF_ALIASES:
        document = {"wrist_pivot_compensation": raw}
        assert launcher_settings_from_document({"teleop": dict(document)}).wrist_pivot_compensation == "Off", raw
        effective, _ = resolve_startup_runtime_settings(
            {"runtime_settings_schema": 2, **document}, _cfg()
        )
        assert effective["wrist_pivot_compensation"] == "Off", raw
        mapper = MapVRActionToRobotAction(motion_smoothing="Off")
        mapper.set_wrist_pivot_state(raw, OFFSET, hand="right")
        assert mapper.wrist_pivot_mode == "Off", raw

    # Missing key falls back to Off at every tolerant reader.
    assert launcher_settings_from_document({"teleop": {}}).wrist_pivot_compensation == "Off"
    effective, _ = resolve_startup_runtime_settings({"runtime_settings_schema": 2}, _cfg())
    assert effective["wrist_pivot_compensation"] == "Off"
    assert config_normalize(None) == launcher_normalize(None) == "Off"

    # YAML-level aliases agree through the config loader.
    cases = [
        ("  wrist_pivot_compensation: true\n", "On"),
        ('  wrist_pivot_compensation: "On"\n', "On"),
        ('  wrist_pivot_compensation: "Full"\n', "On"),
        ("  wrist_pivot_compensation: false\n", "Off"),
        ('  wrist_pivot_compensation: "Roll Only"\n', "Off"),
        ("", "Off"),
    ]
    for index, (teleop_block, expected) in enumerate(cases):
        path = tmp_path / f"config_{index}.yaml"
        _write_minimal_config(path, teleop_block)
        assert load_config(path).teleop.wrist_pivot_compensation == expected, teleop_block


# 4. A stale "Roll Only" value cannot break startup: it normalizes to Off at
# every layer and a latched Off mapper treats it as a no-op.
def test_stale_roll_only_cannot_break_startup(tmp_path):
    path = tmp_path / "config.yaml"
    _write_minimal_config(path, '  wrist_pivot_compensation: "Roll Only"\n')
    assert load_config(path).teleop.wrist_pivot_compensation == "Off"

    assert launcher_settings_from_document(
        {"teleop": {"wrist_pivot_compensation": "Roll Only"}}
    ).wrist_pivot_compensation == "Off"
    effective, _ = resolve_startup_runtime_settings(
        {"runtime_settings_schema": 2, "wrist_pivot_compensation": "Roll Only"}, _cfg()
    )
    assert effective["wrist_pivot_compensation"] == "Off"

    mapper = MapVRActionToRobotAction(
        motion_smoothing="Off",
        wrist_pivot_hand="right",
        wrist_pivot_offset=OFFSET,
    )
    mapper.action(_action((0.0, 0.0, 0.0)))
    mapper.action(_action((0.0, 0.2, 0.0)))
    assert mapper._pos_reference is not None
    assert mapper.set_wrist_pivot_state("Roll Only", OFFSET, hand="right") is False
    assert mapper.wrist_pivot_mode == "Off"
    assert mapper._pos_reference is not None


# 5. On/Off survive a save/load round trip as canonical tokens.
def test_pivot_tokens_survive_save_load_round_trip(tmp_path):
    for token in ("On", "Off"):
        path = tmp_path / f"config_{token}.yaml"
        repository = LauncherSettingsRepository(path)
        repository.save(
            LauncherSettings(wrist_pivot_compensation=token, recording_enabled=False),
            detected_port="dummy",
        )
        assert repository.load().wrist_pivot_compensation == token
        assert load_config(path).teleop.wrist_pivot_compensation == token
        assert f'wrist_pivot_compensation: "{token}"' in path.read_text(encoding="utf-8")
        effective, _ = resolve_startup_runtime_settings(
            {"runtime_settings_schema": 2, "wrist_pivot_compensation": token}, _cfg()
        )
        assert effective["wrist_pivot_compensation"] == token


# 6. Unknown values fall back to Off at the tolerant reader edges.
def test_invalid_value_falls_back_to_off():
    for bad in ("Maybe", "Unsafe", "", "ROLL ONLY", 123, ["On"]):
        assert config_normalize(bad) == "Off"
        assert launcher_normalize(bad) == "Off"
    assert config_normalize(None) == "Off"
    assert launcher_normalize(None) == "Off"

    assert launcher_settings_from_document(
        {"teleop": {"wrist_pivot_compensation": "Maybe"}}
    ).wrist_pivot_compensation == "Off"
    effective, _ = resolve_startup_runtime_settings(
        {"runtime_settings_schema": 2, "wrist_pivot_compensation": "Maybe"}, _cfg()
    )
    assert effective["wrist_pivot_compensation"] == "Off"

    mapper = MapVRActionToRobotAction(motion_smoothing="Off")
    mapper.set_wrist_pivot_state("Maybe", OFFSET, hand="right")
    assert mapper.wrist_pivot_mode == "Off"


# 7. A partial settings packet preserves the existing pivot and natural values.
def test_partial_packet_preserves_pivot_and_natural():
    existing = {
        "runtime_settings_schema": 2,
        "joint_movement_clamp": "Off",
        "joint_movement_clamp_custom_deg": 10.0,
        "end_effector_movement_clamp": "Custom",
        "end_effector_movement_clamp_custom_cm": 3.5,
        "wrist_pivot_compensation": "On",
        "natural_wrist_arc": "Off",
    }
    merged = merge_runtime_settings_preserving_clamps(
        {"workspace_scale": "2:1 (Delicate)"}, existing, _cfg()
    )
    effective, _ = resolve_startup_runtime_settings(merged, _cfg())
    assert effective["workspace_scale"] == "2:1 (Delicate)"
    assert effective["wrist_pivot_compensation"] == "On"
    assert effective["natural_wrist_arc"] == "Off"
    assert effective["joint_movement_clamp"] == "Off"
    assert effective["end_effector_movement_clamp_custom_cm"] == 3.5


# 8. A mode change causes exactly one release/rearm, emits no command, and
# the next engagement relatches at the current pose (zero jump).
def test_mode_change_causes_exactly_one_release_no_command_zero_jump():
    probe, mapper, releases = _latched_probe()

    action_calls = []
    original_action = mapper.action

    def counted_action(action):
        action_calls.append(True)
        return original_action(action)

    mapper.action = counted_action

    assert probe.update_runtime_settings(wrist_pivot_mode="On") is True
    assert releases == [True]
    assert probe._runtime_wrist_pivot_mode == "On"
    assert mapper.wrist_pivot_mode == "On"
    # The setting change itself emits no command: no mapper frame and no robot send.
    assert action_calls == []
    probe.robot.send_action.assert_not_called()

    assert probe.update_runtime_settings(wrist_pivot_mode="On") is False
    assert releases == [True]
    assert action_calls == []

    # Zero-jump next engagement: relatching at the current pose emits no motion.
    relatch = mapper.action(_action((0.0, 0.2, 0.0)))
    for key in ("target_x", "target_y", "target_z", "target_wx", "target_wy", "target_wz"):
        assert relatch[key] == 0.0


# 9. Snapshot/rollback round-trips the pivot+arc pair, including a failed apply.
def test_snapshot_rollback_covers_pivot_and_arc_pair():
    probe, mapper, _ = _latched_probe()
    latched_reference = mapper._pos_reference
    assert latched_reference is not None

    snapshot = probe.runtime_settings_snapshot()
    assert snapshot["controller"]["_runtime_wrist_pivot_mode"] == "Off"
    assert snapshot["controller"]["_runtime_natural_wrist_arc"] is False

    assert probe.update_runtime_settings(wrist_pivot_mode="On") is True
    assert probe._runtime_wrist_pivot_mode == "On"
    assert mapper._pos_reference is None

    # Failed-apply style restore: roll back to the pre-apply transaction state.
    probe.restore_runtime_settings(snapshot)
    assert probe._runtime_wrist_pivot_mode == "Off"
    assert probe._runtime_natural_wrist_arc is False
    assert mapper.wrist_pivot_mode == "Off"
    assert mapper._pos_reference == latched_reference


# 10. A stale reduced_wrist_orientation key is inert.
def test_stale_reduced_key_is_inert(tmp_path):
    parsed = launcher_settings_from_document(
        {"teleop": {"reduced_wrist_orientation": "On", "wrist_pivot_compensation": "Off"}}
    )
    assert not hasattr(parsed, "reduced_wrist_orientation")

    effective, _ = resolve_startup_runtime_settings(
        {
            "runtime_settings_schema": 2,
            "reduced_wrist_orientation": "On",
            "wrist_pivot_compensation": "Off",
        },
        _cfg(),
    )
    assert "reduced_wrist_orientation" not in effective

    path = tmp_path / "config.yaml"
    _write_minimal_config(
        path,
        '  wrist_pivot_compensation: "Off"\n  reduced_wrist_orientation: "On"\n',
    )
    loaded = load_config(path)
    assert loaded.teleop.wrist_pivot_compensation == "Off"
    assert "reduced_wrist_orientation" not in TeleopConfig.__dataclass_fields__
    assert not hasattr(loaded.teleop, "reduced_wrist_orientation")

    mapper = MapVRActionToRobotAction(
        motion_smoothing="Off",
        wrist_pivot_mode=effective["wrist_pivot_compensation"],
        wrist_pivot_offset=OFFSET,
        wrist_pivot_hand="right",
    )
    assert not hasattr(mapper, "reduced_wrist_orientation")
    baseline = MapVRActionToRobotAction(motion_smoothing="Off")
    baseline.action(_action((0.2, -0.1, 0.4)))
    mapper.action(_action((0.2, -0.1, 0.4)))
    assert baseline.action(_action((0.3, -0.2, 0.5))) == mapper.action(
        _action((0.3, -0.2, 0.5))
    )


# 11. Strict edges accept the canonical tokens plus known aliases (including
# stale "Roll Only"/"Full") but reject unknown tokens outright.
def test_strict_edges_accept_aliases_and_reject_unknown():
    from telerobot.server.websocket_server import WebSocketServer

    invalid = ("Maybe", "Unsafe", "", "ROLL ONLY", 123, None, ["On"])
    for bad in invalid:
        assert not is_valid_teleop_settings_payload(
            _base_contract_payload(wrist_pivot_compensation=bad)
        )
    # Known aliases stay accepted at the strict dashboard/HTTP edge.
    for good in ("Off", "On", "Full", "Roll Only", "roll only", "on", "off",
                 "true", "false", True, False):
        assert is_valid_teleop_settings_payload(
            _base_contract_payload(wrist_pivot_compensation=good)
        ), good

    base_packet = {
        "workspace_scale": "1:1 (Normal)",
        "gripper_trigger_mode": "Press Trigger to Open",
        "motion_smoothing": "Balanced",
    }
    for bad in invalid:
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        assert server._accept_runtime_settings(
            dict(base_packet, wrist_pivot_compensation=bad), owner
        ) is False
    # Known aliases stay accepted at the websocket strict edge and forward
    # the canonical token.
    for good, expected in (
        ("On", "On"),
        (True, "On"),
        ("Full", "On"),
        ("full", "On"),
        (False, "Off"),
        ("Roll Only", "Off"),
        ("Off", "Off"),
    ):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        assert server._accept_runtime_settings(
            dict(base_packet, wrist_pivot_compensation=good), owner
        ) is True, good
        assert server.last_runtime_settings["wrist_pivot_compensation"] == expected, good


# 12. Accept + ack with a raw legacy alias succeeds and stores "On".
def test_legacy_alias_ack_compares_canonical_tokens():
    from telerobot.server.websocket_server import WebSocketServer

    base_packet = {
        "workspace_scale": "1:1 (Normal)",
        "gripper_trigger_mode": "Press Trigger to Open",
        "motion_smoothing": "Balanced",
    }
    for raw in ("On", "Full", True):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        assert server._accept_runtime_settings(
            dict(base_packet, wrist_pivot_compensation=raw), owner
        ) is True
        assert server.last_runtime_settings["wrist_pivot_compensation"] == "On"
        # The ack carries the RAW alias back; canonical comparison must
        # accept it instead of failing the transaction into a rollback.
        assert server.acknowledge_runtime_settings(
            owner, applied=True, expected_settings={"wrist_pivot_compensation": raw}
        ) is True
        assert server.last_runtime_settings["wrist_pivot_compensation"] == "On"
        assert owner not in server._runtime_settings_previous

    # A genuine mismatch still fails the ack (no silent pass).
    server = WebSocketServer(use_ssl=False)
    owner = object()
    server._observation_owner = owner
    assert server._accept_runtime_settings(
        dict(base_packet, wrist_pivot_compensation="On"), owner
    ) is True
    assert server.acknowledge_runtime_settings(
        owner, applied=True, expected_settings={"wrist_pivot_compensation": "Off"}
    ) is False
    assert owner in server._runtime_settings_previous


# 13. Arc x Pivot exclusion matrix: the 4 combinations of Arc Off/On x Pivot
# Off/On canonicalize (Arc On implies stored/effective pivot Off) across
# initial load, live change, partial settings update, reconnect, staged
# setting while disconnected, rollback, and soft reset.
def test_arc_by_pivot_exclusion_matrix_across_surfaces(tmp_path):
    combos = list(itertools.product(("Off", "On"), ("Off", "On")))

    for arc, pivot in combos:
        expected_pivot = "Off" if arc == "On" else pivot

        # Surface 1: initial load from config.yaml.
        path = tmp_path / f"config_{arc}_{pivot}.yaml"
        _write_minimal_config(
            path,
            f'  wrist_pivot_compensation: "{pivot}"\n  natural_wrist_arc: "{arc}"\n',
        )
        loaded = load_config(path)
        assert loaded.teleop.wrist_pivot_compensation == expected_pivot, (arc, pivot)
        assert loaded.teleop.natural_wrist_arc == arc, (arc, pivot)

        # Surface 2: live change on a latched controller.
        probe, mapper, releases = _latched_probe()
        action_calls = []
        original_action = mapper.action

        def counted_action(action, _original=original_action):
            action_calls.append(True)
            return _original(action)

        mapper.action = counted_action
        changed = probe.update_runtime_settings(
            wrist_pivot_mode=pivot, natural_wrist_arc=(arc == "On")
        )
        assert probe._runtime_wrist_pivot_mode == expected_pivot, (arc, pivot)
        assert probe._runtime_natural_wrist_arc is (arc == "On"), (arc, pivot)
        assert mapper.wrist_pivot_mode == expected_pivot, (arc, pivot)
        expect_change = (expected_pivot != "Off") or (arc == "On")
        assert changed is expect_change, (arc, pivot)
        if expect_change:
            assert releases == [True], (arc, pivot)
            assert mapper._pos_reference is None, (arc, pivot)
            assert mapper._pending_latch is True, (arc, pivot)
        else:
            assert releases == [], (arc, pivot)
            assert mapper._pos_reference is not None, (arc, pivot)
        assert action_calls == [], (arc, pivot)
        probe.robot.send_action.assert_not_called()

        # Surface 3: partial settings update (arc arrives, pivot preserved).
        existing = {
            "runtime_settings_schema": 2,
            "joint_movement_clamp": "Off",
            "joint_movement_clamp_custom_deg": 10.0,
            "end_effector_movement_clamp": "Custom",
            "end_effector_movement_clamp_custom_cm": 3.5,
            "wrist_pivot_compensation": pivot,
            "natural_wrist_arc": "Off",
        }
        merged = merge_runtime_settings_preserving_clamps(
            {"natural_wrist_arc": arc}, existing, _cfg()
        )
        effective, _ = resolve_startup_runtime_settings(merged, _cfg())
        assert effective["wrist_pivot_compensation"] == expected_pivot, (arc, pivot)
        assert effective["natural_wrist_arc"] == arc, (arc, pivot)

        # Surface 4: reconnect applies the canonical pair to the controller.
        # The CLI apply decision canonicalizes first (Arc On forces pivot
        # Off) and forwards that pair; a reconnecting controller stores
        # exactly the forwarded pair.
        settings = {
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "wrist_pivot_compensation": pivot,
            "natural_wrist_arc": arc,
        }
        recorder = _RecordingController()
        apply_runtime_settings_to_controller(recorder, settings, phase="post-connect")
        assert recorder.forwarded["wrist_pivot_mode"] == expected_pivot, (arc, pivot)
        assert recorder.forwarded["natural_wrist_arc"] is (arc == "On"), (arc, pivot)
        reconnect_probe, reconnect_mapper, reconnect_releases = _latched_probe()
        changed = reconnect_probe.update_runtime_settings(
            wrist_pivot_mode=recorder.forwarded["wrist_pivot_mode"],
            natural_wrist_arc=recorder.forwarded["natural_wrist_arc"],
        )
        assert changed is expect_change, (arc, pivot)
        assert reconnect_probe._runtime_wrist_pivot_mode == expected_pivot, (arc, pivot)
        assert reconnect_probe._runtime_natural_wrist_arc is (arc == "On"), (arc, pivot)
        assert reconnect_mapper.wrist_pivot_mode == expected_pivot, (arc, pivot)
        assert (reconnect_releases == [True]) is expect_change, (arc, pivot)

        # Surface 5: staged setting while disconnected (supervisor owner).
        result, staged = _stopped_owner_apply(
            _base_contract_payload(
                wrist_pivot_compensation=pivot, natural_wrist_arc=arc
            )
        )
        assert result["status"] == "succeeded", (arc, pivot)
        assert staged["wrist_pivot_compensation"] == expected_pivot, (arc, pivot)
        assert staged["natural_wrist_arc"] == arc, (arc, pivot)

        # Surface 6: rollback restores the pre-apply pair.
        rollback_probe, rollback_mapper, _ = _latched_probe()
        latched_reference = rollback_mapper._pos_reference
        snapshot = rollback_probe.runtime_settings_snapshot()
        rollback_probe.update_runtime_settings(
            wrist_pivot_mode=pivot, natural_wrist_arc=(arc == "On")
        )
        assert rollback_probe._runtime_wrist_pivot_mode == expected_pivot, (arc, pivot)
        rollback_probe.restore_runtime_settings(snapshot)
        assert rollback_probe._runtime_wrist_pivot_mode == "Off", (arc, pivot)
        assert rollback_probe._runtime_natural_wrist_arc is False, (arc, pivot)
        assert rollback_mapper.wrist_pivot_mode == "Off", (arc, pivot)
        assert rollback_mapper._pos_reference == latched_reference, (arc, pivot)

        # Surface 7: soft reset rebuilds the pipeline from the remembered
        # (already canonical) pair, so the rebuilt mapper carries it too.
        reset_probe, _, _ = _latched_probe()
        reset_probe.update_runtime_settings(
            wrist_pivot_mode=pivot, natural_wrist_arc=(arc == "On")
        )
        rebuilt = _build_pipeline(
            wrist_pivot_mode=reset_probe._runtime_wrist_pivot_mode,
            natural_wrist_arc=reset_probe._runtime_natural_wrist_arc,
        )
        assert rebuilt.steps[0].wrist_pivot_mode == expected_pivot, (arc, pivot)


# 14. No auto re-enable: Arc On forces pivot Off, and turning Arc back Off
# leaves the pivot Off until the user explicitly chooses On again.
def test_no_auto_reenable_when_arc_goes_off():
    probe, mapper, releases = _latched_probe()

    assert probe.update_runtime_settings(wrist_pivot_mode="On") is True
    assert probe._runtime_wrist_pivot_mode == "On"

    assert probe.update_runtime_settings(natural_wrist_arc=True) is True
    assert probe._runtime_wrist_pivot_mode == "Off"
    assert probe._runtime_natural_wrist_arc is True
    assert mapper.wrist_pivot_mode == "Off"

    assert probe.update_runtime_settings(natural_wrist_arc=False) is True
    assert probe._runtime_natural_wrist_arc is False
    assert probe._runtime_wrist_pivot_mode == "Off"
    assert mapper.wrist_pivot_mode == "Off"

    # Only an explicit new On re-enables the pivot.
    assert probe.update_runtime_settings(wrist_pivot_mode="On") is True
    assert probe._runtime_wrist_pivot_mode == "On"
    assert releases == [True, True, True, True]


# 15. Removal proof: no experimental imports; no reduced setting in production.
def test_no_experimental_imports_and_no_reduced_setting():
    violations = []
    for root in (REPO_ROOT / "src", REPO_ROOT / "launcher"):
        for path in sorted(root.rglob("*.py")):
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith(("import ", "from ")) and "experimental." in line:
                    violations.append(f"{path.relative_to(REPO_ROOT)}:{number}:{stripped}")
    assert violations == []

    assert "reduced_wrist_orientation" not in TeleopConfig.__dataclass_fields__
    assert not hasattr(TeleopConfig(), "reduced_wrist_orientation")
    assert not hasattr(
        MapVRActionToRobotAction(motion_smoothing="Off"), "reduced_wrist_orientation"
    )
    # A shelved key passed to the factory is dropped, never applied.
    pipeline = _build_pipeline(reduced_wrist_orientation="On")
    assert not hasattr(pipeline.steps[0], "reduced_wrist_orientation")

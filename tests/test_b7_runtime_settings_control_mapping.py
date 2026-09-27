"""B7 end-to-end-ish coverage for control-scheme/bindings plumbing (no hardware).

Defaults/back-compat (no keys -> Standard), durable round-trips through the
config writer/repository, invalid stored Custom -> effective Standard + log,
contract accept/reject, websocket accept/reject + state/ack keys, controller
single-release semantics, pre-owner staging, and writer output.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from launcher.control_bindings import (
    alternative_control_bindings,
    standard_control_bindings,
)
from launcher.headless_browser_supervisor import (
    HeadlessBrowserSupervisor,
    _DURABLE_TELEOP_FIELDS,
    _RUNTIME_CLAMP_FIELDS,
)
from launcher.launcher_settings import LauncherSettings
from launcher.launcher_settings_repository import (
    LauncherSettingsRepository,
    launcher_settings_from_document,
)
from launcher.teleop_settings_contract import is_valid_teleop_settings_payload
from launcher.windows_physical_runtime import WindowsPhysicalRuntime
from tests.support import module_available

# The lerobot-backed backend runtime (telerobot.cli/config/controller/server)
# is unavailable in minimal native environments.  Heavy classes below skip
# cleanly there and run wherever the full backend dependencies are
# installed; the launcher-side classes always run.
try:
    from telerobot.cli import (
        apply_runtime_settings_to_controller,
        format_control_bindings_file_line,
        merge_runtime_settings_preserving_clamps,
        resolve_startup_runtime_settings,
        write_runtime_settings_result,
    )
    from telerobot.config import TeleopConfig, load_config
    from telerobot.controller.controller import Controller
    from telerobot.server.websocket_server import WebSocketServer

    _BACKEND_RUNTIME_AVAILABLE = True
except ImportError:
    _BACKEND_RUNTIME_AVAILABLE = False

_NEEDS_BACKEND = unittest.skipUnless(
    _BACKEND_RUNTIME_AVAILABLE,
    "requires the lerobot-backed telerobot runtime "
    f"(lerobot installed: {module_available('lerobot')})",
)


def _valid_custom():
    return {
        "grip": "engage",
        "trigger": "none",
        "face_primary": "gripper_close",
        "face_secondary": "gripper_open",
        "thumbstick_y": "none",
        "thumbstick_x": "wrist_roll_analog",
    }


def _invalid_custom():
    # No engage binding: semantically invalid, but storable as a draft.
    return dict(_valid_custom(), grip="none")


def _legacy_cfg():
    """A config-like object from before B7 (no control attributes)."""
    return SimpleNamespace(
        teleop=SimpleNamespace(
            workspace_scale="1:1 (Normal)",
            gripper_trigger_mode="Press Trigger to Open",
            motion_smoothing="Balanced",
            gripper_speed_mode="Normal",
            natural_wrist_arc="Off",
        ),
        joint_movement_clamp_custom_deg=10.0,
        end_effector_movement_clamp_custom_cm=10.0,
        arms={},
    )


def _runtime_packet(**overrides):
    packet = {
        "type": "runtime_settings",
        "workspace_scale": "1:1 (Normal)",
        "gripper_trigger_mode": "Press Trigger to Open",
        "motion_smoothing": "Balanced",
        "gripper_speed_mode": "Normal",
    }
    packet.update(overrides)
    return packet


if _BACKEND_RUNTIME_AVAILABLE:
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

    def _make_probe():
        probe = _ProbeController.__new__(_ProbeController)
        probe.robot = Mock()
        probe.processors = {"right": SimpleNamespace(steps=[])}
        probe._runtime_position_scale = 1.0
        probe._runtime_rotation_scale = 1.0
        probe._runtime_gripper_trigger_mode = "Press Trigger to Open"
        probe._runtime_motion_smoothing = "Balanced"
        probe._runtime_gripper_speed_scale = 1.0
        probe._runtime_natural_wrist_arc = False
        probe._runtime_control_scheme = "Standard"
        probe._runtime_control_bindings = standard_control_bindings()
        probe._ee_clamp_observations = {}
        probe._ee_clamp_event_count = 0
        releases = []
        original_release = probe.release_teleop_input

        def counted_release():
            releases.append(True)
            original_release()

        probe.release_teleop_input = counted_release
        return probe, releases

    class _RecordingController:
        def __init__(self):
            self.forwarded = {}

        def update_runtime_clamps(self, **kwargs):
            return False

        def update_runtime_settings(self, **kwargs):
            self.forwarded = dict(kwargs)
            return True


class DefaultsBackCompatTests(unittest.TestCase):
    def test_launcher_settings_document_without_keys_is_standard(self):
        settings = launcher_settings_from_document({})
        self.assertEqual(settings.control_scheme, "Standard")
        self.assertEqual(settings.control_bindings, standard_control_bindings())
        settings = launcher_settings_from_document({"teleop": {}})
        self.assertEqual(settings.control_scheme, "Standard")
        self.assertEqual(settings.control_bindings, standard_control_bindings())

    def test_launcher_settings_updated_accepts_new_fields_and_still_rejects_unknown(self):
        settings = LauncherSettings().updated(
            control_scheme="Custom", control_bindings=_valid_custom()
        )
        self.assertEqual(settings.control_scheme, "Custom")
        self.assertEqual(settings.control_bindings, _valid_custom())
        with self.assertRaises(ValueError):
            LauncherSettings().updated(bogus_key="x")

    def test_launcher_settings_isolates_mutable_bindings(self):
        draft = _valid_custom()
        settings = LauncherSettings(control_bindings=draft)
        draft["grip"] = "mutated"
        self.assertEqual(settings.control_bindings["grip"], "engage")


@_NEEDS_BACKEND
class BackendStartupDefaultsTests(unittest.TestCase):
    def test_startup_defaults_are_standard_without_keys(self):
        effective, _ = resolve_startup_runtime_settings({}, _legacy_cfg())
        self.assertEqual(effective["control_scheme"], "Standard")
        self.assertEqual(effective["control_bindings"], standard_control_bindings())

    def test_unknown_scheme_falls_back_to_config_default(self):
        effective, _ = resolve_startup_runtime_settings(
            {"control_scheme": "Bogus", "control_bindings": _valid_custom()},
            _legacy_cfg(),
        )
        self.assertEqual(effective["control_scheme"], "Standard")

    def test_missing_bindings_become_standard_preset(self):
        effective, _ = resolve_startup_runtime_settings(
            {"control_scheme": "Custom"}, _legacy_cfg()
        )
        self.assertEqual(effective["control_scheme"], "Custom")
        self.assertEqual(effective["control_bindings"], standard_control_bindings())

    def test_invalid_stored_custom_preserves_draft_in_effective_dict(self):
        # Storage/transport keeps the draft; the EFFECTIVE config is derived
        # at apply time (the controller falls back to Standard there).
        effective, _ = resolve_startup_runtime_settings(
            {"control_scheme": "Custom", "control_bindings": _invalid_custom()},
            _legacy_cfg(),
        )
        self.assertEqual(effective["control_scheme"], "Custom")
        self.assertEqual(effective["control_bindings"], _invalid_custom())

    def test_teleop_config_defaults_are_standard(self):
        cfg = TeleopConfig()
        self.assertEqual(cfg.control_scheme, "Standard")
        self.assertEqual(cfg.control_bindings, standard_control_bindings())

    def test_load_config_without_keys_is_standard(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            LauncherSettingsRepository(path).save(
                LauncherSettings(recording_enabled=False), detected_port="dummy"
            )
            parsed = load_config(path)
        self.assertEqual(parsed.teleop.control_scheme, "Standard")
        self.assertEqual(parsed.teleop.control_bindings, standard_control_bindings())

    def test_load_config_round_trips_valid_custom(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            LauncherSettingsRepository(path).save(
                LauncherSettings(
                    control_scheme="Custom",
                    control_bindings=_valid_custom(),
                    recording_enabled=False,
                ),
                detected_port="dummy",
            )
            parsed = load_config(path)
        self.assertEqual(parsed.teleop.control_scheme, "Custom")
        self.assertEqual(parsed.teleop.control_bindings, _valid_custom())


class DurableRoundTripTests(unittest.TestCase):
    def test_valid_custom_round_trips_through_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            repository = LauncherSettingsRepository(path)
            repository.save(
                LauncherSettings(
                    control_scheme="Custom",
                    control_bindings=_valid_custom(),
                    recording_enabled=False,
                ),
                detected_port="dummy",
            )
            text = path.read_text(encoding="utf-8")
            self.assertIn('control_scheme: "Custom"', text)
            self.assertIn("control_bindings:", text)
            self.assertIn("gripper_close", text)
            restored = repository.load()
            self.assertEqual(restored.control_scheme, "Custom")
            self.assertEqual(restored.control_bindings, _valid_custom())

    def test_alternative_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            repository = LauncherSettingsRepository(path)
            repository.save(
                LauncherSettings(
                    control_scheme="Alternative", recording_enabled=False
                ),
                detected_port="dummy",
            )
            restored = repository.load()
            self.assertEqual(restored.control_scheme, "Alternative")
            self.assertEqual(
                restored.control_bindings, standard_control_bindings()
            )

    def test_invalid_custom_draft_is_preserved_by_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            repository = LauncherSettingsRepository(path)
            repository.save(
                LauncherSettings(
                    control_scheme="Custom",
                    control_bindings=_invalid_custom(),
                    recording_enabled=False,
                ),
                detected_port="dummy",
            )
            restored = repository.load()
            self.assertEqual(restored.control_scheme, "Custom")
            self.assertEqual(restored.control_bindings, _invalid_custom())

    def test_save_does_not_reset_control_keys_as_session_only(self):
        edited = LauncherSettings(
            workspace_scale="2:1 (Delicate)",
            control_scheme="Custom",
            control_bindings=_valid_custom(),
            gripper_speed_mode="Fast",
            wrist_roll_speed_mode="Slow",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            repository = LauncherSettingsRepository(path)
            repository.save(edited, detected_port="dummy")
            restored = repository.load()
            # Session-only workspace choice resets; durable control keys
            # and (E1.1) durable speed choices stay.
            self.assertEqual(restored.workspace_scale, "1:1 (Normal)")
            self.assertEqual(restored.control_scheme, "Custom")
            self.assertEqual(restored.control_bindings, _valid_custom())
            self.assertEqual(restored.gripper_speed_mode, "Fast")
            self.assertEqual(restored.wrist_roll_speed_mode, "Slow")

    def test_unknown_stored_scheme_is_conservative(self):
        settings = launcher_settings_from_document(
            {"teleop": {"control_scheme": "Bogus"}}
        )
        self.assertEqual(settings.control_scheme, "Standard")

    def test_malformed_stored_bindings_become_preset_with_log(self):
        with self.assertLogs(
            "launcher.launcher_settings_repository", level="WARNING"
        ) as captured:
            settings = launcher_settings_from_document(
                {"teleop": {"control_scheme": "Custom", "control_bindings": {"jetpack": 5}}}
            )
        self.assertEqual(settings.control_bindings, standard_control_bindings())
        self.assertTrue(captured.records)

    def test_invalid_stored_custom_resolves_to_effective_standard_with_log(self):
        from launcher.control_bindings import effective_control_config

        stored = launcher_settings_from_document(
            {"teleop": {"control_scheme": "Custom", "control_bindings": _invalid_custom()}}
        )
        self.assertEqual(stored.control_bindings, _invalid_custom())
        with self.assertLogs("launcher.control_bindings", level="WARNING") as captured:
            scheme, bindings, fallback, errors = effective_control_config(
                stored.control_scheme, stored.control_bindings
            )
        self.assertEqual(scheme, "Standard")
        self.assertEqual(bindings, standard_control_bindings())
        self.assertTrue(fallback)
        self.assertTrue(errors)
        self.assertEqual(len(captured.records), 1)


class ContractTests(unittest.TestCase):
    def _base_payload(self):
        return {
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "wrist_roll_speed_mode": "Normal",
            "natural_wrist_arc": "Off",
            "teleop_frequency": 30,
        }

    def test_payload_without_new_keys_still_valid(self):
        self.assertTrue(is_valid_teleop_settings_payload(self._base_payload()))

    def test_legacy_pivot_key_is_ignored_by_the_contract(self):
        # Old clients may still send the abandoned pivot key with any
        # spelling: it is dropped before validation and never stored.
        for stale in ("Off", "On", "Full", "Roll Only", "Unsafe", 123):
            with self.subTest(stale=stale):
                payload = dict(self._base_payload(), wrist_pivot_compensation=stale)
                self.assertTrue(is_valid_teleop_settings_payload(payload))

    def test_arc_token_round_trips_through_the_contract(self):
        for token in ("Off", "On"):
            with self.subTest(token=token):
                self.assertTrue(
                    is_valid_teleop_settings_payload(
                        dict(self._base_payload(), natural_wrist_arc=token)
                    )
                )

    def test_payload_with_scheme_and_bindings_valid(self):
        payload = dict(
            self._base_payload(),
            control_scheme="Custom",
            control_bindings=_valid_custom(),
        )
        self.assertTrue(is_valid_teleop_settings_payload(payload))

    def test_payload_with_scheme_only_valid(self):
        payload = dict(self._base_payload(), control_scheme="Alternative")
        self.assertTrue(is_valid_teleop_settings_payload(payload))

    def test_semantic_invalid_draft_is_transport_valid(self):
        payload = dict(
            self._base_payload(),
            control_scheme="Custom",
            control_bindings=_invalid_custom(),
        )
        self.assertTrue(is_valid_teleop_settings_payload(payload))

    def test_unknown_scheme_rejected(self):
        payload = dict(self._base_payload(), control_scheme="Bogus")
        self.assertFalse(is_valid_teleop_settings_payload(payload))

    def test_bindings_wrong_types_rejected(self):
        for bad in (
            "engage",
            42,
            True,
            ["engage"],
            {"grip": 5},
            {"grip": "engage", "jetpack": "engage"},
            {"grip": "engage", "trigger": None},
        ):
            with self.subTest(bad=bad):
                payload = dict(self._base_payload(), control_bindings=bad)
                self.assertFalse(is_valid_teleop_settings_payload(payload))

    def test_partial_draft_is_transport_valid(self):
        payload = dict(
            self._base_payload(), control_bindings={"grip": "engage"}
        )
        self.assertTrue(is_valid_teleop_settings_payload(payload))


@_NEEDS_BACKEND
class WebsocketTransportTests(unittest.TestCase):
    def test_accept_carries_scheme_and_bindings(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        accepted = server._accept_runtime_settings(
            _runtime_packet(
                control_scheme="Custom", control_bindings=_valid_custom()
            ),
            owner,
        )
        self.assertTrue(accepted)
        self.assertEqual(server.last_runtime_settings["control_scheme"], "Custom")
        self.assertEqual(
            server.last_runtime_settings["control_bindings"], _valid_custom()
        )

    def test_unknown_scheme_rejects_whole_message(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        self.assertFalse(
            server._accept_runtime_settings(
                _runtime_packet(control_scheme="Bogus"), owner
            )
        )
        self.assertIsNone(server.last_runtime_settings)

    def test_bindings_wrong_types_reject_whole_message(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        for bad in (
            "engage",
            42,
            True,
            ["engage"],
            {"grip": 5},
            {"grip": "engage", "jetpack": "engage"},
        ):
            with self.subTest(bad=bad):
                self.assertFalse(
                    server._accept_runtime_settings(
                        _runtime_packet(control_bindings=bad), owner
                    )
                )
        self.assertIsNone(server.last_runtime_settings)

    def test_semantic_invalid_draft_is_accepted_and_preserved(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        self.assertTrue(
            server._accept_runtime_settings(
                _runtime_packet(
                    control_scheme="Custom", control_bindings=_invalid_custom()
                ),
                owner,
            )
        )
        self.assertEqual(
            server.last_runtime_settings["control_bindings"], _invalid_custom()
        )

    def test_missing_keys_fall_back_to_authoritative_defaults(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        self.assertTrue(server._accept_runtime_settings(_runtime_packet(), owner))
        self.assertEqual(server.last_runtime_settings["control_scheme"], "Standard")
        self.assertEqual(
            server.last_runtime_settings["control_bindings"],
            standard_control_bindings(),
        )

    def test_defaults_merge_carries_keys(self):
        server = WebSocketServer(use_ssl=False)
        server.set_runtime_settings_defaults(
            {"control_scheme": "Custom", "control_bindings": _valid_custom()}
        )
        self.assertEqual(server.runtime_settings_defaults["control_scheme"], "Custom")
        self.assertEqual(
            server.runtime_settings_defaults["control_bindings"], _valid_custom()
        )

    def test_unknown_scheme_in_defaults_is_conservative(self):
        server = WebSocketServer(use_ssl=False)
        server.set_runtime_settings_defaults({"control_scheme": "Bogus"})
        self.assertEqual(server.runtime_settings_defaults["control_scheme"], "Standard")

    def test_applied_ack_merges_keys_into_authoritative_state(self):
        # Both runtime_settings_state and runtime_settings_ack spread the
        # same authoritative defaults dict, so asserting the merge proves
        # both payloads carry the keys.
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        self.assertTrue(
            server._accept_runtime_settings(
                _runtime_packet(
                    control_scheme="Custom", control_bindings=_valid_custom()
                ),
                owner,
            )
        )
        self.assertTrue(
            server.acknowledge_runtime_settings(
                owner,
                applied=True,
                expected_settings=_runtime_packet(
                    control_scheme="Custom", control_bindings=_valid_custom()
                ),
            )
        )
        self.assertEqual(server.runtime_settings_defaults["control_scheme"], "Custom")
        self.assertEqual(
            server.runtime_settings_defaults["control_bindings"], _valid_custom()
        )

    def test_pre_owner_staged_settings_carry_keys(self):
        server = WebSocketServer(use_ssl=False)
        stranger = object()
        self.assertTrue(
            server._accept_runtime_settings(
                _runtime_packet(
                    control_scheme="Alternative",
                    control_bindings=alternative_control_bindings(),
                ),
                stranger,
            )
        )
        staged = server._pending_runtime_settings[stranger]
        self.assertEqual(staged["control_scheme"], "Alternative")
        self.assertEqual(
            staged["control_bindings"], alternative_control_bindings()
        )


@_NEEDS_BACKEND
class OneInFlightGuardB7ReachabilityTests(unittest.TestCase):
    """FIX 15: is the one-in-flight guard latch reachable through B7 flows?

    ``acknowledge_runtime_settings`` returns False (leaving
    ``_runtime_settings_previous`` armed, so later sends from that owner are
    rejected until disconnect) only on an expected-vs-stored content
    mismatch. The B7-relevant comparisons (``control_scheme``,
    ``control_bindings``) normalize BOTH sides,
    so every transport-accepted B7 packet acknowledges cleanly and the guard
    clears. A legacy ``wrist_pivot_compensation`` key is ignored at accept
    time (never stored) and skipped by the ack comparison, so it also acks
    cleanly. The latch stays reachable only through NON-B7 coercions (e.g.
    the pre-existing ``gripper_speed_mode`` repair), which this class pins as
    pre-existing behavior without changing transport semantics.
    """

    def _owned_server(self):
        server = WebSocketServer(use_ssl=False)
        owner = object()
        server._observation_owner = owner
        return server, owner

    def test_b7_payload_shapes_acknowledge_and_clear_the_guard(self):
        shapes = [
            {"control_scheme": "Standard"},
            {"control_scheme": "Alternative"},
            {
                "control_scheme": "Custom",
                "control_bindings": _valid_custom(),
            },
            {
                "control_scheme": "Custom",
                "control_bindings": _invalid_custom(),
            },
            {"control_scheme": "Custom", "control_bindings": {"grip": "engage"}},
            {
                # Legacy pivot key: ignored at accept, skipped by the ack
                # comparison, so an old client still acks cleanly.
                "control_scheme": "Custom",
                "control_bindings": _valid_custom(),
                "wrist_pivot_compensation": "Full",
            },
        ]
        for shape in shapes:
            with self.subTest(shape=sorted(shape)):
                server, owner = self._owned_server()
                packet = _runtime_packet(**shape)
                self.assertTrue(
                    server._accept_runtime_settings(dict(packet), owner)
                )
                self.assertTrue(
                    server.acknowledge_runtime_settings(
                        owner, applied=True, expected_settings=packet
                    )
                )
                self.assertNotIn(owner, server._runtime_settings_previous)
                # The guard is not latched: a subsequent distinct send from
                # the same owner is accepted.
                self.assertTrue(
                    server._accept_runtime_settings(
                        _runtime_packet(control_scheme="Alternative"), owner
                    )
                )

    def test_non_b7_coercion_mismatch_still_latches_pre_existing(self):
        # Pre-existing mechanism (not B7): an invalid gripper_speed_mode is
        # repaired to "Normal" on accept, so acknowledging against the raw
        # packet mismatches and the guard stays armed. E1 made "Fast" a
        # valid mode, so the repair case uses a genuinely unknown token.
        server, owner = self._owned_server()
        packet = _runtime_packet(gripper_speed_mode="Turbo")
        self.assertTrue(
            server._accept_runtime_settings(dict(packet), owner)
        )
        self.assertEqual(
            server.last_runtime_settings["gripper_speed_mode"], "Normal"
        )
        self.assertFalse(
            server.acknowledge_runtime_settings(
                owner, applied=True, expected_settings=packet
            )
        )
        self.assertIn(owner, server._runtime_settings_previous)
        self.assertFalse(
            server._accept_runtime_settings(_runtime_packet(), owner)
        )

    def test_fast_gripper_speed_is_valid_and_acknowledges_cleanly(self):
        # E1: Slow/Normal/Fast are all transport-valid speed modes; a Fast
        # packet acknowledges against the raw packet with no coercion.
        server, owner = self._owned_server()
        packet = _runtime_packet(gripper_speed_mode="Fast",
                                 wrist_roll_speed_mode="Fast")
        self.assertTrue(
            server._accept_runtime_settings(dict(packet), owner)
        )
        self.assertEqual(
            server.last_runtime_settings["gripper_speed_mode"], "Fast"
        )
        self.assertEqual(
            server.last_runtime_settings["wrist_roll_speed_mode"], "Fast"
        )
        self.assertTrue(
            server.acknowledge_runtime_settings(
                owner, applied=True, expected_settings=packet
            )
        )
        self.assertNotIn(owner, server._runtime_settings_previous)


@_NEEDS_BACKEND
class ControllerReleaseTests(unittest.TestCase):
    def test_initial_standard_apply_does_not_release(self):
        probe, releases = _make_probe()
        changed = probe.update_runtime_settings(
            control_scheme="Standard",
            control_bindings=standard_control_bindings(),
        )
        self.assertFalse(changed)
        self.assertEqual(releases, [])

    def test_effective_change_releases_exactly_once(self):
        probe, releases = _make_probe()
        changed = probe.update_runtime_settings(
            control_scheme="Alternative", control_bindings=None
        )
        self.assertTrue(changed)
        self.assertEqual(len(releases), 1)
        self.assertEqual(probe._runtime_control_scheme, "Alternative")

    def test_repeated_effective_config_does_not_release(self):
        probe, releases = _make_probe()
        probe.update_runtime_settings(
            control_scheme="Custom", control_bindings=_valid_custom()
        )
        self.assertEqual(len(releases), 1)
        changed = probe.update_runtime_settings(
            control_scheme="Custom", control_bindings=dict(_valid_custom())
        )
        self.assertFalse(changed)
        self.assertEqual(len(releases), 1)

    def test_invalid_draft_only_change_does_not_release(self):
        probe, releases = _make_probe()
        # From Standard, an invalid Custom draft is effectively Standard.
        changed = probe.update_runtime_settings(
            control_scheme="Custom", control_bindings=_invalid_custom()
        )
        self.assertFalse(changed)
        self.assertEqual(releases, [])
        # A different invalid draft is still effectively Standard.
        changed = probe.update_runtime_settings(
            control_scheme="Custom",
            control_bindings=dict(_invalid_custom(), trigger="gripper_open"),
        )
        self.assertFalse(changed)
        self.assertEqual(releases, [])
        # ... while the stored draft is preserved verbatim.
        self.assertEqual(
            probe._runtime_control_bindings,
            dict(_invalid_custom(), trigger="gripper_open"),
        )

    def test_invalid_to_valid_custom_releases_once(self):
        probe, releases = _make_probe()
        probe.update_runtime_settings(
            control_scheme="Custom", control_bindings=_invalid_custom()
        )
        self.assertEqual(releases, [])
        changed = probe.update_runtime_settings(
            control_scheme="Custom", control_bindings=_valid_custom()
        )
        self.assertTrue(changed)
        self.assertEqual(len(releases), 1)

    def test_unknown_scheme_is_conservative_and_quiet(self):
        probe, releases = _make_probe()
        changed = probe.update_runtime_settings(control_scheme="Bogus")
        self.assertFalse(changed)
        self.assertEqual(releases, [])
        self.assertEqual(probe._runtime_control_scheme, "Standard")

    def test_mapping_change_coalesces_with_arc_change_into_one_release(self):
        probe, releases = _make_probe()
        changed = probe.update_runtime_settings(
            natural_wrist_arc=True,
            control_scheme="Alternative",
            control_bindings=None,
        )
        self.assertTrue(changed)
        self.assertEqual(len(releases), 1)

    def test_unknown_extra_keys_still_ignored(self):
        probe, releases = _make_probe()
        changed = probe.update_runtime_settings(bogus_key="bogus")
        self.assertFalse(changed)
        self.assertEqual(releases, [])

    def test_snapshot_restore_round_trips_control_state(self):
        probe, releases = _make_probe()
        snapshot = probe.runtime_settings_snapshot()
        probe.update_runtime_settings(
            control_scheme="Custom", control_bindings=_valid_custom()
        )
        self.assertEqual(len(releases), 1)
        probe.restore_runtime_settings(snapshot)
        self.assertEqual(probe._runtime_control_scheme, "Standard")
        self.assertEqual(
            probe._runtime_control_bindings, standard_control_bindings()
        )
        # Restored snapshot state is live again: re-applying Custom releases.
        changed = probe.update_runtime_settings(
            control_scheme="Custom", control_bindings=_valid_custom()
        )
        self.assertTrue(changed)
        self.assertEqual(len(releases), 2)

    def test_apply_helper_forwards_scheme_and_bindings(self):
        recorder = _RecordingController()
        apply_runtime_settings_to_controller(
            recorder,
            {
                "workspace_scale": "1:1 (Normal)",
                "gripper_trigger_mode": "Press Trigger to Open",
                "motion_smoothing": "Balanced",
                "gripper_speed_mode": "Normal",
                "natural_wrist_arc": "Off",
                "control_scheme": "Custom",
                "control_bindings": _valid_custom(),
            },
            phase="startup",
        )
        self.assertEqual(recorder.forwarded["control_scheme"], "Custom")
        self.assertEqual(recorder.forwarded["control_bindings"], _valid_custom())


@_NEEDS_BACKEND
class MergePreservingTests(unittest.TestCase):
    def test_partial_vr_packet_keeps_durable_control_mapping(self):
        existing = {
            "runtime_settings_schema": 2,
            "control_scheme": "Custom",
            "control_bindings": _valid_custom(),
        }
        merged = merge_runtime_settings_preserving_clamps(
            {"workspace_scale": "2:1 (Delicate)"}, existing, _legacy_cfg()
        )
        self.assertEqual(merged["control_scheme"], "Custom")
        self.assertEqual(merged["control_bindings"], _valid_custom())
        effective, _ = resolve_startup_runtime_settings(merged, _legacy_cfg())
        self.assertEqual(effective["control_scheme"], "Custom")
        self.assertEqual(effective["control_bindings"], _valid_custom())

    def test_vr_packet_control_values_ride_through_merge(self):
        merged = merge_runtime_settings_preserving_clamps(
            {"control_scheme": "Alternative"}, {}, _legacy_cfg()
        )
        self.assertEqual(merged["control_scheme"], "Alternative")
        self.assertEqual(
            merged["control_bindings"], standard_control_bindings()
        )


class SupervisorPlumbingTests(unittest.TestCase):
    class _Repository:
        def __init__(self):
            self.value = LauncherSettings(recording_enabled=False)

        def load(self):
            return self.value

        def save(self, value):
            self.value = value

    def _supervisor(self, directory):
        return HeadlessBrowserSupervisor(
            config_path=Path(directory) / "config.yaml",
            launch_server=lambda *_args: True,
            stop_server=lambda *_args: None,
            settings_repository=self._Repository(),
        )

    def _payload(self):
        return {
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "wrist_roll_speed_mode": "Normal",
            "natural_wrist_arc": "Off",
            "teleop_frequency": 30,
            "control_scheme": "Custom",
            "control_bindings": _valid_custom(),
        }

    def test_stopped_teleop_settings_persist_and_publish_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor = self._supervisor(directory)
            result = supervisor._set_teleop_settings(self._payload())
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(supervisor.settings.control_scheme, "Custom")
            self.assertEqual(
                supervisor.settings.control_bindings, _valid_custom()
            )
            runtime_text = (
                Path(directory) / "runtime_settings.yaml"
            ).read_text(encoding="utf-8")
            self.assertIn('control_scheme: "Custom"', runtime_text)
            self.assertIn("control_bindings:", runtime_text)
            self.assertIn("gripper_close", runtime_text)

    def test_running_teleop_settings_stage_keys_in_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor = self._supervisor(directory)
            supervisor.backend.lifecycle.begin()
            identity = supervisor.backend.lifecycle.attach_process(
                object(), "test"
            )
            supervisor.backend.lifecycle.mark_ready(identity)
            result = supervisor._set_teleop_settings(self._payload())
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["apply_status"], "pending")
            pending = supervisor._runtime_settings_pending
            self.assertEqual(pending["desired"]["control_scheme"], "Custom")
            self.assertEqual(
                pending["desired"]["control_bindings"], _valid_custom()
            )

    def test_session_reset_keeps_durable_control_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor = self._supervisor(directory)
            supervisor._set_teleop_settings(self._payload())
            supervisor._reset_session_teleop_settings()
            self.assertEqual(supervisor.settings.control_scheme, "Custom")
            self.assertEqual(
                supervisor.settings.control_bindings, _valid_custom()
            )

    def test_snapshot_effective_reflects_applied_mapping_not_desired(self):
        # The robot follows the APPLIED settings: desired Standard with an
        # applied Alternative must show Alternative as effective.
        with tempfile.TemporaryDirectory() as directory:
            supervisor = self._supervisor(directory)
            supervisor._applied_teleop_settings = {
                **supervisor._applied_teleop_settings,
                "control_scheme": "Alternative",
                "control_bindings": alternative_control_bindings(),
            }
            observation = supervisor._build_observation()
            desired = observation["settings"]["desired"]
            self.assertEqual(desired["control_scheme"], "Standard")
            self.assertEqual(
                desired["effective_control_scheme"], "Alternative"
            )
            self.assertEqual(
                desired["effective_control_bindings"],
                alternative_control_bindings(),
            )
            self.assertTrue(desired["control_bindings_valid"])
            self.assertEqual(desired["control_bindings_errors"], [])

    def test_snapshot_effective_validity_follows_applied_not_draft(self):
        # An invalid desired Custom draft with a valid applied Standard must
        # report the APPLIED validity (valid) while still exposing the draft
        # validity separately for the editor warning.
        with tempfile.TemporaryDirectory() as directory:
            supervisor = self._supervisor(directory)
            supervisor._settings = supervisor._settings.updated(
                control_scheme="Custom", control_bindings=_invalid_custom()
            )
            observation = supervisor._build_observation()
            desired = observation["settings"]["desired"]
            # Stored values keep the draft...
            self.assertEqual(desired["control_scheme"], "Custom")
            self.assertEqual(desired["control_bindings"], _invalid_custom())
            # ...the human-facing effective state follows the applied Standard...
            self.assertEqual(desired["effective_control_scheme"], "Standard")
            self.assertEqual(
                desired["effective_control_bindings"],
                standard_control_bindings(),
            )
            self.assertTrue(desired["control_bindings_valid"])
            self.assertEqual(desired["control_bindings_errors"], [])
            # ...and the draft validity is exposed separately for the editor.
            self.assertFalse(desired["draft_control_bindings_valid"])
            self.assertTrue(desired["draft_control_bindings_errors"])
            self.assertIn("control_scheme", desired["teleop_options"])
            self.assertIn(
                "control_binding_compatibility", desired["teleop_options"]
            )

    def _write_vr_result(self, supervisor, *, scheme, bindings, **overrides):
        """Publish a Quest-applied result file without the backend writer.

        Omitted keys are carried forward from the applied state, mirroring
        the CLI merge (merge_runtime_settings_preserving_clamps), so a
        partial VR packet never resets durable fields to defaults.
        """
        applied = dict(supervisor._applied_teleop_settings)
        applied["control_scheme"] = scheme
        applied["control_bindings"] = dict(bindings)
        applied.update(overrides)
        path = supervisor._runtime_settings_result_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "generation": 1,
                    "source": "vr",
                    "status": "applied",
                    "settings": applied,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    def test_vr_applied_mapping_persists_in_durable_settings(self):
        for scheme, bindings in (
            ("Alternative", alternative_control_bindings()),
            ("Custom", _valid_custom()),
        ):
            with self.subTest(scheme=scheme):
                with tempfile.TemporaryDirectory() as directory:
                    repository = self._Repository()
                    supervisor = HeadlessBrowserSupervisor(
                        config_path=Path(directory) / "config.yaml",
                        launch_server=lambda *_args: True,
                        stop_server=lambda *_args: None,
                        settings_repository=repository,
                    )
                    self._write_vr_result(
                        supervisor, scheme=scheme, bindings=bindings
                    )
                    supervisor._consume_runtime_settings_result()
                    # The Quest-applied mapping lands in the supervisor's
                    # durable settings and the applied (robot-following) state.
                    self.assertEqual(
                        supervisor.settings.control_scheme, scheme
                    )
                    self.assertEqual(
                        supervisor.settings.control_bindings, bindings
                    )
                    self.assertEqual(
                        supervisor._applied_teleop_settings["control_scheme"],
                        scheme,
                    )
                    self.assertEqual(
                        supervisor._applied_teleop_settings["control_bindings"],
                        bindings,
                    )
                    self.assertEqual(
                        repository.value.control_scheme, scheme
                    )
                    self.assertEqual(
                        repository.value.control_bindings, bindings
                    )
                    # A later session reset must not wipe the Quest change.
                    supervisor._reset_session_teleop_settings()
                    self.assertEqual(
                        supervisor.settings.control_scheme, scheme
                    )
                    self.assertEqual(
                        supervisor.settings.control_bindings, bindings
                    )
                    # An unrelated desktop edit republishes (not reverts) it.
                    supervisor._persist_settings(
                        workspace_scale="2:1 (Delicate)"
                    )
                    self.assertEqual(
                        supervisor.settings.control_scheme, scheme
                    )
                    runtime_text = (
                        Path(directory) / "runtime_settings.yaml"
                    ).read_text(encoding="utf-8")
                    self.assertIn(f'control_scheme: "{scheme}"', runtime_text)
                    # A backend restart reloads the Quest-applied mapping from
                    # the durable repository.
                    restarted = HeadlessBrowserSupervisor(
                        config_path=Path(directory) / "config.yaml",
                        launch_server=lambda *_args: True,
                        stop_server=lambda *_args: None,
                        settings_repository=repository,
                    )
                    self.assertEqual(
                        restarted.settings.control_scheme, scheme
                    )
                    self.assertEqual(
                        restarted.settings.control_bindings, bindings
                    )

    def test_vr_applied_arc_on_persists_through_reset_and_restart(self):
        # Quest-applied Natural Arc must land in the durable repository like
        # the other durable live controls (arc/scheme/bindings/clamps), or
        # the next supervisor write/restart reverts it.
        with tempfile.TemporaryDirectory() as directory:
            repository = self._Repository()
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda *_args: None,
                settings_repository=repository,
            )
            self._write_vr_result(
                supervisor,
                scheme="Alternative",
                bindings=alternative_control_bindings(),
                natural_wrist_arc="On",
            )
            supervisor._consume_runtime_settings_result()
            self.assertEqual(supervisor.settings.natural_wrist_arc, "On")
            self.assertEqual(supervisor.settings.control_scheme, "Alternative")
            self.assertEqual(
                supervisor._applied_teleop_settings["natural_wrist_arc"], "On"
            )
            self.assertEqual(repository.value.natural_wrist_arc, "On")
            self.assertEqual(repository.value.control_scheme, "Alternative")
            # An unrelated desktop edit republishes (not reverts) the
            # Quest-applied values into the emitted runtime file.
            supervisor._persist_settings(workspace_scale="2:1 (Delicate)")
            runtime_text = (Path(directory) / "runtime_settings.yaml").read_text(
                encoding="utf-8"
            )
            self.assertIn('natural_wrist_arc: "On"', runtime_text)
            self.assertIn('control_scheme: "Alternative"', runtime_text)
            # A later session reset must not wipe the Quest change.
            supervisor._reset_session_teleop_settings()
            self.assertEqual(supervisor.settings.natural_wrist_arc, "On")
            self.assertEqual(supervisor.settings.control_scheme, "Alternative")
            # A backend restart reloads the Quest-applied Arc from the
            # durable repository.
            restarted = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda *_args: None,
                settings_repository=repository,
            )
            self.assertEqual(restarted.settings.natural_wrist_arc, "On")
            self.assertEqual(restarted.settings.control_scheme, "Alternative")

    def test_vr_applied_arc_off_with_custom_bindings_stays_off(self):
        # The reverse direction: an explicit Arc Off plus a Custom binding
        # edit survives consume/reset/reload with bindings intact.
        with tempfile.TemporaryDirectory() as directory:
            repository = self._Repository()
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda *_args: None,
                settings_repository=repository,
            )
            self._write_vr_result(
                supervisor,
                scheme="Custom",
                bindings=_valid_custom(),
                natural_wrist_arc="Off",
            )
            supervisor._consume_runtime_settings_result()
            self.assertEqual(supervisor.settings.natural_wrist_arc, "Off")
            self.assertEqual(supervisor.settings.control_scheme, "Custom")
            self.assertEqual(
                supervisor.settings.control_bindings, _valid_custom()
            )
            self.assertEqual(repository.value.natural_wrist_arc, "Off")
            self.assertEqual(
                repository.value.control_bindings, _valid_custom()
            )
            supervisor._reset_session_teleop_settings()
            self.assertEqual(supervisor.settings.natural_wrist_arc, "Off")
            self.assertEqual(supervisor.settings.control_scheme, "Custom")
            self.assertEqual(
                supervisor.settings.control_bindings, _valid_custom()
            )
            restarted = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda *_args: None,
                settings_repository=repository,
            )
            self.assertEqual(restarted.settings.natural_wrist_arc, "Off")
            self.assertEqual(restarted.settings.control_scheme, "Custom")
            self.assertEqual(
                restarted.settings.control_bindings, _valid_custom()
            )

    def test_partial_vr_scheme_change_keeps_arc_and_clamps(self):
        # A VR result that only changes the control mapping (omitted keys
        # carried forward the way the CLI merges partial packets) must not
        # reset the Arc or clamp choices to defaults.
        with tempfile.TemporaryDirectory() as directory:
            repository = self._Repository()
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda *_args: None,
                settings_repository=repository,
            )
            self._write_vr_result(
                supervisor,
                scheme="Alternative",
                bindings=alternative_control_bindings(),
                natural_wrist_arc="On",
                joint_movement_clamp="Low",
                joint_movement_clamp_custom_deg=25.0,
                end_effector_movement_clamp="Medium",
                end_effector_movement_clamp_custom_cm=7.5,
            )
            supervisor._consume_runtime_settings_result()
            self.assertEqual(supervisor.settings.natural_wrist_arc, "On")
            # Only the mapping changes now; everything else rides through
            # from the previously applied state.
            self._write_vr_result(
                supervisor,
                scheme="Custom",
                bindings=_valid_custom(),
            )
            supervisor._consume_runtime_settings_result()
            self.assertEqual(supervisor.settings.control_scheme, "Custom")
            self.assertEqual(
                supervisor.settings.control_bindings, _valid_custom()
            )
            self.assertEqual(supervisor.settings.natural_wrist_arc, "On")
            self.assertEqual(supervisor.settings.joint_movement_clamp, "Low")
            self.assertEqual(
                supervisor.settings.joint_movement_clamp_custom_deg, 25.0
            )
            self.assertEqual(
                supervisor.settings.end_effector_movement_clamp, "Medium"
            )
            self.assertEqual(
                supervisor.settings.end_effector_movement_clamp_custom_cm, 7.5
            )
            self.assertEqual(repository.value.natural_wrist_arc, "On")
            self.assertEqual(repository.value.joint_movement_clamp, "Low")

    def test_stale_durable_settings_do_not_resurrect_over_applied(self):
        # A stale durable value lingering in _settings is overwritten by the
        # Quest-APPLIED result value, while session-only fields keep their
        # existing reset semantics.
        with tempfile.TemporaryDirectory() as directory:
            repository = self._Repository()
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda *_args: None,
                settings_repository=repository,
            )
            supervisor._settings = supervisor._settings.updated(
                natural_wrist_arc="Off",
                control_scheme="Standard",
                joint_movement_clamp="Low",
                workspace_scale="2:1 (Delicate)",
            )
            self._write_vr_result(
                supervisor,
                scheme="Alternative",
                bindings=alternative_control_bindings(),
                natural_wrist_arc="On",
                joint_movement_clamp="High",
            )
            supervisor._consume_runtime_settings_result()
            # The applied values win; the stale durable values do not come
            # back on a later write.
            self.assertEqual(supervisor.settings.natural_wrist_arc, "On")
            self.assertEqual(supervisor.settings.control_scheme, "Alternative")
            self.assertEqual(supervisor.settings.joint_movement_clamp, "High")
            self.assertEqual(repository.value.natural_wrist_arc, "On")
            supervisor._persist_settings(motion_smoothing="Light")
            self.assertEqual(supervisor.settings.natural_wrist_arc, "On")
            self.assertEqual(supervisor.settings.control_scheme, "Alternative")
            # Session-only choices are untouched by the durable consume and
            # still reset to defaults for the next session.
            self.assertEqual(supervisor.settings.workspace_scale, "2:1 (Delicate)")
            supervisor._reset_session_teleop_settings()
            self.assertEqual(supervisor.settings.workspace_scale, "1:1 (Normal)")
            self.assertEqual(supervisor.settings.natural_wrist_arc, "On")
            self.assertEqual(supervisor.settings.control_scheme, "Alternative")

    def test_vr_consume_persists_every_canonical_durable_field(self):
        # Audit: every member of the canonical durable set must survive a
        # VR-result consume, a session reset, and a restart, so a future
        # hand-spelled subset omission fails loudly.  teleop_frequency is
        # desktop-restart-only and must be left untouched by this channel.
        distinctive = {
            "natural_wrist_arc": "On",
            "control_scheme": "Alternative",
            "control_bindings": _valid_custom(),
            "gripper_speed_mode": "Fast",
            "wrist_roll_speed_mode": "Slow",
            "joint_movement_clamp": "Low",
            "joint_movement_clamp_custom_deg": 25.0,
            "end_effector_movement_clamp": "Medium",
            "end_effector_movement_clamp_custom_cm": 7.5,
        }
        self.assertEqual(
            set(distinctive),
            set(_DURABLE_TELEOP_FIELDS | _RUNTIME_CLAMP_FIELDS),
        )
        for field in sorted(_DURABLE_TELEOP_FIELDS | _RUNTIME_CLAMP_FIELDS):
            with self.subTest(field=field):
                with tempfile.TemporaryDirectory() as directory:
                    repository = self._Repository()
                    supervisor = HeadlessBrowserSupervisor(
                        config_path=Path(directory) / "config.yaml",
                        launch_server=lambda *_args: True,
                        stop_server=lambda *_args: None,
                        settings_repository=repository,
                    )
                    overrides = {field: distinctive[field]}
                    scheme = "Standard"
                    bindings = standard_control_bindings()
                    if field == "control_scheme":
                        scheme = distinctive[field]
                        overrides = {}
                    elif field == "control_bindings":
                        # Keep the draft coherent with its scheme.
                        scheme = "Custom"
                        bindings = distinctive[field]
                        overrides = {}
                    self._write_vr_result(
                        supervisor,
                        scheme=scheme,
                        bindings=bindings,
                        **overrides,
                    )
                    supervisor._consume_runtime_settings_result()
                    expected = distinctive[field]
                    if field == "control_bindings":
                        self.assertEqual(
                            supervisor.settings.control_scheme, "Custom"
                        )
                    self.assertEqual(
                        getattr(supervisor.settings, field), expected
                    )
                    self.assertEqual(
                        getattr(repository.value, field), expected
                    )
                    self.assertEqual(
                        supervisor._applied_teleop_settings[field], expected
                    )
                    supervisor._reset_session_teleop_settings()
                    self.assertEqual(
                        getattr(supervisor.settings, field), expected
                    )
                    restarted = HeadlessBrowserSupervisor(
                        config_path=Path(directory) / "config.yaml",
                        launch_server=lambda *_args: True,
                        stop_server=lambda *_args: None,
                        settings_repository=repository,
                    )
                    self.assertEqual(
                        getattr(restarted.settings, field), expected
                    )
        with self.subTest(field="teleop_frequency_untouched"):
            with tempfile.TemporaryDirectory() as directory:
                repository = self._Repository()
                supervisor = HeadlessBrowserSupervisor(
                    config_path=Path(directory) / "config.yaml",
                    launch_server=lambda *_args: True,
                    stop_server=lambda *_args: None,
                    settings_repository=repository,
                )
                supervisor._settings = supervisor._settings.updated(
                    teleop_frequency=45
                )
                self._write_vr_result(
                    supervisor,
                    scheme="Alternative",
                    bindings=alternative_control_bindings(),
                    natural_wrist_arc="On",
                )
                supervisor._consume_runtime_settings_result()
                self.assertEqual(supervisor.settings.teleop_frequency, 45)
                supervisor._reset_session_teleop_settings()
                self.assertEqual(supervisor.settings.teleop_frequency, 45)

    def test_vr_applied_arc_on_round_trips_and_drops_legacy_pivot_end_to_end(self):
        # A stale result file may still carry the abandoned pivot key
        # alongside Arc On: Arc persists end to end while the pivot key is
        # dropped at consume time and never reaches the settings, the
        # applied state, the durable repository, or a restarted supervisor.
        with tempfile.TemporaryDirectory() as directory:
            repository = self._Repository()
            supervisor = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda *_args: None,
                settings_repository=repository,
            )
            self._write_vr_result(
                supervisor,
                scheme="Standard",
                bindings=standard_control_bindings(),
                natural_wrist_arc="On",
                wrist_pivot_compensation="On",
            )
            supervisor._consume_runtime_settings_result()
            self.assertEqual(supervisor.settings.natural_wrist_arc, "On")
            self.assertFalse(
                hasattr(supervisor.settings, "wrist_pivot_compensation")
            )
            self.assertEqual(
                supervisor._applied_teleop_settings["natural_wrist_arc"], "On"
            )
            self.assertNotIn(
                "wrist_pivot_compensation",
                supervisor._applied_teleop_settings,
            )
            self.assertEqual(repository.value.natural_wrist_arc, "On")
            self.assertFalse(
                hasattr(repository.value, "wrist_pivot_compensation")
            )
            supervisor._reset_session_teleop_settings()
            self.assertEqual(supervisor.settings.natural_wrist_arc, "On")
            restarted = HeadlessBrowserSupervisor(
                config_path=Path(directory) / "config.yaml",
                launch_server=lambda *_args: True,
                stop_server=lambda *_args: None,
                settings_repository=repository,
            )
            self.assertEqual(restarted.settings.natural_wrist_arc, "On")
            self.assertFalse(
                hasattr(restarted.settings, "wrist_pivot_compensation")
            )

    def test_snapshot_options_carry_binding_tables(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor = self._supervisor(directory)
            observation = supervisor._build_observation()
            options = observation["settings"]["desired"]["teleop_options"]
            self.assertEqual(
                options["control_scheme"], ["Standard", "Alternative", "Custom"]
            )
            self.assertEqual(len(options["control_binding_inputs"]), 6)
            # E1 adds precision_toggle to the action ids.
            self.assertEqual(len(options["control_binding_actions"]), 9)
            self.assertEqual(
                options["control_binding_compatibility"]["trigger"],
                ["none", "engage", "gripper_analog", "precision_toggle"],
            )


@_NEEDS_BACKEND
class ResultWriterTests(unittest.TestCase):
    def test_result_writer_echoes_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            result_path = Path(directory) / ".runtime_settings_applied.json"
            write_runtime_settings_result(
                {
                    "runtime_settings_generation": 3,
                    "workspace_scale": "1:1 (Normal)",
                    "gripper_trigger_mode": "Press Trigger to Open",
                    "motion_smoothing": "Balanced",
                    "gripper_speed_mode": "Normal",
                    "natural_wrist_arc": "Off",
                    "control_scheme": "Custom",
                    "control_bindings": _valid_custom(),
                    "joint_movement_clamp": "High",
                    "joint_movement_clamp_custom_deg": 10.0,
                    "end_effector_movement_clamp": "High",
                    "end_effector_movement_clamp_custom_cm": 10.0,
                },
                applied=True,
                path=result_path,
            )
            document = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(document["settings"]["control_scheme"], "Custom")
            self.assertEqual(
                document["settings"]["control_bindings"], _valid_custom()
            )


@_NEEDS_BACKEND
class VrFileSyncBindingsLineTests(unittest.TestCase):
    def _parsed(self, line):
        import yaml

        return yaml.safe_load(line)["control_bindings"]

    def test_partial_draft_round_trips_verbatim(self):
        parsed = self._parsed(format_control_bindings_file_line({"grip": "engage"}))
        self.assertEqual(parsed, {"grip": "engage"})

    def test_none_writes_an_empty_mapping(self):
        self.assertEqual(self._parsed(format_control_bindings_file_line(None)), {})

    def test_unknown_and_non_string_keys_are_dropped(self):
        parsed = self._parsed(
            format_control_bindings_file_line(
                {"grip": "none", "jetpack": "engage", "trigger": 5}
            )
        )
        self.assertEqual(parsed, {"grip": "none"})
        self.assertNotIn("jetpack", parsed)

    def test_partial_draft_resolves_to_standard_after_restart(self):
        from launcher.control_bindings import (
            effective_control_config,
            standard_control_bindings,
        )

        stored = self._parsed(
            format_control_bindings_file_line({"grip": "engage"})
        )
        # The runtime file keeps the draft partial (no Standard fill)...
        self.assertEqual(stored, {"grip": "engage"})
        effective, _ = resolve_startup_runtime_settings(
            {"control_scheme": "Custom", "control_bindings": stored},
            _legacy_cfg(),
        )
        self.assertEqual(effective["control_bindings"], {"grip": "engage"})
        # ...so every consumer's whole-map Standard fallback applies
        # consistently after restart.
        scheme, bindings, fallback, errors = effective_control_config(
            effective["control_scheme"], effective["control_bindings"]
        )
        self.assertEqual(scheme, "Standard")
        self.assertEqual(bindings, standard_control_bindings())
        self.assertTrue(fallback)
        self.assertTrue(errors)


class WindowsRuntimeWriterTests(unittest.TestCase):
    def test_write_runtime_settings_includes_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime_path = Path(directory) / "runtime_settings.yaml"
            runtime = WindowsPhysicalRuntime(
                root_dir=directory,
                runtime_dir=directory,
                config_path=Path(directory) / "config.yaml",
                runtime_settings_path=runtime_path,
                wsl_venv_path="/tmp/venv",
                log=lambda _line: None,
            )
            runtime.write_runtime_settings(
                LauncherSettings(
                    control_scheme="Custom",
                    control_bindings=_valid_custom(),
                )
            )
            text = runtime_path.read_text(encoding="utf-8")
            self.assertIn('control_scheme: "Custom"', text)
            self.assertIn("control_bindings:", text)
            self.assertIn("gripper_close", text)


if __name__ == "__main__":
    unittest.main()

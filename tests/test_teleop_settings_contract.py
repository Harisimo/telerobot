import unittest
import uuid
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path

from tests.support import module_available

if module_available("yaml"):
    from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor
    from launcher.supervisor_api import SupervisorAPIServer, _RequestError

from launcher.teleop_settings_contract import (
    TELEOP_SETTING_ACCEPTED_KEYS,
    is_valid_teleop_settings_payload,
)


def _base_payload():
    return {
        "workspace_scale": "1:1 (Normal)",
        "gripper_trigger_mode": "Press Trigger to Open",
        "motion_smoothing": "Balanced",
        "gripper_speed_mode": "Normal",
        "wrist_roll_speed_mode": "Normal",
        "natural_wrist_arc": "Off",
        "teleop_frequency": 30,
    }


def _api_accepts(payload):
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    envelope = {
        "command_id": str(uuid.uuid4()),
        "expected_revision": 0,
        "issued_at": now.isoformat().replace("+00:00", "Z"),
        "expires_at": (now + timedelta(seconds=20)).isoformat().replace("+00:00", "Z"),
        "payload": payload,
    }
    api = object.__new__(SupervisorAPIServer)
    api._clock = lambda: now
    try:
        SupervisorAPIServer._validate_command_envelope(
            api, envelope, "teleop.settings"
        )
    except _RequestError as error:
        return False, error.code
    return True, None


def _owner_accepts(payload):
    owner = object.__new__(HeadlessBrowserSupervisor)
    owner._settings = SimpleNamespace(
        workspace_scale="1:1 (Normal)",
        gripper_trigger_mode="Press Trigger to Open",
        motion_smoothing="Balanced",
        gripper_speed_mode="Normal",
        wrist_roll_speed_mode="Normal",
        natural_wrist_arc="Off",
        teleop_frequency=30,
        joint_movement_clamp="Off",
        joint_movement_clamp_custom_deg=10.0,
        end_effector_movement_clamp="High",
        end_effector_movement_clamp_custom_cm=10.0,
    )
    owner.backend = SimpleNamespace(
        lifecycle=SimpleNamespace(snapshot=lambda: {"status": "idle"})
    )
    owner._persist_settings = lambda **changes: None
    owner._runtime_telemetry = SimpleNamespace(control_target_hz=30)
    result = HeadlessBrowserSupervisor._set_teleop_settings(owner, payload)
    return result["status"] != "rejected", result.get("reason_code")


@unittest.skipUnless(module_available("yaml"), "settings-owner tests require PyYAML")
class TeleopSettingsContractTests(unittest.TestCase):
    def test_api_owner_and_shared_contract_agree_on_every_accepted_key_shape(self):
        for keys in TELEOP_SETTING_ACCEPTED_KEYS:
            # Natural Arc Off/On round-trips; the shelved reduced key and
            # the abandoned pivot key are dropped, never validated.
            for natural in (None, "Off", "On"):
                for stale_pivot in (None, "Off", "On"):
                    for stale_reduced in (None, "Off", "On"):
                        payload = _base_payload()
                        if natural is None:
                            payload.pop("natural_wrist_arc")
                        else:
                            payload["natural_wrist_arc"] = natural
                        if stale_pivot is not None:
                            payload["wrist_pivot_compensation"] = stale_pivot
                        if stale_reduced is not None:
                            payload["reduced_wrist_orientation"] = stale_reduced
                        for key in keys - payload.keys():
                            payload[key] = 10.0 if key.endswith(("_deg", "_cm")) else "Off"
                        with self.subTest(keys=keys, natural=natural, stale_pivot=stale_pivot, stale_reduced=stale_reduced):
                            self.assertTrue(is_valid_teleop_settings_payload(payload))
                            self.assertEqual(_api_accepts(payload), (True, None))
                            self.assertEqual(_owner_accepts(payload), (True, None))

    def test_legacy_pivot_key_is_ignored_never_validated_at_all_edges(self):
        # Old dashboards/files may still send wrist_pivot_compensation with
        # any spelling (canonical tokens, stale aliases, or garbage): the
        # key is dropped before validation, so every spelling is accepted
        # and none can become active state.
        for stale in ("Off", "On", "Full", "Roll Only", "Unsafe", "ROLL ONLY", "", 123, None, True, False, ["On"]):
            payload = {**_base_payload(), "wrist_pivot_compensation": stale}
            with self.subTest(stale=stale):
                self.assertTrue(is_valid_teleop_settings_payload(payload))
                self.assertEqual(_api_accepts(payload), (True, None))
                self.assertEqual(_owner_accepts(payload), (True, None))
        # The shelved reduced key is likewise ignored, never validated.
        self.assertTrue(
            is_valid_teleop_settings_payload(
                {**_base_payload(), "reduced_wrist_orientation": "On"}
            )
        )

    def test_natural_wrist_arc_round_trips_off_and_on_at_all_edges(self):
        for token in ("Off", "On"):
            payload = {**_base_payload(), "natural_wrist_arc": token}
            with self.subTest(token=token):
                self.assertTrue(is_valid_teleop_settings_payload(payload))
                self.assertEqual(_api_accepts(payload), (True, None))
                self.assertEqual(_owner_accepts(payload), (True, None))

    def test_speed_modes_round_trip_slow_normal_fast_at_all_edges(self):
        # E1: Slow/Normal/Fast are contract-valid for both speed settings.
        for gripper in ("Slow", "Normal", "Fast"):
            for wrist in ("Slow", "Normal", "Fast"):
                payload = {
                    **_base_payload(),
                    "gripper_speed_mode": gripper,
                    "wrist_roll_speed_mode": wrist,
                }
                with self.subTest(gripper=gripper, wrist=wrist):
                    self.assertTrue(is_valid_teleop_settings_payload(payload))
                    self.assertEqual(_api_accepts(payload), (True, None))
                    self.assertEqual(_owner_accepts(payload), (True, None))

    def test_invalid_unknown_and_out_of_range_values_are_rejected_by_both_edges(self):
        invalid = (
            {**_base_payload(), "unexpected": True},
            {**_base_payload(), "motion_smoothing": "Unsafe"},
            {**_base_payload(), "gripper_speed_mode": "Turbo"},
            {**_base_payload(), "wrist_roll_speed_mode": "Turbo"},
            {**_base_payload(), "natural_wrist_arc": "Unsafe"},
            {**_base_payload(), "teleop_frequency": 61},
            {**_base_payload(), "teleop_frequency": True},
            {**_base_payload(), "joint_movement_clamp": "Off", "joint_movement_clamp_custom_deg": 0.09},
            {**_base_payload(), "end_effector_movement_clamp": "Off", "end_effector_movement_clamp_custom_cm": 100.1},
        )
        for payload in invalid:
            with self.subTest(payload=payload):
                self.assertFalse(is_valid_teleop_settings_payload(payload))
                self.assertEqual(_api_accepts(payload), (False, "invalid_payload"))
                self.assertEqual(
                    _owner_accepts(payload),
                    (False, "unsupported_teleop_setting"),
                )

    def test_owner_persists_stopped_frequency_and_keeps_restart_interlock(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.yaml"
            owner = HeadlessBrowserSupervisor(
                config_path=config_path,
                launch_server=lambda *_args: True,
                stop_server=lambda _request: None,
            )
            changed = {**_base_payload(), "teleop_frequency": 40}
            self.assertEqual(owner._set_teleop_settings(changed)["status"], "succeeded")
            self.assertEqual(owner.settings.teleop_frequency, 40)
            self.assertIn("fps: 40", config_path.read_text(encoding="utf-8"))

            owner.backend.lifecycle.begin()
            rejected = owner._set_teleop_settings({**changed, "teleop_frequency": 41})
            self.assertEqual(rejected["reason_code"], "teleop_frequency_restart_required")
            self.assertEqual(owner.settings.teleop_frequency, 40)


if __name__ == "__main__":
    unittest.main()

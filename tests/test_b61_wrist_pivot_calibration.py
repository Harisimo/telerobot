"""Behavioral B6.1 tests for raw-pose solving and durable calibration state."""

from __future__ import annotations

import contextlib
import io
import math

import numpy as np
import pytest

from telerobot.controller.teleop_math import quaternion_to_rotation_matrix
from telerobot.controller.wrist_pivot_calibration import (
    calibration_record,
    load_calibrations,
    save_calibrations,
    solve_pose_samples,
    validate_pose_samples,
)
from telerobot.server.websocket_server import WebSocketServer


def _axis_angle(axis, angle):
    axis = np.asarray(axis, dtype=float)
    axis /= np.linalg.norm(axis)
    return np.r_[axis * np.sin(angle / 2.0), np.cos(angle / 2.0)]


def _capture(offset=(0.035, -0.021, 0.064), pivot=(0.42, -0.17, 0.31)):
    rotations = np.array([
        _axis_angle((1, 0, 0), 0.10),
        _axis_angle((0, 1, 0), -0.22),
        _axis_angle((0, 0, 1), 0.31),
        _axis_angle((1, 1, 0), -0.27),
        _axis_angle((0, 1, 1), 0.41),
        _axis_angle((1, 0, 1), -0.36),
        _axis_angle((1, 1, 1), 0.53),
    ])
    offset = np.asarray(offset, dtype=float)
    pivot = np.asarray(pivot, dtype=float)
    positions = np.array([pivot - quaternion_to_rotation_matrix(q) @ offset for q in rotations])
    return positions.tolist(), rotations.tolist()


def _payload(hand="right"):
    positions, rotations = _capture()
    return {"type": "wrist_pivot_calibrate", "hand": hand, "positions": positions, "rotations": rotations}


def test_valid_raw_like_payload_uses_b60_solver_and_preserves_hand():
    result = solve_pose_samples(_payload("left"))
    assert result["hand"] == "left"
    assert result["valid"] is True
    np.testing.assert_allclose(result["offset_m"], [0.035, -0.021, 0.064], atol=1e-12)
    assert result["sample_count"] == 7
    assert result["matrix_rank"] == 6


@pytest.mark.parametrize("payload", [
    {"hand": "right", "positions": [], "rotations": []},
    {"hand": "right", "positions": [[0, 0, 0]], "rotations": [[0, 0, 0, 1]]},
])
def test_insufficient_capture_fails_cleanly(payload):
    with pytest.raises(ValueError, match="insufficient"):
        solve_pose_samples(payload)


def test_rank_deficient_capture_fails_cleanly():
    payload = {
        "hand": "right",
        "positions": [[0.2, -0.1, 0.3]] * 5,
        "rotations": [[0, 0, 0, 1]] * 5,
    }
    with pytest.raises(ValueError, match="rank-deficient"):
        solve_pose_samples(payload)


def test_nonfinite_capture_fails_before_robot_or_solver_side_effects():
    positions, rotations = _capture()
    positions[0][1] = math.inf
    with pytest.raises(ValueError, match="finite"):
        solve_pose_samples({"hand": "right", "positions": positions, "rotations": rotations})
    with pytest.raises(ValueError, match="finite"):
        validate_pose_samples({"hand": "right", "positions": positions, "rotations": rotations})


def test_left_right_sidecar_roundtrip_and_selected_clear(tmp_path):
    path = tmp_path / "wrist_pivot_calibration.yaml"
    left = calibration_record(solve_pose_samples(_payload("left")), timestamp="2026-09-13T00:00:00+00:00")
    right = calibration_record(solve_pose_samples(_payload("right")), timestamp="2026-09-13T00:00:00+00:00")
    save_calibrations(path, {"left": left, "right": right})
    restored = load_calibrations(path)
    assert set(restored) == {"left", "right"}
    for hand in ("left", "right"):
        assert restored[hand]["handedness"] == hand
        assert restored[hand]["sample_count"] == 7
        np.testing.assert_allclose(restored[hand]["offset_m"], left["offset_m"], atol=1e-15)
        assert restored[hand]["timestamp"] == left["timestamp"]
    save_calibrations(path, {"right": right})
    assert set(load_calibrations(path)) == {"right"}


def test_server_calibration_is_not_runtime_settings_or_robot_action(tmp_path):
    server = WebSocketServer(use_ssl=False)
    server.configure_wrist_pivot_calibration(tmp_path / "pivot.yaml")
    client = object()
    server._observation_owner = client
    result = server._solve_wrist_pivot_request(_payload("right"), client)
    assert result["valid"] is True
    assert server.last_runtime_settings is None
    assert server.runtime_settings_defaults is None
    saved = server._save_wrist_pivot_request({"hand": "right"}, client)
    assert saved["valid"] is True
    assert load_calibrations(tmp_path / "pivot.yaml")["right"]["handedness"] == "right"
    restarted = WebSocketServer(use_ssl=False)
    restarted.configure_wrist_pivot_calibration(tmp_path / "pivot.yaml")
    assert restarted.wrist_pivot_calibrations["right"] == saved["calibration"]
    assert not hasattr(server, "last_action")
    cleared = server._clear_wrist_pivot_request({"hand": "right"}, client)
    assert cleared["valid"] is True
    assert load_calibrations(tmp_path / "pivot.yaml") == {}


def test_save_summary_retains_offsets_and_residual_metrics(tmp_path):
    server = WebSocketServer(use_ssl=False)
    server.configure_wrist_pivot_calibration(tmp_path / "pivot.yaml")
    owner = object()
    server._observation_owner = owner
    assert server._solve_wrist_pivot_request(_payload("right"), owner)["valid"] is True
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        saved = server._save_wrist_pivot_request({"hand": "right"}, owner)
    assert saved["valid"] is True
    line = output.getvalue()
    assert "wrist_pivot.calibration_saved hand=right" in line
    assert "offset_mm=[35.000,-21.000,64.000]" in line
    assert "magnitude_mm=" in line
    assert "samples=7" in line
    assert "rms_mm=0.000" in line
    assert "max_mm=0.000" in line
    assert "condition=" in line


def test_saved_calibration_does_not_change_live_observation_path(tmp_path):
    path = tmp_path / "pivot.yaml"
    record = calibration_record(solve_pose_samples(_payload("right")), timestamp="2026-09-13T00:00:00+00:00")
    save_calibrations(path, {"right": record})
    calibrated = WebSocketServer(use_ssl=False)
    calibrated.configure_wrist_pivot_calibration(path)
    uncalibrated = WebSocketServer(use_ssl=False)
    calibrated_owner, uncalibrated_owner = object(), object()
    frame = {
        "sequence": 0,
        "action": "none",
        "left": {"pos": [0.11, -0.22, 0.33], "rot": [0.0, 0.0, 0.0, 1.0], "joystickX": 0.0, "trigger": 0.5, "enabled": False},
        "right": {"pos": [0.44, -0.55, 0.66], "rot": [0.0, 0.0, 0.0, 1.0], "joystickX": 0.0, "trigger": 0.5, "enabled": False},
    }
    assert calibrated._store_controller_observation(frame, calibrated_owner)
    assert uncalibrated._store_controller_observation(frame, uncalibrated_owner)
    assert calibrated.get_fresh_observation() == uncalibrated.get_fresh_observation() == frame


def test_missing_sidecar_is_backward_compatible(tmp_path):
    assert load_calibrations(tmp_path / "missing.yaml") == {}


def test_calibration_requires_active_owner_and_rejects_malformed_hands(tmp_path):
    server = WebSocketServer(use_ssl=False)
    server.configure_wrist_pivot_calibration(tmp_path / "pivot.yaml")
    idle_client = object()
    assert server._solve_wrist_pivot_request(_payload("right"), idle_client)["valid"] is False
    assert server._save_wrist_pivot_request({"hand": ["right"]}, idle_client)["valid"] is False
    assert server._clear_wrist_pivot_request({"hand": {"right": True}}, idle_client)["valid"] is False

    owner = object()
    server._observation_owner = owner
    assert server._save_wrist_pivot_request({"hand": ["right"]}, owner)["valid"] is False
    assert server._clear_wrist_pivot_request({"hand": {"right": True}}, owner)["valid"] is False
    server._active_policy_session = {"owner": object()}
    assert server._solve_wrist_pivot_request(_payload("right"), owner)["valid"] is False

"""B6.2 fixed-pivot A/B diagnostic server tests (no robot, no camera)."""

from __future__ import annotations

import contextlib
import io
import logging
import math

from telerobot.server.websocket_server import WebSocketServer


def _payload(**overrides):
    message = {
        "type": "wrist_pivot_ab",
        "hand": "right",
        "mode": "Off",
        "frames": 6,
        "off_net_mm": 61.2,
        "on_net_mm": 0.0004,
        "off_rms_mm": 42.5,
        "on_rms_mm": 0.0002,
        "off_max_mm": 70.1,
        "on_max_mm": 0.0005,
        "off_path_mm": 210.4,
        "on_path_mm": 0.0011,
        "off_step_max_mm": 35.0,
        "on_step_max_mm": 0.0004,
        "reduction_pct": 99.9,
        "on_available": True,
    }
    message.update(overrides)
    return message


def test_valid_ab_emits_single_print_line_with_flag(monkeypatch):
    server = WebSocketServer(use_ssl=False)
    assert server.robot is None
    monkeypatch.setenv("TELEROBOT_PIVOT_AB", "1")
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert server._handle_wrist_pivot_ab(_payload()) is True
    lines = [line for line in output.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1
    line = lines[0]
    assert "wrist_pivot.ab hand=right" in line
    assert "mode=Off" in line
    assert "frames=6" in line
    assert "off_rms_mm=42.500" in line
    assert "on_rms_mm=0.000" in line
    assert "off_max_mm=70.100" in line
    assert "on_max_mm=0.001" in line
    assert "reduction_pct=99.9" in line
    assert "note=fixed-pivot wrist rotations only" in line
    # Diagnostic-only: no robot/state interaction.
    assert server.last_runtime_settings is None
    assert server.runtime_settings_defaults is None
    assert server.wrist_pivot_calibrations == {}
    assert not hasattr(server, "last_action")


def test_without_flag_emits_one_debug_record_and_no_stdout(monkeypatch):
    server = WebSocketServer(use_ssl=False)
    monkeypatch.delenv("TELEROBOT_PIVOT_AB", raising=False)
    from telerobot.logger import get_logger
    logger = get_logger()
    captured = []

    class _Capture(logging.Handler):
        def emit(self, record):
            captured.append(record)

    capture = _Capture()
    capture.setLevel(logging.DEBUG)
    previous_level = logger.level
    previous_propagate = logger.propagate
    previous_handlers = list(logger.handlers)
    logger.addHandler(capture)
    logger.setLevel(logging.DEBUG)
    # Keep production's non-propagating semantics: pytest attaches its own
    # capture handler directly to non-propagating loggers AND to root, so a
    # temporary propagate=True would deliver this single emission twice under
    # caplog depending on run order. A directly-attached handler observes the
    # single production emission exactly once regardless of order.
    logger.propagate = False
    try:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert server._handle_wrist_pivot_ab(_payload(hand="left", mode="On")) is True
    finally:
        logger.removeHandler(capture)
        logger.handlers[:] = previous_handlers
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate
    assert output.getvalue() == ""
    matches = [record for record in captured
               if record.name == "telerobot.cli" and record.levelno == logging.DEBUG
               and "wrist_pivot.ab hand=left" in record.getMessage()]
    assert len(matches) == 1
    assert "mode=On" in matches[0].getMessage()


def test_mode_tokens_are_canonical_with_legacy_on_alias(monkeypatch):
    server = WebSocketServer(use_ssl=False)
    monkeypatch.setenv("TELEROBOT_PIVOT_AB", "1")
    for raw_mode, expected in (
        ("Off", "Off"),
        ("On", "On"),
        ("Full", "On"),  # stale alias for the legacy browser summary
        ("Roll Only", "?"),  # retired token is no longer canonical
        ("bogus", "?"),
        (None, "?"),
    ):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert server._handle_wrist_pivot_ab(_payload(mode=raw_mode)) is True
        lines = [line for line in output.getvalue().splitlines() if line.strip()]
        assert len(lines) == 1
        assert f"mode={expected}" in lines[0], raw_mode
    # Telemetry line format is unchanged apart from the mode token.
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert server._handle_wrist_pivot_ab(_payload(mode="On")) is True
    line = [line for line in output.getvalue().splitlines() if line.strip()][0]
    assert line.startswith("wrist_pivot.ab hand=right mode=On frames=6 ")
    assert "note=fixed-pivot wrist rotations only" in line


def test_malformed_payloads_have_no_output_or_state_change(monkeypatch):
    server = WebSocketServer(use_ssl=False)
    monkeypatch.setenv("TELEROBOT_PIVOT_AB", "1")
    before = (server.wrist_pivot_calibrations, server.runtime_settings_defaults)
    bad_payloads = [
        _payload(hand="middle"),
        _payload(hand=["right"]),
        _payload(hand=None),
        _payload(frames=0),
        _payload(frames=-3),
        _payload(frames=4.5),
        _payload(frames=True),
        _payload(off_rms_mm=float("nan")),
        _payload(on_rms_mm=float("inf")),
        _payload(off_max_mm="70.1"),
        _payload(reduction_pct=None),
        {"type": "wrist_pivot_ab"},
        {"hand": "right", "frames": 6},
    ]
    for bad in bad_payloads:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert server._handle_wrist_pivot_ab(bad) is False
        assert output.getvalue() == ""
    assert server.wrist_pivot_calibrations == before[0]
    assert server.runtime_settings_defaults == before[1]
    assert not hasattr(server, "last_action")


def test_frame_packet_handling_unaffected_by_ab():
    server = WebSocketServer(use_ssl=False)
    assert server._handle_wrist_pivot_ab(_payload()) in (True, False)
    owner = object()
    frame = {
        "sequence": 0,
        "action": "none",
        "left": {"pos": [0.11, -0.22, 0.33], "rot": [0.0, 0.0, 0.0, 1.0],
                 "joystickX": 0.0, "trigger": 0.5, "enabled": False},
        "right": {"pos": [0.44, -0.55, 0.66], "rot": [0.0, 0.0, 0.0, 1.0],
                  "joystickX": 0.0, "trigger": 0.5, "enabled": False},
    }
    assert server._store_controller_observation(frame, owner) is True
    assert server.get_fresh_observation() == frame
    # NaN/Inf numerics are rejected as malformed, never stored.
    assert server._handle_wrist_pivot_ab(_payload(off_rms_mm=math.nan)) is False
    assert server.get_fresh_observation() == frame

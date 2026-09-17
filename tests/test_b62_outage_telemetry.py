"""B6.2 outage telemetry ring + reset-log hygiene (no hardware, stdlib only).

Covers task Step 24 F36-41 without requiring numpy/lerobot: only
``telerobot.outage_telemetry`` (stdlib-only) and the on-disk sources of the
call sites are imported.
"""
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from telerobot.outage_telemetry import (  # noqa: E402
    TELEMETRY_RING_CAPACITY,
    FrameTelemetryRing,
    build_frame_snapshot,
    outage_dump_path,
    try_write_outage_dump_once,
    write_outage_dump,
)


class _FakeArray:
    """Minimal numpy-like value: only tolist() is honored, never imported."""

    def __init__(self, values):
        self._values = list(values)

    def tolist(self):
        return list(self._values)


class _StubController:
    """Duck-typed controller: only the cheap diagnostic readers are used."""

    def __init__(self):
        self._runtime_wrist_pivot_compensation = True
        self.sent = {"shoulder_pan": 0.5}
        self.ee_obs = {"right": {"ee_clamped": False, "target_before": [0.1, 0.0, 0.0]}}

    def last_sent_action(self):
        return dict(self.sent)

    def last_ee_clamp_observations(self):
        return {side: dict(info) for side, info in self.ee_obs.items()}


def _ring_with_frames(count, start=0):
    ring = FrameTelemetryRing()
    for index in range(start, start + count):
        ring.append(build_frame_snapshot(frame_index=index))
    return ring


# F36: the ring is bounded (~3 s at 30 Hz = 90 frames).
def test_ring_is_bounded():
    assert TELEMETRY_RING_CAPACITY == 90
    ring = _ring_with_frames(200)
    assert len(ring) == 90
    assert ring.capacity == 90


# F37: the oldest frames roll off first.
def test_oldest_frames_roll_off():
    ring = _ring_with_frames(100, start=0)
    indices = [frame["frame_index"] for frame in ring.snapshot()]
    assert indices == list(range(10, 100))


def test_snapshot_copies_values_never_references():
    controller = _StubController()
    frame = build_frame_snapshot(
        frame_index=1,
        vr_obs={"right": {"pos": _FakeArray([0.1, 0.2, 0.3]), "enabled": True}},
        controller=controller,
        action={"target_x": 0.01, "enabled": True},
    )
    # numpy-like values convert to plain JSON lists.
    assert frame["vr"]["right"]["pos"] == [0.1, 0.2, 0.3]
    # Mutating/clearing the live observations must not touch the snapshot
    # (EE clamp observations are cleared on release).
    controller.sent["shoulder_pan"] = 999.0
    controller.ee_obs.clear()
    assert frame["sent_action"] == {"shoulder_pan": 0.5}
    assert frame["ee_clamp_observations"]["right"]["ee_clamped"] is False


def test_dump_path_shape():
    moment = datetime(2026, 9, 14, 12, 0, 0, tzinfo=timezone.utc)
    path = outage_dump_path(runtime_dir="_runtime", now=moment)
    assert path == Path("_runtime/teleop_outage_20260914T120000Z.json")


def test_dump_writes_valid_json_payload(tmp_path):
    ring = _ring_with_frames(3)
    path = write_outage_dump(ring, runtime_dir=str(tmp_path / "_runtime"))
    assert path.name.startswith("teleop_outage_") and path.suffix == ".json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["frame_count"] == 3
    assert [frame["frame_index"] for frame in payload["frames"]] == [0, 1, 2]


# F38/F39: exactly one dump across retries AND a later second outage.
def test_first_outage_dumps_once_across_retries_and_second_outage(tmp_path):
    runtime_dir = str(tmp_path / "_runtime")
    ring = _ring_with_frames(5)
    state = {}
    calls = []

    def writer(ring_arg, *, runtime_dir, extra, now):
        calls.append((extra or {}).get("failures"))
        return write_outage_dump(ring_arg, runtime_dir=runtime_dir, extra=extra, now=now)

    first = try_write_outage_dump_once(
        ring, state, runtime_dir=runtime_dir, extra={"failures": 1}, writer=writer
    )
    assert first is not None and Path(first).is_file()
    # Retries of the same outage must not re-dump.
    for failures in (2, 3, 4, 5):
        assert try_write_outage_dump_once(
            ring,
            state,
            runtime_dir=runtime_dir,
            extra={"failures": failures},
            writer=writer,
        ) is None
    # A later second outage must not re-dump either (same per-process flag).
    assert try_write_outage_dump_once(
        ring, state, runtime_dir=runtime_dir, extra={"failures": 1}, writer=writer
    ) is None
    assert calls == [1]
    assert len(list(Path(runtime_dir).glob("teleop_outage_*.json"))) == 1
    assert state.get("telemetry_dump_written") is True


# F40: a dump failure can never raise or interfere with the safe-stop path.
def test_dump_failure_is_swallowed_and_safe_path_continues(tmp_path):
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append((record.levelno, record.getMessage()))

    test_logger = logging.getLogger("test_b62_outage_telemetry")
    handler = Capture()
    previous_level = test_logger.level
    test_logger.addHandler(handler)
    test_logger.setLevel(logging.DEBUG)
    try:
        state = {}
        calls = []

        def boom(ring_arg, *, runtime_dir, extra, now):
            calls.append(True)
            raise RuntimeError("disk gone")

        result = try_write_outage_dump_once(
            _ring_with_frames(2),
            state,
            runtime_dir=str(tmp_path / "_runtime"),
            logger=test_logger,
            writer=boom,
        )
    finally:
        test_logger.removeHandler(handler)
        test_logger.setLevel(previous_level)
    # Swallowed: no raise, None result, safe path continues.
    assert result is None
    assert calls == [True]
    # Single DEBUG line, never INFO+.
    assert len(records) == 1
    assert records[0][0] == logging.DEBUG
    # The flag is already set, so no retry storm follows the failure.
    assert state.get("telemetry_dump_written") is True
    assert try_write_outage_dump_once(
        _ring_with_frames(1), state, runtime_dir=str(tmp_path / "_runtime")
    ) is None


# F41: routine reset.requested emissions are DEBUG-only in the sources.
def test_routine_reset_requested_is_debug_only_in_sources():
    for filename in ("src/telerobot/cli.py", "src/telerobot/server/websocket_server.py"):
        lines = (PROJECT_ROOT / filename).read_text(encoding="utf-8").splitlines()
        hits = [i for i, line in enumerate(lines) if "reset.requested" in line]
        assert hits, f"expected reset.requested emissions in {filename}"
        for i in hits:
            # Emissions may span lines (e.g. get_logger().debug(\n f"...").
            window = "\n".join(lines[max(0, i - 2) : i + 1])
            assert "log_message(" not in window, f"INFO emission kept near line {i + 1}"
            assert "print(" not in window, f"stdout emission kept near line {i + 1}"
            assert ".debug(" in window, f"routine reset must be DEBUG near line {i + 1}"


def test_reset_failures_stay_info_visible():
    cli_source = (PROJECT_ROOT / "src/telerobot/cli.py").read_text(encoding="utf-8")
    # Failure/safety reset paths keep their INFO visibility.
    assert "Episode save failed; reset was not started" in cli_source
    server_source = (PROJECT_ROOT / "src/telerobot/server/websocket_server.py").read_text(encoding="utf-8")
    assert "reset_result_unknown" in server_source


def test_telemetry_path_never_logs_per_frame():
    module_source = (PROJECT_ROOT / "src/telerobot/outage_telemetry.py").read_text(encoding="utf-8")
    assert "import logging" not in module_source
    assert "log_message" not in module_source
    assert "print(" not in module_source
    cli_source = (PROJECT_ROOT / "src/telerobot/cli.py").read_text(encoding="utf-8")
    anchor = "One compact telemetry snapshot per successful"
    index = cli_source.index(anchor)
    window = cli_source[index : index + 2000]
    assert "log_message(" not in window
    assert "logger.info(" not in window
    assert "logger.debug(" not in window
    assert "except Exception" in window


# B6.5: pivot telemetry follows the 2-state Off/On wrist_pivot_mode, with a
# safe fallback to the legacy bool attr.  "requested" stays "On" for the
# active mode and "Off" otherwise; "mode" carries the canonical token.
# Mutual exclusion applies: Natural Arc On forces the effective pivot Off.
def test_compensation_snapshot_reports_two_state_pivot_mode():
    from types import SimpleNamespace

    for raw, requested, mode in (
        ("Off", "Off", "Off"),
        ("On", "On", "On"),
        (True, "On", "On"),  # legacy bool alias
        (False, "Off", "Off"),
        ("Full", "On", "On"),  # stale token alias
        ("Roll Only", "Off", "Off"),  # stale token alias
        ("bogus", "Off", "Off"),
        (None, "Off", "Off"),
    ):
        controller = SimpleNamespace(_runtime_wrist_pivot_mode=raw)
        frame = build_frame_snapshot(frame_index=0, controller=controller)
        assert frame["compensation"]["requested"] == requested, raw
        assert frame["compensation"]["mode"] == mode, raw
        # Requested On without Arc means the effective behavior is On.
        assert frame["compensation"]["effective"] == requested, raw

    legacy = SimpleNamespace()
    legacy._runtime_wrist_pivot_compensation = True
    frame = build_frame_snapshot(frame_index=0, controller=legacy)
    assert frame["compensation"]["requested"] == "On"
    assert frame["compensation"]["mode"] == "On"

    missing = SimpleNamespace()
    frame = build_frame_snapshot(frame_index=0, controller=missing)
    assert frame["compensation"]["requested"] == "Off"
    assert frame["compensation"]["mode"] == "Off"


def test_compensation_snapshot_effective_off_when_arc_on():
    from types import SimpleNamespace

    controller = SimpleNamespace(
        _runtime_wrist_pivot_mode="On",
        _runtime_natural_wrist_arc=True,
    )
    frame = build_frame_snapshot(frame_index=0, controller=controller)
    # Arc On implies pivot Off: requested stays On, effective is Off.
    assert frame["compensation"]["requested"] == "On"
    assert frame["compensation"]["mode"] == "On"
    assert frame["compensation"]["natural_wrist_arc"] == "On"
    assert frame["compensation"]["effective"] == "Off"


def test_compensation_snapshot_supports_string_step_modes_with_legacy_fallback():
    from types import SimpleNamespace

    step = SimpleNamespace(
        wrist_pivot_hand="right",
        wrist_pivot_mode="On",
        wrist_pivot_offset=(0.01, 0.02, 0.03),
    )
    legacy_step = SimpleNamespace(
        wrist_pivot_hand="left",
        wrist_pivot_compensation=True,
        wrist_pivot_offset=None,
    )
    controller = SimpleNamespace(
        _runtime_wrist_pivot_mode="On",
        processors={
            "right": SimpleNamespace(steps=[step]),
            "left": SimpleNamespace(steps=[legacy_step]),
        },
    )
    frame = build_frame_snapshot(frame_index=0, controller=controller)
    hands = frame["compensation"]["hands"]
    assert hands["right"]["requested"] == "On"
    assert hands["right"]["mode"] == "On"
    assert hands["right"]["effective"] == "On"
    assert hands["left"]["requested"] == "On"
    assert hands["left"]["mode"] == "On"
    # Requested On but no valid offset: the effective behavior is Off.
    assert hands["left"]["effective"] == "Off"
    assert frame["compensation"]["selected_hand"] is None
    # With two hands there is no single-hand selection; the top-level
    # effective stays the controller-level requested behavior.
    assert frame["compensation"]["effective"] == "On"


def test_compensation_snapshot_effective_mode_tracks_single_hand():
    from types import SimpleNamespace

    step = SimpleNamespace(
        wrist_pivot_hand="right",
        wrist_pivot_mode="On",
        wrist_pivot_offset=(0.01, 0.02, 0.03),
    )
    controller = SimpleNamespace(
        _runtime_wrist_pivot_mode="On",
        processors={"right": SimpleNamespace(steps=[step])},
    )
    frame = build_frame_snapshot(frame_index=0, controller=controller)
    assert frame["compensation"]["selected_hand"] == "right"
    assert frame["compensation"]["effective"] == "On"

    step.wrist_pivot_offset = None
    frame = build_frame_snapshot(frame_index=0, controller=controller)
    assert frame["compensation"]["effective"] == "Off"


def test_compensation_snapshot_hands_effective_off_when_arc_on():
    from types import SimpleNamespace

    step = SimpleNamespace(
        wrist_pivot_hand="right",
        wrist_pivot_mode="On",
        wrist_pivot_offset=(0.01, 0.02, 0.03),
    )
    controller = SimpleNamespace(
        _runtime_wrist_pivot_mode="On",
        _runtime_natural_wrist_arc=True,
        processors={"right": SimpleNamespace(steps=[step])},
    )
    frame = build_frame_snapshot(frame_index=0, controller=controller)
    assert frame["compensation"]["hands"]["right"]["requested"] == "On"
    assert frame["compensation"]["hands"]["right"]["mode"] == "On"
    assert frame["compensation"]["hands"]["right"]["effective"] == "Off"
    assert frame["compensation"]["effective"] == "Off"

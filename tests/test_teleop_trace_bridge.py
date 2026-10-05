"""Teleop trace bridge: explicit desktop session over background D1B rings.

Pins the backend path behind ``POST /api/v1/teleop/trace`` without touching
production code:

* CLI side (``telerobot.cli``): explicit-session state machine
  ``idle -> recording -> stopped`` over background rings that ALWAYS append
  while they exist (Debug on). Start arms a ``start_ns`` boundary without
  clearing; Stop freezes a record list; Save dumps exactly the delimited
  selection with the established ``teleop_d1b_diagnostics`` v1 schema.
  These tests skip when the heavy LeRobot runtime is unavailable (the import
  is guarded; collection never breaks).
* Supervisor side (``launcher`` only, always runs): ``_set_teleop_trace``
  validation/gating, session-aware status-sidecar tolerance, the snapshot
  projection (``{session, recording, records, last_path, updated_at,
  files}``), and the download allowlist.
* Source/cadence pins (real files, no mocks): command poll gated
  ``>= 0.25 s``; status writes only on a consumed command plus ``>= 1.0 s``
  while ``recording``; zero synchronous FS ops in the tick-append site;
  Debug-off block skipped; headset trace files untouched.
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

_TEST_LOGGER = logging.getLogger("test.teleop_trace_bridge")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:  # Heavy runtime (LeRobot) required only for the CLI ring/device side.
    from telerobot.cli import (  # noqa: E402
        TELEOP_TRACE_SESSIONS,
        apply_teleop_trace_action,
        clear_stale_teleop_trace_command,
        clear_stale_teleop_trace_status,
        dump_d1b_teleop_trace,
        dump_teleop_trace_records,
        read_teleop_trace_command,
        teleop_trace_merged_snapshot,
        teleop_trace_record_count,
        teleop_trace_session_record_count,
        teleop_trace_session_slice,
        write_teleop_trace_status,
    )
    from telerobot.outage_telemetry import DiagnosticRing  # noqa: E402

    HAS_TRACE_BRIDGE = True
except Exception:  # ImportError and friends: skip, do not stub production.
    HAS_TRACE_BRIDGE = False


def _record(index: int) -> dict:
    return {"accepted_perf_ns": 1000 + index, "index": index}


def _record_at(stamp: int, index: int) -> dict:
    return {"accepted_perf_ns": stamp, "index": index}


def _fresh_trace_state() -> dict:
    """The loop-owned explicit-session state: always starts idle."""
    return {
        "session": "idle",
        "recording": False,
        "start_ns": None,
        "session_records": None,
        "last_path": None,
    }


class _FakeTraceDevice:
    def __init__(self, records):
        self._records = [dict(item) for item in records]
        self.recording = None
        self.clears = 0

    def get_d1b_diagnostic_snapshot(self):
        return [dict(item) for item in self._records]

    def get_d1b_diagnostic_count(self):
        return len(self._records)

    def clear_d1b_diagnostic_snapshot(self):
        self.clears += 1
        self._records.clear()

    def set_d1b_trace_recording(self, value):
        self.recording = bool(value)


class _ExplodingTraceDoubles:
    """Every dunder/method raises: the bridge must still never raise."""

    def __len__(self):
        raise RuntimeError("boom")

    def clear(self):
        raise RuntimeError("boom")

    def snapshot(self):
        raise RuntimeError("boom")

    def get_d1b_diagnostic_snapshot(self):
        raise RuntimeError("boom")

    def get_d1b_diagnostic_count(self):
        raise RuntimeError("boom")

    def clear_d1b_diagnostic_snapshot(self):
        raise RuntimeError("boom")

    def set_d1b_trace_recording(self, _value):
        raise RuntimeError("boom")


@unittest.skipUnless(HAS_TRACE_BRIDGE, "trace bridge tests require the LeRobot runtime")
class TeleopTraceSessionTests(unittest.TestCase):
    """Explicit-session model: Start/Stop/Save over background rings."""

    def test_debug_on_background_enabled_but_session_starts_idle(self):
        # (1) Debug ON means the rings exist and hold background records,
        # yet the explicit session starts idle with an explicit count of 0.
        ring = DiagnosticRing(maxlen=8)
        for index in range(3):
            ring.append(_record(index))
        device = _FakeTraceDevice([_record(10), _record(11)])
        trace_state = _fresh_trace_state()
        self.assertEqual(trace_state["session"], "idle")
        self.assertFalse(trace_state["recording"])
        # Background history is present (cheap count sees it) ...
        self.assertEqual(teleop_trace_record_count(ring, device), 5)
        self.assertEqual(len(teleop_trace_merged_snapshot(ring, device)), 5)
        # ... but the explicit session count is 0 while idle.
        self.assertEqual(
            teleop_trace_session_record_count(ring, device, trace_state), 0
        )

    def test_start_begins_session_without_clearing(self):
        # (3) Start arms a start_ns boundary; ring counts are retained and
        # background appends continue afterwards.
        ring = DiagnosticRing(maxlen=16)
        for index in range(3):
            ring.append(_record(index))
        device = _FakeTraceDevice([_record(10), _record(11)])
        trace_state = _fresh_trace_state()
        apply_teleop_trace_action(
            "start", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        self.assertEqual(trace_state["session"], "recording")
        self.assertTrue(trace_state["recording"])
        self.assertIsInstance(trace_state["start_ns"], int)
        self.assertIsNone(trace_state["session_records"])
        # Nothing cleared: background history retained.
        self.assertEqual(len(ring), 3)
        self.assertEqual(device.get_d1b_diagnostic_count(), 2)
        self.assertEqual(device.clears, 0)
        # Background appends continue inside the live window.
        ring.append(_record(12))
        device._records.append(_record(13))
        self.assertEqual(len(ring), 4)
        self.assertEqual(device.get_d1b_diagnostic_count(), 3)

    def test_start_never_clears_rings(self):
        # (9) No destructive clear on Start: clear is never called and
        # pre-start background history stays in the merged snapshot.
        ring = DiagnosticRing(maxlen=16)
        for index in range(4):
            ring.append(_record(index))
        device = _FakeTraceDevice([_record(20), _record(21)])
        ring_clear = Mock(wraps=ring.clear)
        ring.clear = ring_clear  # type: ignore[method-assign]
        device_clear = Mock(wraps=device.clear_d1b_diagnostic_snapshot)
        device.clear_d1b_diagnostic_snapshot = device_clear  # type: ignore[method-assign]
        before = {
            record["accepted_perf_ns"]
            for record in teleop_trace_merged_snapshot(ring, device)
        }
        trace_state = _fresh_trace_state()
        apply_teleop_trace_action(
            "start", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        ring_clear.assert_not_called()
        device_clear.assert_not_called()
        self.assertEqual(device.clears, 0)
        after = {
            record["accepted_perf_ns"]
            for record in teleop_trace_merged_snapshot(ring, device)
        }
        self.assertTrue(before.issubset(after))
        self.assertEqual(len(after), 6)

    def test_stop_freezes_session(self):
        # (4) Stop freezes the live window into session_records; the
        # background rings themselves are untouched.
        ring = DiagnosticRing(maxlen=16)
        for index in range(3):
            ring.append(_record(index))
        device = _FakeTraceDevice([_record(10)])
        trace_state = _fresh_trace_state()
        apply_teleop_trace_action(
            "start", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        trace_state["start_ns"] = 1001  # deterministic test boundary
        ring.append(_record_at(5000, 50))
        apply_teleop_trace_action(
            "stop", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        self.assertEqual(trace_state["session"], "stopped")
        self.assertFalse(trace_state["recording"])
        frozen = trace_state["session_records"]
        self.assertIsInstance(frozen, list)
        assert isinstance(frozen, list)
        self.assertGreater(len(frozen), 0)
        for record in frozen:
            stamp = record.get("accepted_perf_ns")
            self.assertIsInstance(stamp, int)
            self.assertGreaterEqual(stamp, 1001)
        # Rings untouched by the freeze.
        self.assertEqual(len(ring), 4)
        self.assertEqual(device.get_d1b_diagnostic_count(), 1)

    def test_records_after_stop_do_not_enter_frozen_count_or_list(self):
        # (5) Later background appends are excluded from the frozen
        # count and list.
        ring = DiagnosticRing(maxlen=32)
        for index in range(2):
            ring.append(_record(index))
        device = _FakeTraceDevice([_record(10)])
        trace_state = _fresh_trace_state()
        apply_teleop_trace_action(
            "start", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        trace_state["start_ns"] = 1001
        apply_teleop_trace_action(
            "stop", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        frozen_count = teleop_trace_session_record_count(
            ring, device, trace_state
        )
        frozen_stamps = {
            record.get("accepted_perf_ns")
            for record in (trace_state["session_records"] or [])
        }
        # Background collection continues after the freeze ...
        ring.append(_record_at(9000, 90))
        ring.append(_record_at(9001, 91))
        device._records.append(_record_at(9002, 92))
        # ... but the frozen count/list do not move.
        self.assertEqual(
            teleop_trace_session_record_count(ring, device, trace_state),
            frozen_count,
        )
        live_stamps = {
            record.get("accepted_perf_ns")
            for record in (trace_state["session_records"] or [])
        }
        self.assertEqual(live_stamps, frozen_stamps)
        self.assertNotIn(9000, live_stamps)
        self.assertNotIn(9001, live_stamps)
        self.assertNotIn(9002, live_stamps)

    def test_save_live_session_exports_exactly_the_delimited_window(self):
        # (6a) Save while recording dumps the live post-Start window only:
        # schema/filename/stamps >= boundary, pre-Start history excluded.
        with tempfile.TemporaryDirectory(prefix="trace-save-live-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring = DiagnosticRing(maxlen=16)
            ring.append(_record_at(1000, 0))
            ring.append(_record_at(1001, 1))
            ring.append(_record_at(1002, 2))
            device = _FakeTraceDevice(
                [_record_at(1003, 3), _record_at(1004, 4)]
            )
            trace_state = _fresh_trace_state()
            apply_teleop_trace_action(
                "start",
                d1b_ring=ring,
                teleop_device=device,
                trace_state=trace_state,
                logger=_TEST_LOGGER,
            )
            trace_state["start_ns"] = 1002
            apply_teleop_trace_action(
                "save",
                d1b_ring=ring,
                teleop_device=device,
                trace_state=trace_state,
                runtime_dir=str(runtime_dir),
                logger=_TEST_LOGGER,
            )
            artifacts = list(runtime_dir.glob("teleop_trace_*.json"))
            self.assertEqual(len(artifacts), 1)
            self.assertRegex(
                artifacts[0].name, r"^teleop_trace_session_\d{8}T\d{6}Z_[0-9a-f]{8}\.json$"
            )
            payload = json.loads(artifacts[0].read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], "teleop_d1b_diagnostics")
            self.assertEqual(payload["version"], 1)
            # Window [1002, 1003, 1004]: pre-Start stamps excluded.
            self.assertEqual(payload["record_count"], 3)
            self.assertEqual(len(payload["records"]), 3)
            stamps = [record["accepted_perf_ns"] for record in payload["records"]]
            self.assertEqual(sorted(stamps), [1002, 1003, 1004])
            for stamp in stamps:
                self.assertGreaterEqual(stamp, trace_state["start_ns"])
            self.assertEqual(trace_state["last_path"], str(artifacts[0]))
            # The live session is still recording after a Save.
            self.assertEqual(trace_state["session"], "recording")

    def test_save_frozen_session_exports_exactly_the_frozen_list(self):
        # (6b) Save while stopped dumps the frozen list exactly, even
        # though background appends continued after the freeze.
        with tempfile.TemporaryDirectory(prefix="trace-save-frozen-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring = DiagnosticRing(maxlen=32)
            ring.append(_record_at(1000, 0))
            ring.append(_record_at(1005, 1))
            device = _FakeTraceDevice([_record_at(1006, 2)])
            trace_state = _fresh_trace_state()
            apply_teleop_trace_action(
                "start",
                d1b_ring=ring,
                teleop_device=device,
                trace_state=trace_state,
                logger=_TEST_LOGGER,
            )
            trace_state["start_ns"] = 1002
            apply_teleop_trace_action(
                "stop", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
                logger=_TEST_LOGGER,
            )
            frozen = [dict(item) for item in (trace_state["session_records"] or [])]
            self.assertEqual(len(frozen), 2)
            ring.append(_record_at(9000, 90))
            device._records.append(_record_at(9001, 91))
            apply_teleop_trace_action(
                "save",
                d1b_ring=ring,
                teleop_device=device,
                trace_state=trace_state,
                runtime_dir=str(runtime_dir),
                logger=_TEST_LOGGER,
            )
            artifacts = list(runtime_dir.glob("teleop_trace_*.json"))
            self.assertEqual(len(artifacts), 1)
            payload = json.loads(artifacts[0].read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], "teleop_d1b_diagnostics")
            self.assertEqual(payload["version"], 1)
            self.assertEqual(payload["record_count"], len(frozen))
            saved_stamps = sorted(
                record["accepted_perf_ns"] for record in payload["records"]
            )
            frozen_stamps = sorted(
                record["accepted_perf_ns"] for record in frozen
            )
            self.assertEqual(saved_stamps, frozen_stamps)
            self.assertNotIn(9000, saved_stamps)
            self.assertNotIn(9001, saved_stamps)
            self.assertNotIn(1000, saved_stamps)
            self.assertEqual(trace_state["last_path"], str(artifacts[0]))

    def test_save_idle_rejected_without_artifact(self):
        # (6) Save with no session writes nothing and keeps last_path clear.
        with tempfile.TemporaryDirectory(prefix="trace-save-idle-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring = DiagnosticRing(maxlen=8)
            ring.append(_record(0))
            device = _FakeTraceDevice([_record(1)])
            trace_state = _fresh_trace_state()
            apply_teleop_trace_action(
                "save",
                d1b_ring=ring,
                teleop_device=device,
                trace_state=trace_state,
                runtime_dir=str(runtime_dir),
                logger=_TEST_LOGGER,
            )
            self.assertEqual(list(runtime_dir.glob("teleop_trace_*.json")), [])
            self.assertIsNone(trace_state["last_path"])
            self.assertEqual(trace_state["session"], "idle")

    def test_new_start_sets_a_new_boundary(self):
        # (8) A new Start after Stop replaces the selection with a fresh
        # boundary; the old frozen list is discarded.
        ring = DiagnosticRing(maxlen=16)
        ring.append(_record(0))
        device = _FakeTraceDevice([_record(1)])
        trace_state = _fresh_trace_state()
        apply_teleop_trace_action(
            "start", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        first_boundary = trace_state["start_ns"]
        self.assertIsInstance(first_boundary, int)
        apply_teleop_trace_action(
            "stop", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        self.assertEqual(trace_state["session"], "stopped")
        self.assertIsNotNone(trace_state["session_records"])
        apply_teleop_trace_action(
            "start", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        self.assertEqual(trace_state["session"], "recording")
        self.assertTrue(trace_state["recording"])
        self.assertIsNone(trace_state["session_records"])
        assert isinstance(trace_state["start_ns"], int)
        assert isinstance(first_boundary, int)
        self.assertGreaterEqual(trace_state["start_ns"], first_boundary)

    def test_legacy_shutdown_dump_still_exports_full_background_rings(self):
        # (10) The shutdown path keeps exporting the FULL merged background
        # rings even after Start/Stop usage (no session filtering).
        with tempfile.TemporaryDirectory(prefix="trace-shutdown-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring = DiagnosticRing(maxlen=32)
            ring.append(_record_at(1000, 0))
            ring.append(_record_at(1001, 1))
            device = _FakeTraceDevice([_record_at(1002, 2)])
            trace_state = _fresh_trace_state()
            apply_teleop_trace_action(
                "start",
                d1b_ring=ring,
                teleop_device=device,
                trace_state=trace_state,
                logger=_TEST_LOGGER,
            )
            trace_state["start_ns"] = 1001
            ring.append(_record_at(9000, 90))
            apply_teleop_trace_action(
                "stop", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
                logger=_TEST_LOGGER,
            )
            ring.append(_record_at(9001, 91))
            path = dump_d1b_teleop_trace(
                ring, device, runtime_dir=str(runtime_dir), logger=_TEST_LOGGER
            )
            self.assertIsNotNone(path)
            assert path is not None
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], "teleop_d1b_diagnostics")
            self.assertEqual(payload["version"], 1)
            # Full background: every ring record, including pre-Start and
            # post-Stop stamps the session windows exclude.
            total = len(ring.snapshot()) + len(
                device.get_d1b_diagnostic_snapshot()
            )
            self.assertEqual(payload["record_count"], total)
            stamps = {
                record.get("accepted_perf_ns") for record in payload["records"]
            }
            self.assertIn(1000, stamps)
            self.assertIn(9000, stamps)
            self.assertIn(9001, stamps)

    def test_session_slice_never_raises_and_filters_by_boundary(self):
        boundary = 1002
        ring = DiagnosticRing(maxlen=8)
        ring.append(_record_at(1000, 0))
        ring.append(_record_at(1005, 1))
        device = _FakeTraceDevice([_record_at(999, 2), _record_at(1002, 3)])
        selected = teleop_trace_session_slice(ring, device, boundary)
        self.assertEqual(
            sorted(record["accepted_perf_ns"] for record in selected),
            [1002, 1005],
        )
        # None boundary keeps the whole merged snapshot.
        self.assertEqual(
            len(teleop_trace_session_slice(ring, device, None)), 4
        )
        broken = _ExplodingTraceDoubles()
        self.assertEqual(teleop_trace_session_slice(broken, broken, boundary), [])
        self.assertEqual(teleop_trace_merged_snapshot(broken, broken), [])

    def test_unknown_action_is_ignored_without_raising(self):
        ring = DiagnosticRing(maxlen=8)
        ring.append(_record(0))
        device = _FakeTraceDevice([_record(1)])
        trace_state = _fresh_trace_state()
        trace_state.update(
            {"session": "recording", "recording": True, "start_ns": 1000}
        )
        apply_teleop_trace_action(
            "bogus", d1b_ring=ring, teleop_device=device, trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        self.assertEqual(trace_state["session"], "recording")
        self.assertTrue(trace_state["recording"])
        self.assertEqual(len(ring), 1)
        self.assertIsNone(device.recording)

    def test_bridge_never_raises_on_broken_doubles(self):
        broken = _ExplodingTraceDoubles()
        trace_state = _fresh_trace_state()
        with tempfile.TemporaryDirectory(prefix="trace-broken-") as raw:
            for action in ("start", "stop", "save", "bogus"):
                apply_teleop_trace_action(
                    action,
                    d1b_ring=broken,
                    teleop_device=broken,
                    trace_state=trace_state,
                    runtime_dir=str(Path(raw) / "_runtime"),
                    logger=_TEST_LOGGER,
                )
        self.assertIn(trace_state.get("session"), set(TELEOP_TRACE_SESSIONS))

    def test_record_counts_and_sidecars_never_raise(self):
        ring = DiagnosticRing(maxlen=8)
        for index in range(3):
            ring.append(_record(index))
        device = _FakeTraceDevice([_record(40), _record(41)])
        self.assertEqual(teleop_trace_record_count(ring, device), 5)
        broken = _ExplodingTraceDoubles()
        self.assertIsInstance(teleop_trace_record_count(broken, broken), int)
        with tempfile.TemporaryDirectory(prefix="trace-sidecar-") as raw:
            directory = Path(raw)
            self.assertIsNone(read_teleop_trace_command(directory / "missing.json"))
            write_teleop_trace_status(
                directory / "status.json",
                recording=True,
                session="recording",
                records=7,
                last_path="trace.json",
                logger=_TEST_LOGGER,
            )
            status = json.loads(
                (directory / "status.json").read_text(encoding="utf-8")
            )
            self.assertTrue(status["recording"])
            self.assertEqual(status["session"], "recording")
            self.assertEqual(status["records"], 7)
            self.assertEqual(status["last_path"], "trace.json")
            self.assertIn("updated_at", status)
            # Debug-ON-no-sidecar shape: idle/false/0 with no paths.
            write_teleop_trace_status(
                directory / "idle.json",
                recording=False,
                session="idle",
                records=0,
                last_path=None,
                logger=_TEST_LOGGER,
            )
            idle = json.loads((directory / "idle.json").read_text(encoding="utf-8"))
            self.assertEqual(idle["session"], "idle")
            self.assertFalse(idle["recording"])
            self.assertEqual(idle["records"], 0)
            self.assertIsNone(idle["last_path"])
            # Unwritable sidecar paths and stale clears fail closed, no raise.
            write_teleop_trace_status(
                directory / "no-such-dir" / "status.json",
                recording=False,
                session="idle",
                records=0,
                last_path=None,
                logger=_TEST_LOGGER,
            )
            command_path = directory / ".teleop_trace_command.json"
            command_path.write_text(json.dumps({"action": "start"}), encoding="utf-8")
            self.assertEqual(
                read_teleop_trace_command(command_path), {"action": "start"}
            )
            self.assertFalse(command_path.exists())
            self.assertTrue(clear_stale_teleop_trace_command(command_path))
            self.assertTrue(clear_stale_teleop_trace_status(directory / "absent.json"))
            self.assertIsNone(
                dump_d1b_teleop_trace(
                    broken, broken, runtime_dir=str(directory / "x" / "y"), logger=_TEST_LOGGER
                )
            )
            # Explicit-record dumps tolerate junk selections, never raise.
            junk_path = dump_teleop_trace_records(
                broken, runtime_dir=str(directory / "z"), logger=_TEST_LOGGER
            )
            self.assertIsNotNone(junk_path)
            # Empty sources still dump an (empty) schema-v1 artifact, never raise.
            empty_path = dump_d1b_teleop_trace(
                None, None, runtime_dir=str(directory / "empty-runtime"), logger=_TEST_LOGGER
            )
            self.assertIsNotNone(empty_path)
            assert empty_path is not None
            empty_payload = json.loads(Path(empty_path).read_text(encoding="utf-8"))
            self.assertEqual(empty_payload["schema"], "teleop_d1b_diagnostics")
            self.assertEqual(empty_payload["version"], 1)
            self.assertEqual(empty_payload["record_count"], 0)


_FIXED_TRACE_STAMP = "20260101T120000Z"
_FIXED_TRACE_GMTIME = time.struct_time((2026, 1, 1, 12, 0, 0, 3, 1, 0))


def _fixed_trace_clock():
    """Deterministic same-second clock for both trace writers.

    Patches the module's ``time.strftime``/``time.gmtime`` so an explicit
    Save and the legacy shutdown dump observe an identical UTC second.
    """
    return (
        patch("time.strftime", return_value=_FIXED_TRACE_STAMP),
        patch("time.gmtime", return_value=_FIXED_TRACE_GMTIME),
    )


@unittest.skipUnless(HAS_TRACE_BRIDGE, "trace bridge tests require the LeRobot runtime")
class ExplicitSaveCollisionTests(unittest.TestCase):
    """Explicit Save vs legacy-shutdown artifact collision (same-second safety)."""

    def _recording_state(self, ring, device, start_ns=1002):
        trace_state = _fresh_trace_state()
        apply_teleop_trace_action(
            "start",
            d1b_ring=ring,
            teleop_device=device,
            trace_state=trace_state,
            logger=_TEST_LOGGER,
        )
        trace_state["start_ns"] = start_ns
        return trace_state

    def _window_fixture(self):
        ring = DiagnosticRing(maxlen=16)
        ring.append(_record_at(1002, 0))
        ring.append(_record_at(1003, 1))
        device = _FakeTraceDevice([_record_at(1004, 2)])
        return ring, device

    def test_explicit_save_and_shutdown_at_same_second_produce_different_paths(self):
        # (1) Save followed by shutdown in one identical mocked UTC second
        # must target different paths (the old shared-name collision).
        with tempfile.TemporaryDirectory(prefix="trace-collide-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring, device = self._window_fixture()
            trace_state = self._recording_state(ring, device)
            strftime_patch, gmtime_patch = _fixed_trace_clock()
            with strftime_patch, gmtime_patch:
                apply_teleop_trace_action(
                    "save",
                    d1b_ring=ring,
                    teleop_device=device,
                    trace_state=trace_state,
                    runtime_dir=str(runtime_dir),
                    logger=_TEST_LOGGER,
                )
                save_path = trace_state["last_path"]
                shutdown_path = dump_d1b_teleop_trace(
                    ring, device, runtime_dir=str(runtime_dir), logger=_TEST_LOGGER
                )
            self.assertIsNotNone(save_path)
            self.assertIsNotNone(shutdown_path)
            assert save_path is not None
            assert shutdown_path is not None
            self.assertNotEqual(str(save_path), str(shutdown_path))
            self.assertTrue(Path(save_path).is_file())
            self.assertTrue(Path(shutdown_path).is_file())
            self.assertEqual(
                sorted(path.name for path in runtime_dir.glob("teleop_trace_*.json")),
                sorted(
                    (
                        Path(save_path).name,
                        Path(shutdown_path).name,
                    )
                ),
            )

    def test_shutdown_keeps_exact_legacy_filename(self):
        # (2) The legacy shutdown dump keeps exactly
        # ``teleop_trace_<UTC>.json`` (no session/suffix tokens).
        with tempfile.TemporaryDirectory(prefix="trace-legacy-name-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring, device = self._window_fixture()
            strftime_patch, gmtime_patch = _fixed_trace_clock()
            with strftime_patch, gmtime_patch:
                path = dump_d1b_teleop_trace(
                    ring, device, runtime_dir=str(runtime_dir), logger=_TEST_LOGGER
                )
            self.assertIsNotNone(path)
            assert path is not None
            self.assertEqual(
                Path(path).name, f"teleop_trace_{_FIXED_TRACE_STAMP}.json"
            )

    def test_explicit_save_uses_session_filename(self):
        # (3) Explicit Saves use
        # ``teleop_trace_session_<UTC>_<8hex>.json`` (lowercase hex).
        with tempfile.TemporaryDirectory(prefix="trace-session-name-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring, device = self._window_fixture()
            trace_state = self._recording_state(ring, device)
            strftime_patch, gmtime_patch = _fixed_trace_clock()
            with strftime_patch, gmtime_patch:
                apply_teleop_trace_action(
                    "save",
                    d1b_ring=ring,
                    teleop_device=device,
                    trace_state=trace_state,
                    runtime_dir=str(runtime_dir),
                    logger=_TEST_LOGGER,
                )
            self.assertIsNotNone(trace_state["last_path"])
            assert trace_state["last_path"] is not None
            self.assertRegex(
                Path(trace_state["last_path"]).name,
                r"^teleop_trace_session_20260101T120000Z_[0-9a-f]{8}\.json$",
            )

    def test_two_saves_in_same_second_produce_different_paths(self):
        # (4) Repeated Saves in one mocked second differ (uuid suffix).
        with tempfile.TemporaryDirectory(prefix="trace-resave-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring, device = self._window_fixture()
            trace_state = self._recording_state(ring, device)
            strftime_patch, gmtime_patch = _fixed_trace_clock()
            with strftime_patch, gmtime_patch:
                apply_teleop_trace_action(
                    "save",
                    d1b_ring=ring,
                    teleop_device=device,
                    trace_state=trace_state,
                    runtime_dir=str(runtime_dir),
                    logger=_TEST_LOGGER,
                )
                first = trace_state["last_path"]
                apply_teleop_trace_action(
                    "save",
                    d1b_ring=ring,
                    teleop_device=device,
                    trace_state=trace_state,
                    runtime_dir=str(runtime_dir),
                    logger=_TEST_LOGGER,
                )
                second = trace_state["last_path"]
            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
            self.assertNotEqual(first, second)
            self.assertEqual(len(list(runtime_dir.glob("teleop_trace_*.json"))), 2)

    def test_first_save_bytes_unchanged_after_second_save(self):
        # (5) Saved files are immutable: a second Save adds a file without
        # touching the first file's bytes.
        with tempfile.TemporaryDirectory(prefix="trace-immutable-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring, device = self._window_fixture()
            trace_state = self._recording_state(ring, device)
            strftime_patch, gmtime_patch = _fixed_trace_clock()
            with strftime_patch, gmtime_patch:
                apply_teleop_trace_action(
                    "save",
                    d1b_ring=ring,
                    teleop_device=device,
                    trace_state=trace_state,
                    runtime_dir=str(runtime_dir),
                    logger=_TEST_LOGGER,
                )
                first = trace_state["last_path"]
                assert first is not None
                first_bytes = Path(first).read_bytes()
                apply_teleop_trace_action(
                    "save",
                    d1b_ring=ring,
                    teleop_device=device,
                    trace_state=trace_state,
                    runtime_dir=str(runtime_dir),
                    logger=_TEST_LOGGER,
                )
            self.assertEqual(Path(first).read_bytes(), first_bytes)

    def test_explicit_save_unchanged_after_shutdown_dump(self):
        # (6) The legacy shutdown dump never overwrites an explicit Save.
        with tempfile.TemporaryDirectory(prefix="trace-save-shutdown-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring, device = self._window_fixture()
            trace_state = self._recording_state(ring, device)
            strftime_patch, gmtime_patch = _fixed_trace_clock()
            with strftime_patch, gmtime_patch:
                apply_teleop_trace_action(
                    "save",
                    d1b_ring=ring,
                    teleop_device=device,
                    trace_state=trace_state,
                    runtime_dir=str(runtime_dir),
                    logger=_TEST_LOGGER,
                )
                save_path = trace_state["last_path"]
                assert save_path is not None
                save_bytes = Path(save_path).read_bytes()
                shutdown_path = dump_d1b_teleop_trace(
                    ring, device, runtime_dir=str(runtime_dir), logger=_TEST_LOGGER
                )
            self.assertIsNotNone(shutdown_path)
            self.assertEqual(Path(save_path).read_bytes(), save_bytes)
            self.assertEqual(
                Path(str(shutdown_path)).name,
                f"teleop_trace_{_FIXED_TRACE_STAMP}.json",
            )

    def test_explicit_save_artifact_schema_is_diagnostics_v1(self):
        # (9) The session-named artifact keeps the ``teleop_d1b_diagnostics``
        # v1 schema with exactly the delimited session contents.
        with tempfile.TemporaryDirectory(prefix="trace-session-schema-") as raw:
            runtime_dir = Path(raw) / "_runtime"
            ring, device = self._window_fixture()
            trace_state = self._recording_state(ring, device)
            apply_teleop_trace_action(
                "save",
                d1b_ring=ring,
                teleop_device=device,
                trace_state=trace_state,
                runtime_dir=str(runtime_dir),
                logger=_TEST_LOGGER,
            )
            self.assertIsNotNone(trace_state["last_path"])
            assert trace_state["last_path"] is not None
            self.assertRegex(
                Path(trace_state["last_path"]).name,
                r"^teleop_trace_session_\d{8}T\d{6}Z_[0-9a-f]{8}\.json$",
            )
            payload = json.loads(
                Path(trace_state["last_path"]).read_text(encoding="utf-8")
            )
            self.assertEqual(payload["schema"], "teleop_d1b_diagnostics")
            self.assertEqual(payload["version"], 1)
            self.assertEqual(payload["record_count"], 3)
            self.assertEqual(len(payload["records"]), 3)
            self.assertEqual(
                sorted(record["accepted_perf_ns"] for record in payload["records"]),
                [1002, 1003, 1004],
            )

    def test_save_uniqueness_comes_from_dump_time_uuid_only(self):
        # (10) No new filesystem polling or control-loop work: the only uuid
        # computation lives inside the Save dump helper, and the command
        # poll (>= 0.25 s) plus status cadence (>= 1.0 s) lines are unchanged.
        source = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("uuid.uuid4().hex[:8]", source)
        self.assertEqual(source.count("uuid.uuid4().hex[:8]"), 1)
        helper = source.index("def dump_teleop_trace_records(")
        following = source.index("\ndef ", helper + 1)
        self.assertIn("uuid.uuid4().hex[:8]", source[helper:following])
        self.assertIn("import uuid", source)
        self.assertIn("last_trace_command_check >= 0.25", source)
        self.assertIn("last_trace_status_write >= 1.0", source)


@unittest.skipUnless(HAS_TRACE_BRIDGE, "trace bridge tests require the LeRobot runtime")
class TeleopTraceCadenceTests(unittest.TestCase):
    """Source pins over the real loop files (11-14)."""

    @staticmethod
    def _cli_source() -> str:
        return (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
            encoding="utf-8"
        )

    @staticmethod
    def _server_source() -> str:
        return (
            PROJECT_ROOT / "src" / "telerobot" / "server" / "websocket_server.py"
        ).read_text(encoding="utf-8")

    def test_command_poll_gated_by_quarter_second(self):
        # (11) The one-shot trace command file is polled beside the
        # quest-capture file at most every 0.25 s.
        source = self._cli_source()
        self.assertIn("last_trace_command_check >= 0.25", source)
        poll = source.index("last_trace_command_check >= 0.25")
        reader = source.index("read_teleop_trace_command(teleop_trace_command_path)")
        self.assertLess(poll, reader)

    def test_status_write_gated_on_consumed_command_plus_periodic_while_recording(self):
        # (12) Sidecar writes happen once per consumed command, plus at most
        # every 1.0 s while the explicit session is recording.
        source = self._cli_source()
        self.assertIn('trace_state["recording"]', source)
        self.assertIn("last_trace_status_write >= 1.0", source)
        periodic = source.index("last_trace_status_write >= 1.0")
        recording_gate = source.index('trace_state["recording"]\n')
        self.assertLess(recording_gate, periodic)
        # Exactly two loop call sites (the def line excluded):
        # consumed-command + periodic-while-recording.
        self.assertEqual(source.count("write_teleop_trace_status(\n"), 2)

    def test_no_sync_fs_inside_tick_append_site_or_per_record(self):
        # (13) The 60 Hz tick append is memory-only: no write_text / replace /
        # unlink / open( / stat inside the tick-append site, and no per-record
        # status/command FS work.
        source = self._cli_source()
        anchor = source.index("Background D1B collection: memory-only append")
        end = source.index("d1b_last_tick_ns = now_ns", anchor)
        window = source[anchor:end]
        self.assertIn("d1b_ring.append({", window)
        for token in (
            ".write_text",
            ".replace(",
            ".unlink(",
            "open(",
            ".stat(",
            "write_teleop_trace_status",
            "dump_teleop_trace_records",
            "read_teleop_trace_command",
        ):
            self.assertNotIn(token, window, msg=f"tick site must not contain {token}")
        # The websocket receive append is likewise memory-only and never
        # gated on the explicit session flag.
        server = self._server_source()
        receive_anchor = server.index(
            "if self._d1b_diagnostic_ring is not None:"
        )
        receive_window = server[receive_anchor : receive_anchor + 2500]
        self.assertIn("self._d1b_diagnostic_ring.append({", receive_window)
        for token in (".write_text", ".replace(", ".unlink(", "open(", ".stat("):
            self.assertNotIn(
                token, receive_window, msg=f"receive site must not contain {token}"
            )
        self.assertNotIn("_d1b_trace_recording", receive_window)

    def test_debug_off_block_skipped(self):
        # (14) The whole trace-command/status block is skipped when Debug/D1B
        # is off (ring None); the loop-level guard is unchanged.
        source = self._cli_source()
        self.assertIn("if d1b_ring is not None:", source)
        guard = source.index("if d1b_ring is not None:\n                if now_runtime_check - last_trace_command_check")
        self.assertGreaterEqual(guard, 0)
        # Functionally: no rings means empty snapshots and zero counts.
        self.assertEqual(teleop_trace_merged_snapshot(None, None), [])
        self.assertEqual(
            teleop_trace_session_record_count(None, None, _fresh_trace_state()), 0
        )
        self.assertEqual(teleop_trace_record_count(None, None), 0)


@unittest.skipUnless(HAS_TRACE_BRIDGE, "trace bridge tests require the LeRobot runtime")
class HeadsetTraceUntouchedTests(unittest.TestCase):
    """(15) Headset/browser trace files carry no server-session tokens."""

    @staticmethod
    def _web_ui_text(name: str) -> str:
        return (
            PROJECT_ROOT / "src" / "telerobot" / "web_ui" / "js" / name
        ).read_text(encoding="utf-8")

    def test_headset_manager_keeps_browser_schema_only(self):
        source = self._web_ui_text("websocket-manager.js")
        for marker in (
            "window.__telerobotD1B",
            "teleop_d1b_browser",
            "/api/d1b/capture",
            "_d1bRecords",
            "16384",
        ):
            self.assertIn(marker, source)
        for token in (
            "session_records",
            "start_ns",
            ".teleop_trace_command",
            "teleop_trace_session",
        ):
            self.assertNotIn(token, source)

    def test_headset_panel_keeps_panel_copy_only(self):
        source = self._web_ui_text("components/websocket-panel.js")
        # Only the Testing-tab embedded section title remains (peer tab;
        # no General-page entry button).
        self.assertEqual(source.count("'Teleop Trace'"), 1)
        for label in ("Start Trace", "Stop Trace", "Save Trace to PC", "Download Trace"):
            self.assertIn(f"'{label}'", source)
        for marker in ("d1bDiagnosticsEnabled", "window.__telerobotD1B"):
            self.assertIn(marker, source)
        for token in (
            "session_records",
            "start_ns",
            ".teleop_trace_command",
            "teleop_trace_session",
        ):
            self.assertNotIn(token, source)


def _trace_supervisor(directory: str, *, debug_logs: bool, server_status: str):
    from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor

    supervisor = HeadlessBrowserSupervisor(
        config_path=Path(directory) / "config.yaml",
        launch_server=lambda *_args: True,
        stop_server=lambda *_args: None,
    )
    supervisor._settings = supervisor._settings.updated(debug_logs=debug_logs)
    supervisor.backend.lifecycle.snapshot = Mock(
        return_value={"status": server_status}
    )
    return supervisor


class SupervisorTeleopTraceTests(unittest.TestCase):
    def test_trace_rejects_invalid_payloads(self):
        with tempfile.TemporaryDirectory(prefix="trace-payload-") as directory:
            supervisor = _trace_supervisor(
                directory, debug_logs=True, server_status="running"
            )
            invalid = (
                {},
                {"action": "bogus"},
                {"action": "start", "extra": 1},
                {"enabled": True},
                "start",
                None,
                ["start"],
            )
            for payload in invalid:
                with self.subTest(payload=payload):
                    result = supervisor._set_teleop_trace(payload)
                    self.assertEqual(result["status"], "rejected")
                    self.assertEqual(result["reason_code"], "invalid_payload")
            self.assertEqual(len(invalid), 7)
            self.assertFalse(
                (Path(directory) / ".teleop_trace_command.json").exists()
            )

    def test_trace_requires_a_running_server(self):
        with tempfile.TemporaryDirectory(prefix="trace-stopped-") as directory:
            supervisor = _trace_supervisor(
                directory, debug_logs=True, server_status="idle"
            )
            result = supervisor._set_teleop_trace({"action": "start"})
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["reason_code"], "server_must_be_running")
            self.assertFalse(
                (Path(directory) / ".teleop_trace_command.json").exists()
            )

    def test_trace_unavailable_without_debug_mode(self):
        with tempfile.TemporaryDirectory(prefix="trace-nodebug-") as directory:
            supervisor = _trace_supervisor(
                directory, debug_logs=False, server_status="running"
            )
            result = supervisor._set_teleop_trace({"action": "start"})
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["reason_code"], "trace_unavailable")
            self.assertFalse(
                (Path(directory) / ".teleop_trace_command.json").exists()
            )

    def test_debug_toggle_alone_creates_no_session(self):
        # (2) Flipping Debug Mode writes no command, no sidecar, and the
        # snapshot stays idle/false/0.
        with tempfile.TemporaryDirectory(prefix="trace-debugtoggle-") as directory:
            supervisor = _trace_supervisor(
                directory, debug_logs=False, server_status="running"
            )
            supervisor._settings = supervisor._settings.updated(debug_logs=True)
            self.assertFalse(
                (Path(directory) / ".teleop_trace_command.json").exists()
            )
            self.assertFalse(supervisor._teleop_trace_status_path.exists())
            snapshot = supervisor._teleop_trace_snapshot()
            self.assertEqual(snapshot["session"], "idle")
            self.assertFalse(snapshot["recording"])
            self.assertEqual(snapshot["records"], 0)
            self.assertIsNone(snapshot["last_path"])
            self.assertIsNone(snapshot["updated_at"])

    def test_trace_success_writes_a_oneshot_command(self):
        with tempfile.TemporaryDirectory(prefix="trace-ok-") as directory:
            supervisor = _trace_supervisor(
                directory, debug_logs=True, server_status="running"
            )
            for action in ("start", "stop", "save"):
                with self.subTest(action=action):
                    result = supervisor._set_teleop_trace({"action": action})
                    self.assertEqual(result["status"], "succeeded")
                    command = json.loads(
                        (Path(directory) / ".teleop_trace_command.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    self.assertEqual(command["action"], action)
                    self.assertIn("requested_at", command)
                    self.assertIn("request_id", command)

    def test_status_sidecar_tolerates_garbage(self):
        with tempfile.TemporaryDirectory(prefix="trace-status-") as directory:
            supervisor = _trace_supervisor(
                directory, debug_logs=True, server_status="running"
            )
            self.assertEqual(supervisor._read_teleop_trace_status(), {})
            supervisor._teleop_trace_status_path.write_text(
                "{not json", encoding="utf-8"
            )
            self.assertEqual(supervisor._read_teleop_trace_status(), {})
            supervisor._teleop_trace_status_path.write_text("[1,2]", encoding="utf-8")
            self.assertEqual(supervisor._read_teleop_trace_status(), {})

    def test_debug_on_no_sidecar_snapshot_is_idle(self):
        # (1) Debug ON with no sidecar: idle/false/0, no paths, no files.
        with tempfile.TemporaryDirectory(prefix="trace-nosidecar-") as directory:
            supervisor = _trace_supervisor(
                directory, debug_logs=True, server_status="running"
            )
            self.assertFalse(supervisor._teleop_trace_status_path.exists())
            snapshot = supervisor._teleop_trace_snapshot()
            self.assertEqual(snapshot["origin"], "server_d1b_session")
            self.assertTrue(snapshot["available"])
            self.assertEqual(snapshot["session"], "idle")
            self.assertFalse(snapshot["recording"])
            self.assertEqual(snapshot["records"], 0)
            self.assertIsNone(snapshot["last_path"])
            self.assertIsNone(snapshot["updated_at"])
            self.assertEqual(snapshot["files"], [])

    def test_snapshot_projects_session_status_and_allowlisted_files(self):
        with tempfile.TemporaryDirectory(prefix="trace-snap-") as directory:
            supervisor = _trace_supervisor(
                directory, debug_logs=True, server_status="running"
            )
            runtime_dir = supervisor._teleop_trace_runtime_dir()
            runtime_dir.mkdir(parents=True, exist_ok=True)
            genuine = "teleop_trace_20260101T120000Z.json"
            browser = "teleop_trace_browser_20260101T120000_123456Z_deadbeef.json"
            (runtime_dir / genuine).write_text("{}", encoding="utf-8")
            (runtime_dir / browser).write_text("{}", encoding="utf-8")
            (runtime_dir / "teleop_trace_notes.txt").write_text("x", encoding="utf-8")
            (runtime_dir / "teleop_trace_20260101T120000Z.tmp").write_text("x", encoding="utf-8")
            supervisor._teleop_trace_status_path.write_text(
                json.dumps(
                    {
                        "session": "recording",
                        "recording": True,
                        "records": 9,
                        "last_path": str(runtime_dir / genuine),
                        "updated_at": "2026-01-01T12:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            snapshot = supervisor._teleop_trace_snapshot()
            self.assertEqual(snapshot["origin"], "server_d1b_session")
            self.assertTrue(snapshot["available"])
            self.assertEqual(snapshot["session"], "recording")
            self.assertTrue(snapshot["recording"])
            self.assertEqual(snapshot["records"], 9)
            self.assertEqual(
                snapshot["last_path"], str(runtime_dir / genuine)
            )
            self.assertEqual(snapshot["updated_at"], "2026-01-01T12:00:00Z")
            self.assertEqual(len(snapshot["files"]), 2)
            self.assertEqual(
                {entry["name"] for entry in snapshot["files"]},
                {genuine, browser},
            )
            # A stopped session projects verbatim too.
            supervisor._teleop_trace_status_path.write_text(
                json.dumps(
                    {
                        "session": "stopped",
                        "recording": False,
                        "records": 4,
                        "last_path": str(runtime_dir / genuine),
                        "updated_at": "2026-01-02T12:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            stopped = supervisor._teleop_trace_snapshot()
            self.assertEqual(stopped["session"], "stopped")
            self.assertFalse(stopped["recording"])
            self.assertEqual(stopped["records"], 4)
            # Unknown session tokens fall back to idle (fail closed).
            supervisor._teleop_trace_status_path.write_text(
                json.dumps({"session": "bogus", "recording": True, "records": 3}),
                encoding="utf-8",
            )
            fallback = supervisor._teleop_trace_snapshot()
            self.assertEqual(fallback["session"], "idle")
            supervisor._settings = supervisor._settings.updated(debug_logs=False)
            self.assertFalse(supervisor._teleop_trace_snapshot()["available"])

    def test_saved_session_artifact_is_downloadable_via_allowlist(self):
        # (7) A Save artifact lands under the shared _runtime dir with an
        # allowlisted name, so the existing download path serves it.
        with tempfile.TemporaryDirectory(prefix="trace-dl-save-") as raw:
            if not HAS_TRACE_BRIDGE:
                self.skipTest("trace bridge tests require the LeRobot runtime")
            runtime_dir = Path(raw) / "_runtime"
            ring = DiagnosticRing(maxlen=8)
            ring.append(_record_at(1002, 0))
            device = _FakeTraceDevice([_record_at(1003, 1)])
            trace_state = _fresh_trace_state()
            apply_teleop_trace_action(
                "start",
                d1b_ring=ring,
                teleop_device=device,
                trace_state=trace_state,
                logger=_TEST_LOGGER,
            )
            trace_state["start_ns"] = 1002
            apply_teleop_trace_action(
                "save",
                d1b_ring=ring,
                teleop_device=device,
                trace_state=trace_state,
                runtime_dir=str(runtime_dir),
                logger=_TEST_LOGGER,
            )
            artifacts = list(runtime_dir.glob("teleop_trace_*.json"))
            self.assertEqual(len(artifacts), 1)
            name = artifacts[0].name
            with tempfile.TemporaryDirectory(prefix="trace-dl-sup-") as directory:
                supervisor = _trace_supervisor(
                    directory, debug_logs=True, server_status="running"
                )
                target_runtime = supervisor._teleop_trace_runtime_dir()
                target_runtime.mkdir(parents=True, exist_ok=True)
                (target_runtime / name).write_text(
                    artifacts[0].read_text(encoding="utf-8"), encoding="utf-8"
                )
                resolved = supervisor.read_teleop_trace_file(name)
                self.assertIsNotNone(resolved)
                assert resolved is not None
                self.assertTrue(resolved.is_file())
                payload = json.loads(resolved.read_text(encoding="utf-8"))
                self.assertEqual(payload["schema"], "teleop_d1b_diagnostics")
                self.assertEqual(payload["version"], 1)

    def test_download_allowlist_accepts_only_genuine_artifacts(self):
        with tempfile.TemporaryDirectory(prefix="trace-dl-") as directory:
            supervisor = _trace_supervisor(
                directory, debug_logs=True, server_status="running"
            )
            runtime_dir = supervisor._teleop_trace_runtime_dir()
            runtime_dir.mkdir(parents=True, exist_ok=True)
            genuine = "teleop_trace_20260101T120000Z.json"
            session = "teleop_trace_session_20260101T120000Z_deadbeef.json"
            browser = "teleop_trace_browser_20260101T120000_123456Z_deadbeef.json"
            (runtime_dir / genuine).write_text("{}", encoding="utf-8")
            (runtime_dir / session).write_text("{}", encoding="utf-8")
            (runtime_dir / browser).write_text("{}", encoding="utf-8")
            accepted = (
                supervisor.read_teleop_trace_file(genuine),
                supervisor.read_teleop_trace_file(session),
                supervisor.read_teleop_trace_file(browser),
            )
            self.assertEqual(len(accepted), 3)
            for resolved in accepted:
                self.assertIsNotNone(resolved)
                assert resolved is not None
                self.assertTrue(resolved.is_file())
            rejected = (
                "..",
                "../teleop_trace_20260101T120000Z.json",
                "../teleop_trace_session_20260101T120000Z_deadbeef.json",
                "/abs/teleop_trace_20260101T120000Z.json",
                "teleop_trace_20260101T120000Z.tmp",
                "teleop_trace_session_20260101T120000Z_deadbeef.json.tmp",
                "teleop_trace_notes.txt",
                "teleop_trace_session_notes.txt",
                "teleop_trace_session_20260101T120000Z.json",
                "teleop_trace_session_20260101T120000Z_DEADBEEF.json",
                "teleop_trace_session_20260101T120000Z_deadbee.json",
                "teleop_trace_session_20260101T120000Z_deadbeef.txt",
                "random.json",
                "teleop_trace_20260101T120001Z.json",
                "",
                None,
                42,
            )
            for name in rejected:
                with self.subTest(name=name):
                    self.assertIsNone(supervisor.read_teleop_trace_file(name))
            self.assertEqual(len(rejected), 17)


if __name__ == "__main__":
    unittest.main()

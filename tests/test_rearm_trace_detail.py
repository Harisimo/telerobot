"""First-command-after-rearm detail lives in the Teleop Trace ring, not the terminal.

Contract (pins the real ``src/telerobot/cli.py`` source plus the real
``DiagnosticRing`` behavior; stdlib-only so it runs without the LeRobot
runtime):

* Terminal: the rearm emission is exactly the concise
  ``control.rearmed safely seq=%s frame=%s max_abs_delta=%s clamped=%s
  ee_clamped=%s`` debug line — the per-joint maps (``per_joint_delta``,
  ``first_req_vs_meas``, ``first_sent_vs_meas``) are computed but never
  formatted into terminal output.
* Ring: the first-command-after-rearm branch appends ONE structured
  ``rearm_detail`` event to the EXISTING ``d1b_ring`` (``DiagnosticRing``)
  carrying the three detailed maps verbatim plus ``clamped`` /
  ``clamped_joints`` / ``ee_clamped``. The event is JSON-serializable,
  bounded (single append per rearm), memory-only (no FS), and stamped
  with ``perf_counter_ns`` so the existing merged-snapshot/session-slice
  ordering keeps working.
* One-shot placement: the ``rearm_detail`` append exists exactly once,
  inside the ``pending_first_command_diagnostic`` branch only — never in
  the per-tick ``control_tick`` append site.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from telerobot.outage_telemetry import DiagnosticRing  # noqa: E402


def _cli_source() -> str:
    return (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(
        encoding="utf-8"
    )


def _rearm_window(source: str) -> str:
    """The one-shot first-command-after-rearm branch (up to its guard end)."""
    start = source.index("if pending_first_command_diagnostic:")
    end = source.index(
        "if quest_capture is not None and quest_capture.active:", start
    )
    return source[start:end]


def _rearm_detail_append_window(source: str) -> str:
    """The ``d1b_ring.append({...})`` call carrying ``kind: rearm_detail``."""
    anchor = source.index('"kind": "rearm_detail"')
    open_call = source.rindex("d1b_ring.append({", 0, anchor)
    close_call = source.index("})", anchor)
    return source[open_call:close_call]


class RearmTerminalConciseTests(unittest.TestCase):
    """(1, 2) The terminal emission is the concise scalar line only."""

    REARM_FORMAT = (
        "control.rearmed safely seq=%s frame=%s max_abs_delta=%s "
        "clamped=%s ee_clamped=%s"
    )

    def test_terminal_emission_is_the_single_concise_line(self):
        source = _cli_source()
        self.assertEqual(source.count(self.REARM_FORMAT), 1)
        debug_idx = source.index(self.REARM_FORMAT)
        logger_debug_idx = source.rindex("logger.debug(", 0, debug_idx)
        call_window = source[logger_debug_idx: debug_idx + 600]
        for scalar in ("max_abs_delta=", "clamped=", "ee_clamped="):
            self.assertIn(scalar, call_window)

    def test_no_detailed_maps_in_terminal_emission(self):
        source = _cli_source()
        debug_idx = source.index(self.REARM_FORMAT)
        logger_debug_idx = source.rindex("logger.debug(", 0, debug_idx)
        call_window = source[logger_debug_idx: debug_idx + 600]
        for array in (
            "per_joint_delta=",
            "first_req_vs_meas=",
            "first_sent_vs_meas=",
        ):
            self.assertNotIn(array, call_window)
        # The whole one-shot rearm branch emits to the terminal only via
        # that single logger.debug: no print() and no %-style/dict payload
        # formatting of the detailed maps anywhere in the branch.
        window = _rearm_window(source)
        self.assertNotIn("print(", window)

    def test_detailed_maps_are_computed_but_not_terminal_formatted(self):
        # The maps stay computed (their per-key assignments exist) yet no
        # logging/terminal call ever receives them as a payload.
        source = _cli_source()
        for computation in (
            "per_joint_delta[key] = ",
            "first_req_vs_meas[key] = ",
            "first_sent_vs_meas[key] = ",
        ):
            self.assertIn(computation, source)
        window = _rearm_window(source)
        for array in ("per_joint_delta=", "first_req_vs_meas=", "first_sent_vs_meas="):
            self.assertNotIn(array, window)


class RearmDetailRingShapeTests(unittest.TestCase):
    """(3, 5) The ring event exists with the required structured shape."""

    EXPECTED_KEYS = (
        "kind",
        "sequence",
        "perf_counter_ns",
        "frame",
        "frame_enabled",
        "enabled_sides",
        "per_joint_delta",
        "first_req_vs_meas",
        "first_sent_vs_meas",
        "clamped",
        "clamped_joints",
        "ee_clamped",
    )

    def test_rearm_detail_append_uses_the_existing_ring_api(self):
        source = _cli_source()
        self.assertEqual(source.count('"kind": "rearm_detail"'), 1)
        window = _rearm_detail_append_window(source)
        self.assertIn("d1b_ring.append({", window)

    def test_rearm_detail_event_carries_every_required_field(self):
        window = _rearm_detail_append_window(_cli_source())
        for key in self.EXPECTED_KEYS:
            self.assertIn(f'"{key}":', window)
        self.assertIn('"kind": "rearm_detail"', window)
        self.assertIn('"sequence": first_sequence', window)
        self.assertIn('"frame": diag_frame', window)
        self.assertIn('"per_joint_delta": per_joint_delta', window)
        self.assertIn('"first_req_vs_meas": first_req_vs_meas', window)
        self.assertIn('"first_sent_vs_meas": first_sent_vs_meas', window)
        self.assertIn('"clamped": diag_clamped', window)
        self.assertIn('"clamped_joints":', window)
        self.assertIn('"ee_clamped": diag_ee_clamped', window)

    def test_rearm_detail_append_is_guarded_and_never_raises(self):
        # Debug-off (ring None) skips; any failure is swallowed so
        # telemetry can never disturb control.
        window = _rearm_window(_cli_source())
        guard_idx = window.index("if d1b_ring is not None:")
        detail_idx = window.index('"kind": "rearm_detail"')
        self.assertLess(guard_idx, detail_idx)
        tail = window[detail_idx:]
        self.assertIn("except Exception:", tail)

    def test_rearm_detail_append_is_memory_only(self):
        window = _rearm_window(_cli_source())
        for token in (
            ".write_text",
            ".replace(",
            ".unlink(",
            "open(",
            ".stat(",
            "dump_teleop_trace_records",
            "dump_d1b_teleop_trace",
        ):
            self.assertNotIn(token, window, msg=f"rearm site must not contain {token}")


class RearmDetailRoundTripTests(unittest.TestCase):
    """(4, 5) The detailed dictionaries round-trip through the ring exactly."""

    def _rearm_detail_event(self) -> dict:
        # Mirrors the production ``rearm_detail`` shape key-for-key (the
        # key set is pinned against the real source above).
        return {
            "kind": "rearm_detail",
            "sequence": 41,
            "perf_counter_ns": time.perf_counter_ns(),
            "frame": "enabled",
            "frame_enabled": 1,
            "enabled_sides": ["left"],
            "per_joint_delta": {"shoulder_pan": 0.012, "elbow_flex": -0.004},
            "first_req_vs_meas": {"shoulder_pan": 0.001, "elbow_flex": 0.0},
            "first_sent_vs_meas": {"shoulder_pan": 0.002, "elbow_flex": -0.001},
            "clamped": True,
            "clamped_joints": ["wrist_roll"],
            "ee_clamped": False,
        }

    def test_three_detailed_maps_round_trip_exactly(self):
        ring = DiagnosticRing(maxlen=8)
        event = self._rearm_detail_event()
        ring.append(event)
        records = ring.snapshot()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["kind"], "rearm_detail")
        self.assertEqual(record["per_joint_delta"], event["per_joint_delta"])
        self.assertEqual(record["first_req_vs_meas"], event["first_req_vs_meas"])
        self.assertEqual(record["first_sent_vs_meas"], event["first_sent_vs_meas"])

    def test_clamp_and_frame_fields_are_preserved(self):
        ring = DiagnosticRing(maxlen=8)
        event = self._rearm_detail_event()
        ring.append(event)
        (record,) = ring.snapshot()
        self.assertEqual(record["sequence"], 41)
        self.assertEqual(record["frame"], "enabled")
        self.assertEqual(record["frame_enabled"], 1)
        self.assertEqual(record["enabled_sides"], ["left"])
        self.assertIs(record["clamped"], True)
        self.assertEqual(record["clamped_joints"], ["wrist_roll"])
        self.assertIs(record["ee_clamped"], False)

    def test_none_maps_round_trip_as_none(self):
        ring = DiagnosticRing(maxlen=8)
        event = self._rearm_detail_event()
        event.update(
            {"per_joint_delta": None, "first_req_vs_meas": None, "first_sent_vs_meas": None}
        )
        ring.append(event)
        (record,) = ring.snapshot()
        self.assertIsNone(record["per_joint_delta"])
        self.assertIsNone(record["first_req_vs_meas"])
        self.assertIsNone(record["first_sent_vs_meas"])

    def test_event_is_json_serializable_and_dump_compatible(self):
        ring = DiagnosticRing(maxlen=8)
        ring.append(self._rearm_detail_event())
        # In-memory snapshot serializes cleanly ...
        json.dumps(ring.snapshot())
        # ... and the established v1 dump path preserves the detail.
        with tempfile.TemporaryDirectory(prefix="rearm-detail-") as raw:
            path = ring.dump(Path(raw) / "teleop_trace_test.json")
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], "teleop_d1b_diagnostics")
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["record_count"], 1)
        (record,) = payload["records"]
        self.assertEqual(record["kind"], "rearm_detail")
        self.assertEqual(
            record["per_joint_delta"], {"shoulder_pan": 0.012, "elbow_flex": -0.004}
        )

    def test_existing_kind_consumers_keep_working_beside_rearm_detail(self):
        # Neighbouring records keep their kinds; kind-equality consumers
        # (control_tick / receive_accept filters) skip the new event.
        ring = DiagnosticRing(maxlen=8)
        ring.append({"kind": "control_tick", "sequence": 40, "perf_counter_ns": 1000})
        ring.append(self._rearm_detail_event())
        ring.append(
            {"kind": "receive_accept", "sequence": 41, "accepted_perf_ns": 2000}
        )
        records = ring.snapshot()
        self.assertEqual(len(records), 3)
        ticks = [item for item in records if item.get("kind") == "control_tick"]
        self.assertEqual(len(ticks), 1)
        self.assertEqual(ticks[0]["sequence"], 40)
        details = [item for item in records if item.get("kind") == "rearm_detail"]
        self.assertEqual(len(details), 1)
        self.assertEqual(
            details[0]["first_sent_vs_meas"],
            {"shoulder_pan": 0.002, "elbow_flex": -0.001},
        )

    def test_rearm_detail_stamp_sorts_with_the_existing_merge_key(self):
        # The existing trace dumps sort merged records by
        # ``accepted_perf_ns`` falling back to ``perf_counter_ns``; the
        # production sort expression is pinned here so the new event (which
        # carries perf_counter_ns) interleaves instead of collapsing to 0.
        source = _cli_source()
        self.assertIn(
            'record.get("accepted_perf_ns", record.get("perf_counter_ns", 0))',
            source,
        )
        key = lambda record: record.get(  # noqa: E731
            "accepted_perf_ns", record.get("perf_counter_ns", 0)
        ) or 0
        events = [
            {"kind": "control_tick", "perf_counter_ns": 3000},
            {**self._rearm_detail_event(), "perf_counter_ns": 2000},
            {"kind": "receive_accept", "accepted_perf_ns": 1000},
        ]
        events.sort(key=key)
        self.assertEqual(events[0]["kind"], "receive_accept")
        self.assertEqual(events[-1]["kind"], "control_tick")
        self.assertGreater(key(events[1]), 0)


class RearmOneShotPlacementTests(unittest.TestCase):
    """(6) Exactly one append, in the first-command branch only."""

    def test_exactly_one_rearm_detail_append_in_cli(self):
        source = _cli_source()
        self.assertEqual(source.count('"kind": "rearm_detail"'), 1)
        # Only two ring appends exist: the per-tick control_tick and the
        # one-shot rearm_detail.
        self.assertEqual(source.count("d1b_ring.append({"), 2)

    def test_rearm_detail_lives_inside_the_first_command_branch(self):
        source = _cli_source()
        branch_start = source.index("if pending_first_command_diagnostic:")
        branch_end = source.index(
            "if quest_capture is not None and quest_capture.active:", branch_start
        )
        detail_idx = source.index('"kind": "rearm_detail"')
        self.assertLess(branch_start, detail_idx)
        self.assertLess(detail_idx, branch_end)
        # The one-shot flag is cleared on entry, so a second command in the
        # same rearm generation cannot re-append.
        flag_clear = source.index(
            "pending_first_command_diagnostic = False", branch_start
        )
        self.assertLess(flag_clear, detail_idx)

    def test_per_tick_site_has_no_rearm_work(self):
        source = _cli_source()
        anchor = source.index("Background D1B collection: memory-only append")
        end = source.index("d1b_last_tick_ns = now_ns", anchor)
        tick_window = source[anchor:end]
        self.assertIn("d1b_ring.append({", tick_window)
        self.assertIn('"kind": "control_tick"', tick_window)
        self.assertNotIn("rearm_detail", tick_window)
        self.assertNotIn("per_joint_delta", tick_window)
        self.assertNotIn("first_req_vs_meas", tick_window)
        self.assertNotIn("first_sent_vs_meas", tick_window)


if __name__ == "__main__":
    unittest.main()

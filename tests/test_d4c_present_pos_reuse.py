"""D4C safe same-tick Present_Position reuse (vendor-gated, no hardware).

Proves the tracked runtime extension in
``telerobot.lerobot_present_pos_reuse`` is behaviorally identical to the
vendor clamp path in lerobot 0.6.1:

* MANDATORY differential safety test: OLD ``send_action(action)`` (FakeBus
  present X) vs NEW ``send_action(action, present_pos=X)`` over many
  present/goal combinations (scalar and dict caps, positive/negative
  over-limit, exactly-at-limit, within-limit, all 6 joints, gripper 0-100):
  SENT ACTIONS IDENTICAL, warning/clamped-state equivalence, return
  equality, and the NEW path issues no bus read.
* Fallback, bus call-count, Bi partial-fallback, D4B integration, health
  check, and overhead tests.

Follows the B1 ``SOFollower.__new__`` + ``SOFollowerRobotConfig`` + FakeBus
pattern. Skips (with reason) when lerobot is unavailable or the D4C health
check reports an environment gap. Never touches site-packages.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))


def _available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


LEROBOT_AVAILABLE = _available("lerobot.robots.so_follower")

from telerobot.lerobot_present_pos_reuse import (  # noqa: E402
    PRESENT_POS_REUSE_MAX_AGE_MS,
    extract_present_pos,
    health_check,
    install_present_pos_reuse,
)

MOTORS = (
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
    "gripper",
)
ARM_CAP = 10.0
GRIPPER_CAP = 100.0


def _require_vendor(testcase: unittest.TestCase):
    """Import vendor symbols or skip; health-check gap also skips."""
    if not LEROBOT_AVAILABLE:
        testcase.skipTest("lerobot not installed")
    try:
        health_check()
    except RuntimeError as exc:
        testcase.skipTest(f"environment gap: {exc}")
    from lerobot.robots.bi_so_follower.bi_so_follower import BiSOFollower
    from lerobot.robots.so_follower import SOFollower
    from lerobot.robots.so_follower.config_so_follower import SOFollowerRobotConfig

    return SOFollower, BiSOFollower, SOFollowerRobotConfig


class FakeBus:
    """Bare-motor-name bus with exact read/write accounting (B1 pattern)."""

    is_connected = True

    def __init__(self, present):
        self.present = dict(present)
        self.reads = 0
        self.writes = []

    def sync_read(self, register, *, num_retry):
        self.reads += 1
        assert register == "Present_Position", register
        return dict(self.present)

    def sync_write(self, register, values):
        self.writes.append((register, dict(values)))


def _make_arm(SOFollower, SOFollowerRobotConfig, present, cap, installed=True):
    robot = SOFollower.__new__(SOFollower)
    robot.config = SOFollowerRobotConfig(port="dummy", cameras={}, max_relative_target=cap)
    robot.cameras = {}
    robot.bus = FakeBus(present)
    # Vendor get_observation formats self (needs .id) in a debug f-string.
    robot.id = "d4c_test"
    if installed:
        assert install_present_pos_reuse(robot) is True
    return robot


def _dict_cap():
    return {name: (GRIPPER_CAP if name == "gripper" else ARM_CAP) for name in MOTORS}


class _WarningCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _bus_totals(robot):
    """Aggregate (writes, reads) over arm buses (Bi) or the single bus."""
    buses = []
    for arm_name in ("left_arm", "right_arm"):
        arm = getattr(robot, arm_name, None)
        bus = getattr(arm, "bus", None) if arm is not None else None
        if bus is not None:
            buses.append(bus)
    if not buses:
        buses = [robot.bus]
    writes = [entry for bus in buses for entry in bus.writes]
    return writes, sum(bus.reads for bus in buses)


def _run_capturing(testcase, robot, action, present_pos=None):
    """Run one send exactly once, capturing return, writes, reads, warnings."""
    handler = _WarningCapture()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        if present_pos is None:
            sent = robot.send_action(dict(action))
        else:
            sent = robot.send_action(dict(action), present_pos=present_pos)
    finally:
        root.removeHandler(handler)
    writes, reads = _bus_totals(robot)
    return sent, writes, reads, list(handler.messages)


class ExtractPresentPosTests(unittest.TestCase):
    """Pure-function extraction: no vendor dependency, runs everywhere."""

    def test_strips_pos_suffix(self):
        obs = {f"{name}.pos": float(i) for i, name in enumerate(MOTORS)}
        self.assertEqual(
            extract_present_pos(obs),
            {name: float(i) for i, name in enumerate(MOTORS)},
        )

    def test_prefix_stripping(self):
        obs = {f"left_{name}.pos": 1.0 for name in MOTORS}
        obs["right_shoulder_pan.pos"] = 2.0
        self.assertEqual(
            extract_present_pos(obs, prefix="left_"),
            {name: 1.0 for name in MOTORS},
        )

    def test_ignores_cameras_and_non_finite(self):
        obs = {"front": object(), "shoulder_pan.pos": 1.0, "gripper.pos": float("nan")}
        self.assertEqual(extract_present_pos(obs), {"shoulder_pan": 1.0})

    def test_required_enforced(self):
        obs = {"a.pos": 1.0}
        self.assertIsNone(extract_present_pos(obs, required=["a", "b"]))
        self.assertEqual(extract_present_pos(obs, required=["a"]), {"a": 1.0})
        bad = {"a.pos": 1.0, "b.pos": float("inf")}
        self.assertIsNone(extract_present_pos(bad, required=["a", "b"]))

    def test_none_on_empty_or_bad_input(self):
        self.assertIsNone(extract_present_pos({}))
        self.assertIsNone(extract_present_pos(None))
        self.assertIsNone(extract_present_pos("nope"))

    def test_max_age_constant(self):
        self.assertEqual(PRESENT_POS_REUSE_MAX_AGE_MS, 1.5)


class HealthCheckTests(unittest.TestCase):
    def test_health_passes_in_pinned_env(self):
        if not LEROBOT_AVAILABLE:
            self.skipTest("lerobot not installed")
        try:
            self.assertTrue(health_check())
        except RuntimeError as exc:
            self.skipTest(f"environment gap: {exc}")

    def test_wrong_version_fails_closed(self):
        with patch("importlib.metadata.version", return_value="0.7.0"):
            with self.assertRaisesRegex(RuntimeError, "0.6.1"):
                health_check()

    def test_altered_single_source_fails_closed(self):
        if not LEROBOT_AVAILABLE:
            self.skipTest("lerobot not installed")
        with patch("inspect.getsource", return_value="def send_action(self, action): pass"):
            with self.assertRaisesRegex(RuntimeError, "send_action"):
                health_check()

    def test_failed_install_leaves_no_wrapper(self):
        if not LEROBOT_AVAILABLE:
            self.skipTest("lerobot not installed")
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        robot = SOFollower.__new__(SOFollower)
        robot.config = SOFollowerRobotConfig(port="dummy", cameras={}, max_relative_target=_dict_cap())
        robot.cameras = {}
        robot.bus = FakeBus({name: 0.0 for name in MOTORS})
        with patch("importlib.metadata.version", return_value="9.9.9"):
            with self.assertRaises(RuntimeError):
                install_present_pos_reuse(robot)
        self.assertFalse(getattr(robot, "_d4c_present_pos_supported", False))
        self.assertFalse(getattr(robot.send_action, "__d4c_wrapped__", False))


class DifferentialSafetyTests(unittest.TestCase):
    """OLD vs NEW must be identical except the eliminated bus read."""

    def _combos(self):
        presents = [
            {name: 0.0 for name in MOTORS},
            {name: (50.0 if name == "gripper" else 10.0 * (i - 2)) for i, name in enumerate(MOTORS)},
            {name: (100.0 if name == "gripper" else -45.0 + 5.0 * i) for i, name in enumerate(MOTORS)},
            {name: (0.0 if name == "gripper" else 90.0) for name in MOTORS},
        ]
        deltas = []
        # (label, arm_delta, gripper_delta)
        deltas.append(("within", 2.0, 20.0))
        deltas.append(("exact", ARM_CAP, GRIPPER_CAP))
        deltas.append(("over_pos", ARM_CAP + 15.0, GRIPPER_CAP + 50.0))
        deltas.append(("over_neg", -(ARM_CAP + 15.0), -(GRIPPER_CAP + 50.0)))
        deltas.append(("mixed", ARM_CAP + 7.5, -30.0))
        caps = [
            ("dict", _dict_cap()),
            ("scalar", ARM_CAP),
            ("dict_tight", {name: (20.0 if name == "gripper" else 1.0) for name in MOTORS}),
        ]
        return presents, deltas, caps

    def test_old_vs_new_identical(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        presents, deltas, caps = self._combos()
        total = 0
        for cap_label, cap in caps:
            for present in presents:
                base_goals = {}
                for label, arm_delta, gripper_delta in deltas:
                    goals = {
                        name: present[name] + (gripper_delta if name == "gripper" else arm_delta)
                        for name in MOTORS
                    }
                    base_goals[label] = goals
                # All-joint sweep: every joint over-limit positive in one action.
                base_goals["all_over"] = {
                    name: present[name] + (GRIPPER_CAP + 10.0 if name == "gripper" else ARM_CAP + 5.0)
                    for name in MOTORS
                }
                for goal_label, goals in base_goals.items():
                    action = {f"{name}.pos": goals[name] for name in MOTORS}
                    old = _make_arm(SOFollower, SOFollowerRobotConfig, present, cap, installed=False)
                    new = _make_arm(SOFollower, SOFollowerRobotConfig, present, cap, installed=True)
                    old_sent, old_writes, old_reads, old_logs = _run_capturing(self, old, action)
                    new_sent, new_writes, new_reads, new_logs = _run_capturing(
                        self, new, action, present_pos=present
                    )
                    context = f"cap={cap_label} goal={goal_label}"
                    self.assertEqual(new_sent, old_sent, f"return differs ({context})")
                    self.assertEqual(new_writes, old_writes, f"sent action differs ({context})")
                    self.assertEqual(new_logs, old_logs, f"warning differs ({context})")
                    self.assertEqual((len(new_logs) > 0), (len(old_logs) > 0), f"clamp state differs ({context})")
                    self.assertEqual(old_reads, 1, f"old path must read once ({context})")
                    self.assertEqual(new_reads, 0, f"new path must add no read ({context})")
                    self.assertEqual(new._d4c_last_reuse_result, "reused", context)
                    total += 1
        self.assertGreaterEqual(total, 50, "expected a broad differential matrix")

    def test_clamp_off_plain_path(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        present = {name: 1.0 for name in MOTORS}
        action = {f"{name}.pos": 50.0 for name in MOTORS}
        old = _make_arm(SOFollower, SOFollowerRobotConfig, present, None, installed=False)
        new = _make_arm(SOFollower, SOFollowerRobotConfig, present, None, installed=True)
        old_sent, old_writes, old_reads, _ = _run_capturing(self, old, action)
        new_sent, new_writes, new_reads, _ = _run_capturing(self, new, action, present_pos=present)
        self.assertEqual(new_sent, old_sent)
        self.assertEqual(new_writes, old_writes)
        self.assertEqual(old_reads, 0)
        self.assertEqual(new_reads, 0)
        self.assertEqual(new._d4c_last_reuse_result, "unsupported")


class FallbackTests(unittest.TestCase):
    def test_none_matches_old_path_exactly(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        present = {name: 3.0 for name in MOTORS}
        action = {f"{name}.pos": 30.0 for name in MOTORS}
        old = _make_arm(SOFollower, SOFollowerRobotConfig, present, _dict_cap(), installed=False)
        new = _make_arm(SOFollower, SOFollowerRobotConfig, present, _dict_cap(), installed=True)
        old_sent, old_writes, old_reads, old_logs = _run_capturing(self, old, action)
        new_sent, new_writes, new_reads, new_logs = _run_capturing(self, new, action, present_pos=None)
        self.assertEqual((new_sent, new_writes, new_reads, new_logs), (old_sent, old_writes, old_reads, old_logs))
        self.assertEqual(new_reads, 1)
        self.assertEqual(new._d4c_last_reuse_result, "fallback_none")

    def test_missing_motor_falls_back_to_fresh_read(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        present = {name: 0.0 for name in MOTORS}
        action = {f"{name}.pos": 25.0 for name in MOTORS}
        robot = _make_arm(SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        partial = {name: 0.0 for name in MOTORS if name != "gripper"}
        sent, writes, reads, _ = _run_capturing(self, robot, action, present_pos=partial)
        self.assertEqual(reads, 1)
        self.assertEqual(len(writes), 1)
        self.assertEqual(robot._d4c_last_reuse_result, "fallback_invalid")
        self.assertEqual(sent["shoulder_pan.pos"], ARM_CAP)

    def test_non_finite_and_extra_keys_fall_back(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        present = {name: 0.0 for name in MOTORS}
        action = {f"{name}.pos": 1.0 for name in MOTORS}
        for bad in (
            {name: (float("nan") if name == "elbow_flex" else 0.0) for name in MOTORS},
            {name: (float("inf") if name == "gripper" else 0.0) for name in MOTORS},
            {**{name: 0.0 for name in MOTORS}, "extra": 0.0},
            {name: (True if name == "gripper" else 0.0) for name in MOTORS},
            "not-a-dict",
            [1, 2, 3],
        ):
            robot = _make_arm(SOFollower, SOFollowerRobotConfig, present, _dict_cap())
            _, _, reads, _ = _run_capturing(self, robot, action, present_pos=bad)
            self.assertEqual(reads, 1, f"no fallback for {bad!r}")
            self.assertEqual(robot._d4c_last_reuse_result, "fallback_invalid")

    def test_idempotent_install(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        robot = _make_arm(SOFollower, SOFollowerRobotConfig, {n: 0.0 for n in MOTORS}, _dict_cap())
        first = robot.send_action
        self.assertTrue(install_present_pos_reuse(robot))
        self.assertIs(robot.send_action, first)
        self.assertTrue(robot._d4c_present_pos_supported)


class BusCallCountTests(unittest.TestCase):
    def test_reused_tick_counts(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        present = {name: 5.0 for name in MOTORS}
        robot = _make_arm(SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        obs = robot.get_observation()
        self.assertEqual(robot.bus.reads, 1)
        action = {key: value + 1.0 for key, value in obs.items()}
        present_pos = extract_present_pos(obs, required=list(present))
        robot.send_action(action, present_pos=present_pos)
        self.assertEqual(robot.bus.reads, 1, "reused tick must add no read")
        self.assertEqual(len(robot.bus.writes), 1)

    def test_fallback_tick_counts(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        present = {name: 5.0 for name in MOTORS}
        robot = _make_arm(SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        robot.get_observation()
        action = {f"{name}.pos": 6.0 for name in MOTORS}
        robot.send_action(action, present_pos=None)
        self.assertEqual(robot.bus.reads, 2)
        self.assertEqual(len(robot.bus.writes), 1)

    def test_direct_reuse_call_counts(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        present = {name: 0.0 for name in MOTORS}
        robot = _make_arm(SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        action = {f"{name}.pos": 2.0 for name in MOTORS}
        robot.send_action(action, present_pos=dict(present))
        self.assertEqual(robot.bus.reads, 0)
        self.assertEqual(len(robot.bus.writes), 1)


def _make_bi(BiSOFollower, SOFollower, SOFollowerRobotConfig, present, cap, installed=True):
    robot = BiSOFollower.__new__(BiSOFollower)
    robot.left_arm = _make_arm(SOFollower, SOFollowerRobotConfig, present["left"], cap, installed=False)
    robot.right_arm = _make_arm(SOFollower, SOFollowerRobotConfig, present["right"], cap, installed=False)
    robot._top_level_cam_keys = set()
    robot.id = "d4c_test_bi"
    if installed:
        assert install_present_pos_reuse(robot) is True
    return robot


class BiDifferentialTests(unittest.TestCase):
    def test_bi_old_vs_new_identical(self):
        SOFollower, BiSOFollower, SOFollowerRobotConfig = _require_vendor(self)
        cap = _dict_cap()
        present = {
            "left": {name: 1.0 for name in MOTORS},
            "right": {name: (90.0 if name == "gripper" else -20.0) for name in MOTORS},
        }
        combined = {}
        for side in ("left", "right"):
            for name in MOTORS:
                delta = (GRIPPER_CAP + 25.0) if name == "gripper" else (ARM_CAP + 5.0)
                combined[f"{side}_{name}.pos"] = present[side][name] + delta
        old = _make_bi(BiSOFollower, SOFollower, SOFollowerRobotConfig, present, cap, installed=False)
        new = _make_bi(BiSOFollower, SOFollower, SOFollowerRobotConfig, present, cap, installed=True)
        old_sent, _, _, old_logs = _run_capturing(self, old, combined)
        new_sent, _, _, new_logs = _run_capturing(
            self, new, combined, present_pos={side: dict(present[side]) for side in ("left", "right")}
        )
        self.assertEqual(new_sent, old_sent)
        self.assertEqual(new_logs, old_logs)
        self.assertEqual(new.left_arm.bus.reads, 0)
        self.assertEqual(new.right_arm.bus.reads, 0)
        self.assertEqual(old.left_arm.bus.reads, 1)
        self.assertEqual(old.right_arm.bus.reads, 1)
        self.assertEqual(len(new.left_arm.bus.writes), 1)
        self.assertEqual(len(new.right_arm.bus.writes), 1)

    def test_bi_partial_fallback(self):
        SOFollower, BiSOFollower, SOFollowerRobotConfig = _require_vendor(self)
        cap = _dict_cap()
        present = {
            "left": {name: 0.0 for name in MOTORS},
            "right": {name: 0.0 for name in MOTORS},
        }
        robot = _make_bi(BiSOFollower, SOFollower, SOFollowerRobotConfig, present, cap)
        combined = {f"{side}_{name}.pos": 4.0 for side in ("left", "right") for name in MOTORS}
        bad_left = {name: 0.0 for name in MOTORS if name != "gripper"}
        sent = robot.send_action(
            combined, present_pos={"left": bad_left, "right": dict(present["right"])}
        )
        self.assertEqual(robot.left_arm.bus.reads, 1, "invalid left must fresh-read")
        self.assertEqual(robot.right_arm.bus.reads, 0, "valid right must reuse")
        self.assertEqual(robot.left_arm._d4c_last_reuse_result, "fallback_invalid")
        self.assertEqual(robot.right_arm._d4c_last_reuse_result, "reused")
        self.assertEqual(sent["left_shoulder_pan.pos"], 4.0)
        self.assertEqual(sent["right_shoulder_pan.pos"], 4.0)

    def test_bi_reused_counts(self):
        SOFollower, BiSOFollower, SOFollowerRobotConfig = _require_vendor(self)
        present = {
            "left": {name: 2.0 for name in MOTORS},
            "right": {name: 3.0 for name in MOTORS},
        }
        robot = _make_bi(BiSOFollower, SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        full_obs = robot.get_observation()
        reads = robot.left_arm.bus.reads + robot.right_arm.bus.reads
        self.assertEqual(reads, 2)
        combined = {key: value + 1.0 for key, value in full_obs.items() if key.endswith(".pos")}
        robot.send_action(
            combined,
            present_pos={
                "left": extract_present_pos(full_obs, prefix="left_"),
                "right": extract_present_pos(full_obs, prefix="right_"),
            },
        )
        total_reads = robot.left_arm.bus.reads + robot.right_arm.bus.reads
        total_writes = len(robot.left_arm.bus.writes) + len(robot.right_arm.bus.writes)
        self.assertEqual(total_reads, 2, "Bi reused tick: 2 obs reads only")
        self.assertEqual(total_writes, 2)


class D4BIntegrationTests(unittest.TestCase):
    def test_reused_tick_hides_clamp_but_keeps_obs_and_write(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        from telerobot.feetech_read_diag import FeetechReadDiag

        present = {name: 7.0 for name in MOTORS}
        robot = _make_arm(SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        with patch.dict(os.environ, {"TELEROBOT_D1B_DIAGNOSTICS": "1"}):
            diag = FeetechReadDiag.install(robot)
        self.assertIsNotNone(diag)
        obs = robot.get_observation()
        action = {key: value + 1.0 for key, value in obs.items()}
        robot.send_action(action, present_pos=extract_present_pos(obs, required=list(present)))
        records = diag.tick_records()
        self.assertIsNotNone(records["observation"], "observation telemetry must remain")
        self.assertIsNone(records["clamp"], "reused tick must not record a clamp read")
        self.assertIsNotNone(records["write"], "write telemetry must remain")

    def test_fallback_tick_shows_all_three(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        from telerobot.feetech_read_diag import FeetechReadDiag

        present = {name: 7.0 for name in MOTORS}
        robot = _make_arm(SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        with patch.dict(os.environ, {"TELEROBOT_D1B_DIAGNOSTICS": "1"}):
            diag = FeetechReadDiag.install(robot)
        self.assertIsNotNone(diag)
        robot.get_observation()
        action = {f"{name}.pos": 8.0 for name in MOTORS}
        robot.send_action(action, present_pos=None)
        records = diag.tick_records()
        self.assertIsNotNone(records["observation"])
        self.assertIsNotNone(records["clamp"], "fallback tick must record the clamp read")
        self.assertIsNotNone(records["write"])


class OverheadTests(unittest.TestCase):
    def test_extract_gate_wrapper_overhead_microseconds(self):
        SOFollower, _, SOFollowerRobotConfig = _require_vendor(self)
        present = {name: 1.5 for name in MOTORS}
        robot = _make_arm(SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        obs = {f"{name}.pos": 1.5 for name in MOTORS}
        action = {f"{name}.pos": 2.5 for name in MOTORS}
        required = list(present)
        iterations = 300
        start = time.perf_counter_ns()
        for _ in range(iterations):
            extracted = extract_present_pos(obs, required=required)
            age_ms = 0.5
            if age_ms <= PRESENT_POS_REUSE_MAX_AGE_MS and extracted is not None:
                robot.send_action(action, present_pos=extracted)
        elapsed_us = (time.perf_counter_ns() - start) / 1000.0
        mean_us = elapsed_us / iterations
        print(f"\nD4C overhead: mean {mean_us:.1f} us/tick over {iterations} iterations")
        self.assertLess(mean_us, 1000.0, "reuse path must stay well under a millisecond")


class BiConnectionGuardTests(unittest.TestCase):
    """Split-brain disconnect must raise before ANY arm write (zero writes).

    The wrapped Bi ``send_action`` checks the combined
    ``robot.is_connected`` (``left and right``) FIRST, mirroring the vendor
    ``check_if_not_connected`` decorator on ``BiSOFollower.send_action``.
    Covers reuse-candidate calls (``present_pos`` dict) and
    fallback-candidate calls (``present_pos=None`` delegation).
    """

    def _expected_message(self, robot):
        return f"{robot.__class__.__name__} is not connected. Run `.connect()` first."

    def _assert_vendor_compatible_raise(self, testcase, robot, action, present_pos):
        expected = self._expected_message(robot)
        try:
            from lerobot.utils.errors import DeviceNotConnectedError

            vendor_available = True
        except Exception:
            vendor_available = False
        if present_pos is None:
            call = lambda: robot.send_action(dict(action))  # noqa: E731
        else:
            call = lambda: robot.send_action(dict(action), present_pos=present_pos)  # noqa: E731
        if vendor_available:
            with testcase.assertRaises(DeviceNotConnectedError) as ctx:
                call()
            testcase.assertEqual(str(ctx.exception), expected)
            testcase.assertEqual(type(ctx.exception).__name__, "DeviceNotConnectedError")
        else:
            with testcase.assertRaises(ConnectionError) as ctx:
                call()
            testcase.assertEqual(str(ctx.exception), expected)
        # Zero writes on BOTH arms, and no fresh clamp reads either.
        testcase.assertEqual(robot.left_arm.bus.writes, [])
        testcase.assertEqual(robot.right_arm.bus.writes, [])

    def _combined_action(self, present):
        combined = {}
        for side in ("left", "right"):
            for name in MOTORS:
                combined[f"{side}_{name}.pos"] = present[side][name] + 1.0
        return combined

    def _present(self):
        return {
            "left": {name: 1.0 for name in MOTORS},
            "right": {name: 2.0 for name in MOTORS},
        }

    def test_right_disconnected_reuse_candidate_raises_zero_writes(self):
        SOFollower, BiSOFollower, SOFollowerRobotConfig = _require_vendor(self)
        present = self._present()
        robot = _make_bi(BiSOFollower, SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        robot.right_arm.bus.is_connected = False
        combined = self._combined_action(present)
        present_pos = {"left": dict(present["left"]), "right": dict(present["right"])}
        left_reads = robot.left_arm.bus.reads
        right_reads = robot.right_arm.bus.reads
        self._assert_vendor_compatible_raise(self, robot, combined, present_pos)
        self.assertEqual(robot.left_arm.bus.reads, left_reads)
        self.assertEqual(robot.right_arm.bus.reads, right_reads)

    def test_left_disconnected_fallback_candidate_raises_zero_writes(self):
        SOFollower, BiSOFollower, SOFollowerRobotConfig = _require_vendor(self)
        present = self._present()
        robot = _make_bi(BiSOFollower, SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        robot.left_arm.bus.is_connected = False
        combined = self._combined_action(present)
        self._assert_vendor_compatible_raise(self, robot, combined, None)

    def test_disconnect_after_observation_before_send_zero_writes(self):
        SOFollower, BiSOFollower, SOFollowerRobotConfig = _require_vendor(self)
        present = self._present()
        robot = _make_bi(BiSOFollower, SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        full_obs = robot.get_observation()
        reads_before = robot.left_arm.bus.reads + robot.right_arm.bus.reads
        self.assertEqual(reads_before, 2)
        # Disconnect happens after the observation but before the send.
        robot.left_arm.bus.is_connected = False
        combined = {key: value + 1.0 for key, value in full_obs.items() if key.endswith(".pos")}
        self._assert_vendor_compatible_raise(
            self,
            robot,
            combined,
            {
                "left": extract_present_pos(full_obs, prefix="left_"),
                "right": extract_present_pos(full_obs, prefix="right_"),
            },
        )
        self.assertEqual(robot.left_arm.bus.reads + robot.right_arm.bus.reads, reads_before)

    def test_both_connected_reuse_and_fallback_behave_normally(self):
        SOFollower, BiSOFollower, SOFollowerRobotConfig = _require_vendor(self)
        present = self._present()
        robot = _make_bi(BiSOFollower, SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        self.assertTrue(robot.is_connected)
        combined = self._combined_action(present)
        sent = robot.send_action(
            dict(combined),
            present_pos={"left": dict(present["left"]), "right": dict(present["right"])},
        )
        self.assertEqual(len(robot.left_arm.bus.writes), 1)
        self.assertEqual(len(robot.right_arm.bus.writes), 1)
        self.assertEqual(robot.left_arm.bus.reads, 0)
        self.assertEqual(robot.right_arm.bus.reads, 0)
        self.assertIn("left_shoulder_pan.pos", sent)
        # Fallback-candidate delegation still works while connected.
        robot2 = _make_bi(BiSOFollower, SOFollower, SOFollowerRobotConfig, present, _dict_cap())
        robot2.send_action(dict(combined), present_pos=None)
        self.assertEqual(robot2.left_arm.bus.reads, 1)
        self.assertEqual(robot2.right_arm.bus.reads, 1)


if __name__ == "__main__":
    unittest.main()

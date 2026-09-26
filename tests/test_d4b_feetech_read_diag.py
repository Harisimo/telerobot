"""D4B Feetech read-attempt telemetry (no hardware, no lerobot import).

Uses fake bus/reader/follower classes that mirror the verified vendor seam:
whole-op ``sync_read``/``sync_write`` entries on the bus, a per-attempt
``txRxPacket`` call on the reader object, and follower ``get_observation``
/ ``send_action`` role context. Only ``telerobot.feetech_read_diag`` (and
the stdlib-only ``telerobot.outage_telemetry`` ring) is imported.
"""
import json
import os
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from telerobot.feetech_read_diag import (  # noqa: E402
    MAX_ATTEMPTS_PER_OP,
    FeetechReadDiag,
    is_enabled,
)

COMM_SUCCESS = 0
COMM_RX_FAIL = -3
COMM_RX_TIMEOUT = -6
COMM_RX_CORRUPT = -7

_RESULT_TEXT = {
    COMM_SUCCESS: "[TxRxResult] Communication success!",
    COMM_RX_FAIL: "[TxRxResult] Failed get status packet from device!",
    COMM_RX_TIMEOUT: "[TxRxResult] There is no status packet!",
    COMM_RX_CORRUPT: "[TxRxResult] Incorrect status packet!",
}


class FakePacketHandler:
    def getTxRxResult(self, result):
        return _RESULT_TEXT.get(result, "")


class FakeSyncReader:
    """Mirrors GroupSyncRead: id table + per-attempt scripted result."""

    def __init__(self, script=None):
        self.port = "fake"
        self.start_address = 0
        self.data_length = 0
        self.data_dict = {}
        self.tx_calls = 0
        self._script = list(script or [(COMM_SUCCESS, [])])

    def clearParam(self):
        self.data_dict.clear()

    def addParam(self, motor_id):
        self.data_dict[motor_id] = []

    def txRxPacket(self):
        self.tx_calls += 1
        if self._script:
            code, missing = self._script.pop(0)
        else:
            code, missing = (COMM_SUCCESS, [])
        for motor_id in self.data_dict:
            if motor_id in missing:
                self.data_dict[motor_id] = []
            else:
                self.data_dict[motor_id] = [0] * self.data_length
        return code

    def isAvailable(self, motor_id, address, data_length):
        if motor_id not in self.data_dict:
            return False
        if address < self.start_address or (
            self.start_address + self.data_length - data_length < address
        ):
            return False
        return len(self.data_dict[motor_id]) >= data_length


class FakeSyncWriter:
    def __init__(self):
        self.tx_calls = 0

    def clearParam(self):
        pass

    def txPacket(self):
        self.tx_calls += 1
        return COMM_SUCCESS


class FakeBus:
    """Mirrors the SerialMotorsBus retry loop without any I/O."""

    def __init__(self, script=None):
        self.packet_handler = FakePacketHandler()
        self.sync_reader = FakeSyncReader(script=script)
        self.sync_writer = FakeSyncWriter()
        self.read_calls = []
        self.write_calls = []

    def _is_comm_success(self, comm):
        return comm == COMM_SUCCESS

    def sync_read(self, data_name, motors=None, *, normalize=True, num_retry=0):
        self.read_calls.append({"num_retry": num_retry})
        ids = [1, 2]
        self.sync_reader.clearParam()
        self.sync_reader.start_address = 36
        self.sync_reader.data_length = 2
        for motor_id in ids:
            self.sync_reader.addParam(motor_id)
        comm = COMM_RX_FAIL
        for _n_try in range(1 + num_retry):
            comm = self.sync_reader.txRxPacket()
            if self._is_comm_success(comm):
                break
        if not self._is_comm_success(comm):
            raise ConnectionError(
                "Failed to sync read '%s' on ids=%s after %d tries. %s"
                % (data_name, ids, num_retry + 1, self.packet_handler.getTxRxResult(comm))
            )
        return {"joint_%d" % motor_id: float(motor_id) for motor_id in ids}

    def sync_write(self, data_name, values, *, normalize=True, num_retry=0):
        self.write_calls.append({"num_retry": num_retry})
        self.sync_writer.txPacket()
        return None


class FakeFollower:
    def __init__(self, bus=None, clamp_read=True):
        self.bus = bus or FakeBus()
        self.clamp_read = clamp_read

    def get_observation(self, num_retry=0):
        return dict(self.bus.sync_read("Present_Position", num_retry=num_retry))

    def send_action(self, action):
        if self.clamp_read:
            self.bus.sync_read("Present_Position", num_retry=0)
        self.bus.sync_write("Goal_Position", dict(action))
        return dict(action)


class FakeBiFollower:
    def __init__(self, left=None, right=None):
        self.left_arm = left or FakeFollower()
        self.right_arm = right or FakeFollower()

    def get_observation(self):
        obs = {}
        obs.update(self.left_arm.get_observation())
        obs.update(self.right_arm.get_observation())
        return obs

    def send_action(self, action):
        sent = {}
        sent.update(self.left_arm.send_action(action))
        sent.update(self.right_arm.send_action(action))
        return sent


FAKE_TYPES = (FakeFollower, FakeBiFollower)


def _install(robot, monkeypatch):
    monkeypatch.setenv("TELEROBOT_D1B_DIAGNOSTICS", "1")
    assert is_enabled()
    diag = FeetechReadDiag.install(robot, follower_types=FAKE_TYPES)
    assert diag is not None
    return diag


def test_first_attempt_success_recorded(monkeypatch):
    follower = FakeFollower()
    diag = _install(follower, monkeypatch)
    obs = follower.get_observation()
    assert obs == {"joint_1": 1.0, "joint_2": 2.0}
    tick = diag.tick_records()
    rec = tick["observation"]
    assert tick["clamp"] is None and tick["write"] is None
    assert rec["role"] == "observation"
    assert rec["final_success"] is True
    assert rec["final_error_type"] is None
    assert len(rec["attempts"]) == 1
    attempt = rec["attempts"][0]
    assert attempt["attempt_index"] == 0
    assert attempt["success"] is True
    assert attempt["timeout_flag"] is False
    assert attempt["partial_flag"] is False
    assert attempt["motors_expected"] == 2
    assert attempt["motors_responded"] == 2
    assert attempt["attempt_duration_ms"] >= 0.0
    assert rec["end_perf_ns"] >= rec["start_perf_ns"]
    assert rec["total_duration_ms"] >= 0.0
    # Buffer clears after readout.
    cleared = diag.tick_records()
    assert cleared == {"observation": None, "clamp": None, "write": None}


def test_one_failure_then_success(monkeypatch):
    bus = FakeBus(script=[(COMM_RX_TIMEOUT, []), (COMM_SUCCESS, [])])
    follower = FakeFollower(bus=bus)
    diag = _install(follower, monkeypatch)
    follower.get_observation(num_retry=1)
    rec = diag.tick_records()["observation"]
    assert rec["final_success"] is True
    assert len(rec["attempts"]) == 2
    first, second = rec["attempts"]
    assert first["success"] is False
    assert first["timeout_flag"] is True
    assert "no status packet" in first["status_result"].lower()
    assert second["success"] is True
    assert second["timeout_flag"] is False
    assert bus.sync_reader.tx_calls == 2
    assert [call["num_retry"] for call in bus.read_calls] == [1]


def test_two_failures_then_success(monkeypatch):
    script = [(COMM_RX_FAIL, []), (COMM_RX_CORRUPT, []), (COMM_SUCCESS, [])]
    bus = FakeBus(script=script)
    follower = FakeFollower(bus=bus)
    diag = _install(follower, monkeypatch)
    follower.get_observation(num_retry=2)
    rec = diag.tick_records()["observation"]
    assert len(rec["attempts"]) == 3
    assert [a["success"] for a in rec["attempts"]] == [False, False, True]
    assert "Incorrect status packet" in rec["attempts"][1]["status_result"]
    assert rec["final_success"] is True
    assert rec["final_error_type"] is None


def test_terminal_failure_records_error_type(monkeypatch):
    bus = FakeBus(script=[(COMM_RX_TIMEOUT, []), (COMM_RX_TIMEOUT, [])])
    follower = FakeFollower(bus=bus)
    diag = _install(follower, monkeypatch)
    try:
        follower.get_observation(num_retry=1)
    except ConnectionError:
        pass
    else:
        raise AssertionError("expected ConnectionError to propagate")
    rec = diag.tick_records()["observation"]
    assert rec["final_success"] is False
    assert rec["final_error_type"] == "ConnectionError"
    assert len(rec["attempts"]) == 2
    assert all(a["timeout_flag"] for a in rec["attempts"])
    assert bus.sync_reader.tx_calls == 2


def test_partial_response_metadata(monkeypatch):
    bus = FakeBus(script=[(COMM_SUCCESS, [2])])
    follower = FakeFollower(bus=bus)
    diag = _install(follower, monkeypatch)
    follower.get_observation()
    attempt = diag.tick_records()["observation"]["attempts"][0]
    assert attempt["success"] is True
    assert attempt["motors_expected"] == 2
    assert attempt["motors_responded"] == 1
    assert attempt["partial_flag"] is True


def test_observation_vs_clamp_vs_write_roles(monkeypatch):
    follower = FakeFollower()
    diag = _install(follower, monkeypatch)
    follower.get_observation()
    follower.send_action({"joint_1": 1.5})
    tick = diag.tick_records()
    assert tick["observation"]["role"] == "observation"
    assert tick["clamp"]["role"] == "clamp"
    assert tick["write"]["role"] == "write"
    assert len(tick["observation"]["attempts"]) == 1
    assert len(tick["clamp"]["attempts"]) == 1
    assert "attempts" not in tick["write"]
    assert tick["write"]["final_success"] is True
    assert tick["write"]["final_error_type"] is None
    assert tick["write"]["end_perf_ns"] >= tick["write"]["start_perf_ns"]
    assert tick["write"]["total_duration_ms"] >= 0.0


def test_bi_follower_variant_merges_per_arm_ops(monkeypatch):
    robot = FakeBiFollower()
    diag = _install(robot, monkeypatch)
    robot.get_observation()
    robot.send_action({"joint_1": 1.0})
    tick = diag.tick_records()
    # Dual-arm ticks merge the two per-arm ops per role (bounded).
    assert tick["observation"]["role"] == "observation"
    assert len(tick["observation"]["attempts"]) == 2
    assert len(tick["clamp"]["attempts"]) == 2
    assert tick["write"]["role"] == "write"
    assert diag.counters["merged_ops"] >= 3


def test_disabled_install_is_production_path(monkeypatch):
    monkeypatch.setenv("TELEROBOT_D1B_DIAGNOSTICS", "0")
    assert not is_enabled()
    follower = FakeFollower()
    assert "sync_read" not in follower.bus.__dict__
    assert "sync_write" not in follower.bus.__dict__
    assert "txRxPacket" not in follower.bus.sync_reader.__dict__
    assert "get_observation" not in follower.__dict__
    assert "send_action" not in follower.__dict__
    assert FeetechReadDiag.install(follower, follower_types=FAKE_TYPES) is None
    assert "sync_read" not in follower.bus.__dict__
    assert "sync_write" not in follower.bus.__dict__
    assert "txRxPacket" not in follower.bus.sync_reader.__dict__
    assert "get_observation" not in follower.__dict__
    assert "send_action" not in follower.__dict__
    assert not hasattr(follower.bus.sync_read, "__d4b_wrapped__")
    assert follower.get_observation() == {"joint_1": 1.0, "joint_2": 2.0}


def test_retry_count_and_call_counts_unchanged(monkeypatch):
    bus = FakeBus(script=[(COMM_SUCCESS, [])])
    follower = FakeFollower(bus=bus)
    diag = _install(follower, monkeypatch)
    follower.get_observation(num_retry=3)
    assert len(bus.read_calls) == 1
    assert bus.read_calls[0]["num_retry"] == 3
    # Success on the first attempt: no extra bus traffic was added.
    assert bus.sync_reader.tx_calls == 1
    assert diag.counters["ops"] == 1
    assert diag.counters["attempts"] == 1


def test_buffers_are_bounded(monkeypatch):
    bus = FakeBus(script=[(COMM_RX_TIMEOUT, [])] * 40)
    follower = FakeFollower(bus=bus)
    diag = _install(follower, monkeypatch)
    try:
        follower.get_observation(num_retry=11)
    except ConnectionError:
        pass
    else:
        raise AssertionError("expected ConnectionError to propagate")
    rec = diag.tick_records()["observation"]
    assert len(rec["attempts"]) == MAX_ATTEMPTS_PER_OP
    assert len(rec["attempts"]) <= 4
    assert diag.counters["truncated_attempts"] > 0
    # Same-role overflow across many ticks never accumulates.
    for _ in range(10):
        bus.sync_reader._script = [(COMM_RX_TIMEOUT, [])] * 40
        try:
            follower.get_observation(num_retry=11)
        except ConnectionError:
            pass
        tick = diag.tick_records()
        assert len(tick["observation"]["attempts"]) <= MAX_ATTEMPTS_PER_OP


def test_d1b_export_stays_valid_with_feetech_reads(tmp_path, monkeypatch):
    from telerobot.outage_telemetry import DiagnosticRing

    follower = FakeFollower()
    diag = _install(follower, monkeypatch)
    follower.get_observation()
    follower.send_action({"joint_1": 1.0})
    ring = DiagnosticRing(maxlen=4)
    ring.append({"kind": "control_tick", "sequence": 7, "feetech_reads": diag.tick_records()})
    path = ring.dump(tmp_path / "d1b.json")
    exported = json.loads(path.read_text(encoding="utf-8"))
    assert exported["schema"] == "teleop_d1b_diagnostics"
    record = exported["records"][0]
    assert record["kind"] == "control_tick"
    reads = record["feetech_reads"]
    assert set(reads) == {"observation", "clamp", "write"}
    assert reads["observation"]["attempts"][0]["motors_responded"] == 2


def test_module_has_no_sleep_extra_calls_or_serial_access():
    source = (PROJECT_ROOT / "src/telerobot/feetech_read_diag.py").read_text(encoding="utf-8")
    assert "sleep" not in source
    assert "sync_read(" not in source
    assert "sync_write(" not in source
    assert "txRxPacket(" not in source
    for token in ("readPort", "writePort", "openPort", "clearPort", "import serial", "from serial"):
        assert token not in source
    assert "serial" not in source
    assert "num_retry" not in source
    # Timing uses only monotonic counters; presence uses in-memory checks.
    assert "perf_counter_ns" in source
    assert "isAvailable" in source


def test_diagnostic_overhead_per_wrap_is_small(monkeypatch, capsys):
    follower = FakeFollower()
    diag = _install(follower, monkeypatch)
    follower.get_observation()
    diag.tick_records()
    iterations = 100000
    started = time.perf_counter()
    for _ in range(iterations):
        follower.get_observation()
    elapsed_s = time.perf_counter() - started
    diag.tick_records()
    per_wrap_us = elapsed_s / iterations * 1e6
    with capsys.disabled():
        print(f"\n[D4B overhead] {iterations} wrapped reads: {per_wrap_us:.3f} us/read")
    assert per_wrap_us < 500.0
    assert os.getenv("TELEROBOT_D1B_DIAGNOSTICS") == "1"


# -- D4C.2 FIX 3: discard_pending lifecycle ---------------------------------
#
# The control loop drains the per-tick buffer only on successful ticks
# (``tick_records`` at the export site). Failed ticks (``continue``),
# limit trips (``break``), ``None`` results (``else``), and shutdown
# (``finally``) must discard pending state via ``discard_pending`` so a
# failed tick's partial record can never merge into the next drained
# tick. These diag-level tests model exactly those call sequences; there
# is no cheap cli/control-loop harness exercising those sites directly.


def test_failure_without_discard_leaks_into_next_tick(monkeypatch):
    """Pin the leak mechanism: an undrained failure merges into next tick."""
    bus = FakeBus(script=[(COMM_RX_TIMEOUT, []), (COMM_RX_TIMEOUT, [])])
    follower = FakeFollower(bus=bus)
    diag = _install(follower, monkeypatch)
    try:
        follower.get_observation(num_retry=1)
    except ConnectionError:
        pass
    else:
        raise AssertionError("expected ConnectionError to propagate")
    merged_before = diag.counters["merged_ops"]
    # No drain and no discard here (the pre-fix behavior).
    bus.sync_reader._script = [(COMM_SUCCESS, [])]
    follower.get_observation()
    rec = diag.tick_records()["observation"]
    assert diag.counters["merged_ops"] == merged_before + 1
    assert len(rec["attempts"]) == 3
    assert rec["final_success"] is False


def test_failure_then_discard_then_success_sees_only_fresh(monkeypatch):
    """Models the cli failure-``continue`` site: discard before retry."""
    bus = FakeBus(script=[(COMM_RX_TIMEOUT, []), (COMM_RX_TIMEOUT, [])])
    follower = FakeFollower(bus=bus)
    diag = _install(follower, monkeypatch)
    try:
        follower.get_observation(num_retry=1)
    except ConnectionError:
        pass
    else:
        raise AssertionError("expected ConnectionError to propagate")
    merged_before = diag.counters["merged_ops"]
    tx_before = bus.sync_reader.tx_calls
    diag.discard_pending()
    # Discard issues no bus I/O and invents no counters.
    assert bus.sync_reader.tx_calls == tx_before
    assert diag.counters["merged_ops"] == merged_before
    bus.sync_reader._script = [(COMM_SUCCESS, [])]
    follower.get_observation()
    rec = diag.tick_records()["observation"]
    assert rec["final_success"] is True
    assert rec["final_error_type"] is None
    assert len(rec["attempts"]) == 1
    assert rec["attempts"][0]["success"] is True
    assert diag.counters["merged_ops"] == merged_before


def test_repeated_failures_with_discard_do_not_accumulate(monkeypatch):
    """failure, failure, success with discards: bounded, no accumulation."""
    bus = FakeBus(script=[(COMM_RX_TIMEOUT, [])] * 4)
    follower = FakeFollower(bus=bus)
    diag = _install(follower, monkeypatch)
    merged_before = diag.counters["merged_ops"]
    for _ in range(2):
        try:
            follower.get_observation(num_retry=1)
        except ConnectionError:
            pass
        else:
            raise AssertionError("expected ConnectionError to propagate")
        diag.discard_pending()
    assert diag.counters["merged_ops"] == merged_before
    bus.sync_reader._script = [(COMM_SUCCESS, [])]
    follower.get_observation()
    rec = diag.tick_records()["observation"]
    assert rec["final_success"] is True
    assert rec["final_error_type"] is None
    assert len(rec["attempts"]) == 1
    assert diag.counters["merged_ops"] == merged_before


def test_failed_clamp_does_not_leak(monkeypatch):
    """Models the trip-``break``/``None``-``else`` sites for the clamp role."""
    bus = FakeBus(script=[(COMM_RX_TIMEOUT, []), (COMM_RX_TIMEOUT, [])])
    follower = FakeFollower(bus=bus)
    diag = _install(follower, monkeypatch)
    try:
        follower.send_action({"joint_1": 1.5})
    except ConnectionError:
        pass
    else:
        raise AssertionError("expected ConnectionError to propagate")
    merged_before = diag.counters["merged_ops"]
    diag.discard_pending()
    bus.sync_reader._script = [(COMM_SUCCESS, [])]
    follower.send_action({"joint_1": 1.5})
    tick = diag.tick_records()
    assert tick["clamp"]["final_success"] is True
    assert tick["clamp"]["final_error_type"] is None
    assert len(tick["clamp"]["attempts"]) == 1
    assert tick["write"]["final_success"] is True
    assert diag.counters["merged_ops"] == merged_before


def test_failed_write_does_not_leak(monkeypatch):
    """A failed write record is dropped by discard, not merged forward."""
    follower = FakeFollower()
    diag = _install(follower, monkeypatch)

    def _boom():
        raise ConnectionError("write transport down")

    follower.bus.sync_writer.txPacket = _boom
    try:
        follower.send_action({"joint_1": 1.5})
    except ConnectionError:
        pass
    else:
        raise AssertionError("expected ConnectionError to propagate")
    assert diag.tick_records()["write"]["final_success"] is False
    # Second failure, then the shutdown-style discard.
    follower.bus.sync_writer.txPacket = _boom
    try:
        follower.send_action({"joint_1": 1.5})
    except ConnectionError:
        pass
    merged_before = diag.counters["merged_ops"]
    diag.discard_pending()
    follower.bus.sync_writer = FakeSyncWriter()
    follower.send_action({"joint_1": 1.5})
    tick = diag.tick_records()
    assert tick["write"]["final_success"] is True
    assert tick["write"]["final_error_type"] is None
    assert diag.counters["merged_ops"] == merged_before


def test_discard_pending_clears_without_bus_io(monkeypatch):
    """Discard clears the tick buffer and in-flight ops; counters kept."""
    follower = FakeFollower()
    diag = _install(follower, monkeypatch)
    follower.get_observation()
    follower.send_action({"joint_1": 1.5})
    counters_before = dict(diag.counters)
    tx_before = follower.bus.sync_reader.tx_calls
    writes_before = len(follower.bus.write_calls)
    diag.discard_pending()
    assert diag.tick_records() == {"observation": None, "clamp": None, "write": None}
    assert diag.counters == counters_before
    assert follower.bus.sync_reader.tx_calls == tx_before
    assert len(follower.bus.write_calls) == writes_before
    # Discarding twice (shutdown-style) is clean.
    diag.discard_pending()
    assert diag.tick_records() == {"observation": None, "clamp": None, "write": None}


def test_shutdown_style_discard_on_fresh_diag_is_clean(monkeypatch):
    follower = FakeFollower()
    diag = _install(follower, monkeypatch)
    diag.discard_pending()
    assert diag.tick_records() == {"observation": None, "clamp": None, "write": None}
    assert diag.counters["merged_ops"] == 0


def test_cli_control_loop_discards_at_all_four_sites():
    """Pin the cli call sites: failure-continue, trip-break, None-else, finally."""
    source = (PROJECT_ROOT / "src/telerobot/cli.py").read_text(encoding="utf-8")
    assert source.count("discard_pending()") == 4
    # The single successful-export drain stays exactly one.
    assert source.count("feetech_read_diag.tick_records()") == 1
    # Every discard is guarded so diagnostics can never disturb control.
    assert source.count("if feetech_read_diag is not None:") >= 4

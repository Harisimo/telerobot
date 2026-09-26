"""D4B diagnostic-only Feetech read-attempt telemetry.

DIAGNOSTIC ONLY: this module never changes control behavior. It installs
runtime wrappers (monkey-patches on live instances only, never on vendor
files) that time the existing bus traffic and inspect results that are
already in memory. No extra bus I/O is issued, the retry count and the
timeouts are untouched, and every wrapper degrades to a plain pass-through
whenever anything unexpected happens.

Vendor seam (verified against the installed lerobot 0.6.1 package; the
layout moved since older notes, so both old and new paths are quoted):

* ``lerobot/motors/motors_bus.py`` (old: ``robots/motors_bus.py``):
  ``SerialMotorsBus.sync_read`` (whole-op entry, line ~1128) delegates to
  ``SerialMotorsBus._sync_read`` (retry loop ``for n_try in range(...)``
  with one extra try per retry, line ~1173). Each loop iteration calls the
  per-attempt function ``GroupSyncRead.txRxPacket`` on
  ``self.sync_reader`` (line ~1185) and checks the result code with
  ``self._is_comm_success`` (line ~459, equality against
  ``self._comm_success`` which the Feetech bus sets to the SDK success
  code). Per-try failures are only emitted at DEBUG log level; a terminal
  failure raises ``ConnectionError``. Values are decoded after the loop
  with ``getData`` per id.
* ``lerobot/motors/motors_bus.py``: ``SerialMotorsBus.sync_write``
  (line ~1221) delegates to ``SerialMotorsBus._sync_write`` (line ~1262),
  whose loop calls the TX-only ``GroupSyncWrite.txPacket`` (no status
  packet is ever awaited for writes).
* ``lerobot/robots/so_follower/so_follower.py`` (old:
  ``robots/so_follower.py``): ``SOFollower.get_observation`` reads
  ``Present_Position`` through the bus whole-op entry (~line 183);
  ``SOFollower.send_action`` reads ``Present_Position`` again for the
  movement clamp (~line 224) and then issues ``Goal_Position`` through the
  bus whole-op write entry (~line 229). Both reads flow through the same
  bus method. ``BiSOFollower.get_observation`` / ``send_action`` only
  fan out to the two arm followers.
* ``scservo_sdk/group_sync_read.py`` (old SDK name ``scservo``):
  ``GroupSyncRead.txRxPacket`` (line ~76) is ``txPacket`` followed by
  ``rxPacket``; ``rxPacket`` (line ~58) walks the in-memory id table and
  returns the first non-success code, so a partial read surfaces as a
  failed result code while the per-id presence stays inspectable via
  ``isAvailable`` (line ~83, pure in-memory length checks, no I/O).
  ``GroupSyncWrite.txPacket`` is transmit-only.
* ``scservo_sdk/protocol_packet_handler.py`` ``getTxRxResult`` (line ~29)
  maps the numeric result to text: the success code maps to a success
  message, the RX-timeout code maps to a "no status packet" message and
  the corrupt code maps to an "incorrect status packet" message. Code
  constants live in ``scservo_sdk/scservo_def.py``.

Per-attempt data obtainable in memory (no extra I/O): the numeric result
code returned by the per-attempt call, its text mapping through the
packet handler, success via the bus predicate, the expected id set from
the reader id table, and per-id presence via ``isAvailable``. NOT
obtainable: raw byte counts (the SDK exposes no per-attempt byte tally),
so there is no byte field anywhere in the records below.
"""

import importlib
import time

#: Hard cap on attempts stored per read op (bounds memory per tick).
MAX_ATTEMPTS_PER_OP = 4
#: Hard cap on attempts stored per merged role slot (covers dual-arm ticks).
MAX_ATTEMPTS_PER_ROLE = 8
#: Upper bound on stored status-text length.
STATUS_MAX_CHARS = 160

_DIAG_ENV_VAR = "TELEROBOT_D1B_DIAGNOSTICS"


def is_enabled():
    """Return True only when the D1B diagnostics gate is set to "1"."""
    try:
        import os

        return os.getenv(_DIAG_ENV_VAR, "0") == "1"
    except Exception:
        return False


def _lazy_follower_types():
    """Best-effort lazy lookup of the follower classes (never at import)."""
    try:
        try:
            so_mod = importlib.import_module("lerobot.robots.so_follower.so_follower")
        except Exception:
            so_mod = importlib.import_module("lerobot.robots.so_follower")
        try:
            bi_mod = importlib.import_module("lerobot.robots.bi_so_follower.bi_so_follower")
        except Exception:
            bi_mod = importlib.import_module("lerobot.robots.bi_so_follower")
        return (getattr(so_mod, "SOFollower", None), getattr(bi_mod, "BiSOFollower", None))
    except Exception:
        return (None, None)


def _copy_attempt(attempt):
    try:
        return dict(attempt)
    except Exception:
        return {}


def _copy_record(record):
    if record is None:
        return None
    try:
        out = dict(record)
    except Exception:
        return None
    if "attempts" in record:
        try:
            out["attempts"] = [_copy_attempt(a) for a in record.get("attempts", [])]
        except Exception:
            out["attempts"] = []
    return out


class FeetechReadDiag:
    """Runtime read/write telemetry installed only under the D1B gate.

    The constructor takes optional follower class objects so tests can
    inject fakes without importing lerobot; when omitted they are looked
    up lazily (best effort) inside installation and duck-typing is used
    as a fallback.
    """

    def __init__(self, follower_types=None):
        self._follower_types = follower_types
        self._obs_depth = 0
        self._send_depth = 0
        self._active = {}
        self._tick = {"observation": None, "clamp": None, "write": None}
        self._counters = {
            "ops": 0,
            "attempts": 0,
            "read_errors": 0,
            "write_errors": 0,
            "truncated_attempts": 0,
            "merged_ops": 0,
            "stray_attempts": 0,
        }
        self._originals = []

    # -- installation ---------------------------------------------------

    @classmethod
    def install(cls, robot, follower_types=None):
        """Attach telemetry to *robot*; return None when the gate is off."""
        if not is_enabled():
            return None
        diag = cls(follower_types=follower_types)
        diag.attach(robot)
        return diag

    def attach(self, robot):
        """Wrap follower and bus entry points on a live robot instance."""
        try:
            arms, _dual = self._discover_arms(robot)
        except Exception:
            return self
        try:
            self._wrap_follower_method(robot, "get_observation", "obs")
        except Exception:
            pass
        try:
            self._wrap_follower_method(robot, "send_action", "send")
        except Exception:
            pass
        for arm in arms or ():
            try:
                if arm is robot:
                    pass
                else:
                    self._wrap_follower_method(arm, "get_observation", "obs")
                    self._wrap_follower_method(arm, "send_action", "send")
            except Exception:
                pass
            try:
                bus = getattr(arm, "bus", None)
            except Exception:
                bus = None
            if bus is None:
                continue
            try:
                self._wrap_bus_read(bus)
            except Exception:
                pass
            try:
                self._wrap_bus_write(bus)
            except Exception:
                pass
            try:
                reader = getattr(bus, "sync_reader", None)
            except Exception:
                reader = None
            if reader is not None:
                try:
                    self._wrap_attempts(bus, reader)
                except Exception:
                    pass
        return self

    def _discover_arms(self, robot):
        so_cls, bi_cls = (None, None)
        try:
            if self._follower_types is not None:
                so_cls, bi_cls = self._follower_types
            else:
                so_cls, bi_cls = _lazy_follower_types()
        except Exception:
            so_cls, bi_cls = (None, None)
        try:
            if bi_cls is not None and isinstance(robot, bi_cls):
                return ([robot.left_arm, robot.right_arm], True)
        except Exception:
            pass
        try:
            if so_cls is not None and isinstance(robot, so_cls):
                return ([robot], False)
        except Exception:
            pass
        try:
            left = getattr(robot, "left_arm", None)
            right = getattr(robot, "right_arm", None)
        except Exception:
            left, right = (None, None)
        if left is not None and right is not None:
            return ([left, right], True)
        return ([robot], False)

    # -- wrappers --------------------------------------------------------

    def _wrap_follower_method(self, obj, name, kind):
        try:
            orig = getattr(obj, name)
        except Exception:
            return False
        try:
            if not callable(orig):
                return False
            if getattr(orig, "__d4b_wrapped__", False):
                return False
        except Exception:
            return False
        diag = self
        if kind == "obs":
            def wrapper(*args, **kwargs):
                diag._obs_depth += 1
                try:
                    return orig(*args, **kwargs)
                finally:
                    diag._obs_depth -= 1
        else:
            def wrapper(*args, **kwargs):
                diag._send_depth += 1
                try:
                    return orig(*args, **kwargs)
                finally:
                    diag._send_depth -= 1
        try:
            wrapper.__d4b_wrapped__ = True
            setattr(obj, name, wrapper)
        except Exception:
            return False
        try:
            self._originals.append((obj, name, orig))
        except Exception:
            pass
        return True

    def _wrap_bus_read(self, bus):
        try:
            orig = getattr(bus, "sync_read")
        except Exception:
            return False
        try:
            if not callable(orig):
                return False
            if getattr(orig, "__d4b_wrapped__", False):
                return False
        except Exception:
            return False
        diag = self

        def wrapper(*args, **kwargs):
            try:
                if diag._obs_depth > 0:
                    role = "observation"
                elif diag._send_depth > 0:
                    role = "clamp"
                else:
                    role = None
            except Exception:
                role = None
            try:
                start = time.perf_counter_ns()
            except Exception:
                start = 0
            try:
                op = diag._begin_read(bus, role, start)
            except Exception:
                op = None
            try:
                result = orig(*args, **kwargs)
            except Exception as exc:
                try:
                    end = time.perf_counter_ns()
                except Exception:
                    end = start
                try:
                    diag._finish_read(bus, op, role, start, end, exc)
                except Exception:
                    pass
                raise
            try:
                end = time.perf_counter_ns()
            except Exception:
                end = start
            try:
                diag._finish_read(bus, op, role, start, end, None)
            except Exception:
                pass
            return result

        try:
            wrapper.__d4b_wrapped__ = True
            setattr(bus, "sync_read", wrapper)
        except Exception:
            return False
        try:
            self._originals.append((bus, "sync_read", orig))
        except Exception:
            pass
        return True

    def _wrap_bus_write(self, bus):
        try:
            orig = getattr(bus, "sync_write")
        except Exception:
            return False
        try:
            if not callable(orig):
                return False
            if getattr(orig, "__d4b_wrapped__", False):
                return False
        except Exception:
            return False
        diag = self

        def wrapper(*args, **kwargs):
            try:
                start = time.perf_counter_ns()
            except Exception:
                start = 0
            try:
                result = orig(*args, **kwargs)
            except Exception as exc:
                try:
                    end = time.perf_counter_ns()
                except Exception:
                    end = start
                try:
                    diag._finish_write(start, end, exc)
                except Exception:
                    pass
                raise
            try:
                end = time.perf_counter_ns()
            except Exception:
                end = start
            try:
                diag._finish_write(start, end, None)
            except Exception:
                pass
            return result

        try:
            wrapper.__d4b_wrapped__ = True
            setattr(bus, "sync_write", wrapper)
        except Exception:
            return False
        try:
            self._originals.append((bus, "sync_write", orig))
        except Exception:
            pass
        return True

    def _wrap_attempts(self, bus, reader):
        try:
            orig = getattr(reader, "txRxPacket")
        except Exception:
            return False
        try:
            if not callable(orig):
                return False
            if getattr(orig, "__d4b_wrapped__", False):
                return False
        except Exception:
            return False
        diag = self

        def wrapper(*args, **kwargs):
            try:
                start = time.perf_counter_ns()
            except Exception:
                start = 0
            try:
                code = orig(*args, **kwargs)
            except Exception as exc:
                try:
                    end = time.perf_counter_ns()
                except Exception:
                    end = start
                try:
                    diag._record_attempt(bus, reader, start, end, None, exc)
                except Exception:
                    pass
                raise
            try:
                end = time.perf_counter_ns()
            except Exception:
                end = start
            try:
                diag._record_attempt(bus, reader, start, end, code, None)
            except Exception:
                pass
            return code

        try:
            wrapper.__d4b_wrapped__ = True
            setattr(reader, "txRxPacket", wrapper)
        except Exception:
            return False
        try:
            self._originals.append((reader, "txRxPacket", orig))
        except Exception:
            pass
        return True

    # -- bookkeeping (never raises) --------------------------------------

    def _begin_read(self, bus, role, start):
        op = {"role": role, "start": start, "attempts": [], "truncated": 0, "total": 0}
        try:
            self._active[id(bus)] = op
        except Exception:
            pass
        return op

    def _record_attempt(self, bus, reader, start, end, code, exc):
        try:
            self._counters["attempts"] += 1
        except Exception:
            pass
        try:
            op = self._active.get(id(bus))
        except Exception:
            op = None
        if op is None:
            try:
                self._counters["stray_attempts"] += 1
            except Exception:
                pass
            return
        try:
            duration_ms = (end - start) / 1000000.0
        except Exception:
            duration_ms = 0.0
        if exc is not None:
            success = False
            status = None
        else:
            try:
                success = bool(bus._is_comm_success(code))
            except Exception:
                try:
                    success = code == 0
                except Exception:
                    success = False
            try:
                handler = getattr(bus, "packet_handler", None)
                status = handler.getTxRxResult(code) if handler is not None else None
            except Exception:
                status = None
            try:
                if isinstance(status, str) and len(status) > STATUS_MAX_CHARS:
                    status = status[:STATUS_MAX_CHARS]
            except Exception:
                pass
        try:
            if success:
                timeout_flag = False
            elif isinstance(status, str) and "no status packet" in status.lower():
                timeout_flag = True
            elif status is None:
                timeout_flag = None
            else:
                timeout_flag = False
        except Exception:
            timeout_flag = None
        expected = None
        responded = None
        try:
            table = getattr(reader, "data_dict", None)
            ids = list(table.keys()) if table is not None else None
        except Exception:
            ids = None
        try:
            addr = getattr(reader, "start_address", None)
            length = getattr(reader, "data_length", None)
        except Exception:
            addr, length = (None, None)
        if ids is not None and addr is not None and length is not None:
            try:
                expected = len(ids)
            except Exception:
                expected = None
            try:
                hits = 0
                for motor_id in ids:
                    try:
                        if reader.isAvailable(motor_id, addr, length):
                            hits += 1
                    except Exception:
                        continue
                responded = hits
            except Exception:
                responded = None
        try:
            if expected is not None and responded is not None:
                partial = responded < expected
            else:
                partial = None
        except Exception:
            partial = None
        try:
            index = int(op.get("total", 0))
        except Exception:
            index = 0
        attempt = {
            "attempt_index": index,
            "attempt_duration_ms": duration_ms,
            "success": success,
            "timeout_flag": timeout_flag,
            "partial_flag": partial,
            "status_result": status,
            "motors_expected": expected,
            "motors_responded": responded,
        }
        try:
            op["total"] = index + 1
            if len(op["attempts"]) < MAX_ATTEMPTS_PER_OP:
                op["attempts"].append(attempt)
            else:
                op["truncated"] = int(op.get("truncated", 0)) + 1
                self._counters["truncated_attempts"] += 1
        except Exception:
            pass

    def _finish_read(self, bus, op, role, start, end, exc):
        try:
            self._counters["ops"] += 1
            if exc is not None:
                self._counters["read_errors"] += 1
        except Exception:
            pass
        if op is None:
            return
        try:
            current = self._active.get(id(bus))
            if current is op:
                del self._active[id(bus)]
        except Exception:
            pass
        try:
            duration_ms = (end - start) / 1000000.0
        except Exception:
            duration_ms = 0.0
        try:
            error_type = type(exc).__name__ if exc is not None else None
        except Exception:
            error_type = "Error"
        record = {
            "role": role,
            "start_perf_ns": start,
            "end_perf_ns": end,
            "total_duration_ms": duration_ms,
            "final_success": exc is None,
            "final_error_type": error_type,
            "attempts": [dict(a) for a in op.get("attempts", [])],
        }
        if role in ("observation", "clamp"):
            try:
                self._store_role(role, record)
            except Exception:
                pass

    def _finish_write(self, start, end, exc):
        try:
            self._counters["ops"] += 1
            if exc is not None:
                self._counters["write_errors"] += 1
        except Exception:
            pass
        try:
            duration_ms = (end - start) / 1000000.0
        except Exception:
            duration_ms = 0.0
        try:
            error_type = type(exc).__name__ if exc is not None else None
        except Exception:
            error_type = "Error"
        record = {
            "role": "write",
            "start_perf_ns": start,
            "end_perf_ns": end,
            "total_duration_ms": duration_ms,
            "final_success": exc is None,
            "final_error_type": error_type,
        }
        try:
            self._store_role("write", record)
        except Exception:
            pass

    def _store_role(self, role, record):
        try:
            current = self._tick.get(role)
        except Exception:
            return
        if current is None:
            try:
                self._tick[role] = record
            except Exception:
                pass
            return
        try:
            self._counters["merged_ops"] += 1
        except Exception:
            pass
        try:
            merged = list(current.get("attempts", []))
            for attempt in record.get("attempts", []):
                if len(merged) < MAX_ATTEMPTS_PER_ROLE:
                    merged.append(dict(attempt))
                else:
                    try:
                        self._counters["truncated_attempts"] += 1
                    except Exception:
                        pass
            current["attempts"] = merged
        except Exception:
            pass
        try:
            current["start_perf_ns"] = min(current["start_perf_ns"], record["start_perf_ns"])
            current["end_perf_ns"] = max(current["end_perf_ns"], record["end_perf_ns"])
            current["total_duration_ms"] = float(current["total_duration_ms"]) + float(
                record["total_duration_ms"]
            )
            current["final_success"] = bool(current["final_success"]) and bool(
                record["final_success"]
            )
            if current.get("final_error_type") is None:
                current["final_error_type"] = record.get("final_error_type")
        except Exception:
            pass

    # -- readout ----------------------------------------------------------

    def discard_pending(self):
        """Clear pending in-flight state without bus I/O (never raises).

        Drops the per-tick buffer (``_tick``) and any in-flight whole-op
        entries (``_active``) so a failed tick cannot leak partial attempts
        into the next drained tick. Aggregate ``_counters`` are untouched.
        """
        try:
            self._tick = {"observation": None, "clamp": None, "write": None}
        except Exception:
            pass
        try:
            self._active = {}
        except Exception:
            pass

    def tick_records(self):
        """Return the current tick payload and clear the per-tick buffer."""
        try:
            payload = {
                "observation": _copy_record(self._tick.get("observation")),
                "clamp": _copy_record(self._tick.get("clamp")),
                "write": _copy_record(self._tick.get("write")),
            }
        except Exception:
            payload = {"observation": None, "clamp": None, "write": None}
        try:
            self._tick = {"observation": None, "clamp": None, "write": None}
        except Exception:
            pass
        return payload

    @property
    def counters(self):
        """Aggregate counters for overhead measurement (bounded ints)."""
        try:
            return dict(self._counters)
        except Exception:
            return {}

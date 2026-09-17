"""No-hardware guard: real hardware access fails loudly inside the harness.

Patches ``serial.Serial`` / ``serial.serial_for_url`` (when present),
``serial.tools.list_ports.comports`` enumeration, and the real SO-101 robot
constructors / connect paths so any attempt to touch hardware raises
:class:`NoHardwareError` naming the offending call.  Hardwareless mode also
aborts loudly when a real robot port is supplied via config or environment
(see :func:`reject_real_robot_port` / :func:`ensure_no_real_robot_port`),
so the test path can never silently drop back to production hardware.
Every harness entry point wraps itself in :func:`guard`.  Constructing the
fake robot sink must be sufficient for the controllers -- nothing in the
harness opens a port.
"""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager


class NoHardwareError(RuntimeError):
    """Raised when harness code paths attempt to touch real hardware."""


_GUARD_ACTIVE = False

_PATCHED = []

#: Environment variables treated as real-robot-port pointers.  Any non-empty
#: value aborts hardwareless mode loudly on :func:`guard` entry (and via
#: :func:`ensure_no_real_robot_port`).
ROBOT_PORT_ENV_VARS = (
    "TELEROBOT_ROBOT_PORT",
    "TELEROBOT_RIGHT_PORT",
    "TELEROBOT_LEFT_PORT",
    "TELEROBOT_LEADER_PORT",
    "TELEROBOT_FOLLOWER_PORT",
    "ROBOT_PORT",
    "SO101_PORT",
    "LEADER_PORT",
    "FOLLOWER_PORT",
)


def _raise_serial(*args, **kwargs):
    raise NoHardwareError(
        "serial.Serial is blocked by the teleop no-hardware guard "
        "(hardwareless harness: use FakeRobotActionSink)"
    )


def _raise_serial_for_url(*args, **kwargs):
    raise NoHardwareError(
        "serial.serial_for_url is blocked by the teleop no-hardware guard "
        "(hardwareless harness: use FakeRobotActionSink)"
    )


def _raise_comports(*args, **kwargs):
    raise NoHardwareError(
        "serial.tools.list_ports.comports is blocked by the teleop "
        "no-hardware guard (hardwareless harness must not enumerate ports)"
    )


def _make_blocked_init(class_path):
    def _blocked_init(self, *args, **kwargs):
        raise NoHardwareError(
            f"{class_path}.__init__ is blocked by the teleop no-hardware "
            "guard (hardwareless harness: use FakeRobotActionSink)"
        )

    return _blocked_init


def _make_blocked_connect(class_path):
    def _blocked_connect(self, *args, **kwargs):
        raise NoHardwareError(
            f"{class_path}.connect is blocked by the teleop no-hardware guard"
        )

    return _blocked_connect


def _candidate_robot_classes():
    """Yield (import_path, attr) pairs for real SO-101 robot classes."""
    return [
        ("lerobot.robots.so_follower", "SOFollower"),
        ("lerobot.robots.bi_so_follower", "BiSOFollower"),
        ("lerobot.robots.so_follower_so101", "SOFollower"),
    ]


def reject_real_robot_port(port, *, source="config"):
    """Abort loudly when a real robot port is supplied to a harness path.

    The hardwareless harness never opens a device port; ANY non-empty port
    value (``/dev/tty*``, ``COM*``, USB descriptions, ...) is rejected with
    a :class:`NoHardwareError` naming the source.  Call this wherever a
    config value could otherwise drop the test path back to production
    hardware.
    """
    if port is None:
        return
    text = str(port).strip()
    if not text:
        return
    raise NoHardwareError(
        f"real robot port {text!r} supplied via {source} is blocked by the "
        "teleop no-hardware guard (hardwareless harness: use "
        "FakeRobotActionSink)"
    )


def ensure_no_real_robot_port(*, _environ=None):
    """Abort loudly when the environment points at a real robot port.

    Scans :data:`ROBOT_PORT_ENV_VARS`; any non-empty value raises
    :class:`NoHardwareError` naming the variable.
    """
    env = os.environ if _environ is None else _environ
    for name in ROBOT_PORT_ENV_VARS:
        try:
            value = env.get(name)
        except Exception:
            continue
        if value is None or not str(value).strip():
            continue
        raise NoHardwareError(
            f"real robot port {str(value).strip()!r} supplied via env:{name} "
            "is blocked by the teleop no-hardware guard (hardwareless "
            "harness: use FakeRobotActionSink)"
        )


def _patch_attr(obj, name, replacement):
    """Replace ``obj.name`` with ``replacement``; return undo info or None."""
    try:
        original = getattr(obj, name, None)
    except Exception:
        return None
    if original is None or original is replacement:
        return None
    try:
        setattr(obj, name, replacement)
    except Exception:
        return None
    return (obj, name, original)


def _apply_patches():
    """Install blocking patches.  Returns a list of (obj, name, original)."""
    undos = []

    # serial.Serial / serial.serial_for_url (pyserial).  Patch the attribute
    # on the real module when importable; also patch any already-imported
    # alias modules.
    try:
        import serial as _serial  # type: ignore

        for _name, _raiser in (("Serial", _raise_serial),
                               ("serial_for_url", _raise_serial_for_url)):
            if hasattr(_serial, _name):
                undos.append((_serial, _name, getattr(_serial, _name)))
                setattr(_serial, _name, _raiser)
    except Exception:
        pass
    # serial.tools.list_ports.comports enumeration.
    try:
        import serial.tools.list_ports as _list_ports  # type: ignore

        if hasattr(_list_ports, "comports"):
            undos.append((_list_ports, "comports", _list_ports.comports))
            _list_ports.comports = _raise_comports
    except Exception:
        pass
    _serial_targets = (
        ("Serial", _raise_serial),
        ("serial_for_url", _raise_serial_for_url),
        ("comports", _raise_comports),
    )
    for module_name, module in list(sys.modules.items()):
        if module is None:
            continue
        try:
            is_serial_module = module_name == "serial" or module_name.startswith("serial.")
        except Exception:
            continue
        if not is_serial_module:
            continue
        for _name, _raiser in _serial_targets:
            if not hasattr(module, _name):
                continue
            current = getattr(module, _name)
            if current is _raiser or any(o is module and n == _name for o, n, _ in undos):
                continue
            undos.append((module, _name, current))
            try:
                setattr(module, _name, _raiser)
            except Exception:
                undos.pop()

    # Real SO-101 robot constructors / connect paths.  Import attempts are
    # best-effort: the guard must work whether or not lerobot is installed.
    for import_path, attr in _candidate_robot_classes():
        try:
            module = __import__(import_path, fromlist=[attr])
            cls = getattr(module, attr, None)
        except Exception:
            continue
        if cls is None:
            continue
        class_path = f"{import_path}.{attr}"
        try:
            undos.append((cls, "__init__", cls.__init__))
            cls.__init__ = _make_blocked_init(class_path)
        except Exception:
            pass
        try:
            connect = getattr(cls, "connect", None)
            if connect is not None and not getattr(connect, "_no_hardware_block", False):
                undos.append((cls, "connect", connect))
                blocked = _make_blocked_connect(class_path)
                blocked._no_hardware_block = True  # type: ignore[attr-defined]
                cls.connect = blocked
        except Exception:
            pass

    # Generic sweep: any already-imported class literally named SOFollower /
    # BiSOFollower gets its connect path blocked (covers vendored copies).
    for module in list(sys.modules.values()):
        if module is None:
            continue
        for attr in ("SOFollower", "BiSOFollower"):
            try:
                cls = getattr(module, attr, None)
            except Exception:
                continue
            if not isinstance(cls, type):
                continue
            if any(o is cls for o, _, _ in undos):
                continue
            try:
                undos.append((cls, "__init__", cls.__init__))
                cls.__init__ = _make_blocked_init(f"{getattr(module, '__name__', 'unknown')}.{attr}")
            except Exception:
                pass
    return undos


def _revert_patches(undos):
    for obj, name, original in reversed(undos):
        try:
            setattr(obj, name, original)
        except Exception:
            pass


@contextmanager
def guard():
    """Block real hardware access for the duration of the context.

    Fails closed on entry: when the environment (or a supplied config port)
    points at a real robot device, hardwareless mode aborts loudly with
    :class:`NoHardwareError` instead of running against production hardware.
    Nesting is safe (the guard stays active until the outermost exit).
    """
    ensure_no_real_robot_port()
    global _GUARD_ACTIVE
    undos = _apply_patches()
    prev = _GUARD_ACTIVE
    _GUARD_ACTIVE = True
    try:
        yield
    finally:
        _GUARD_ACTIVE = False if not prev else True
        _revert_patches(undos)


def assert_no_hardware_active():
    """Assert the no-hardware guard is currently engaged."""
    if not _GUARD_ACTIVE:
        raise AssertionError("teleop no-hardware guard is not active")


def _expect_no_hardware(label, func, results):
    """Run ``func``; require a :class:`NoHardwareError` naming the call."""
    try:
        func()
    except NoHardwareError as exc:
        results[label] = f"blocked: {exc}"
        return
    except Exception as exc:  # noqa: BLE001 - self-test must name the wrong error
        raise AssertionError(
            f"{label} raised {type(exc).__name__}, not NoHardwareError"
        ) from exc
    raise AssertionError(f"{label} did not raise under the guard")


def self_test():
    """Prove the guard trips on every real-hardware path it blocks.

    Probes ``serial.Serial`` / ``serial.serial_for_url`` construction,
    ``serial.tools.list_ports.comports`` enumeration, real ``SOFollower`` /
    ``BiSOFollower`` construction AND ``connect()``, supplied real robot
    ports (config value + env pointer), and the fail-closed
    :func:`assert_no_hardware_active` outside the guard.

    Returns a dict of probe results (each ``blocked: ...`` message names the
    offending call).  Raises AssertionError if any probe fails to trip (or
    fails for the wrong reason).
    """
    # Fail-closed outside the guard: touching this without guard() active
    # must abort instead of running unguarded.  When self_test() itself runs
    # nested inside an active guard (e.g. the b7_no_hardware_selftest
    # scenario under guarded_stack()), there is no "outside" to probe --
    # record that and let the standalone fast-suite test cover fail-closed.
    results = {}
    if _GUARD_ACTIVE:
        results["guard_outside"] = (
            "nested (ok: already inside an active guard; "
            "fail-closed is covered by the standalone probe)"
        )
    else:
        try:
            assert_no_hardware_active()
        except AssertionError as exc:
            results["guard_outside"] = f"fail-closed: {exc}"
        else:
            raise AssertionError(
                "assert_no_hardware_active() did not fail outside guard()")
    with guard():
        assert_no_hardware_active()
        # serial.Serial must raise NoHardwareError (or be absent entirely).
        try:
            import serial as _serial  # type: ignore
        except Exception:
            results["serial.Serial"] = "absent (ok: no serial package)"
            results["serial.serial_for_url"] = "absent (ok: no serial package)"
        else:
            _dev = "COM9" if sys.platform.startswith("win") else "/dev/ttyUSB9"
            _expect_no_hardware(
                "serial.Serial", lambda: _serial.Serial(_dev), results)
            if hasattr(_serial, "serial_for_url"):
                _expect_no_hardware(
                    "serial.serial_for_url",
                    lambda: _serial.serial_for_url("loop://", baudrate=9600),
                    results)
            else:
                results["serial.serial_for_url"] = "absent (ok: no serial_for_url attr)"
        # comports enumeration must raise NoHardwareError (or be absent).
        try:
            import serial.tools.list_ports as _list_ports  # type: ignore
        except Exception:
            results["serial.tools.list_ports.comports"] = "absent (ok)"
        else:
            if hasattr(_list_ports, "comports"):
                _expect_no_hardware(
                    "serial.tools.list_ports.comports",
                    lambda: _list_ports.comports(), results)
            else:
                results["serial.tools.list_ports.comports"] = "absent (ok)"
        # SO-Follower constructors AND connect() must raise NoHardwareError
        # when importable.  connect() is probed on an uninitialized instance
        # (via __new__) because __init__ itself is blocked.
        probed = False
        for import_path, attr in _candidate_robot_classes():
            try:
                module = __import__(import_path, fromlist=[attr])
                cls = getattr(module, attr, None)
            except Exception:
                continue
            if cls is None or not isinstance(cls, type):
                continue
            probed = True
            _expect_no_hardware(
                f"{import_path}.{attr}.__init__", lambda _c=cls: _c(), results)

            def _connect(_c=cls):
                _c.connect(cls.__new__(_c))

            _expect_no_hardware(
                f"{import_path}.{attr}.connect", _connect, results)
        if not probed:
            results["so_follower"] = "absent (ok: lerobot not importable here)"
        # A supplied real robot port (config value) must abort loudly.
        _expect_no_hardware(
            "config robot port",
            lambda: reject_real_robot_port(
                "COM3" if sys.platform.startswith("win") else "/dev/ttyACM0",
                source="self-test config"),
            results)
        # An env pointer at a device must abort loudly.
        _expect_no_hardware(
            "env robot port",
            lambda: ensure_no_real_robot_port(
                _environ={"TELEROBOT_ROBOT_PORT": "/dev/ttyUSB0"}),
            results)
        # guard() entry itself must abort when the env points at a device.
        try:
            _saved = os.environ.get("TELEROBOT_ROBOT_PORT")
            os.environ["TELEROBOT_ROBOT_PORT"] = "/dev/ttyUSB0"
            try:
                with guard():
                    pass
            finally:
                if _saved is None:
                    os.environ.pop("TELEROBOT_ROBOT_PORT", None)
                else:
                    os.environ["TELEROBOT_ROBOT_PORT"] = _saved
        except NoHardwareError as exc:
            results["guard_entry_env"] = f"blocked: {exc}"
        else:
            raise AssertionError("guard() entry did not abort on env robot port")
    return results

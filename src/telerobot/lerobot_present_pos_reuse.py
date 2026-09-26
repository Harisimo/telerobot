"""D4C: safe same-tick Present_Position reuse for the joint movement clamp.

Background: ``SOFollower.send_action`` performs a redundant second
``bus.sync_read("Present_Position")`` on every clamped tick even though the
teleop cycle already read the same positions via ``get_observation`` a
fraction of a millisecond earlier. This module eliminates that redundant
read by letting the caller hand the already-read positions back in.

DESIGN DECISION (why a tracked runtime extension, not a site-packages patch):
the repository has no patch convention and ``.agents/AGENTS.md`` forbids
editing the installed LeRobot package. A site-packages edit would be
invisible to version control, unreviewable, and wiped by the next
``pip install``. Instead this module extends the *live follower instances*
at runtime (created by :func:`telerobot.config.load_robot`): the instance
``send_action`` gains an optional ``present_pos`` argument while the plain
``send_action(action)`` path keeps working exactly as before. On the reuse
path the ORIGINAL bound vendor ``send_action`` is invoked with
``bus.sync_read`` temporarily injected so ``"Present_Position"`` returns the
supplied same-tick positions; every other register delegates to the live
bus method. The vendor clamp body therefore runs VERBATIM (same
``ensure_safe_goal_position``, same ``sync_write("Goal_Position")``, same
return value, same warnings) with zero extra bus I/O. A fail-closed
:func:`health_check` pins the exact vendor source shape this was verified
against (lerobot 0.6.1); any drift raises ``RuntimeError`` and nothing is
installed, so the clamp can never be silently bypassed.

No cache is kept anywhere: no module/global/instance position storage. The
supplied dict is consumed per call (copied once for the injection). No
sleeps, no extra bus I/O, no retry/timeout/baud/servo changes.
"""

from __future__ import annotations

import inspect
import math

#: Maximum age of the same-cycle observation for reuse to be allowed.
PRESENT_POS_REUSE_MAX_AGE_MS = 1.5

#: Exact vendor version this extension was verified against.
EXPECTED_LEROBOT_VERSION = "0.6.1"

#: Result flag values stored on wrapped instances after each send.
REUSE_RESULT_REUSED = "reused"
REUSE_RESULT_FALLBACK_NONE = "fallback_none"
REUSE_RESULT_FALLBACK_INVALID = "fallback_invalid"
REUSE_RESULT_UNSUPPORTED = "unsupported"


def _is_finite_number(value) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _lazy_vendor_symbols():
    """Import vendor symbols lazily (keeps this module import-cycle free)."""
    try:
        so_mod = __import__(
            "lerobot.robots.so_follower.so_follower", fromlist=["SOFollower"]
        )
    except Exception:
        so_mod = __import__("lerobot.robots.so_follower", fromlist=["SOFollower"])
    try:
        bi_mod = __import__(
            "lerobot.robots.bi_so_follower.bi_so_follower",
            fromlist=["BiSOFollower"],
        )
    except Exception:
        bi_mod = __import__(
            "lerobot.robots.bi_so_follower", fromlist=["BiSOFollower"]
        )
    utils_mod = __import__("lerobot.robots.utils", fromlist=["ensure_safe_goal_position"])
    return (
        getattr(so_mod, "SOFollower", None),
        getattr(bi_mod, "BiSOFollower", None),
        getattr(utils_mod, "ensure_safe_goal_position", None),
    )


def health_check() -> bool:
    """Fail-closed vendor-shape check. Raises RuntimeError on any drift."""
    import importlib.metadata as metadata

    try:
        version = metadata.version("lerobot")
    except Exception as exc:
        raise RuntimeError(
            "D4C health check failed: expected installed lerobot version "
            f"{EXPECTED_LEROBOT_VERSION!r}, but the version lookup failed ({exc})."
        ) from exc
    if version != EXPECTED_LEROBOT_VERSION:
        raise RuntimeError(
            "D4C health check failed: expected lerobot version "
            f"{EXPECTED_LEROBOT_VERSION!r}, found {version!r}. Refusing to "
            "install Present_Position reuse (vendor clamp body may differ)."
        )

    SOFollower, BiSOFollower, ensure_safe_goal_position = _lazy_vendor_symbols()
    if SOFollower is None or BiSOFollower is None or ensure_safe_goal_position is None:
        raise RuntimeError(
            "D4C health check failed: expected importable SOFollower, "
            "BiSOFollower and ensure_safe_goal_position from lerobot 0.6.1."
        )
    try:
        params = inspect.signature(ensure_safe_goal_position).parameters
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "D4C health check failed: expected ensure_safe_goal_position to "
            f"expose a 2-parameter signature, introspection failed ({exc})."
        ) from exc
    if len(params) != 2:
        raise RuntimeError(
            "D4C health check failed: expected ensure_safe_goal_position to "
            f"take exactly 2 parameters (goal_present_pos, max_relative_target), "
            f"found {len(params)}."
        )
    try:
        single_source = inspect.getsource(SOFollower.send_action)
    except (OSError, TypeError) as exc:
        raise RuntimeError(
            "D4C health check failed: expected readable SOFollower.send_action "
            f"source ({exc})."
        ) from exc
    if 'sync_read("Present_Position"' not in single_source:
        raise RuntimeError(
            "D4C health check failed: expected SOFollower.send_action to "
            'contain sync_read("Present_Position" (vendor clamp read).'
        )
    if "ensure_safe_goal_position(" not in single_source:
        raise RuntimeError(
            "D4C health check failed: expected SOFollower.send_action to "
            "contain ensure_safe_goal_position( (vendor clamp body)."
        )
    try:
        bi_source = inspect.getsource(BiSOFollower.send_action)
    except (OSError, TypeError) as exc:
        raise RuntimeError(
            "D4C health check failed: expected readable BiSOFollower.send_action "
            f"source ({exc})."
        ) from exc
    if ".left_arm.send_action(" not in bi_source:
        raise RuntimeError(
            "D4C health check failed: expected BiSOFollower.send_action to "
            "contain .left_arm.send_action( (vendor fan-out)."
        )
    if ".right_arm.send_action(" not in bi_source:
        raise RuntimeError(
            "D4C health check failed: expected BiSOFollower.send_action to "
            "contain .right_arm.send_action( (vendor fan-out)."
        )
    return True


def extract_present_pos(obs, prefix=None, required=None):
    """Extract bare-motor positions from an observation dict.

    Args:
        obs: observation mapping such as ``{"shoulder_pan.pos": 1.0}`` (or
            ``{"left_shoulder_pan.pos": ...}`` with ``prefix="left_"``).
        prefix: optional side prefix to strip (``"left_"`` / ``"right_"``).
        required: optional iterable of bare motor names. When given, return
            ``None`` unless every required motor is present with a finite
            numeric value.

    Returns:
        ``dict[str, float]`` of bare motor name to position, or ``None``
        when nothing usable (or any required motor missing/non-finite).
        Only finite numbers are kept; camera keys and anything else is
        ignored. Values are passed through uncoerced.
    """
    if not isinstance(obs, dict):
        return None
    found: dict = {}
    for key, value in obs.items():
        if not isinstance(key, str):
            continue
        name = key
        if prefix:
            if not name.startswith(prefix):
                continue
            name = name[len(prefix):]
        if not name.endswith(".pos"):
            continue
        if not _is_finite_number(value):
            continue
        found[name[: -len(".pos")]] = value
    if required is not None:
        try:
            needed = list(required)
        except TypeError:
            return None
        for name in needed:
            if name not in found:
                return None
        return {name: found[name] for name in needed}
    if not found:
        return None
    return found


def _bare_goal_motors(action):
    """Bare motor names the vendor clamp body derives from an action."""
    return {
        key.removesuffix(".pos")
        for key in action
        if isinstance(key, str) and key.endswith(".pos")
    }


def _valid_present_pos(present_pos, action) -> bool:
    """Per-call validation: dict, exact key match, all finite numbers."""
    if not isinstance(present_pos, dict):
        return False
    try:
        bare = _bare_goal_motors(action)
    except Exception:
        return False
    if not bare:
        return False
    try:
        if set(present_pos.keys()) != bare:
            return False
    except Exception:
        return False
    for value in present_pos.values():
        if not _is_finite_number(value):
            return False
    return True


def _wrap_single_arm(arm) -> bool:
    """Extend one live follower instance with ``send_action(action, present_pos=None)``."""
    if getattr(arm, "_d4c_present_pos_supported", False):
        return True
    try:
        orig = arm.send_action
    except Exception:
        return False
    if not callable(orig):
        return False
    if getattr(orig, "__d4c_wrapped__", False):
        arm._d4c_present_pos_supported = True
        return True

    def send_action(action, present_pos=None):
        try:
            clamp = arm.config.max_relative_target
        except Exception:
            clamp = None
        if present_pos is None:
            arm._d4c_last_reuse_result = REUSE_RESULT_FALLBACK_NONE
            return orig(action)
        if clamp is None:
            arm._d4c_last_reuse_result = REUSE_RESULT_UNSUPPORTED
            return orig(action)
        if not _valid_present_pos(present_pos, action):
            arm._d4c_last_reuse_result = REUSE_RESULT_FALLBACK_INVALID
            return orig(action)
        try:
            bus = arm.bus
        except Exception:
            arm._d4c_last_reuse_result = REUSE_RESULT_FALLBACK_INVALID
            return orig(action)
        try:
            saved_sync_read = bus.sync_read
        except Exception:
            arm._d4c_last_reuse_result = REUSE_RESULT_FALLBACK_INVALID
            return orig(action)
        supplied = dict(present_pos)

        def _injected_sync_read(register, *args, **kwargs):
            if register == "Present_Position":
                return dict(supplied)
            return saved_sync_read(register, *args, **kwargs)

        bus.sync_read = _injected_sync_read
        try:
            result = orig(action)
        finally:
            bus.sync_read = saved_sync_read
        arm._d4c_last_reuse_result = REUSE_RESULT_REUSED
        return result

    send_action.__d4c_wrapped__ = True
    arm.send_action = send_action
    arm._d4c_present_pos_supported = True
    arm._d4c_last_reuse_result = REUSE_RESULT_FALLBACK_NONE
    return True


def _wrap_bi_robot(robot) -> bool:
    """Extend one live dual-arm instance with per-side ``present_pos``."""
    if getattr(robot, "_d4c_present_pos_supported", False):
        return True
    try:
        orig = robot.send_action
    except Exception:
        return False
    if not callable(orig):
        return False
    if getattr(orig, "__d4c_wrapped__", False):
        robot._d4c_present_pos_supported = True
        return True
    try:
        left_arm = robot.left_arm
        right_arm = robot.right_arm
    except Exception:
        return False

    def send_action(action, present_pos=None):
        if not robot.is_connected:
            try:
                from lerobot.utils.errors import DeviceNotConnectedError
            except Exception:
                raise ConnectionError(
                    f"{robot.__class__.__name__} is not connected. Run `.connect()` first."
                )
            raise DeviceNotConnectedError(
                f"{robot.__class__.__name__} is not connected. Run `.connect()` first."
            )
        if present_pos is None:
            robot._d4c_last_reuse_result = REUSE_RESULT_FALLBACK_NONE
            return orig(action)
        if not isinstance(present_pos, dict):
            robot._d4c_last_reuse_result = REUSE_RESULT_FALLBACK_INVALID
            return orig(action)
        try:
            left_action = {
                key.removeprefix("left_"): value
                for key, value in action.items()
                if isinstance(key, str) and key.startswith("left_")
            }
            right_action = {
                key.removeprefix("right_"): value
                for key, value in action.items()
                if isinstance(key, str) and key.startswith("right_")
            }
        except Exception:
            robot._d4c_last_reuse_result = REUSE_RESULT_FALLBACK_INVALID
            return orig(action)
        left_pp = present_pos.get("left")
        right_pp = present_pos.get("right")
        if getattr(left_arm, "_d4c_present_pos_supported", False):
            sent_left = left_arm.send_action(left_action, present_pos=left_pp)
        else:
            left_arm._d4c_last_reuse_result = REUSE_RESULT_UNSUPPORTED
            sent_left = left_arm.send_action(left_action)
        if getattr(right_arm, "_d4c_present_pos_supported", False):
            sent_right = right_arm.send_action(right_action, present_pos=right_pp)
        else:
            right_arm._d4c_last_reuse_result = REUSE_RESULT_UNSUPPORTED
            sent_right = right_arm.send_action(right_action)
        prefixed_left = {f"left_{key}": value for key, value in sent_left.items()}
        prefixed_right = {f"right_{key}": value for key, value in sent_right.items()}
        robot._d4c_last_reuse_result = REUSE_RESULT_REUSED
        return {**prefixed_left, **prefixed_right}

    send_action.__d4c_wrapped__ = True
    robot.send_action = send_action
    robot._d4c_present_pos_supported = True
    robot._d4c_last_reuse_result = REUSE_RESULT_FALLBACK_NONE
    return True


def install_present_pos_reuse(robot) -> bool:
    """Install the reuse extension on live follower instance(s).

    Runs :func:`health_check` first (fail-closed: ``RuntimeError`` and
    nothing installed on any vendor drift). Idempotent. Returns ``True``
    only when every applicable instance was extended.
    """
    health_check()
    try:
        left_arm = getattr(robot, "left_arm", None)
        right_arm = getattr(robot, "right_arm", None)
    except Exception:
        left_arm, right_arm = None, None
    if left_arm is not None and right_arm is not None:
        left_ok = _wrap_single_arm(left_arm)
        right_ok = _wrap_single_arm(right_arm)
        bi_ok = _wrap_bi_robot(robot)
        return bool(left_ok and right_ok and bi_ok)
    return bool(_wrap_single_arm(robot))

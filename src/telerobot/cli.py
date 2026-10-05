import argparse
import asyncio
import json
import math
import sys
import builtins
import logging
import os
import time
import threading
import uuid
import yaml

import cv2
import numpy as np
from datetime import datetime, timezone
from pathlib import Path

from lerobot.utils.robot_utils import precise_sleep
from lerobot.utils.visualization_utils import init_rerun, log_rerun_data

from telerobot.config import (
    gripper_speed_scale_for_mode,
    load_robot,
    normalize_gripper_speed_mode,
    normalize_natural_wrist_arc,
    normalize_wrist_roll_speed_mode,
    wrist_roll_speed_scale_for_mode,
)
from telerobot.control_bindings import (
    CONTROL_INPUT_IDS,
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from telerobot.controller import build_controller
from telerobot.controller.vr_processor import sanitize_stale_controller_observation
from telerobot.dataset import (
    setup_dataset,
    end_active_episode,
    discard_active_episode,
    record_step,
    finalize_dataset,
)
from telerobot.logger import (
    TIMING_INTERVAL,
    LoopTimingWindow,
    format_teleop_summary,
    get_logger,
    log_message,
    maybe_log_loop_timing,
    teleop_metrics_have_samples,
)
from telerobot.server import setup_webxr_server, setup_websocket_server
from telerobot.quest_motion_capture import (
    QuestMotionCapture,
    action_clamp_summary,
    capture_context,
    joint_clamp_delta,
    robot_state_observation,
)
from telerobot.quest_motion_capture import replay_capture
from telerobot.outage_telemetry import (
    DiagnosticRing,
    FrameTelemetryRing,
    build_frame_snapshot,
    try_write_outage_dump_once,
)
from telerobot.camera_runtime import (
    LatestUrlCameraReader,
    camera_source_from_obj,
    format_recording_camera_cadence,
    is_url_camera_source,
    make_mock_camera_frame,
    read_recording_camera_batch,
    recording_camera_sampled_rates,
    update_camera_fps_estimate,
    update_recording_camera_cadence,
)


# A fresh visual-content rate around the ~16.7 FPS auto-exposure floor (dim
# scene => long exposure => fewer new frames; the driver pads deliveries back
# to the negotiated rate with duplicates) is transparency-only information:
# recording cadence is unchanged.  Warn once per camera at startup when the
# fresh rate falls below this absolute FPS threshold, with a relative guard
# (see the warning site) so cameras that legitimately negotiate low rates do
# not false-alarm.
FRESH_RATE_WARNING_FPS = 20.0


def clear_stale_quest_capture_command(path: Path) -> bool:
    """Discard a one-shot capture request left by a stopped backend.

    The command file is only meaningful after this process has finished
    startup and exposed the running dashboard endpoint.  Clearing it before
    loading the robot prevents a request that was never consumed from being
    applied to a later server launch.  Live requests cannot race this point:
    the endpoint is not created until startup has completed.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


# Server-side D1B teleop-trace bridge (desktop dashboard action
# ``POST /api/v1/teleop/trace``). The supervisor writes a one-shot
# ``.teleop_trace_command.json`` next to the config; the CLI polls it on the
# same cadence as the quest-capture file. The trace reuses the existing
# merged receive+tick ring dump (schema ``teleop_d1b_diagnostics`` v1) — no
# second format — and never touches headset/browser capture behavior.
TELEOP_TRACE_ACTIONS = frozenset({"start", "stop", "save"})
TELEOP_TRACE_COMMAND_NAME = ".teleop_trace_command.json"
TELEOP_TRACE_STATUS_NAME = ".teleop_trace_status.json"
# Explicit desktop trace sessions. Background D1B collection (both rings)
# always appends while the rings exist, independent of this state; only a
# Testing Start arms a session window, Stop freezes it, Save exports it.
TELEOP_TRACE_SESSIONS = frozenset({"idle", "recording", "stopped"})


def clear_stale_teleop_trace_command(path: Path) -> bool:
    """Discard a one-shot trace request left by a stopped backend.

    Same one-shot semantics as the quest-capture command: a request that
    was never consumed must not leak into a later server launch.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def clear_stale_teleop_trace_status(path: Path) -> bool:
    """Discard a trace status sidecar left by a stopped backend.

    A stale ``recording: true`` from a killed process would mislead the
    dashboard; the running loop rewrites the sidecar after every command
    and periodically while recording.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def dump_d1b_teleop_trace(d1b_ring, teleop_device, *, runtime_dir="_runtime", logger=None):
    """Merge the receive + tick D1B rings into one timestamped trace dump.

    Legacy full-background export for the shutdown path: same merge order,
    same ``_runtime/teleop_trace_<UTC>.json`` name, same
    ``teleop_d1b_diagnostics`` v1 schema. Explicit desktop Save uses
    ``dump_teleop_trace_records`` (session window only) instead. Never
    raises; returns the dump path, or None when skipped/failed.
    """
    try:
        receive_records = teleop_device.get_d1b_diagnostic_snapshot() if teleop_device is not None else []
        tick_records = d1b_ring.snapshot() if d1b_ring is not None else []
        export_ring = DiagnosticRing(maxlen=max(len(tick_records) + len(receive_records), 1))
        combined_records = receive_records + tick_records
        combined_records.sort(key=lambda record: record.get("accepted_perf_ns", record.get("perf_counter_ns", 0)) or 0)
        for record in combined_records:
            export_ring.append(record)
        path = export_ring.dump(Path(runtime_dir) / f"teleop_trace_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.json")
        log_message(logger, f"Teleop trace saved: {path}")
        return path
    except Exception as exc:
        log_message(logger, f"Teleop trace export failed: {type(exc).__name__}: {exc}")
        return None


def read_teleop_trace_command(path: Path):
    """Read + unlink one one-shot trace command; never raises.

    Returns the parsed document (possibly not a dict), or None when there
    is no command or it cannot be read/parsed.
    """
    try:
        if not path.exists():
            return None
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return document
    except Exception:
        return None


def _teleop_trace_record_stamp(record):
    """Best-effort monotonic stamp for one merged D1B record; never raises.

    Prefers ``accepted_perf_ns``, then ``perf_counter_ns``, then
    ``receive_perf_ns``; returns None when no usable stamp exists.
    """
    try:
        if not isinstance(record, dict):
            return None
        for key in ("accepted_perf_ns", "perf_counter_ns", "receive_perf_ns"):
            try:
                value = record.get(key)
            except Exception:
                continue
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                return int(value)
    except Exception:
        pass
    return None


def teleop_trace_merged_snapshot(d1b_ring, teleop_device):
    """Merged receive + tick snapshot sorted by stamp; never raises.

    Uses ``.snapshot()`` copies only — the live rings are never iterated
    or mutated — so background appends can continue concurrently.
    """
    try:
        receive_records = teleop_device.get_d1b_diagnostic_snapshot() if teleop_device is not None else []
    except Exception:
        receive_records = []
    try:
        tick_records = d1b_ring.snapshot() if d1b_ring is not None else []
    except Exception:
        tick_records = []
    try:
        combined = list(receive_records or []) + list(tick_records or [])
    except Exception:
        return []
    try:
        combined.sort(key=lambda record: _teleop_trace_record_stamp(record) or 0)
    except Exception:
        pass
    return combined


def teleop_trace_session_slice(d1b_ring, teleop_device, start_ns):
    """Live explicit-session window of the merged snapshot; never raises.

    Keeps only records stamped at or after *start_ns*; a None boundary
    keeps the whole merged snapshot (legacy-shaped state only).
    """
    try:
        merged = teleop_trace_merged_snapshot(d1b_ring, teleop_device)
        if start_ns is None:
            return merged
        try:
            boundary = int(start_ns)
        except Exception:
            return merged
        selected = []
        for record in merged:
            stamp = _teleop_trace_record_stamp(record)
            if stamp is not None and stamp >= boundary:
                selected.append(record)
        return selected
    except Exception:
        return []


def dump_teleop_trace_records(records, *, runtime_dir="_runtime", logger=None):
    """Dump one explicit record selection with the established schema; never raises.

    Explicit desktop-session export: ``_runtime/teleop_trace_session_<UTC>_<8hex>.json``
    (8 lowercase hex from a Save-time ``uuid4``, matching the browser upload
    suffix convention) with the ``teleop_d1b_diagnostics`` v1 schema, via a
    throwaway ``DiagnosticRing``. The suffix is generated here at Save time
    only — no polling or control-loop work — so repeated Saves in the same UTC
    second never collide with each other or with the legacy
    ``teleop_trace_<UTC>.json`` shutdown dump. Saved files are never
    overwritten or deleted afterwards. Returns the dump path, or None.
    """
    try:
        selected = list(records or [])
    except Exception:
        selected = []
    try:
        export_ring = DiagnosticRing(maxlen=max(len(selected), 1))
        for record in selected:
            try:
                export_ring.append(record)
            except Exception:
                pass
        path = export_ring.dump(Path(runtime_dir) / f"teleop_trace_session_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{uuid.uuid4().hex[:8]}.json")
        log_message(logger, f"Teleop trace saved: {path}")
        return path
    except Exception as exc:
        log_message(logger, f"Teleop trace export failed: {type(exc).__name__}: {exc}")
        return None


def teleop_trace_session_record_count(d1b_ring, teleop_device, trace_state) -> int:
    """Explicit-session record count for the status sidecar; never raises.

    Frozen length when stopped, live start-filtered count while recording
    (bounded snapshot work at the status cadence only), 0 when idle.
    """
    try:
        session = trace_state.get("session", "idle") if isinstance(trace_state, dict) else "idle"
    except Exception:
        session = "idle"
    try:
        if session == "stopped":
            frozen = trace_state.get("session_records") if isinstance(trace_state, dict) else None
            return len(frozen) if frozen is not None else 0
        if session == "recording":
            start_ns = trace_state.get("start_ns") if isinstance(trace_state, dict) else None
            return len(teleop_trace_session_slice(d1b_ring, teleop_device, start_ns))
    except Exception:
        pass
    return 0


def teleop_trace_record_count(d1b_ring, teleop_device) -> int:
    """Count buffered trace records cheaply (no record copies)."""
    total = 0
    try:
        total += len(d1b_ring) if d1b_ring is not None else 0
    except Exception:
        pass
    try:
        counter = getattr(teleop_device, "get_d1b_diagnostic_count", None)
        if callable(counter):
            total += int(counter() or 0)
        elif teleop_device is not None:
            total += len(teleop_device.get_d1b_diagnostic_snapshot())
    except Exception:
        pass
    return total


def write_teleop_trace_status(path: Path, *, recording, records, last_path, logger=None, session="idle") -> None:
    """Atomically write the trace status sidecar; never raises."""
    try:
        session_value = session if session in TELEOP_TRACE_SESSIONS else "idle"
    except Exception:
        session_value = "idle"
    payload = {
        "recording": bool(recording),
        "session": session_value,
        "records": int(records or 0),
        "last_path": str(last_path) if last_path is not None else None,
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    try:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        temporary.replace(path)
    except Exception as exc:
        log_message(logger, f"Teleop trace status write failed: {type(exc).__name__}: {exc}")


def apply_teleop_trace_action(action, *, d1b_ring, teleop_device, trace_state, runtime_dir="_runtime", logger=None) -> None:
    """Apply one validated trace action; unknown actions are ignored.

    *trace_state* is the explicit-session state machine owned by the
    teleop loop: ``{"session": "idle"|"recording"|"stopped",
    "start_ns": int|None, "session_records": list|None,
    "recording": bool, "last_path": str|None}`` where ``recording`` mirrors
    ``session == "recording"`` for UI back-compat. Background D1B rings are
    never cleared, armed, or disarmed here — they always append while they
    exist. Never raises.
    """
    try:
        if action == "start":
            try:
                start_ns = time.perf_counter_ns()
            except Exception:
                start_ns = None
            trace_state["session"] = "recording"
            trace_state["start_ns"] = start_ns
            trace_state["session_records"] = None
            trace_state["recording"] = True
            log_message(logger, "Teleop trace started: session boundary armed (background rings retained)")
        elif action == "stop":
            try:
                session = trace_state.get("session", "idle")
            except Exception:
                session = "idle"
            if session == "stopped":
                log_message(logger, "Teleop trace stop ignored: session already frozen")
            elif session == "recording":
                try:
                    start_ns = trace_state.get("start_ns")
                except Exception:
                    start_ns = None
                try:
                    frozen = teleop_trace_session_slice(d1b_ring, teleop_device, start_ns)
                except Exception:
                    frozen = []
                try:
                    frozen_count = len(frozen)
                except Exception:
                    frozen_count = 0
                trace_state["session_records"] = frozen
                trace_state["session"] = "stopped"
                trace_state["recording"] = False
                log_message(logger, f"Teleop trace stopped: session frozen with {frozen_count} records (background collection continues)")
            else:
                log_message(logger, "Teleop trace stop ignored: no active session")
        elif action == "save":
            try:
                session = trace_state.get("session", "idle")
            except Exception:
                session = "idle"
            if session not in TELEOP_TRACE_SESSIONS:
                try:
                    session = "recording" if trace_state.get("recording") else "idle"
                except Exception:
                    session = "idle"
            if session == "idle":
                log_message(logger, "Teleop trace save rejected: no trace session started")
            elif session == "stopped":
                try:
                    frozen = trace_state.get("session_records") or []
                except Exception:
                    frozen = []
                path = dump_teleop_trace_records(
                    frozen, runtime_dir=runtime_dir, logger=logger
                )
                if path is not None:
                    trace_state["last_path"] = str(path)
            else:
                try:
                    start_ns = trace_state.get("start_ns")
                except Exception:
                    start_ns = None
                try:
                    selected = teleop_trace_session_slice(d1b_ring, teleop_device, start_ns)
                except Exception:
                    selected = []
                path = dump_teleop_trace_records(
                    selected, runtime_dir=runtime_dir, logger=logger
                )
                if path is not None:
                    trace_state["last_path"] = str(path)
        else:
            log_message(logger, f"Ignoring unknown teleop trace action: {action!r}")
    except Exception as exc:
        log_message(logger, f"Teleop trace command failed: {type(exc).__name__}: {exc}")


def configure_logging_verbosity(debug_logs: bool) -> None:
    logging.basicConfig(
        level=logging.INFO if debug_logs else logging.WARNING,
        format="%(levelname)s:%(name)s:%(message)s",
        force=True,
    )
    # Keep lifecycle INFO messages visible while allowing the established
    # TELEROBOT_DEBUG mode to expose opt-in diagnostics on the same logger.
    logging.getLogger("telerobot.cli").setLevel(
        logging.DEBUG if debug_logs else logging.INFO
    )

    if not debug_logs:
        for noisy_logger in [
            "aioice",
            "aioice.ice",
            "aiortc",
            "websockets",
            "websockets.server",
            "aiohttp",
            "aiohttp.access",
            "telerobot.server.webxr_server",
            "lerobot",
            "lerobot.cameras.opencv.camera_opencv",
            "lerobot.robots.so_follower.so_follower",
            "av",
            "av.logging",
            "lerobot.common.video",
            "lerobot.datasets.image_writer",
        ]:
            logging.getLogger(noisy_logger).setLevel(logging.ERROR)

        try:
            import av

            av.logging.set_level(av.logging.FATAL)
        except ImportError:
            pass


def _reset_request_allowed(
    *, recording: bool, reset_action_active: bool, elapsed_s: float
) -> bool:
    return not recording and not reset_action_active and elapsed_s > 8.0


def _finalize_request_allowed(*, recording: bool, finalized: bool) -> bool:
    return not recording and not finalized


def _run_intentional_reset(teleop_device, reset_callback) -> None:
    """Run a reset while suppressing the expected controller-timeout transition."""
    begin = getattr(teleop_device, "begin_reset_suppression", None)
    end = getattr(teleop_device, "end_reset_suppression", None)
    if callable(begin):
        begin()
    try:
        reset_callback()
    finally:
        if callable(end):
            end()


def _camera_delivery_stats_from_readers(camera_readers):
    """Collect cached bridge delivery/transport rates per recording camera.

    Purely reads poller-cached state (never network I/O on the teleop loop).
    Both keys are optional: a camera is included only when at least one
    measurement exists, and the logger omits any segment lacking data.
    """
    stats = {}
    for name, reader in (camera_readers or {}).items():
        delivered = (
            reader.get_delivered_fps()
            if hasattr(reader, "get_delivered_fps")
            else None
        )
        transport = (
            reader.get_transport_fps()
            if hasattr(reader, "get_transport_fps")
            else None
        )
        entry = {}
        if delivered is not None:
            entry["delivered_fps"] = delivered
        if transport is not None:
            entry["transport_fps"] = transport
        if entry:
            stats[name] = entry
    return stats or None


def _runtime_controls_signature(
    *,
    workspace_scale,
    gripper_trigger_mode,
    motion_smoothing,
    gripper_speed_mode,
    wrist_roll_speed_mode,
    settings,
):
    """Hashable signature for one runtime-controls emission.

    Covers the displayed values plus the clamp modes/customs so a
    clamp-only change is distinguishable from an exact repeat.  Never
    raises: unparseable bindings fall back to an empty key.
    """
    try:
        raw_bindings = (settings or {}).get("control_bindings") if isinstance(settings, dict) else None
        bindings = normalize_control_bindings(raw_bindings)
        bindings_key = (
            json.dumps(bindings, sort_keys=True)
            if bindings is not None
            else json.dumps(standard_control_bindings(), sort_keys=True)
        )
    except Exception:
        bindings_key = ""
    if isinstance(settings, dict):
        get = settings.get
    else:
        get = lambda _key, _default=None: _default  # noqa: E731
    try:
        scheme = normalize_control_scheme(get("control_scheme", "Standard"))
    except Exception:
        scheme = "Standard"
    return (
        workspace_scale,
        gripper_trigger_mode,
        motion_smoothing,
        gripper_speed_mode,
        wrist_roll_speed_mode,
        get("natural_wrist_arc", "Off"),
        scheme,
        bindings_key,
        get("joint_movement_clamp"),
        get("joint_movement_clamp_custom_deg"),
        get("end_effector_movement_clamp"),
        get("end_effector_movement_clamp_custom_cm"),
    )


def _format_runtime_clamp_suffix(settings, cfg=None):
    """Concise clamp state for the runtime-controls lines.

    Clamp-only changes previously re-logged an identical-looking line;
    including the clamp state keeps those emissions distinguishable.
    Never raises; unknown values render as ``?``.
    """
    try:
        if isinstance(settings, dict):
            joint = settings.get("joint_movement_clamp", None)
            joint_custom = settings.get("joint_movement_clamp_custom_deg", None)
            ee = settings.get("end_effector_movement_clamp", None)
            ee_custom = settings.get("end_effector_movement_clamp_custom_cm", None)
        else:
            joint = joint_custom = ee = ee_custom = None
        if joint is None and cfg is not None:
            joint = getattr(cfg, "joint_movement_clamp", "?")
        if joint_custom is None and cfg is not None:
            joint_custom = getattr(cfg, "joint_movement_clamp_custom_deg", None)
        if ee is None and cfg is not None:
            ee = getattr(cfg, "end_effector_movement_clamp", "?")
        if ee_custom is None and cfg is not None:
            ee_custom = getattr(cfg, "end_effector_movement_clamp_custom_cm", None)
        joint_text = str(joint) if joint is not None else "?"
        ee_text = str(ee) if ee is not None else "?"
        if joint == "Custom" and isinstance(joint_custom, (int, float)):
            joint_text = f"{joint_text}({joint_custom}deg)"
        if ee == "Custom" and isinstance(ee_custom, (int, float)):
            ee_text = f"{ee_text}({ee_custom}cm)"
        return f", joint_clamp={joint_text}, ee_clamp={ee_text}"
    except Exception:
        return ", joint_clamp=?, ee_clamp=?"


# E2.3 console cleanup: last emitted runtime-controls signatures per
# channel.  An exact repeat is suppressed; any real change logs once.
_last_desktop_runtime_controls_signature = None
_last_vr_runtime_controls_signature = None


def reset_runtime_controls_log_state():
    """Reset the runtime-controls dedup state (test hook)."""
    global _last_desktop_runtime_controls_signature
    global _last_vr_runtime_controls_signature
    _last_desktop_runtime_controls_signature = None
    _last_vr_runtime_controls_signature = None


def _should_emit_runtime_controls(channel, signature):
    """Dedup predicate for the runtime-controls lines (test seam).

    Returns True once per distinct signature; exact repeats return False.
    Failures/warnings never route through here.
    """
    global _last_desktop_runtime_controls_signature
    global _last_vr_runtime_controls_signature
    if channel == "vr":
        if signature == _last_vr_runtime_controls_signature:
            return False
        _last_vr_runtime_controls_signature = signature
        return True
    if signature == _last_desktop_runtime_controls_signature:
        return False
    _last_desktop_runtime_controls_signature = signature
    return True


def _fetch_controller_input(
    teleop_device, controller, controller_input_active, logger
):
    """Fetch one frame, discarding it if input loss was just observed."""
    vr_obs = teleop_device.get_fresh_observation()
    if teleop_device.consume_input_loss_transition():
        vr_obs = None
        if controller_input_active:
            controller.release_teleop_input()
            controller_input_active = False
            log_message(logger, "Controller input lost; arm commands are paused.")
    return vr_obs, controller_input_active


def _close_episode_before_reset(
    dataset,
    logger,
    *,
    discard: bool,
    reset_callback,
    reset_after_recording: bool = True,
) -> None:
    """Close the recording buffer before any automatic robot reset begins."""
    # Never move the robot while the episode buffer is still open: a failed
    # save/discard must leave reset unapplied and the recording state intact.
    if discard:
        discard_active_episode(dataset, logger)
        outcome = "discarded"
    else:
        end_active_episode(dataset, logger)
        outcome = "saved"
    if reset_after_recording:
        try:
            reset_callback()
        except Exception as e:
            log_message(
                logger,
                f"Episode {outcome}, but automatic reset failed: {type(e).__name__}: {e}",
            )


def _load_action_secret():
    """Read and immediately remove the launcher's one-shot action secret file."""
    secret_path = os.environ.pop("TELEROBOT_ACTION_SECRET_FILE", None)
    if not secret_path:
        return None

    path = Path(secret_path)
    try:
        secret = path.read_text(encoding="utf-8").strip()
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError("Launcher action secret is invalid")
    return secret


def _move_controller_to_dataset_pose(controller, target_state):
    """Run the existing soft reset against a temporary AI-only target."""
    original_initial_obs = getattr(controller, "initial_obs", None)
    if original_initial_obs is None or not hasattr(controller, "soft_reset"):
        raise RuntimeError("Soft pose transition is unavailable")
    current_state = controller.robot.get_observation()
    deltas = [
        abs(float(target_state[key]) - float(current_state[key]))
        for key in target_state
        if key in current_state
    ]
    if len(deltas) != len(target_state):
        raise RuntimeError("Current robot state is incomplete")
    max_delta = max(deltas, default=0.0)
    steps = max(2, min(60, math.ceil(max_delta / 0.5)))
    get_logger().debug(
        f"reset.requested trigger=dataset_pose max_delta={max_delta:.3f} steps={steps}",
    )
    print(
        "Dataset-derived pose move: "
        f"max delta {max_delta:.3f}, {steps} steps over 5 seconds.",
        flush=True,
    )
    controller.initial_obs = dict(target_state)
    try:
        controller.soft_reset(duration_s=5.0, steps=steps)
    finally:
        controller.initial_obs = original_initial_obs


# Resolve default config path relative to the project root
PROJECT_ROOT = Path(__file__).parent.parent.parent
DEFAULT_CONFIG_PATH = str(PROJECT_ROOT / "config.yaml")
RUNTIME_SETTINGS_PATH = PROJECT_ROOT / "runtime_settings.yaml"
RUNTIME_SETTINGS_RESULT_PATH = PROJECT_ROOT / ".runtime_settings_applied.json"
SSL_CERT_FILE = str(PROJECT_ROOT / "ssl_cert" / "server.crt")
SSL_KEY_FILE = str(PROJECT_ROOT / "ssl_cert" / "server.key")
WINDOWS_NATIVE_ENV = "TELEROBOT_WINDOWS_NATIVE"
RUNTIME_SETTINGS_FRESH_ENV = "TELEROBOT_RUNTIME_SETTINGS_FRESH"
ACTIVE_WSL_ROOT_ENV = "TELEROBOT_ACTIVE_WSL_ROOT"


def validate_windows_native_camera_sources(cameras) -> None:
    """Reject a Windows launch that would fall back to WSL/V4L2 capture.

    Windows camera frames are already produced by the native bridge and are
    represented in ``config.yaml`` as HTTP/MJPEG sources.  This gate runs
    immediately after config loading, before robot/camera setup can open a
    capture.  It is intentionally opt-in so Linux/WSL editions retain their
    existing direct-camera behavior.
    """
    if os.getenv(WINDOWS_NATIVE_ENV, "0") != "1":
        return
    direct = []
    for name, camera in (cameras or {}).items():
        try:
            source = camera_source_from_obj(camera)
        except Exception as exc:
            raise RuntimeError(
                f"Windows-native camera '{name}' has an unreadable source"
            ) from exc
        if not is_url_camera_source(source):
            direct.append(f"{name}={source}")
    if direct:
        raise RuntimeError(
            "Windows-native backend refuses direct WSL camera sources; "
            "launch the Windows camera bridges and regenerate config.yaml. "
            f"Invalid sources: {', '.join(direct)}"
        )


def verify_active_checkout_provenance(config_path: str | Path) -> None:
    """Fail closed if a launched WSL backend imports another checkout."""
    active_raw = os.getenv(ACTIVE_WSL_ROOT_ENV, "").strip()
    if not active_raw:
        return
    active_root = Path(active_raw).resolve()
    source_root = (active_root / "src").resolve()
    module_path = Path(__file__).resolve()
    package_path = Path(__import__("telerobot").__file__).resolve()
    resolved_config = Path(config_path).resolve()

    def under(path: Path, parent: Path) -> bool:
        try:
            path.relative_to(parent)
            return True
        except ValueError:
            return False

    if not under(module_path, source_root) or not under(package_path, source_root):
        raise RuntimeError(
            "WSL backend imported TeLeRobot outside the active checkout: "
            f"module={module_path}, package={package_path}, active={active_root}"
        )
    if not under(resolved_config, active_root):
        raise RuntimeError(
            "WSL backend config is outside the active checkout: "
            f"config={resolved_config}, active={active_root}"
        )


def runtime_settings_file_mtime(path: Path | None = None):
    """Return the current runtime-settings mtime for loop baseline tracking."""
    path = RUNTIME_SETTINGS_PATH if path is None else path
    try:
        return path.stat().st_mtime if path.exists() else None
    except OSError:
        return None


def recording_readers_for_cameras(
    url_camera_readers, bridge_camera_names, direct_camera_names
):
    """Select the already-open readers used for one dataset recording tick."""
    names = list(bridge_camera_names) + list(direct_camera_names)
    return {
        name: url_camera_readers[name]
        for name in names
        if name in url_camera_readers
    }


def precision_mode_to_runtime_scales(mode: str) -> tuple[float, float]:
    """Convert launcher workspace scale into live position/rotation scales.

    Keep this runtime whitelist in sync with ``config.precision_mode_to_scales``.
    """
    mode = (mode or "").lower()

    if mode.startswith("2:1") or "delicate" in mode:
        return 0.5, 0.5

    return 1.0, 1.0


def load_runtime_settings(path: Path) -> dict:
    """Load runtime teleop settings from YAML. Returns empty dict if unavailable."""
    try:
        if not path.exists():
            return {}

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            return {}

        return data
    except Exception:
        return {}


_RUNTIME_SETTING_OPTIONS = {
    "workspace_scale": ("1:1 (Normal)", "2:1 (Delicate)"),
    "gripper_trigger_mode": ("Press Trigger to Close", "Press Trigger to Open"),
    "motion_smoothing": ("Off", "Light", "Balanced", "Smooth", "Very Smooth"),
    "gripper_speed_mode": ("Slow", "Normal", "Fast"),
    "wrist_roll_speed_mode": ("Slow", "Normal", "Fast"),
    "natural_wrist_arc": ("Off", "On"),
    "control_scheme": ("Standard", "Alternative", "Custom"),
    "joint_movement_clamp": ("Off", "Low", "Medium", "High", "Custom"),
    "end_effector_movement_clamp": ("Off", "Low", "Medium", "High", "Custom"),
}
# Runtime control-bindings transport key.  The value is a mapping (not an
# option string), so it is validated/normalized separately from the table
# above; a normalized draft rides the settings dict while the EFFECTIVE
# config (Standard fallback for invalid drafts) is computed at apply time.
_CONTROL_BINDINGS_RUNTIME_KEY = "control_bindings"


def format_control_bindings_file_line(bindings: dict | None) -> str:
    """Format the runtime file's control_bindings line verbatim.

    Exactly the known input keys present in the draft with string values are
    written (in canonical order); unknown keys and non-string values are
    dropped and missing keys are NOT filled. A partial/invalid draft stays
    partial/invalid so every consumer's whole-map Standard fallback applies
    consistently — the same way the config.yaml writers preserve drafts.
    """
    entries = ", ".join(
        f"{input_id}: {json.dumps(bindings[input_id], ensure_ascii=False)}"
        for input_id in CONTROL_INPUT_IDS
        if isinstance(bindings, dict) and isinstance(bindings.get(input_id), str)
    )
    return "control_bindings: { " + entries + " }\n"


_RUNTIME_CLAMP_CUSTOM_BOUNDS = {
    "joint_movement_clamp_custom_deg": (0.1, 100.0, 10.0),
    "end_effector_movement_clamp_custom_cm": (0.1, 100.0, 10.0),
}
_RUNTIME_CLAMP_KEYS = (
    "joint_movement_clamp",
    "joint_movement_clamp_custom_deg",
    "end_effector_movement_clamp",
    "end_effector_movement_clamp_custom_cm",
)
# Settings schema version meaning "clamp modes are explicit user choices".
# runtime_settings.yaml files without ``runtime_settings_schema`` (or with a
# version < 2) are from the legacy default-Off era, where a stored "Off" is
# the old default rather than an intentional choice. Mirrors
# SETTINGS_SCHEMA_VERSION in launcher/launcher_options.py; writers emit
# ``runtime_settings_schema: 2`` and readers migrate only marker-less/older
# clamp "Off" values to "Medium" (E2.3 current default; was "High").
RUNTIME_SETTINGS_SCHEMA_VERSION = 2
_LEGACY_CLAMP_MODE_KEYS = ("joint_movement_clamp", "end_effector_movement_clamp")


def runtime_settings_schema_version(saved: object) -> int:
    """Return the schema version of a loaded runtime-settings document."""
    if not isinstance(saved, dict):
        return 0
    version = saved.get("runtime_settings_schema", 0)
    if isinstance(version, bool):
        return 0
    try:
        return int(version)
    except (TypeError, ValueError, OverflowError):
        return 0


def _is_legacy_runtime_settings(saved: object) -> bool:
    return runtime_settings_schema_version(saved) < RUNTIME_SETTINGS_SCHEMA_VERSION


def apply_legacy_runtime_schema_migration(settings: dict) -> dict:
    """Map legacy default-Off clamp modes to Medium without mutating input.

    Marker-gated (NOT value-only): only documents whose
    ``runtime_settings_schema`` is missing or < 2 are migrated, and only the
    two clamp mode keys with value "Off" (or YAML-1.1 ``False``). Marked
    (>= 2) explicit Off/Low/Medium/High/Custom values pass through exactly.
    E2.3: the migration target is the current default "Medium" (was "High")
    because the marker-less "Off" encodes "legacy implicit default", which
    now resolves to the new default.
    """
    if not isinstance(settings, dict):
        return {}
    if not _is_legacy_runtime_settings(settings):
        return dict(settings)
    migrated = dict(settings)
    for key in _LEGACY_CLAMP_MODE_KEYS:
        value = migrated.get(key, None)
        if value is False:
            value = "Off"
        if value == "Off":
            migrated[key] = "Medium"
    return migrated


def runtime_settings_defaults_from_config(cfg) -> dict:
    """Return the durable config values used when no runtime value is saved."""
    teleop = getattr(cfg, "teleop", None)
    # The Natural Arc mode normalizes stale spellings at this read edge.  A
    # shelved reduced_wrist_orientation key is never defaulted.  (The
    # abandoned wrist_pivot_compensation key is ignored when present in old
    # files; it can never become active.)
    arc_default = normalize_natural_wrist_arc(
        getattr(teleop, "natural_wrist_arc", "Off")
    )
    config_bindings = normalize_control_bindings(
        getattr(teleop, "control_bindings", None)
    )
    return {
        "workspace_scale": getattr(teleop, "workspace_scale", "1:1 (Normal)"),
        "gripper_trigger_mode": getattr(
            teleop, "gripper_trigger_mode", "Press Trigger to Open"
        ),
        "motion_smoothing": getattr(teleop, "motion_smoothing", "Balanced"),
        "gripper_speed_mode": getattr(teleop, "gripper_speed_mode", "Normal"),
        "wrist_roll_speed_mode": getattr(teleop, "wrist_roll_speed_mode", "Normal"),
        "natural_wrist_arc": arc_default,
        # B7 durable control mapping: existing installs with no keys behave
        # exactly as before (Standard).  Unknown config schemes stay
        # conservative (-> Standard).
        "control_scheme": normalize_control_scheme(
            getattr(teleop, "control_scheme", "Standard")
        ),
        "control_bindings": (
            dict(config_bindings)
            if config_bindings is not None
            else standard_control_bindings()
        ),
        # Runtime clamp defaults are intentionally independent of the robot
        # config.  The generated config may contain a legacy ``Off`` value,
        # but an absent runtime-settings key must fail safe to MEDIUM (E2.3
        # current default; was HIGH).  A value
        # explicitly persisted in runtime_settings.yaml is merged below and
        # remains authoritative (including an explicit Off).
        "joint_movement_clamp": "Medium",
        "joint_movement_clamp_custom_deg": getattr(
            cfg, "joint_movement_clamp_custom_deg", 10.0
        ),
        "end_effector_movement_clamp": "Medium",
        "end_effector_movement_clamp_custom_cm": getattr(
            cfg, "end_effector_movement_clamp_custom_cm", 10.0
        ),
    }


def resolve_startup_runtime_settings(saved: dict, cfg) -> tuple[dict, str]:
    """Merge and validate persisted runtime values before robot connection.

    The runtime file is the current-session authority. Config values are only
    fallbacks for missing/invalid entries, so an explicit persisted Off/Low/
    Medium/High selection cannot be replaced by connect-time defaults.
    """
    defaults = runtime_settings_defaults_from_config(cfg)
    saved = saved if isinstance(saved, dict) else {}
    # Shelved reduced keys in old files are dropped before persisting; they
    # can never enable anything.
    saved = {k: v for k, v in saved.items() if k != "reduced_wrist_orientation"}
    effective = dict(defaults)
    effective.pop("reduced_wrist_orientation", None)
    source = "persisted" if saved else "defaults"
    # Marker-gated legacy migration: a missing/older runtime_settings_schema
    # means a stored "Off" is the legacy default, not an explicit user
    # choice, so only those two clamp keys map "Off" -> "Medium" (E2.3
    # current default). Marked (>= 2) explicit Off values are honored
    # exactly below.
    legacy_schema = _is_legacy_runtime_settings(saved)

    for key, options in _RUNTIME_SETTING_OPTIONS.items():
        value = saved.get(key, defaults[key])
        if value is False and key in {
            "joint_movement_clamp", "end_effector_movement_clamp"
        }:
            value = "Off"
        if legacy_schema and key in _LEGACY_CLAMP_MODE_KEYS and value == "Off":
            value = "Medium"
        if value in options:
            effective[key] = value

    # B7: the stored bindings value rides through conservatively normalized
    # (an invalid Custom DRAFT is preserved verbatim; the EFFECTIVE config
    # falls back to the Standard preset at apply time).  Missing/unusable
    # values become the Standard preset here.
    stored_bindings = normalize_control_bindings(
        saved.get(_CONTROL_BINDINGS_RUNTIME_KEY, defaults["control_bindings"])
    )
    effective[_CONTROL_BINDINGS_RUNTIME_KEY] = (
        dict(stored_bindings)
        if stored_bindings is not None
        else standard_control_bindings()
    )

    invalid_custom = set()
    for key, (lower, upper, fallback) in _RUNTIME_CLAMP_CUSTOM_BOUNDS.items():
        value = saved.get(key, defaults[key])
        try:
            value = float(value)
            if not math.isfinite(value) or not lower <= value <= upper:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            invalid_custom.add(key)
            value = float(defaults[key]) if defaults.get(key) is not None else fallback
        effective[key] = value

    # A Custom preset with an unusable custom value is incompatible. Fall back
    # to the validated config preset rather than constructing a partial clamp.
    for mode_key, custom_key in (
        ("joint_movement_clamp", "joint_movement_clamp_custom_deg"),
        ("end_effector_movement_clamp", "end_effector_movement_clamp_custom_cm"),
    ):
        if effective[mode_key] == "Custom" and (
            custom_key not in saved or custom_key in invalid_custom
        ):
            # Config's custom value is already validated by load_config.
            effective[custom_key] = float(defaults[custom_key])
            if custom_key in invalid_custom:
                effective[mode_key] = (
                    defaults[mode_key]
                    if defaults[mode_key] != "Custom"
                    else "Medium"
                )

    # A non-degree arm cannot accept a non-Off joint clamp. load_robot has the
    # same compatibility rule for config.yaml; apply it to persisted runtime
    # values before the controller is constructed so connect cannot fail late.
    if effective["joint_movement_clamp"] != "Off" and any(
        not bool(getattr(arm_cfg, "use_degrees", True))
        for arm_cfg in getattr(cfg, "arms", {}).values()
    ):
        effective["joint_movement_clamp"] = "Off"

    # The abandoned wrist_pivot_compensation key is dropped when present in
    # old files; it can never become active.
    effective.pop("wrist_pivot_compensation", None)

    return effective, source


def merge_runtime_settings_preserving_clamps(
    settings: dict, existing: dict, cfg
) -> dict:
    """Complete a partial VR packet without discarding durable clamp state."""
    packet = settings if isinstance(settings, dict) else {}
    # Shelved reduced keys are dropped, never merged or persisted.  The
    # abandoned wrist_pivot_compensation key from old clients/files is
    # likewise dropped gracefully; it can never become active.
    merged = {k: v for k, v in packet.items() if k != "reduced_wrist_orientation"}
    merged.pop("wrist_pivot_compensation", None)
    existing = existing if isinstance(existing, dict) else {}
    defaults = runtime_settings_defaults_from_config(cfg)
    # Propagate the provenance marker so a marked explicit Off survives the
    # subsequent resolve instead of being re-migrated as legacy default-Off.
    if "runtime_settings_schema" not in merged and "runtime_settings_schema" in existing:
        merged["runtime_settings_schema"] = existing["runtime_settings_schema"]
    legacy_existing = _is_legacy_runtime_settings(existing)
    for key in _RUNTIME_CLAMP_KEYS:
        if key not in merged:
            if key in existing:
                value = existing[key]
                if value is False and key in _LEGACY_CLAMP_MODE_KEYS:
                    value = "Off"
                # A marker-less legacy file must not re-apply its default Off
                # after migration; a fresh VR packet clamp (present above) or
                # a marker-present explicit Off still applies exactly.
                if (
                    legacy_existing
                    and key in _LEGACY_CLAMP_MODE_KEYS
                    and value == "Off"
                ):
                    value = "Medium"
                merged[key] = value
            else:
                merged[key] = defaults[key]
    merged.pop("reduced_wrist_orientation", None)
    merged.pop("wrist_pivot_compensation", None)
    if "natural_wrist_arc" not in merged:
        merged["natural_wrist_arc"] = existing.get(
            "natural_wrist_arc", defaults["natural_wrist_arc"]
        )
    # B7: a partial VR packet keeps the durable control mapping; a present
    # value rides through conservatively normalized (drafts preserved, the
    # EFFECTIVE config falls back to Standard at apply time).  Unknown
    # schemes stay conservative (-> Standard).
    if "control_scheme" not in merged:
        merged["control_scheme"] = normalize_control_scheme(
            existing.get("control_scheme", defaults["control_scheme"])
        )
    else:
        merged["control_scheme"] = normalize_control_scheme(
            merged["control_scheme"]
        )
    if "control_bindings" not in merged:
        existing_bindings = normalize_control_bindings(
            existing.get("control_bindings", defaults["control_bindings"])
        )
        merged["control_bindings"] = (
            dict(existing_bindings)
            if existing_bindings is not None
            else standard_control_bindings()
        )
    else:
        packet_bindings = normalize_control_bindings(merged["control_bindings"])
        merged["control_bindings"] = (
            dict(packet_bindings)
            if packet_bindings is not None
            else standard_control_bindings()
        )
    # The Natural Arc mode is normalized to its canonical Off/On token so a
    # stale or malformed partial packet can never carry anything else.
    merged["natural_wrist_arc"] = normalize_natural_wrist_arc(
        merged.get("natural_wrist_arc", "Off")
    )
    return merged


def apply_runtime_settings_to_controller(controller, settings: dict, *, phase: str = "startup") -> bool:
    """Apply the effective runtime tuple without rebuilding controller state."""
    if not controller or not isinstance(settings, dict):
        return False
    workspace_scale = settings.get("workspace_scale", "1:1 (Normal)")
    position_scale, rotation_scale = precision_mode_to_runtime_scales(workspace_scale)
    # Normalize the Natural Arc mode to its canonical Off/On token at the
    # apply decision.
    arc_mode = normalize_natural_wrist_arc(settings.get("natural_wrist_arc", "Off"))
    clamp_changed = False
    if hasattr(controller, "update_runtime_clamps"):
        clamp_changed = controller.update_runtime_clamps(
            joint_movement_clamp=settings.get("joint_movement_clamp"),
            joint_movement_clamp_custom_deg=settings.get(
                "joint_movement_clamp_custom_deg"
            ),
            end_effector_movement_clamp=settings.get("end_effector_movement_clamp"),
            end_effector_movement_clamp_custom_cm=settings.get(
                "end_effector_movement_clamp_custom_cm"
            ),
        )
    # E1: speed modes resolve through the canonical tables (no inline
    # ternaries). Modes ride alongside the derived scales so the controller
    # remembers the selection for telemetry/rollback; both apply live with
    # no latch reset.
    gripper_speed_mode = normalize_gripper_speed_mode(
        settings.get("gripper_speed_mode", "Normal")
    )
    wrist_roll_speed_mode = normalize_wrist_roll_speed_mode(
        settings.get("wrist_roll_speed_mode", "Normal")
    )
    runtime_changed = controller.update_runtime_settings(
        position_scale=position_scale,
        rotation_scale=rotation_scale,
        gripper_trigger_mode=settings.get(
            "gripper_trigger_mode", "Press Trigger to Open"
        ),
        motion_smoothing=settings.get("motion_smoothing", "Balanced"),
        gripper_speed_scale=gripper_speed_scale_for_mode(gripper_speed_mode),
        gripper_speed_mode=gripper_speed_mode,
        wrist_roll_speed_scale=wrist_roll_speed_scale_for_mode(wrist_roll_speed_mode),
        wrist_roll_speed_mode=wrist_roll_speed_mode,
        natural_wrist_arc=(arc_mode == "On"),
        # B7: the stored scheme/draft flows to the controller, which
        # computes the EFFECTIVE config (Standard fallback for invalid
        # drafts) and releases input exactly once on effective change.
        control_scheme=normalize_control_scheme(
            settings.get("control_scheme", "Standard")
        ),
        control_bindings=(
            normalize_control_bindings(settings.get("control_bindings"))
            or standard_control_bindings()
        ),
    )
    return bool(clamp_changed or runtime_changed)


def runtime_settings_delta(settings: dict, baseline: dict) -> dict:
    """Return the top-level fields where ``settings`` differs from ``baseline``.

    Used for debug logging only: when a connect-boundary apply actually
    changes controller state, the log names just the changed fields instead
    of dumping the whole settings dict.  Non-dict inputs yield ``{}``.
    """
    if not isinstance(settings, dict) or not isinstance(baseline, dict):
        return {}
    return {
        key: settings[key]
        for key in settings
        if key not in baseline or baseline[key] != settings[key]
    }


def log_runtime_settings_applied(
    logger,
    *,
    phase: str,
    source: str,
    changed: bool,
    settings: dict,
    baseline: dict,
) -> None:
    """Emit one debug line for a connect-boundary runtime-settings apply.

    Unchanged applies log a concise ``changed=False`` line with no dict;
    changed applies log only the changed fields (delta vs ``baseline``),
    never the whole dict.  The startup ``loaded`` summary remains the one
    place that records the full tuple.  Applying behavior is untouched.
    """
    if not changed:
        logger.debug(
            "runtime settings applied phase=%s source=%s changed=%s",
            phase,
            source,
            changed,
        )
        return
    logger.debug(
        "runtime settings applied phase=%s source=%s changed=%s delta=%s",
        phase,
        source,
        changed,
        runtime_settings_delta(settings, baseline),
    )


def write_runtime_settings_result(
    settings: dict,
    *,
    applied: bool,
    error: str | None = None,
    source: str = "desktop",
    path: Path | None = None,
) -> None:
    """Publish the controller's authoritative result for one runtime file."""
    if not isinstance(settings, dict):
        return
    path = RUNTIME_SETTINGS_RESULT_PATH if path is None else Path(path)
    # Normalize the reported Arc mode to its canonical Off/On token.
    arc_mode = normalize_natural_wrist_arc(settings.get("natural_wrist_arc", "Off"))
    result = {
        "generation": settings.get("runtime_settings_generation", 0),
        "source": source,
        "status": "applied" if applied else "rejected",
        "settings": {
            key: settings[key]
            for key in (
                "workspace_scale",
                "gripper_trigger_mode",
                "motion_smoothing",
                "gripper_speed_mode",
                "wrist_roll_speed_mode",
                "natural_wrist_arc",
                "control_scheme",
                "control_bindings",
                "joint_movement_clamp",
                "joint_movement_clamp_custom_deg",
                "end_effector_movement_clamp",
                "end_effector_movement_clamp_custom_cm",
            )
            if key in settings
        },
    }
    if error:
        result["error"] = str(error)[:256]
    if "natural_wrist_arc" in result["settings"]:
        result["settings"]["natural_wrist_arc"] = arc_mode
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def auto_accept_existing_calibration(prompt=""):
    """Auto-accept LeRobot calibration prompts in non-interactive launcher mode."""
    if os.getenv("TELEROBOT_DEBUG", "0") == "1":
        if prompt:
            print(prompt, end="", flush=True)
        print(
            "\nAuto-accepting existing calibration file in non-interactive launcher mode.",
            flush=True,
        )
    return ""


def main():
    logger = get_logger()

    parser = argparse.ArgumentParser(
        description="TeLeRobot — VR teleoperation for SO-ARM101"
    )
    parser.add_argument(
        "-c",
        "--config",
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to YAML config file (default: {DEFAULT_CONFIG_PATH})",
    )
    # --- DUMMY FLAG ---
    parser.add_argument(
        "--dummy",
        action="store_true",
        help="Run in dummy mode without requiring physical robot connection",
    )
    parser.add_argument(
        "--calibrate-only",
        action="store_true",
        help="Connect and calibrate the robot, then exit without starting teleoperation/server.",
    )
    parser.add_argument(
        "--replay-quest-motion",
        default=None,
        help="Replay a captured Quest motion directory through pure processors and exit.",
    )
    parser.add_argument(
        "--replay-output",
        default=None,
        help="Optional JSONL output path for --replay-quest-motion.",
    )

    args = parser.parse_args()
    if args.replay_quest_motion:
        output = replay_capture(args.replay_quest_motion, args.replay_output)
        print(f"Quest motion replay written: {output}", flush=True)
        return
    quest_capture_command_path = (
        Path(args.config).resolve().parent / ".quest_motion_capture_command.json"
    )
    teleop_trace_command_path = (
        Path(args.config).resolve().parent / TELEOP_TRACE_COMMAND_NAME
    )
    teleop_trace_status_path = (
        Path(args.config).resolve().parent / TELEOP_TRACE_STATUS_NAME
    )
    verify_active_checkout_provenance(args.config)
    clear_stale_quest_capture_command(quest_capture_command_path)
    clear_stale_teleop_trace_command(teleop_trace_command_path)
    clear_stale_teleop_trace_status(teleop_trace_status_path)
    action_secret = _load_action_secret()

    debug_logs = os.getenv("TELEROBOT_DEBUG", "0") == "1"
    mock_cameras = os.getenv("TELEROBOT_MOCK_CAMERAS", "0") == "1"

    configure_logging_verbosity(debug_logs)

    # The launcher's Stop sends SIGINT to this process, so any startup
    # stage below can be interrupted. A KeyboardInterrupt raised before
    # the old loop-scoped try used to escape main() as a raw traceback
    # and skip every cleanup step (bound servers, partially opened
    # robot/dataset resources). The whole lifecycle from load_robot
    # through the teleop loop is therefore guarded here, and every
    # resource the cleanup touches is pre-initialized so the shared
    # except/finally below runs idempotently no matter how far startup
    # got. Genuine (non-KeyboardInterrupt) startup errors still clean up
    # here and then propagate with their original traceback.
    duo_robot = None
    cfg = None
    camera_server = None
    teleop_device = None
    controller = None
    dataset = None
    url_camera_readers = {}
    recording = False
    finalized_dataset = False
    push_to_hub = False
    controller_input_active = False
    robot_connected = False
    teleop_loop_started = False
    # Last valid teleop-metrics window retained for the single teleop-stop
    # summary line.  Updated only from emission-tick window results
    # that carry real samples; never touches control, telemetry push, or
    # trace/diagnostic paths.
    last_valid_teleop_metrics = None
    quest_capture = None
    d1b_enabled = os.getenv("TELEROBOT_D1B_DIAGNOSTICS", "0") == "1"
    d1b_ring = DiagnosticRing() if d1b_enabled else None
    d1b_last_tick_ns = None
    d1b_last_fresh_sequence = None
    # Desktop trace bridge: the D1B rings are background collectors that
    # always append while they exist (Debug on), independent of any
    # explicit session. The explicit session starts idle; only a Testing
    # Start arms a window. Shutdown still dumps the full merged rings.
    trace_state = {"session": "idle", "recording": False, "start_ns": None, "session_records": None, "last_path": None}
    last_trace_command_check = 0.0
    last_trace_status_write = 0.0
    # D4B diagnostic-only Feetech read-attempt telemetry. Installed only
    # under the D1B gate; the install itself is guarded so control can
    # never be affected when diagnostics are off or unavailable.
    feetech_read_diag = None

    try:
        duo_robot, cfg = load_robot(args.config)
        if d1b_enabled:
            try:
                from telerobot.feetech_read_diag import FeetechReadDiag

                feetech_read_diag = FeetechReadDiag.install(duo_robot)
            except Exception:
                feetech_read_diag = None
        validate_windows_native_camera_sources(getattr(duo_robot, "cameras", None))
        persisted_runtime_settings = load_runtime_settings(RUNTIME_SETTINGS_PATH)
        startup_runtime_settings, startup_runtime_source = resolve_startup_runtime_settings(
            persisted_runtime_settings, cfg
        )
        if debug_logs:
            logger.debug(
                "runtime settings loaded source=%s path=%s values=%s",
                startup_runtime_source,
                RUNTIME_SETTINGS_PATH,
                startup_runtime_settings,
            )

        if getattr(args, "calibrate_only", False):
            try:
                duo_robot.connect()
                print(
                    "Calibration-only mode complete. Exiting before server/teleop starts."
                )
            finally:
                try:
                    duo_robot.disconnect()
                except Exception:
                    pass
            return

        # Initialize url_camera_readers before the WebSocket server is created so
        # the server holds a reference to the same dict. Readers are added later
        # (after arm/camera setup) and will be visible to the server via the shared
        # reference, since get_observation reads camera_readers lazily at request time.
        url_camera_readers = {}
        # Last source-frame forwarded to WebRTC for each manual reader.  The
        # control loop is intentionally much faster than the camera; retain the
        # latest frame in WebRTC instead of copying/converting the same image on
        # every control iteration.
        # Robot commands still follow the configured 30 Hz control cadence; camera
        # capture/delivery cadence must never be used as a control-rate substitute.
        streamed_camera_frame_ids = {}
        inference_only = os.getenv("TELEROBOT_INFERENCE_ONLY", "0") == "1"

        camera_server = setup_webxr_server(
            duo_robot,
            logger,
            dataset_configured=cfg.dataset is not None,
            cert_file=SSL_CERT_FILE,
            key_file=SSL_KEY_FILE,
            action_secret=action_secret,
            inference_only=inference_only,
        )
        # Shared with the WebSocket gripper protocol so VR/reset dispatch cannot
        # overlap the one confirmed command or its after-state verification.
        robot_action_lock = threading.RLock()
        teleop_device = setup_websocket_server(
            cert_file=SSL_CERT_FILE,
            key_file=SSL_KEY_FILE,
            robot=duo_robot,
            camera_readers=url_camera_readers,
            action_secret=action_secret,
            action_lock=robot_action_lock,
            local_only=inference_only,
            quest_capture_command_path=quest_capture_command_path,
        )
        controller = build_controller(duo_robot, cfg)
        # Apply the effective persisted tuple before any physical connect. The
        # controller method updates cfg, arm limits, and processors atomically;
        # this prevents the later robot handshake from resurrecting config
        # defaults over the dashboard's current values.
        startup_runtime_changed = apply_runtime_settings_to_controller(
            controller, startup_runtime_settings, phase="pre-connect"
        )
        if debug_logs:
            log_runtime_settings_applied(
                logger,
                phase="pre-connect",
                source=startup_runtime_source,
                changed=startup_runtime_changed,
                settings=startup_runtime_settings,
                baseline=runtime_settings_defaults_from_config(cfg),
            )
        if hasattr(teleop_device, "set_runtime_settings_defaults"):
            teleop_device.set_runtime_settings_defaults(startup_runtime_settings)
        # Haptics are a best-effort browser notification channel. The
        # controller remains fully functional when the channel is absent.
        if hasattr(controller, "set_haptic_event_sink"):
            controller.set_haptic_event_sink(teleop_device.publish_haptic_event)
        quest_capture = QuestMotionCapture(PROJECT_ROOT)
        if hasattr(controller, "soft_reset"):
            _reset_callback = controller.soft_reset
        else:
            def _reset_callback() -> None:
                print(
                    "soft reset unavailable; skipping Start-Pose reset (fail closed).",
                    flush=True,
                )
        teleop_device.configure_reset(
            _reset_callback,
            lambda: getattr(controller, "initial_obs", None),
        )

        def _move_to_dataset_pose(target_state):
            """Reuse the existing soft reset without changing its stored target."""
            _move_controller_to_dataset_pose(controller, target_state)

        teleop_device.configure_dataset_pose(_move_to_dataset_pose)
        dataset = setup_dataset(duo_robot, cfg, logger)

        # --- DUMMY MODE HARDWARE BYPASS ---
        original_input = builtins.input
        bridge_url_cameras_for_manual_read = {}
        wsl_cameras_for_manual_read = {}
        failed_wsl_readers = set()

        # Remove direct WSL cameras from duo_robot.cameras so they are never
        # opened by LeRobot in either dummy or real-arm mode. They are handled
        # by TeLeRobot's non-blocking LatestUrlCameraReader background readers.
        if getattr(duo_robot, "cameras", None):
            for cam_name, cam in list(duo_robot.cameras.items()):
                try:
                    source = camera_source_from_obj(cam)
                except Exception:
                    source = None
                if source is not None and not is_url_camera_source(source):
                    wsl_cameras_for_manual_read[cam_name] = cam
            for cam_name in wsl_cameras_for_manual_read:
                duo_robot.cameras.pop(cam_name, None)

        if args.dummy:
            builtins.input = original_input
            if debug_logs:
                log_message(logger, "Dummy Mode: skipped physical robot connection.")
        else:
            if not getattr(args, "calibrate_only", False) and not sys.stdin.isatty():
                builtins.input = auto_accept_existing_calibration

            connect_completed = False
            try:
                # Windows-native cameras arrive as HTTP/MJPEG URLs.
                # LeRobot's OpenCVCamera tries to set capture width/height/fourcc on connect(),
                # which can fail for URL streams. Temporarily remove URL cameras during
                # physical robot connection, then restore them so TeLeRobot's low-latency
                # URL reader handles them in the main camera streaming loop.
                if getattr(duo_robot, "cameras", None):
                    for cam_name, cam in list(duo_robot.cameras.items()):
                        try:
                            source = camera_source_from_obj(cam)
                        except Exception:
                            source = None

                        if is_url_camera_source(source):
                            bridge_url_cameras_for_manual_read[cam_name] = cam

                    for cam_name in bridge_url_cameras_for_manual_read:
                        duo_robot.cameras.pop(cam_name, None)

                    if bridge_url_cameras_for_manual_read:
                        log_message(
                            logger,
                            "Windows-native URL cameras will be opened by TeLeRobot's low-latency reader after arm connection.",
                        )

                duo_robot.connect()
                # Re-apply the same current tuple at the connect boundary so
                # a robot implementation that rebuilds arm state during its
                # handshake still receives the persisted settings.
                connected_runtime_changed = apply_runtime_settings_to_controller(
                    controller, startup_runtime_settings, phase="post-connect"
                )
                if debug_logs:
                    log_runtime_settings_applied(
                        logger,
                        phase="post-connect",
                        source=startup_runtime_source,
                        changed=connected_runtime_changed,
                        settings=startup_runtime_settings,
                        baseline=runtime_settings_defaults_from_config(cfg),
                    )
                connect_completed = True
            finally:
                # Keep Windows-native URL cameras out of duo_robot.cameras in real-arm mode.
                # LeRobot's SOFollower.is_connected includes camera connection state, and URL cameras
                # are intentionally handled by TeLeRobot's low-latency URL reader instead of LeRobot.
                # LeRobot may leave the motor bus partially marked connected
                # when its handshake fails (for example when the arm has no
                # power). Only a fully returned connect call owns disconnect.
                robot_connected = connect_completed and bool(
                    getattr(duo_robot, "is_connected", False)
                )
                teleop_connected = bool(getattr(teleop_device, "is_connected", False))

                builtins.input = original_input

                # Only raise the connection error when the connect attempt did not
                # already fail: during a KeyboardInterrupt (launcher SIGINT) this
                # raise would replace the in-flight exception with a traceback.
                if (
                    not robot_connected or not teleop_connected
                ) and sys.exc_info()[0] is None:
                    raise ValueError("Robot or teleop is not connected!")

        if cfg.use_rerun:
            init_rerun(session_name="vr_lerobot_teleop")

        # Temporarily remove all cameras from duo_robot.cameras so
        # robot.get_observation() reads only arm joint state. Direct
        # WSL cameras can fail during camera reads; this ensures startup
        # succeeds even with unstable cameras. Cameras are restored
        # immediately after the observation is captured.
        saved_cameras = {}
        if getattr(duo_robot, "cameras", None):
            for cam_name, cam in list(duo_robot.cameras.items()):
                if cam_name in bridge_url_cameras_for_manual_read:
                    continue
                # Re-remove WSL cameras in case duo_robot.connect() re-added them.
                if cam_name in wsl_cameras_for_manual_read:
                    duo_robot.cameras.pop(cam_name, None)
                    continue
                saved_cameras[cam_name] = duo_robot.cameras.pop(cam_name)

        try:
            controller.capture_initial_observations()
            if bridge_url_cameras_for_manual_read and debug_logs:
                log_message(
                    logger,
                    "Windows-native cameras: captured initial arm pose; URL cameras are handled by TeLeRobot's reader.",
                )
        except Exception as e:
            if args.dummy:
                if debug_logs:
                    log_message(
                        logger,
                        "Dummy Mode: Skipped capturing initial hardware observations.",
                    )
            else:
                raise e
        finally:
            for cam_name, cam in saved_cameras.items():
                duo_robot.cameras[cam_name] = cam

        recording = False
        finalized_dataset = False
        push_to_hub = cfg.dataset.push_to_hub if cfg.dataset else False

        def _publish_dataset_state() -> None:
            teleop_device.set_dataset_state(
                configured=dataset is not None,
                recording=recording,
                finalized=finalized_dataset,
                auto_return=bool(cfg.dataset.reset_after_recording) if cfg.dataset is not None else True,
            )

        _publish_dataset_state()

        def _reset_after_recording() -> None:
            if args.dummy:
                return
            logger.debug("reset.requested trigger=auto_after_episode")

            def reset_robot() -> None:
                with robot_action_lock:
                    if hasattr(controller, "soft_reset"):
                        controller.soft_reset()
                    else:
                        print(
                            "soft reset unavailable; skipping Start-Pose reset (fail closed).",
                            flush=True,
                        )

            _run_intentional_reset(teleop_device, reset_robot)

        # Real-arm bridge mode: URL cameras were removed from duo_robot.cameras so LeRobot
        # keeps the arm connected. Open them here with TeLeRobot's low-latency URL reader.
        if bridge_url_cameras_for_manual_read and not mock_cameras:
            for cam_name, cam in bridge_url_cameras_for_manual_read.items():
                try:
                    source = camera_source_from_obj(cam)

                    if is_url_camera_source(source):
                        if debug_logs:
                            log_message(
                                logger,
                                f"Windows-native camera service: opening low-latency reader for '{cam_name}'...",
                            )
                        reader = LatestUrlCameraReader(source, name=cam_name)
                        if reader.running:
                            url_camera_readers[cam_name] = reader
                            if debug_logs:
                                log_message(
                                    logger,
                                    f"Windows-native camera service: reader for '{cam_name}' opened.",
                                )
                        else:
                            log_message(
                                logger,
                                f"Windows-native camera service: reader for '{cam_name}' failed to open or timed out.",
                            )
                except Exception as e:
                    log_message(
                        logger,
                        f"Windows-native camera service: failed to open reader for '{cam_name}': {type(e).__name__}: {e}",
                    )

        # Open direct WSL cameras via LatestUrlCameraReader so camera reads
        # never block the teleop loop (the same pattern as Windows-native cameras).
        if wsl_cameras_for_manual_read and not mock_cameras:
            for cam_name, cam in list(wsl_cameras_for_manual_read.items()):
                try:
                    source = camera_source_from_obj(cam)
                    cam_cfg = cfg.cameras.get(cam_name)
                    reader = LatestUrlCameraReader(
                        source,
                        width=cam_cfg.width if cam_cfg else None,
                        height=cam_cfg.height if cam_cfg else None,
                        fps=cam_cfg.fps if cam_cfg else None,
                        fourcc=cam_cfg.fourcc if cam_cfg else None,
                        name=cam_name,
                    )
                    if reader.running:
                        url_camera_readers[cam_name] = reader
                        if debug_logs:
                            log_message(
                                logger, f"Direct WSL camera reader for '{cam_name}' opened."
                            )
                    else:
                        log_message(
                            logger,
                            f"Direct WSL camera reader for '{cam_name}' failed to open.",
                        )
                        wsl_cameras_for_manual_read.pop(cam_name, None)
                        failed_wsl_readers.add(cam_name)
                        duo_robot.cameras.pop(cam_name, None)
                except Exception as e:
                    log_message(
                        logger,
                        f"Direct WSL camera reader for '{cam_name}' failed: {type(e).__name__}: {e}",
                    )
                    wsl_cameras_for_manual_read.pop(cam_name, None)
                    failed_wsl_readers.add(cam_name)
                    duo_robot.cameras.pop(cam_name, None)

        # Dummy mode: connect cameras manually because robot.connect() is skipped.
        # Bridge URL cameras are opened through LatestUrlCameraReader (MJPEG via cv2.VideoCapture internally).
        # WSL cameras are handled above -- skip them here.
        if (
            getattr(args, "dummy", False)
            and not mock_cameras
            and getattr(duo_robot, "cameras", None)
        ):
            for cam_name, cam in duo_robot.cameras.items():
                try:
                    source = camera_source_from_obj(cam)

                    if cam_name in wsl_cameras_for_manual_read:
                        continue
                    if is_url_camera_source(source):
                        if debug_logs:
                            log_message(
                                logger,
                                f"Dummy Mode: opening low-latency URL camera reader for '{cam_name}'...",
                            )
                        reader = LatestUrlCameraReader(source, name=cam_name)
                        if reader.running:
                            url_camera_readers[cam_name] = reader
                            if debug_logs:
                                log_message(
                                    logger,
                                    f"Dummy Mode: URL camera reader for '{cam_name}' opened.",
                                )
                        else:
                            log_message(
                                logger,
                                f"Dummy Mode: failed to open URL camera reader for '{cam_name}'.",
                            )
                        continue

                    if hasattr(cam, "is_connected") and not cam.is_connected:
                        log_message(
                            logger, f"Dummy Mode: connecting camera '{cam_name}'..."
                        )
                        cam.connect(warmup=True)
                        log_message(logger, f"Dummy Mode: camera '{cam_name}' connected.")

                except Exception as e:
                    log_message(
                        logger,
                        f"Dummy Mode: failed to connect camera '{cam_name}': {type(e).__name__}: {e}",
                    )

        log_message(
            logger,
            "Starting teleop loop. Connect your VR headset to teleoperate the robot...",
        )
        loop_count = 0
        camera_fps_stats = {}
        recording_camera_cadence = {}
        # Filtered view of the recording cameras, rebuilt while recording.
        # Pre-initialized so the timing call below can always read it safely.
        recording_readers = {}
        # One grouped startup diagnostic after every camera bridge has a
        # measurement.  Normal mode shows one concise ready line plus the
        # low-fresh warning when needed; debug mode additionally shows the
        # full per-camera negotiated/backend/delivered/fresh diagnostic.
        camera_diagnostics_logged = False
        loop_timing = LoopTimingWindow(
            target_hz=float(cfg.fps), telemetry_enabled=True
        )
        last_reset_time = 0.0
        reset_action_active = False
        # Startup runtime settings were validated and applied before the robot
        # connect above. Treat the file as the current baseline here so the
        # polling loop does not apply the same generation a second time;
        # later mtime changes remain the explicit live-update mechanism.
        runtime_settings_mtime = (
            None
            if os.getenv(RUNTIME_SETTINGS_FRESH_ENV, "0") == "1"
            else runtime_settings_file_mtime(RUNTIME_SETTINGS_PATH)
        )
        last_runtime_settings_check = 0.0
        last_desktop_runtime_generation = None
        baseline_runtime = load_runtime_settings(RUNTIME_SETTINGS_PATH)
        if baseline_runtime.get("runtime_settings_source", "desktop") == "desktop":
            last_desktop_runtime_generation = baseline_runtime.get(
                "runtime_settings_generation", 0
            )
        last_capture_command_check = 0.0
        capture_sample_id = 0
        last_vr_runtime_settings = None
        last_vr_runtime_owner = None
        blocked_vr_runtime_marker = None
        robot_io_failures = 0
        robot_io_failure_limit = 5
        robot_link_first_failure_t = None
        last_command_before_resume = None
        pending_first_command_diagnostic = False
        controller_input_active = False
        teleop_loop_started = True
        # Bounded outage-diagnosis ring: ~3 s at 30 Hz (90 frames). One
        # compact snapshot per successful control frame; no per-frame
        # logging, no filesystem writes, no extra robot I/O here.
        frame_telemetry_ring = FrameTelemetryRing()
        telemetry_frame_index = 0
        telemetry_outage_state = {"telemetry_dump_written": False}

        while True:
            camera_server.inference_only = (
                inference_only or teleop_device.is_policy_active()
            )
            t0 = time.perf_counter()
            t_control = t_rerun = t_dataset = None
            input_metadata = None
            input_age_s = None
            input_stats = None
            command_path_started_ns = None
            current_capture_sample_id = None
            robot_read_s = robot_send_s = ik_s = command_path_s = None
            control_attempted = False
            control_completed = False
            result = None
            # Start-to-start loop cadence sampling for the timing line below.
            loop_timing.begin(t0)

            # The reader health pollers cache these snapshots, so collecting
            # them never blocks.  Wait for all cameras, then emit one summary
            # and (when needed) one warning naming only the affected cameras.
            if url_camera_readers and not camera_diagnostics_logged:
                diagnostic_parts = []
                ready_camera_names = []
                warning_parts = []
                all_diagnostics_ready = True
                for diag_name, diag_reader in url_camera_readers.items():
                    diag_health = (
                        diag_reader.get_bridge_health()
                        if hasattr(diag_reader, "get_bridge_health")
                        else None
                    )
                    if not (
                        isinstance(diag_health, dict)
                        and diag_health.get("capture_measurement_ready")
                        and diag_health.get("delivered_fps") is not None
                    ):
                        all_diagnostics_ready = False
                        break
                    try:
                        fresh_value = float(diag_health.get("capture_fps"))
                    except (TypeError, ValueError, OverflowError):
                        fresh_value = None
                    fresh_text = (
                        f", fresh {fresh_value:.1f} FPS"
                        if fresh_value is not None
                        else ", fresh unknown"
                    )
                    try:
                        delivered_diag_value = float(diag_health["delivered_fps"])
                    except (TypeError, ValueError, OverflowError):
                        delivered_diag_value = None
                    delivered_diag_text = (
                        f"{delivered_diag_value:.1f} FPS"
                        if delivered_diag_value is not None
                        else "unknown FPS"
                    )
                    diagnostic_parts.append(
                        f"{diag_name}: requested "
                        f"{diag_health.get('width')}x{diag_health.get('height')}"
                        f"@{diag_health.get('fps_target')}, negotiated "
                        f"{diag_health.get('actual_width')}x{diag_health.get('actual_height')}"
                        f"@{diag_health.get('actual_fps')} "
                        f"{diag_health.get('actual_fourcc', '')} "
                        f"(backend {diag_health.get('backend', '')}), delivered "
                        f"{delivered_diag_text}"
                        f"{fresh_text}"
                    )
                    ready_camera_names.append(diag_name)
                    try:
                        negotiated_value = float(diag_health.get("actual_fps"))
                    except (TypeError, ValueError, OverflowError):
                        negotiated_value = 0.0
                    if not negotiated_value > 0:
                        try:
                            negotiated_value = float(diag_health.get("fps_target"))
                        except (TypeError, ValueError, OverflowError):
                            negotiated_value = 0.0
                    if (
                        fresh_value is not None
                        and negotiated_value > 0
                        and fresh_value >= 0
                        and fresh_value < FRESH_RATE_WARNING_FPS
                        and fresh_value < 0.8 * negotiated_value
                    ):
                        warning_parts.append(
                            f"{diag_name} {fresh_value:.1f}/{negotiated_value:g}"
                        )

                if all_diagnostics_ready:
                    log_message(
                        logger,
                        "📷 Cameras ready: " + ", ".join(ready_camera_names),
                    )
                    if debug_logs:
                        log_message(
                            logger,
                            "📷 Cameras: " + "; ".join(diagnostic_parts),
                        )
                    if warning_parts:
                        log_message(
                            logger,
                            "⚠️ Low camera FPS: " + ", ".join(warning_parts) + ".",
                        )
                    camera_diagnostics_logged = True

            # Poll runtime teleop settings without reconnecting hardware/cameras.
            now_runtime_check = time.perf_counter()
            if now_runtime_check - last_runtime_settings_check >= 0.5:
                last_runtime_settings_check = now_runtime_check

                try:
                    current_mtime = (
                        RUNTIME_SETTINGS_PATH.stat().st_mtime
                        if RUNTIME_SETTINGS_PATH.exists()
                        else None
                    )
                except Exception:
                    current_mtime = None

                if (
                    current_mtime is not None
                    and current_mtime != runtime_settings_mtime
                ):
                    runtime_settings_mtime = current_mtime
                    # Marker-gated legacy migration: a marker-less legacy
                    # file must not re-apply its default Off after the
                    # one-time migration; a marker-present explicit Off
                    # still applies exactly.
                    runtime_settings = apply_legacy_runtime_schema_migration(
                        load_runtime_settings(RUNTIME_SETTINGS_PATH)
                    )
                    # Drop the abandoned pivot key from stale files and
                    # normalize the Arc mode to its canonical Off/On token;
                    # the published result/defaults below stay canonical too.
                    runtime_settings.pop("wrist_pivot_compensation", None)
                    runtime_settings["natural_wrist_arc"] = normalize_natural_wrist_arc(
                        runtime_settings.get("natural_wrist_arc", "Off")
                    )
                    # B7: the stored scheme/draft rides through conservatively
                    # normalized (an invalid Custom DRAFT is preserved
                    # verbatim; the EFFECTIVE config falls back to the
                    # Standard preset at apply time).  Unknown schemes stay
                    # conservative (-> Standard).
                    runtime_settings["control_scheme"] = normalize_control_scheme(
                        runtime_settings.get("control_scheme", "Standard")
                    )
                    desktop_bindings = normalize_control_bindings(
                        runtime_settings.get("control_bindings")
                    )
                    runtime_settings["control_bindings"] = (
                        dict(desktop_bindings)
                        if desktop_bindings is not None
                        else standard_control_bindings()
                    )
                    runtime_generation = runtime_settings.get(
                        "runtime_settings_generation", 0
                    )
                    runtime_source = runtime_settings.get(
                        "runtime_settings_source", "desktop"
                    )

                    workspace_scale = runtime_settings.get(
                        "workspace_scale",
                        getattr(cfg.teleop, "workspace_scale", "1:1 (Normal)"),
                    )
                    position_scale, rotation_scale = precision_mode_to_runtime_scales(
                        workspace_scale
                    )
                    gripper_trigger_mode = runtime_settings.get(
                        "gripper_trigger_mode",
                        getattr(
                            cfg.teleop, "gripper_trigger_mode", "Press Trigger to Open"
                        ),
                    )
                    motion_smoothing = runtime_settings.get(
                        "motion_smoothing",
                        getattr(cfg.teleop, "motion_smoothing", "Balanced"),
                    )
                    gripper_speed_mode = normalize_gripper_speed_mode(
                        runtime_settings.get(
                            "gripper_speed_mode",
                            getattr(cfg.teleop, "gripper_speed_mode", "Normal"),
                        )
                    )
                    wrist_roll_speed_mode = normalize_wrist_roll_speed_mode(
                        runtime_settings.get(
                            "wrist_roll_speed_mode",
                            getattr(cfg.teleop, "wrist_roll_speed_mode", "Normal"),
                        )
                    )

                    with robot_action_lock:
                        clamp_changed = False
                        clamp_error = None
                        if hasattr(controller, "update_runtime_clamps"):
                            try:
                                clamp_changed = controller.update_runtime_clamps(
                                    joint_movement_clamp=runtime_settings.get(
                                        "joint_movement_clamp"
                                    ),
                                    joint_movement_clamp_custom_deg=runtime_settings.get(
                                        "joint_movement_clamp_custom_deg"
                                    ),
                                    end_effector_movement_clamp=runtime_settings.get(
                                        "end_effector_movement_clamp"
                                    ),
                                    end_effector_movement_clamp_custom_cm=runtime_settings.get(
                                        "end_effector_movement_clamp_custom_cm"
                                    ),
                                )
                            except (TypeError, ValueError, OverflowError) as error:
                                clamp_error = error
                        runtime_changed = False
                        if clamp_error is None:
                            runtime_changed = controller.update_runtime_settings(
                                position_scale=position_scale,
                                rotation_scale=rotation_scale,
                                gripper_trigger_mode=gripper_trigger_mode,
                                motion_smoothing=motion_smoothing,
                                gripper_speed_scale=gripper_speed_scale_for_mode(
                                    gripper_speed_mode
                                ),
                                gripper_speed_mode=gripper_speed_mode,
                                wrist_roll_speed_scale=wrist_roll_speed_scale_for_mode(
                                    wrist_roll_speed_mode
                                ),
                                wrist_roll_speed_mode=wrist_roll_speed_mode,
                                natural_wrist_arc=(
                                    runtime_settings.get("natural_wrist_arc", "Off") == "On"
                                ),
                                # B7: the stored scheme/draft flows to the
                                # controller, which computes the EFFECTIVE
                                # config (Standard fallback for invalid
                                # drafts) and releases input exactly once on
                                # effective change.
                                control_scheme=normalize_control_scheme(
                                    runtime_settings.get("control_scheme", "Standard")
                                ),
                                control_bindings=(
                                    normalize_control_bindings(
                                        runtime_settings.get("control_bindings")
                                    )
                                    or standard_control_bindings()
                                ),
                            )
                        elif os.getenv("TELEROBOT_DEBUG", "0") == "1":
                            log_message(
                                logger,
                                f"⚠️ Ignored invalid live clamp settings: {type(clamp_error).__name__}: {clamp_error}",
                            )
                    apply_succeeded = clamp_error is None
                    write_runtime_settings_result(
                        runtime_settings,
                        applied=apply_succeeded,
                        source=runtime_source if runtime_source in ("desktop", "vr") else "desktop",
                        error=(
                            f"{type(clamp_error).__name__}: {clamp_error}"
                            if clamp_error is not None else None
                        ),
                    )
                    if runtime_source == "desktop":
                        last_desktop_runtime_generation = runtime_generation
                    if apply_succeeded and hasattr(teleop_device, "set_runtime_settings_defaults"):
                        teleop_device.set_runtime_settings_defaults(runtime_settings)
                        publish_state = getattr(
                            teleop_device, "publish_runtime_settings_state", None
                        )
                        if callable(publish_state):
                            publish_state(increment_revision=True)
                    if runtime_changed or clamp_changed:
                        desktop_controls_signature = _runtime_controls_signature(
                            workspace_scale=workspace_scale,
                            gripper_trigger_mode=gripper_trigger_mode,
                            motion_smoothing=motion_smoothing,
                            gripper_speed_mode=gripper_speed_mode,
                            wrist_roll_speed_mode=wrist_roll_speed_mode,
                            settings=runtime_settings,
                        )
                        if _should_emit_runtime_controls("desktop", desktop_controls_signature):
                            log_message(
                                logger,
                                f"⚙️ Runtime controls updated: {workspace_scale}, {gripper_trigger_mode}, smoothing={motion_smoothing}, gripper_speed={gripper_speed_mode}, wrist_roll_speed={wrist_roll_speed_mode}{_format_runtime_clamp_suffix(runtime_settings, cfg)}",
                            )

            # Apply runtime settings sent from the VR/web UI.
            vr_runtime_settings = getattr(teleop_device, "last_runtime_settings", None)
            if isinstance(vr_runtime_settings, dict):
                runtime_for_apply = vr_runtime_settings
                _vr_bindings = normalize_control_bindings(
                    vr_runtime_settings.get("control_bindings")
                )
                vr_runtime_tuple = (
                    vr_runtime_settings.get("workspace_scale"),
                    vr_runtime_settings.get("gripper_trigger_mode"),
                    vr_runtime_settings.get("motion_smoothing"),
                    vr_runtime_settings.get("gripper_speed_mode"),
                    vr_runtime_settings.get("wrist_roll_speed_mode"),
                    vr_runtime_settings.get("joint_movement_clamp"),
                    vr_runtime_settings.get("joint_movement_clamp_custom_deg"),
                    vr_runtime_settings.get("end_effector_movement_clamp"),
                    vr_runtime_settings.get("end_effector_movement_clamp_custom_cm"),
                    vr_runtime_settings.get("natural_wrist_arc"),
                    # B7: scheme conservatively normalized; bindings as a
                    # canonical string so the tuple stays hashable (it is
                    # nested into the blocked-marker tuple below).
                    normalize_control_scheme(
                        vr_runtime_settings.get("control_scheme", "Standard")
                    ),
                    json.dumps(_vr_bindings, sort_keys=True)
                    if _vr_bindings is not None
                    else json.dumps(standard_control_bindings(), sort_keys=True),
                )
                channel_conflict = False
                vr_owner = getattr(teleop_device, "_observation_owner", None)
                if (
                    vr_runtime_tuple != last_vr_runtime_settings
                    or vr_owner is not last_vr_runtime_owner
                ):
                    channel_runtime = apply_legacy_runtime_schema_migration(
                        load_runtime_settings(RUNTIME_SETTINGS_PATH)
                    )
                    # Older/browser clients can send a partial packet.  Keep
                    # the durable clamp tuple when applying and rewriting the
                    # shared file; the raw packet remains the ACK expectation
                    # so the server's one-in-flight handshake is unchanged.
                    runtime_for_apply = merge_runtime_settings_preserving_clamps(
                        vr_runtime_settings, channel_runtime, cfg
                    )
                    channel_source = channel_runtime.get("runtime_settings_source", "desktop")
                    channel_generation = channel_runtime.get("runtime_settings_generation", 0)
                    channel_conflict = (
                        channel_source == "desktop"
                        and channel_generation != last_desktop_runtime_generation
                    )
                    if channel_conflict:
                        # A desktop transaction owns the shared file/result
                        # channel until its apply result is published. Do not
                        # let an older VR packet overwrite that transaction.
                        marker = (id(vr_owner), vr_runtime_tuple, channel_generation)
                        if marker != blocked_vr_runtime_marker and hasattr(
                            teleop_device, "acknowledge_runtime_settings"
                        ):
                            teleop_device.acknowledge_runtime_settings(
                                websocket=vr_owner,
                                applied=False,
                                expected_settings=vr_runtime_settings,
                                reason="desktop_runtime_settings_pending",
                            )
                        blocked_vr_runtime_marker = marker
                # A rejected packet is intentionally not recorded as applied.
                # Keep retry eligibility tied to the owner as well as the
                # values, so a same-value packet from a new claimant is not
                # suppressed by the previous owner's observation.
                if (
                    (
                        vr_runtime_tuple != last_vr_runtime_settings
                        or vr_owner is not last_vr_runtime_owner
                    )
                    and not channel_conflict
                ):
                    blocked_vr_runtime_marker = None
                    workspace_scale = runtime_for_apply.get(
                        "workspace_scale",
                        getattr(cfg.teleop, "workspace_scale", "1:1 (Normal)"),
                    )
                    gripper_trigger_mode = runtime_for_apply.get(
                        "gripper_trigger_mode",
                        getattr(
                            cfg.teleop, "gripper_trigger_mode", "Press Trigger to Open"
                        ),
                    )
                    motion_smoothing = runtime_for_apply.get(
                        "motion_smoothing",
                        getattr(cfg.teleop, "motion_smoothing", "Balanced"),
                    )
                    gripper_speed_mode = normalize_gripper_speed_mode(
                        runtime_for_apply.get(
                            "gripper_speed_mode",
                            getattr(cfg.teleop, "gripper_speed_mode", "Normal"),
                        )
                    )
                    wrist_roll_speed_mode = normalize_wrist_roll_speed_mode(
                        runtime_for_apply.get(
                            "wrist_roll_speed_mode",
                            getattr(cfg.teleop, "wrist_roll_speed_mode", "Normal"),
                        )
                    )

                    position_scale, rotation_scale = precision_mode_to_runtime_scales(
                        workspace_scale
                    )

                    controller_kwargs = dict(
                        position_scale=position_scale,
                        rotation_scale=rotation_scale,
                        gripper_trigger_mode=gripper_trigger_mode,
                        motion_smoothing=motion_smoothing,
                        gripper_speed_scale=gripper_speed_scale_for_mode(
                            gripper_speed_mode
                        ),
                        gripper_speed_mode=gripper_speed_mode,
                        wrist_roll_speed_scale=wrist_roll_speed_scale_for_mode(
                            wrist_roll_speed_mode
                        ),
                        wrist_roll_speed_mode=wrist_roll_speed_mode,
                        natural_wrist_arc=(
                            runtime_for_apply.get("natural_wrist_arc", "Off") == "On"
                        ),
                        # B7: runtime_for_apply already rode through the
                        # conservative merge above (drafts preserved, unknown
                        # schemes -> Standard).  The controller computes the
                        # EFFECTIVE config and releases input exactly once
                        # on effective change.
                        control_scheme=normalize_control_scheme(
                            runtime_for_apply.get("control_scheme", "Standard")
                        ),
                        control_bindings=(
                            normalize_control_bindings(
                                runtime_for_apply.get("control_bindings")
                            )
                            or standard_control_bindings()
                        ),
                    )
                    # E1: controller_kwargs above already carries the canonical
                    # gripper/wrist scales and modes; no re-derivation here.

                    with robot_action_lock:
                        # Capture rollback objects only after taking the same
                        # lock used by reset/process, so a rebuild cannot
                        # detach the objects referenced by the snapshot.
                        clamp_snapshot = (
                            controller.runtime_clamp_snapshot()
                            if hasattr(controller, "runtime_clamp_snapshot")
                            else None
                        )
                        runtime_snapshot = (
                            controller.runtime_settings_snapshot()
                            if hasattr(controller, "runtime_settings_snapshot")
                            else None
                        )
                        clamp_changed = False
                        clamp_error = None
                        if hasattr(controller, "update_runtime_clamps"):
                            try:
                                clamp_changed = controller.update_runtime_clamps(
                                    joint_movement_clamp=runtime_for_apply.get(
                                        "joint_movement_clamp"
                                    ),
                                    joint_movement_clamp_custom_deg=runtime_for_apply.get(
                                        "joint_movement_clamp_custom_deg"
                                    ),
                                    end_effector_movement_clamp=runtime_for_apply.get(
                                        "end_effector_movement_clamp"
                                    ),
                                    end_effector_movement_clamp_custom_cm=runtime_for_apply.get(
                                        "end_effector_movement_clamp_custom_cm"
                                    ),
                                )
                            except (TypeError, ValueError, OverflowError) as error:
                                clamp_error = error
                        runtime_changed = False
                        if clamp_error is None:
                            runtime_changed = controller.update_runtime_settings(**controller_kwargs)
                        apply_succeeded = clamp_error is None
                        ack_succeeded = True
                        if hasattr(teleop_device, "acknowledge_runtime_settings"):
                            ack_succeeded = teleop_device.acknowledge_runtime_settings(
                                websocket=getattr(teleop_device, "_observation_owner", None),
                                applied=apply_succeeded,
                                expected_settings=vr_runtime_settings,
                                reason=(
                                    f"{type(clamp_error).__name__}: {clamp_error}"
                                    if clamp_error is not None else None
                                ),
                            )
                        if not apply_succeeded or not ack_succeeded:
                            if clamp_snapshot is not None:
                                controller.restore_runtime_clamps(clamp_snapshot)
                            if runtime_snapshot is not None and hasattr(
                                controller, "restore_runtime_settings"
                            ):
                                controller.restore_runtime_settings(runtime_snapshot)
                            if not ack_succeeded:
                                apply_succeeded = False
                    if apply_succeeded and (runtime_changed or clamp_changed):
                        vr_controls_signature = _runtime_controls_signature(
                            workspace_scale=workspace_scale,
                            gripper_trigger_mode=gripper_trigger_mode,
                            motion_smoothing=motion_smoothing,
                            gripper_speed_mode=gripper_speed_mode,
                            wrist_roll_speed_mode=wrist_roll_speed_mode,
                            settings=runtime_for_apply,
                        )
                        if _should_emit_runtime_controls("vr", vr_controls_signature):
                            log_message(
                                logger,
                                f"⚙️ VR runtime controls updated: {workspace_scale}, {gripper_trigger_mode}, smoothing={motion_smoothing}, gripper_speed={gripper_speed_mode or '(unchanged)'}, wrist_roll_speed={wrist_roll_speed_mode or '(unchanged)'}{_format_runtime_clamp_suffix(runtime_for_apply, cfg)}",
                            )

                    # Keep runtime_settings.yaml in sync so launcher/server state agrees.
                    try:
                        if not apply_succeeded:
                            raise ValueError("live clamp settings were rejected")
                        existing_runtime = load_runtime_settings(RUNTIME_SETTINGS_PATH)
                        runtime_generation = existing_runtime.get(
                            "runtime_settings_generation", 0
                        )
                        if (
                            isinstance(runtime_generation, int)
                            and not isinstance(runtime_generation, bool)
                        ):
                            runtime_generation += 1
                        else:
                            runtime_generation = 1
                        lines = (
                            "# Runtime teleop settings generated by VR/web UI\n"
                            f"runtime_settings_schema: {RUNTIME_SETTINGS_SCHEMA_VERSION}\n"
                            f"runtime_settings_generation: {runtime_generation}\n"
                            "runtime_settings_source: vr\n"
                            f'workspace_scale: "{workspace_scale}"\n'
                            f'gripper_trigger_mode: "{gripper_trigger_mode}"\n'
                            f'motion_smoothing: "{motion_smoothing}"\n'
                        )
                        if gripper_speed_mode is not None:
                            lines += f'gripper_speed_mode: "{gripper_speed_mode}"\n'
                        if wrist_roll_speed_mode is not None:
                            lines += f'wrist_roll_speed_mode: "{wrist_roll_speed_mode}"\n'
                        # Shelved reduced keys and the abandoned pivot key are
                        # never rewritten to the shared file.
                        runtime_for_apply.pop("reduced_wrist_orientation", None)
                        runtime_for_apply.pop("wrist_pivot_compensation", None)
                        lines += (
                            f'natural_wrist_arc: "{runtime_for_apply.get("natural_wrist_arc", "Off")}"\n'
                        )
                        # B7: the stored scheme/draft persists verbatim so
                        # launcher/server state agrees (values are already
                        # conservatively normalized above; entries escaped).
                        _vr_file_bindings = normalize_control_bindings(
                            runtime_for_apply.get("control_bindings")
                        )
                        if _vr_file_bindings is None:
                            _vr_file_bindings = standard_control_bindings()
                        lines += (
                            f'control_scheme: "{normalize_control_scheme(runtime_for_apply.get("control_scheme", "Standard"))}"\n'
                            + format_control_bindings_file_line(_vr_file_bindings)
                        )
                        for key in (
                            "joint_movement_clamp",
                            "joint_movement_clamp_custom_deg",
                            "end_effector_movement_clamp",
                            "end_effector_movement_clamp_custom_cm",
                        ):
                            if key in runtime_for_apply:
                                value = runtime_for_apply[key]
                                if isinstance(value, str):
                                    lines += f'{key}: "{value}"\n'
                                else:
                                    lines += f"{key}: {value}\n"
                        RUNTIME_SETTINGS_PATH.write_text(lines, encoding="utf-8")
                        runtime_settings_mtime = RUNTIME_SETTINGS_PATH.stat().st_mtime
                        result_settings = {
                            "runtime_settings_generation": runtime_generation,
                            "workspace_scale": workspace_scale,
                            "gripper_trigger_mode": gripper_trigger_mode,
                            "motion_smoothing": motion_smoothing,
                            "gripper_speed_mode": gripper_speed_mode,
                            "wrist_roll_speed_mode": wrist_roll_speed_mode,
                            "natural_wrist_arc": runtime_for_apply.get(
                                "natural_wrist_arc", "Off"
                            ),
                            "control_scheme": normalize_control_scheme(
                                runtime_for_apply.get("control_scheme", "Standard")
                            ),
                            "control_bindings": (
                                normalize_control_bindings(
                                    runtime_for_apply.get("control_bindings")
                                )
                                or standard_control_bindings()
                            ),
                            "joint_movement_clamp": runtime_for_apply.get(
                                "joint_movement_clamp", getattr(cfg, "joint_movement_clamp", "Medium")
                            ),
                            "joint_movement_clamp_custom_deg": runtime_for_apply.get(
                                "joint_movement_clamp_custom_deg", getattr(cfg, "joint_movement_clamp_custom_deg", 10.0)
                            ),
                            "end_effector_movement_clamp": runtime_for_apply.get(
                                "end_effector_movement_clamp", getattr(cfg, "end_effector_movement_clamp", "Medium")
                            ),
                            "end_effector_movement_clamp_custom_cm": runtime_for_apply.get(
                                "end_effector_movement_clamp_custom_cm", getattr(cfg, "end_effector_movement_clamp_custom_cm", 10.0)
                            ),
                        }
                        write_runtime_settings_result(
                            result_settings, applied=True, source="vr"
                        )
                    except Exception as e:
                        if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                            log_message(
                                logger,
                                f"Failed to sync VR runtime settings file: {type(e).__name__}: {e}",
                            )

                    if apply_succeeded:
                        last_vr_runtime_settings = vr_runtime_tuple
                        last_vr_runtime_owner = vr_owner
                elif not channel_conflict:
                    # Duplicate of the last applied packet from the same
                    # owner: nothing to mutate, but the server armed its
                    # one-in-flight guard on accept, so acknowledge the
                    # duplicate truthfully (it IS the applied state) to pop
                    # the guard. Skipping this ack latches the guard and the
                    # next distinct packet is rejected until disconnect.
                    if hasattr(teleop_device, "acknowledge_runtime_settings"):
                        teleop_device.acknowledge_runtime_settings(
                            websocket=vr_owner,
                            applied=True,
                            expected_settings=vr_runtime_settings,
                            reason=None,
                        )

            # Capture commands are one-shot files written by the desktop
            # supervisor.  Polling this management path does not touch the
            # controller or robot and keeps the normal loop structure intact.
            capture_poll_interval = 0.25 if quest_capture.active else 1.0
            if now_runtime_check - last_capture_command_check >= capture_poll_interval:
                last_capture_command_check = now_runtime_check
                try:
                    if quest_capture_command_path.exists():
                        command = yaml.safe_load(
                            quest_capture_command_path.read_text(encoding="utf-8")
                        ) or {}
                        quest_capture_command_path.unlink(missing_ok=True)
                        if isinstance(command, dict) and isinstance(command.get("enabled"), bool):
                            if command["enabled"] and not quest_capture.active:
                                capture_path = quest_capture.start(capture_context(cfg, controller))
                                log_message(logger, f"Quest capture started: {capture_path}")
                            elif not command["enabled"] and quest_capture.active:
                                capture_path = quest_capture.stop()
                                log_message(logger, f"Quest capture stopped: samples={quest_capture.sample_count} path={capture_path}")
                except Exception as exc:
                    log_message(logger, f"Quest capture command failed: {type(exc).__name__}: {exc}")

            # Desktop trace commands are one-shot files written by the
            # supervisor (POST /api/v1/teleop/trace). Polled beside the
            # quest-capture file; skipped entirely when Debug/D1B is off.
            if d1b_ring is not None:
                if now_runtime_check - last_trace_command_check >= 0.25:
                    last_trace_command_check = now_runtime_check
                    try:
                        document = read_teleop_trace_command(teleop_trace_command_path)
                        if document is not None:
                            action = document.get("action") if isinstance(document, dict) else None
                            if action in TELEOP_TRACE_ACTIONS:
                                apply_teleop_trace_action(
                                    action,
                                    d1b_ring=d1b_ring,
                                    teleop_device=teleop_device,
                                    trace_state=trace_state,
                                    runtime_dir="_runtime",
                                    logger=logger,
                                )
                            else:
                                log_message(logger, f"Ignoring unknown teleop trace command: {action!r}")
                            write_teleop_trace_status(
                                teleop_trace_status_path,
                                recording=trace_state["recording"],
                                session=trace_state.get("session", "idle"),
                                records=teleop_trace_session_record_count(d1b_ring, teleop_device, trace_state),
                                last_path=trace_state["last_path"],
                                logger=logger,
                            )
                            last_trace_status_write = now_runtime_check
                    except Exception as exc:
                        log_message(logger, f"Teleop trace command failed: {type(exc).__name__}: {exc}")
                if (
                    trace_state["recording"]
                    and now_runtime_check - last_trace_status_write >= 1.0
                ):
                    last_trace_status_write = now_runtime_check
                    try:
                        write_teleop_trace_status(
                            teleop_trace_status_path,
                            recording=True,
                            session=trace_state.get("session", "idle"),
                            records=teleop_trace_session_record_count(d1b_ring, teleop_device, trace_state),
                            last_path=trace_state["last_path"],
                            logger=logger,
                        )
                    except Exception as exc:
                        log_message(logger, f"Teleop trace status failed: {type(exc).__name__}: {exc}")

            # Get only the active owner's fresh teleop action. A timeout or
            # disconnect produces one transition, so mapper state is reset once.
            was_controller_input_active = controller_input_active
            vr_obs, controller_input_active = _fetch_controller_input(
                teleop_device, controller, controller_input_active, logger
            )
            if was_controller_input_active and not controller_input_active:
                # A release/reset transition is not a control sample.  Drop
                # the in-flight window so the final active metrics cannot be
                # paired with release/reset work from an inactive session.
                loop_timing.reset()
            metadata_reader = getattr(
                teleop_device, "get_last_consumed_input_metadata", None
            )
            if callable(metadata_reader):
                input_metadata = metadata_reader()
                if vr_obs is not None and isinstance(input_metadata, dict):
                    input_age_s = input_metadata.get("receive_age_s")
            counter_reader = getattr(teleop_device, "get_input_counters", None)
            if callable(counter_reader):
                input_stats = counter_reader()
            if vr_obs is not None:
                command_path_started_ns = time.perf_counter_ns()
                if quest_capture is not None and quest_capture.active:
                    capture_sample_id += 1
                    current_capture_sample_id = capture_sample_id
                    quest_capture.record(
                        {
                            "kind": "input",
                            "sample_id": current_capture_sample_id,
                            "sequence": input_metadata.get("sequence") if isinstance(input_metadata, dict) else None,
                            "controller_observation": vr_obs,
                            "input_metadata": input_metadata,
                            "action": vr_obs.get("action") if isinstance(vr_obs, dict) else None,
                        }
                    )
            camera_frames = {}

            if vr_obs is None:
                pass
            else:
                if not controller_input_active:
                    # Start a fresh compatible window when input resumes;
                    # startup/no-fresh iterations are not control samples.
                    loop_timing.reset()
                    first_sequence = (
                        vr_obs.get("sequence")
                        if isinstance(vr_obs, dict)
                        else "unknown"
                    )
                    # The resume sequence is reported once by the concise
                    # first-command event below (paired 1:1 via
                    # pending_first_command_diagnostic), not here.
                    sent_reader = getattr(controller, "last_sent_action", None)
                    try:
                        last_command_before_resume = (
                            sent_reader() if callable(sent_reader) else None
                        )
                    except Exception:
                        last_command_before_resume = None
                    pending_first_command_diagnostic = True
                controller_input_active = True
                action_str = vr_obs.get("action", "none")

                if action_str == "reset":
                    now_reset = time.perf_counter()

                    if recording and not reset_action_active:
                        try:
                            _close_episode_before_reset(
                                dataset,
                                logger,
                                discard=False,
                                reset_after_recording=cfg.dataset.reset_after_recording,
                                reset_callback=_reset_after_recording,
                            )
                        except Exception as e:
                            log_message(
                                logger,
                                f"Episode save failed; reset was not started: {type(e).__name__}: {e}",
                            )
                        else:
                            cadence_summary = format_recording_camera_cadence(
                                recording_camera_cadence
                            )
                            if cadence_summary:
                                log_message(logger, cadence_summary)
                            recording_camera_cadence.clear()
                            recording = False
                            loop_timing.reset()
                            _publish_dataset_state()
                            last_reset_time = now_reset
                        reset_action_active = True
                        continue

                    # Safety guard:
                    # Accept reset only on the rising edge of a reset action,
                    # and never more often than once every 8 seconds.
                    reset_allowed = _reset_request_allowed(
                        recording=recording,
                        reset_action_active=reset_action_active,
                        elapsed_s=now_reset - last_reset_time,
                    )

                    reset_action_active = True

                    if reset_allowed:
                        last_reset_time = now_reset
                        logger.debug(
                            f"reset.requested trigger=vr_action recording={recording}",
                        )
                        if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                            log_message(logger, "🔄 Reset action accepted.")
                        if not args.dummy:
                            def reset_robot():
                                with robot_action_lock:
                                    if hasattr(controller, "soft_reset"):
                                        controller.soft_reset()
                                    else:
                                        print(
                                            "soft reset unavailable; skipping Start-Pose reset (fail closed).",
                                            flush=True,
                                        )

                            _run_intentional_reset(teleop_device, reset_robot)
                            # Reset work is a session boundary, not a normal
                            # teleop control sample.  Do not mix its duration
                            # into the next active window.
                            loop_timing.reset()
                            # The next accepted observation starts a fresh
                            # control session after the reset transition.
                            controller_input_active = False
                    else:
                        if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                            log_message(
                                logger, "Ignored repeated/reset-cooldown reset action."
                            )
                elif action_str == "start_episode" and teleop_device.is_policy_active():
                    log_message(
                        logger,
                        "Start Episode ignored: stop autonomous policy control first.",
                    )
                elif action_str == "start_episode" and dataset is None:
                    log_message(logger, "Start Episode ignored: no dataset is configured.")
                elif action_str == "start_episode" and finalized_dataset:
                    log_message(
                        logger,
                        "Start Episode ignored: the dataset is already finalized. Restart the server to record more episodes.",
                    )
                elif action_str == "start_episode" and not recording:
                    log_message(
                        logger,
                        f"🔴 Recording episode...",
                    )
                    recording = True
                    recording_camera_cadence.clear()
                    loop_timing.reset()
                    for reader in url_camera_readers.values():
                        reader.reset_recording_queue()
                    _publish_dataset_state()
                    # Clear per-session diagnostics for the new episode
                    if hasattr(dataset, "_record_error_reported"):
                        dataset._record_error_reported = False
                    if hasattr(dataset, "_shape_warned"):
                        dataset._shape_warned.clear()
                elif action_str == "stop_episode" and recording:
                    try:
                        _close_episode_before_reset(
                            dataset,
                            logger,
                            discard=False,
                            reset_after_recording=cfg.dataset.reset_after_recording,
                            reset_callback=_reset_after_recording,
                        )
                    except Exception as e:
                        log_message(
                            logger,
                            f"Episode save failed; reset was not started: {type(e).__name__}: {e}",
                        )
                    else:
                        cadence_summary = format_recording_camera_cadence(
                            recording_camera_cadence
                        )
                        if cadence_summary:
                            log_message(logger, cadence_summary)
                        recording_camera_cadence.clear()
                        recording = False
                        loop_timing.reset()
                        _publish_dataset_state()
                elif action_str == "discard_episode" and recording:
                    try:
                        _close_episode_before_reset(
                            dataset,
                            logger,
                            discard=True,
                            reset_after_recording=cfg.dataset.reset_after_recording,
                            reset_callback=_reset_after_recording,
                        )
                    except Exception as e:
                        log_message(
                            logger,
                            f"Episode discard failed; reset was not started: {type(e).__name__}: {e}",
                        )
                    else:
                        recording = False
                        loop_timing.reset()
                        _publish_dataset_state()
                elif action_str == "save_dataset" and recording:
                    log_message(
                        logger,
                        "Finalize Dataset blocked while an episode is recording. Save or discard the episode first.",
                    )
                elif action_str == "save_dataset" and _finalize_request_allowed(
                    recording=recording, finalized=finalized_dataset
                ):
                    finalize_dataset(dataset, push_to_hub, logger)
                    finalized_dataset = True
                    _publish_dataset_state()
                elif action_str in {
                    "start_episode",
                    "stop_episode",
                    "discard_episode",
                    "save_dataset",
                }:
                    # Repeated/invalid dataset-control pulses never fall through
                    # into the robot teleoperation processor.
                    pass
                else:
                    if action_str != "reset":
                        reset_action_active = False

                    if not args.dummy:
                        control_attempted = True
                        try:
                            with robot_action_lock:
                                # F6 stale-input safety: a re-consumed frame
                                # (fresh is False) keeps holding its absolute
                                # inputs, but the control copy must not
                                # re-integrate velocity/incremental inputs.
                                # The sanitizer copies, so the retained vr_obs
                                # above (raw capture, telemetry) is untouched.
                                control_obs = vr_obs
                                if (
                                    isinstance(input_metadata, dict)
                                    and input_metadata.get("fresh") is False
                                ):
                                    control_obs = sanitize_stale_controller_observation(
                                        vr_obs
                                    )
                                result = controller.process_vr_observation(control_obs)
                        except (ConnectionError, TimeoutError) as error:
                            robot_io_failures += 1
                            if robot_io_failures == 1:
                                robot_link_first_failure_t = time.perf_counter()
                                log_message(
                                    logger,
                                    f"Robot communication interrupted (error={type(error).__name__} new_outage=true failures={robot_io_failures}); motor commands are paused while the backend retries.",
                                )
                                # First-failure detail stays at DEBUG: full
                                # exception message, known configured serial
                                # port(s) (never probed), operation context,
                                # and outage count.
                                try:
                                    _telemetry_ports = {
                                        str(side): getattr(arm, "port", None)
                                        for side, arm in getattr(cfg, "arms", {}).items()
                                    }
                                except Exception:
                                    _telemetry_ports = {}
                                logger.debug(
                                    "robot.io_first_failure op=process_vr_observation "
                                    "error=%s detail=%s port=%s failures=%s",
                                    type(error).__name__,
                                    str(error),
                                    _telemetry_ports,
                                    robot_io_failures,
                                )
                                # Dump the bounded telemetry ring ONCE per
                                # process on the first new outage. Retries and
                                # later outages never re-dump
                                # (telemetry_dump_written flag). The helper
                                # swallows all errors and DEBUG-logs them, so
                                # a telemetry failure can never prevent the
                                # safe-stop path below; the outer guard is
                                # belt-and-braces.
                                try:
                                    try_write_outage_dump_once(
                                        frame_telemetry_ring,
                                        telemetry_outage_state,
                                        runtime_dir=str(PROJECT_ROOT / "_runtime"),
                                        extra={
                                            "error": type(error).__name__,
                                            "detail": str(error),
                                            "failures": robot_io_failures,
                                            "port": _telemetry_ports,
                                            "op": "process_vr_observation",
                                        },
                                        logger=logger,
                                    )
                                except Exception:
                                    pass

                            if recording:
                                try:
                                    discard_active_episode(dataset, logger)
                                except Exception as discard_error:
                                    log_message(
                                        logger,
                                        f"Failed to discard interrupted episode: {type(discard_error).__name__}: {discard_error}",
                                    )
                                    recording = False
                                    _publish_dataset_state()
                                    break
                                recording = False
                                loop_timing.reset()
                                _publish_dataset_state()

                            if robot_io_failures >= robot_io_failure_limit:
                                log_message(
                                    logger,
                                    f"Robot communication did not recover after 5 attempts (failures={robot_io_failures}). Stopping the backend safely; check arm power and USB before restarting.",
                                )
                                loop_timing.note(
                                    work_s=time.perf_counter() - t0,
                                    quest_age_s=input_age_s,
                                    input_stats=input_stats,
                                    control_attempted=True,
                                    control_completed=False,
                                )
                                # D4B: the failed tick never reaches the
                                # export drain; drop partial read state so it
                                # cannot leak into the next tick. Never
                                # disturbs control/shutdown.
                                try:
                                    if feetech_read_diag is not None:
                                        feetech_read_diag.discard_pending()
                                except Exception:
                                    pass
                                break

                            loop_timing.note(
                                work_s=time.perf_counter() - t0,
                                quest_age_s=input_age_s,
                                input_stats=input_stats,
                                control_attempted=True,
                                control_completed=False,
                            )
                            time.sleep(0.25)
                            # D4B: same discard as the trip path above; the
                            # retried tick never drains.
                            try:
                                if feetech_read_diag is not None:
                                    feetech_read_diag.discard_pending()
                            except Exception:
                                pass
                            continue
                        else:
                            if robot_io_failures:
                                if robot_link_first_failure_t is not None:
                                    outage_s = (
                                        time.perf_counter() - robot_link_first_failure_t
                                    )
                                    log_message(
                                        logger,
                                        f"Robot communication restored (outage_s={outage_s:.2f}).",
                                    )
                                else:
                                    log_message(logger, "Robot communication restored.")
                                robot_io_failures = 0
                                robot_link_first_failure_t = None
                        t_control = time.perf_counter()
                        timing_reader = getattr(
                            controller, "last_teleop_timing_ns", None
                        )
                        timing_ns = timing_reader() if callable(timing_reader) else None
                        # D4C passive read of the same-tick Present_Position
                        # reuse outcome; copied, never held, never disturbs
                        # control.
                        present_pos_reuse = None
                        try:
                            reuse_reader = getattr(
                                controller, "last_present_pos_reuse", None
                            )
                            reuse_state = reuse_reader() if callable(reuse_reader) else None

                            def _reuse_entry(entry):
                                if not isinstance(entry, dict):
                                    return None
                                return {
                                    "present_pos_reused": entry.get("reused"),
                                    "reuse_age_ms": entry.get("age_ms"),
                                    "reuse_fallback_reason": entry.get("fallback_reason"),
                                }

                            if isinstance(reuse_state, dict) and (
                                "left" in reuse_state or "right" in reuse_state
                            ):
                                present_pos_reuse = {
                                    side: _reuse_entry(reuse_state.get(side))
                                    for side in ("left", "right")
                                }
                            elif isinstance(reuse_state, dict):
                                present_pos_reuse = _reuse_entry(reuse_state)
                        except Exception:
                            present_pos_reuse = None
                        if timing_ns is not None and len(timing_ns) == 3:
                            robot_read_s, ik_s, robot_send_s = (
                                value / 1_000_000_000.0 for value in timing_ns
                            )
                        if command_path_started_ns is not None:
                            command_path_s = (
                                time.perf_counter_ns() - command_path_started_ns
                            ) / 1_000_000_000.0

                        if result is not None:
                            control_completed = True
                            obs, action = result
                            telemetry_frame_index += 1
                            # Background D1B collection: memory-only append whenever
                            # the ring exists, independent of the explicit
                            # desktop session (a Stop never disables this).
                            if d1b_ring is not None:
                                try:
                                    now_ns = time.perf_counter_ns()
                                    sequence = input_metadata.get("sequence") if isinstance(input_metadata, dict) else None
                                    fresh = input_metadata.get("fresh") if isinstance(input_metadata, dict) else None
                                    skipped_since_previous = None
                                    if fresh and isinstance(sequence, int) and isinstance(d1b_last_fresh_sequence, int):
                                        skipped_since_previous = max(0, sequence - d1b_last_fresh_sequence - 1)
                                    if fresh and isinstance(sequence, int):
                                        d1b_last_fresh_sequence = sequence
                                    stage_reader = getattr(controller, "last_d1b_processor_timings_ns", None)
                                    stages = stage_reader() if callable(stage_reader) else {}
                                    arc_gain = stages.get("arc_gain") or {
                                        side: values.get("arc_gain", {})
                                        for side, values in stages.items()
                                        if side in ("left", "right") and isinstance(values, dict)
                                    }
                                    if isinstance(stages.get("processor_total"), int):
                                        processor_total_ms = stages["processor_total"] / 1_000_000.0
                                        stage_ms = {key: value / 1_000_000.0 for key, value in stages.items() if key not in ("processor_total", "arc_gain") and isinstance(value, int)}
                                    else:
                                        processor_total_ms = {
                                            side: values.get("processor_total", 0) / 1_000_000.0
                                            for side, values in stages.items()
                                            if side in ("left", "right") and isinstance(values, dict)
                                        }
                                        stage_ms = {
                                            side: {key: value / 1_000_000.0 for key, value in values.items() if key != "arc_gain" and isinstance(value, int)}
                                            for side, values in stages.items()
                                            if side in ("left", "right") and isinstance(values, dict)
                                        }
                                    ee_reader = getattr(controller, "last_ee_clamp_observations", None)
                                    ee_observations = ee_reader() if callable(ee_reader) else {}
                                    # E1 session modes for the tick record (best
                                    # effort; any failure is swallowed by the
                                    # surrounding guard so telemetry never
                                    # disturbs control).
                                    try:
                                        _tick_precision_by_side = controller.last_precision_by_side()
                                        tick_precision_active = (
                                            isinstance(_tick_precision_by_side, dict)
                                            and any(
                                                value is True
                                                for value in _tick_precision_by_side.values()
                                            )
                                        )
                                    except Exception:
                                        tick_precision_active = False
                                    try:
                                        tick_gripper_speed = getattr(
                                            controller, "_runtime_gripper_speed_mode", "Normal"
                                        )
                                        if not isinstance(tick_gripper_speed, str):
                                            tick_gripper_speed = "Normal"
                                    except Exception:
                                        tick_gripper_speed = "Normal"
                                    try:
                                        tick_wrist_speed = getattr(
                                            controller, "_runtime_wrist_roll_speed_mode", "Normal"
                                        )
                                        if not isinstance(tick_wrist_speed, str):
                                            tick_wrist_speed = "Normal"
                                    except Exception:
                                        tick_wrist_speed = "Normal"
                                    # D4B passive read of the per-tick Feetech
                                    # attempt buffer; clears it for the next
                                    # tick and can never disturb control.
                                    feetech_reads = None
                                    try:
                                        if feetech_read_diag is not None:
                                            feetech_reads = feetech_read_diag.tick_records()
                                    except Exception:
                                        feetech_reads = None
                                    d1b_ring.append({
                                        "kind": "control_tick",
                                        "sequence": sequence,
                                        "fresh": fresh,
                                        "accepted_to_tick_ms": input_age_s * 1000.0 if isinstance(input_age_s, (int, float)) else None,
                                        "skipped_since_previous_consumed_new_sequence": skipped_since_previous,
                                        "post_send_interval_ms": (now_ns - d1b_last_tick_ns) / 1_000_000.0 if d1b_last_tick_ns is not None else None,
                                        "command_path_over_target_period_ms": max(0.0, (command_path_s - (1.0 / float(cfg.fps))) * 1000.0) if command_path_s is not None else None,
                                        "perf_counter_ns": now_ns,
                                        "robot_get_observation_ms": robot_read_s * 1000.0 if robot_read_s is not None else None,
                                        "processor_total_ms": processor_total_ms if stages else (ik_s * 1000.0 if ik_s is not None else None),
                                        "processor_stages_ms": stage_ms,
                                        "send_action_and_feedback_ms": robot_send_s * 1000.0 if robot_send_s is not None else None,
                                        "command_path_ms": command_path_s * 1000.0 if command_path_s is not None else None,
                                        "input_fresh": fresh,
                                        "arc_gain": arc_gain,
                                        "ee_clamp_observations": ee_observations,
                                        "feetech_reads": feetech_reads,
                                        "present_pos_reuse": present_pos_reuse,
                                        "precision_mode_active": tick_precision_active,
                                        "selected_gripper_speed": tick_gripper_speed,
                                        "selected_wrist_roll_speed": tick_wrist_speed,
                                    })
                                    d1b_last_tick_ns = now_ns
                                except Exception:
                                    pass
                            # One compact telemetry snapshot per successful
                            # control frame. Values are copied (never held by
                            # reference); any failure is swallowed silently so
                            # telemetry can never disturb control or log spam.
                            try:
                                frame_telemetry_ring.append(
                                    build_frame_snapshot(
                                        frame_index=telemetry_frame_index,
                                        vr_obs=vr_obs,
                                        input_metadata=input_metadata,
                                        controller=controller,
                                        cfg=cfg,
                                        action=action,
                                        timing_s={
                                            "robot_read": robot_read_s,
                                            "processor": ik_s,
                                            "robot_send": robot_send_s,
                                            "command_path": command_path_s,
                                        },
                                        monotonic_s=time.monotonic(),
                                    )
                                )
                            except Exception:
                                pass
                            if pending_first_command_diagnostic:
                                pending_first_command_diagnostic = False
                                try:
                                    per_joint_delta = None
                                    if isinstance(action, dict) and isinstance(
                                        last_command_before_resume, dict
                                    ):
                                        per_joint_delta = {}
                                        for key in action:
                                            if key in last_command_before_resume:
                                                try:
                                                    per_joint_delta[key] = float(
                                                        action[key]
                                                    ) - float(
                                                        last_command_before_resume[key]
                                                    )
                                                except (TypeError, ValueError):
                                                    continue
                                        if not per_joint_delta:
                                            per_joint_delta = None
                                    diag_sent_reader = getattr(
                                        controller, "last_sent_action", None
                                    )
                                    diag_sent = (
                                        diag_sent_reader()
                                        if callable(diag_sent_reader)
                                        else None
                                    )
                                    diag_clamped, diag_clamped_joints = (
                                        action_clamp_summary(action, diag_sent)
                                    )
                                    diag_ee_reader = getattr(
                                        controller,
                                        "last_ee_clamp_observations",
                                        None,
                                    )
                                    diag_ee_obs = (
                                        diag_ee_reader()
                                        if callable(diag_ee_reader)
                                        else {}
                                    )
                                    diag_ee_clamped = "unknown"
                                    if isinstance(diag_ee_obs, dict):
                                        for info in diag_ee_obs.values():
                                            if isinstance(info, dict) and isinstance(
                                                info.get("ee_clamped"), bool
                                            ):
                                                diag_ee_clamped = info.get("ee_clamped")
                                                break
                                    # First-requested vs CURRENT measured joints and
                                    # first-sent vs measured: near-zero means the
                                    # resume held the live pose (no stale catch-up).
                                    # Measured joints come from the obs already
                                    # returned above, numeric-filtered the same way
                                    # as the capture path.
                                    try:
                                        diag_measured = robot_state_observation(obs)
                                    except Exception:
                                        diag_measured = None
                                    if not isinstance(diag_measured, dict):
                                        diag_measured = None
                                    first_req_vs_meas = None
                                    if isinstance(action, dict) and isinstance(
                                        diag_measured, dict
                                    ):
                                        first_req_vs_meas = {}
                                        for key in action:
                                            if key in diag_measured:
                                                try:
                                                    first_req_vs_meas[key] = float(
                                                        action[key]
                                                    ) - float(diag_measured[key])
                                                except (TypeError, ValueError):
                                                    continue
                                        if not first_req_vs_meas:
                                            first_req_vs_meas = None
                                    first_sent_vs_meas = None
                                    if isinstance(diag_sent, dict) and isinstance(
                                        diag_measured, dict
                                    ):
                                        first_sent_vs_meas = {}
                                        for key in diag_sent:
                                            if key in diag_measured:
                                                try:
                                                    first_sent_vs_meas[key] = float(
                                                        diag_sent[key]
                                                    ) - float(diag_measured[key])
                                                except (TypeError, ValueError):
                                                    continue
                                        if not first_sent_vs_meas:
                                            first_sent_vs_meas = None
                                    # Neutral vs engaged resume frame: this block only
                                    # knows what the stored packets claim. Report
                                    # it truthfully as frame_enabled/enabled_sides.
                                    # Note: first_sent_vs_meas is an estimate
                                    # against that cycle's observation, not a
                                    # synchronized servo displacement measurement.
                                    diag_frame = "neutral"
                                    diag_enabled_sides = []
                                    try:
                                        if isinstance(vr_obs, dict):
                                            for diag_side in ("left", "right"):
                                                diag_packet = vr_obs.get(diag_side)
                                                if isinstance(
                                                    diag_packet, dict
                                                ) and bool(diag_packet.get("enabled")):
                                                    diag_enabled_sides.append(diag_side)
                                            if diag_enabled_sides:
                                                diag_frame = "enabled"
                                    except Exception:
                                        diag_frame = "neutral"
                                        diag_enabled_sides = []
                                    if "left" in diag_enabled_sides and "right" in diag_enabled_sides:
                                        diag_enabled_sides_str = "both"
                                    elif len(diag_enabled_sides) == 1:
                                        diag_enabled_sides_str = diag_enabled_sides[0]
                                    else:
                                        diag_enabled_sides_str = "none"
                                    diag_frame_enabled = 1 if diag_enabled_sides else 0
                                    # Presentation-only summary: the per-joint
                                    # maps above stay out of the terminal but
                                    # are preserved verbatim as ONE structured
                                    # ``rearm_detail`` event in the Teleop
                                    # Trace ring (appended below).
                                    max_abs_delta = None
                                    for _delta_map in (per_joint_delta, first_req_vs_meas, first_sent_vs_meas):
                                        if not isinstance(_delta_map, dict):
                                            continue
                                        for _delta_value in _delta_map.values():
                                            try:
                                                _magnitude = abs(float(_delta_value))
                                            except (TypeError, ValueError):
                                                continue
                                            if max_abs_delta is None or _magnitude > max_abs_delta:
                                                max_abs_delta = _magnitude
                                    logger.debug(
                                        "control.rearmed safely seq=%s frame=%s max_abs_delta=%s clamped=%s ee_clamped=%s",
                                        first_sequence,
                                        diag_frame,
                                        f"{max_abs_delta:.3f}" if max_abs_delta is not None else "unknown",
                                        diag_clamped,
                                        diag_ee_clamped,
                                    )
                                    # Teleop Trace detail (one-shot): preserve
                                    # the full per-joint diagnostic maps as ONE
                                    # structured ring event. Terminal output
                                    # stays the concise scalar line above;
                                    # this append is memory-only (no FS, no
                                    # per-tick work, no control changes).
                                    try:
                                        if d1b_ring is not None:
                                            d1b_ring.append({
                                                "kind": "rearm_detail",
                                                "sequence": first_sequence,
                                                "perf_counter_ns": time.perf_counter_ns(),
                                                "frame": diag_frame,
                                                "frame_enabled": diag_frame_enabled,
                                                "enabled_sides": list(diag_enabled_sides) if isinstance(diag_enabled_sides, (list, tuple)) else diag_enabled_sides,
                                                "per_joint_delta": per_joint_delta,
                                                "first_req_vs_meas": first_req_vs_meas,
                                                "first_sent_vs_meas": first_sent_vs_meas,
                                                "clamped": diag_clamped,
                                                "clamped_joints": list(diag_clamped_joints) if isinstance(diag_clamped_joints, (list, tuple)) else diag_clamped_joints,
                                                "ee_clamped": diag_ee_clamped,
                                            })
                                    except Exception:
                                        pass
                                except Exception:
                                    pass
                            if quest_capture is not None and quest_capture.active:
                                sent_action_reader = getattr(
                                    controller, "last_sent_action", None
                                )
                                sent_action = (
                                    sent_action_reader()
                                    if callable(sent_action_reader)
                                    else None
                                )
                                clamped, clamped_joints = action_clamp_summary(
                                    action, sent_action
                                )
                                ee_observations_reader = getattr(
                                    controller, "last_ee_clamp_observations", None
                                )
                                ee_observations = (
                                    ee_observations_reader()
                                    if callable(ee_observations_reader)
                                    else {}
                                )
                                capture_sides = (
                                    (controller.arm_name,)
                                    if hasattr(controller, "arm_name")
                                    else ("left", "right")
                                )
                                # E2.1 per-tick discrimination fields
                                # (diagnostic-only, capture-active ticks
                                # only). Every source below is an in-scope
                                # local or a passive copy — zero robot/bus
                                # reads — so capture-off behavior is
                                # bit-identical (this whole block is skipped
                                # when capture is inactive).
                                joint_clamp_delta_tick = joint_clamp_delta(
                                    action, sent_action
                                )
                                joint_clamp_limit_tick = None
                                try:
                                    live_limits = getattr(
                                        cfg, "max_relative_target", None
                                    )
                                    if isinstance(live_limits, dict) and live_limits:
                                        joint_clamp_limit_tick = {
                                            str(motor): float(limit)
                                            for motor, limit in live_limits.items()
                                        }
                                except Exception:
                                    joint_clamp_limit_tick = None
                                configured_fps_tick = None
                                try:
                                    configured_fps_tick = float(
                                        getattr(cfg, "fps", None)
                                    )
                                except Exception:
                                    configured_fps_tick = None
                                tick_perf_ns = time.perf_counter_ns()
                                present_pos_reuse_tick = None
                                try:
                                    if isinstance(present_pos_reuse, dict):
                                        if ("left" in present_pos_reuse
                                                or "right" in present_pos_reuse):
                                            present_pos_reuse_tick = {
                                                side: dict(present_pos_reuse.get(side))
                                                if isinstance(
                                                    present_pos_reuse.get(side), dict)
                                                else None
                                                for side in ("left", "right")
                                            }
                                        else:
                                            present_pos_reuse_tick = dict(
                                                present_pos_reuse)
                                except Exception:
                                    present_pos_reuse_tick = None
                                for side in capture_sides:
                                    packet = vr_obs.get(side) if isinstance(vr_obs, dict) else None
                                    if isinstance(packet, dict):
                                        ee_info = ee_observations.get(side, {})
                                        quest_capture.record(
                                            {
                                                "kind": "result",
                                                "sample_id": current_capture_sample_id,
                                                "sequence": input_metadata.get("sequence") if isinstance(input_metadata, dict) else None,
                                                "replay_time_s": input_metadata.get("consumed_at") if isinstance(input_metadata, dict) else None,
                                                "side": side,
                                                "controller_observation": packet,
                                                "robot_observation": robot_state_observation(obs),
                                                "live_action": action,
                                                "sent_action": sent_action,
                                                "clamped": clamped,
                                                "clamped_joints": clamped_joints,
                                                "joint_clamp_delta": joint_clamp_delta_tick,
                                                "joint_clamp_limit_tick": joint_clamp_limit_tick,
                                                "configured_fps": configured_fps_tick,
                                                "tick_perf_ns": tick_perf_ns,
                                                "present_pos_reuse": present_pos_reuse_tick,
                                                "ee_clamped": ee_info.get("ee_clamped"),
                                                "ee_target_before": ee_info.get("target_before"),
                                                "ee_target_after": ee_info.get("target_after"),
                                                "ee_clamped_distance_m": ee_info.get("clamped_distance_m"),
                                                "timing_s": {
                                                    "robot_read": robot_read_s,
                                                    "processor": ik_s,
                                                    "robot_send": robot_send_s,
                                                    "command_path": command_path_s,
                                                },
                                            }
                                        )
                            for cam_name in duo_robot.cameras:
                                if cam_name in obs:
                                    camera_frames[cam_name] = obs[cam_name]

                            if cfg.use_rerun:
                                log_rerun_data(observation=obs, action=action)

                            t_rerun = time.perf_counter()

                            if recording:
                                obs_for_record = dict(obs)
                                recording_readers = recording_readers_for_cameras(
                                    url_camera_readers,
                                    bridge_url_cameras_for_manual_read,
                                    wsl_cameras_for_manual_read,
                                )
                                (
                                    sampled_frames,
                                    sampled_camera_frame_ids,
                                    sampled_camera_statuses,
                                ) = read_recording_camera_batch(
                                    recording_readers,
                                )
                                for cam_name in recording_readers:
                                        frame = sampled_frames.get(cam_name)
                                        if frame is not None:
                                            frame = cv2.cvtColor(
                                                frame, cv2.COLOR_BGR2RGB
                                            )
                                            # Resize if actual frame shape doesn't match expected dataset feature
                                            feat_key = f"observation.images.{cam_name}"
                                            if (
                                                dataset is not None
                                                and feat_key in dataset.features
                                            ):
                                                feat_shape = dataset.features[
                                                    feat_key
                                                ].get("shape")
                                                if feat_shape and len(feat_shape) == 3:
                                                    expected_h, expected_w = (
                                                        feat_shape[0],
                                                        feat_shape[1],
                                                    )
                                                    actual_h, actual_w = frame.shape[:2]
                                                    if (actual_h, actual_w) != (
                                                        expected_h,
                                                        expected_w,
                                                    ):
                                                        if not getattr(
                                                            dataset, "_shape_warned", {}
                                                        ).get(cam_name):
                                                            log_message(
                                                                logger,
                                                                f"Resizing camera '{cam_name}' frames from ({actual_h},{actual_w}) to ({expected_h},{expected_w}) to match dataset schema. Consider using a supported camera resolution.",
                                                            )
                                                            if not hasattr(
                                                                dataset, "_shape_warned"
                                                            ):
                                                                dataset._shape_warned = {}
                                                            dataset._shape_warned[
                                                                cam_name
                                                            ] = True
                                                        frame = cv2.resize(
                                                            frame,
                                                            (expected_w, expected_h),
                                                        )
                                        else:
                                            if debug_logs:
                                                log_message(
                                                    logger,
                                                    f"Recording: camera '{cam_name}' reader returned no frame, using black placeholder",
                                                )
                                            cam_cfg = cfg.cameras.get(cam_name)
                                            h = cam_cfg.height if cam_cfg else 480
                                            w = cam_cfg.width if cam_cfg else 640
                                            frame = np.zeros((h, w, 3), dtype=np.uint8)
                                        obs_for_record[cam_name] = frame
                                try:
                                    record_step(dataset, cfg, obs_for_record, action)
                                    t_dataset = time.perf_counter()
                                    update_recording_camera_cadence(
                                        recording_camera_cadence,
                                        recording_readers,
                                        sampled_camera_frame_ids,
                                        sampled_camera_statuses,
                                    )
                                except Exception as e:
                                    if not getattr(
                                        dataset, "_record_error_reported", False
                                    ):
                                        log_message(
                                            logger,
                                            f"Dataset record error: {type(e).__name__}: {e}",
                                        )
                                        dataset._record_error_reported = True
                                    try:
                                        discard_active_episode(dataset, logger)
                                    except Exception as discard_error:
                                        log_message(
                                            logger,
                                            f"Failed to discard incomplete episode: {type(discard_error).__name__}: {discard_error}",
                                        )
                                    recording = False
                                    loop_timing.reset()
                                    _publish_dataset_state()
                        else:
                            # D4B: a None result means the tick produced no
                            # export drain; drop any partial read state so it
                            # cannot leak into the next tick. Never disturbs
                            # control.
                            try:
                                if feetech_read_diag is not None:
                                    feetech_read_diag.discard_pending()
                            except Exception:
                                pass

            # Camera streaming
            if mock_cameras:
                for cam_name in duo_robot.cameras.keys():
                    frame = make_mock_camera_frame(cam_name, loop_count)
                    update_camera_fps_estimate(camera_fps_stats, cam_name, frame)
                    camera_server.update_camera_frame(cam_name, frame)
            else:
                stream_cameras = {}
                if getattr(duo_robot, "cameras", None):
                    stream_cameras.update(duo_robot.cameras)
                if bridge_url_cameras_for_manual_read:
                    stream_cameras.update(bridge_url_cameras_for_manual_read)
                if wsl_cameras_for_manual_read:
                    stream_cameras.update(wsl_cameras_for_manual_read)

                for cam_name, cam in stream_cameras.items():
                    if cam_name in failed_wsl_readers:
                        continue
                    try:
                        if cam_name in url_camera_readers:
                            reader = url_camera_readers[cam_name]
                            frame, frame_id = reader.read_latest_after(
                                streamed_camera_frame_ids.get(cam_name)
                            )
                            if frame is not None:
                                streamed_camera_frame_ids[cam_name] = frame_id
                                update_camera_fps_estimate(
                                    camera_fps_stats, cam_name, frame
                                )
                                # This is the measured WSL ingress rate from
                                # the bridge.  It is intentionally not capped
                                # to the configured recording profile.
                                camera_fps_stats.setdefault(cam_name, {})[
                                    "reader_fps"
                                ] = reader.get_reader_fps()
                                camera_server.update_camera_frame(cam_name, frame)
                            continue

                        source = camera_source_from_obj(cam)
                        if is_url_camera_source(source):
                            reader = LatestUrlCameraReader(source, name=cam_name)
                            if reader.running:
                                url_camera_readers[cam_name] = reader
                            continue

                        # Defensive: never route WSL cameras through the content path
                        if (
                            cam_name in wsl_cameras_for_manual_read
                            or cam_name in failed_wsl_readers
                        ):
                            continue

                        if hasattr(cam, "is_connected") and not cam.is_connected:
                            continue

                        frame = (
                            camera_frames.get(cam_name)
                            if camera_frames
                            else cam.async_read(timeout_ms=15000)
                        )

                        # LeRobot OpenCV camera frames are RGB, while WebXRServer.update_frame()
                        # normalizes OpenCV-style BGR input to RGB for WebRTC.
                        # Convert physical/LeRobot camera frames back to BGR here so the
                        # existing WebXR normalization does not swap red/blue channels.
                        try:
                            if frame is not None:
                                frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
                        except Exception:
                            pass

                        update_camera_fps_estimate(camera_fps_stats, cam_name, frame)
                        camera_server.update_camera_frame(cam_name, frame)

                    except Exception as e:
                        if os.getenv("TELEROBOT_DEBUG", "0") == "1":
                            log_message(
                                logger,
                                f"Camera read failed for {cam_name}: {type(e).__name__}: {e}",
                            )

            t_camera = time.perf_counter()

            loop_count += 1
            manual_camera_names = (
                set(bridge_url_cameras_for_manual_read.keys())
                | set(wsl_cameras_for_manual_read.keys())
                | set(failed_wsl_readers)
                | set(url_camera_readers.keys())
            )
            # Fold this iteration's timing samples into the rolling window on
            # every loop, but only consume-and-clear them (``take``) on the
            # iterations that actually emit a timing line.  ``take`` already
            # folds in the current iteration, so the emission branch must not
            # also ``note`` it or the last iteration would be double-counted.
            timing_work_s = time.perf_counter() - t0
            timing_control_s = (t_control - t0) if t_control is not None else None
            timing_record_s = (
                t_dataset - (t_rerun or t_control or t0)
                if t_dataset is not None
                else None
            )
            timing_camera_s = t_camera - (t_dataset or t_rerun or t_control or t0)
            capture_progress = (
                (True, quest_capture.sample_count, max(0.0, time.monotonic() - quest_capture.started_monotonic))
                if quest_capture is not None
                and quest_capture.active
                and quest_capture.started_monotonic is not None
                else (False, 0, None)
            )
            if loop_count % TIMING_INTERVAL == 0:
                ee_clamp_event_reader = getattr(controller, "ee_clamp_event_count", None)
                ee_clamp_events = int(ee_clamp_event_reader()) if callable(ee_clamp_event_reader) else None
                # Single consume-and-clear per emission (take folds in the
                # current iteration; never also note it). The same result
                # feeds the log line AND the headset telemetry push below,
                # so both surfaces describe the identical window.
                timing_take = loop_timing.take(
                    work_s=timing_work_s,
                    control_s=timing_control_s,
                    record_s=timing_record_s,
                    camera_s=timing_camera_s,
                    quest_age_s=input_age_s,
                    ik_s=ik_s,
                    robot_read_s=robot_read_s,
                    robot_send_s=robot_send_s,
                    command_path_s=command_path_s,
                    input_stats=input_stats,
                    control_attempted=control_attempted,
                    control_completed=control_completed,
                )
                # Retain the last valid window for the single teleop-stop
                # summary emitted in the ``finally:`` block.  Display-only
                # retention: the WebXR push below keeps its own cadence and
                # data source untouched.
                _take_metrics = timing_take.get("teleop_metrics")
                if teleop_metrics_have_samples(_take_metrics):
                    last_valid_teleop_metrics = dict(_take_metrics)
                maybe_log_loop_timing(
                    logger,
                    loop_count,
                    t0,
                    t_control,
                    t_rerun,
                    t_camera,
                    camera_fps_stats,
                    manual_camera_names=manual_camera_names,
                    t_dataset=t_dataset,
                    recording=recording,
                    dataset_sampled_rates=(
                        recording_camera_sampled_rates(recording_camera_cadence)
                        if recording
                        else None
                    ),
                    camera_delivery_stats=(
                        _camera_delivery_stats_from_readers(recording_readers)
                        if recording
                        else None
                    ),
                    capture_active=capture_progress[0],
                    capture_samples=capture_progress[1],
                    capture_duration_s=capture_progress[2],
                    ee_clamp_events=ee_clamp_events,
                    **timing_take,
                )
                # Headset Testing-tab telemetry: reuse the already-computed
                # window above (no second timing computation). Emission lives
                # on this TIMING_INTERVAL branch, so the push is <=1 Hz by
                # construction (100 loops ≈ 3.3 s at 30 Hz). Gated on the
                # diagnostics ring: nothing is pushed while Debug/D1B is off.
                if d1b_ring is not None and teleop_device is not None:
                    try:
                        _telemetry_metrics = (timing_take.get("teleop_metrics") or {})
                        _telemetry_valid = (
                            isinstance(_telemetry_metrics.get("actual_hz"), (int, float))
                            or isinstance(_telemetry_metrics.get("work_ms"), (int, float))
                        )
                        _capture_path = (
                            str(quest_capture.path)
                            if quest_capture is not None and quest_capture.path is not None
                            else None
                        )
                        teleop_device.publish_teleop_telemetry({
                            "active": bool(_telemetry_valid),
                            "teleop_metrics": dict(_telemetry_metrics),
                            "capture": {
                                "active": bool(capture_progress[0]),
                                "samples": int(capture_progress[1]),
                                "duration_s": capture_progress[2],
                                "path": _capture_path,
                            },
                        })
                    except Exception:
                        pass
            else:
                loop_timing.note(
                    work_s=timing_work_s,
                    control_s=timing_control_s,
                    record_s=timing_record_s,
                    camera_s=timing_camera_s,
                    quest_age_s=input_age_s,
                    ik_s=ik_s,
                    robot_read_s=robot_read_s,
                    robot_send_s=robot_send_s,
                    command_path_s=command_path_s,
                    input_stats=input_stats,
                    control_attempted=control_attempted,
                    control_completed=control_completed,
                )

            precise_sleep(max(1.0 / cfg.fps - (time.perf_counter() - t0), 0.0))

    except KeyboardInterrupt:
        if teleop_loop_started:
            log_message(logger, "\nStopping teleop...")
        else:
            log_message(
                logger,
                "Server startup cancelled. Partially started resources were released.",
            )
    finally:
        # D4B: drop any partial read state so shutdown export/diagnostics
        # never see a stale tick. Diagnostic-only; can never disturb
        # shutdown.
        try:
            if feetech_read_diag is not None:
                feetech_read_diag.discard_pending()
        except Exception:
            pass
        if quest_capture is not None and quest_capture.active:
            try:
                capture_path = quest_capture.stop()
                log_message(logger, f"Quest capture stopped: samples={quest_capture.sample_count} path={capture_path}")
            except Exception as exc:
                log_message(logger, f"Quest capture close failed: {type(exc).__name__}: {exc}")
        # Teleop-stop summary: exactly one display-only line from the last
        # valid sample.  Guarded by ``teleop_loop_started`` (never on a
        # cancelled startup) and by the retained sample (never when no
        # valid window was observed).  The ``Teleop summary`` prefix is
        # ignored by ``RuntimeTelemetry.consume`` by design.
        if teleop_loop_started and last_valid_teleop_metrics is not None:
            try:
                _teleop_summary = format_teleop_summary(last_valid_teleop_metrics)
            except Exception:
                _teleop_summary = None
            if _teleop_summary:
                log_message(logger, _teleop_summary)
        # Also runs when startup was cancelled before every resource
        # existed: skip what was never created so partial startup is
        # released resource by resource.
        shutdown_errors = []
        if teleop_device is not None:
            teleop_device.clear_controller_input()
        if controller_input_active and controller is not None:
            try:
                controller.release_teleop_input()
            except Exception:
                pass
        for reader in url_camera_readers.values():
            try:
                reader.release()
            except Exception:
                pass
        try:
            if recording and dataset is not None:
                try:
                    discard_active_episode(dataset, logger)
                except Exception as e:
                    shutdown_errors.append(f"active episode: {type(e).__name__}: {e}")
                    log_message(
                        logger,
                        f"Failed to discard active episode during shutdown: {type(e).__name__}: {e}",
                    )
            if dataset is not None and not finalized_dataset:
                try:
                    finalize_dataset(dataset, push_to_hub, logger)
                except Exception as e:
                    shutdown_errors.append(f"dataset finalization: {type(e).__name__}: {e}")
                    log_message(logger, f"Failed to finalize dataset during shutdown: {type(e).__name__}: {e}")
        finally:
            # The CLI owns these background services, so an ordinary loop
            # exit (or a cancelled startup) must release their ports and
            # the robot connection as well. Disconnect the arm only when
            # the connect stage actually reported a connected robot.
            if teleop_device is not None:
                try:
                    asyncio.run(teleop_device.disconnect())
                except Exception as e:
                    shutdown_errors.append(f"WebSocket server: {type(e).__name__}: {e}")
                    log_message(
                        logger,
                        f"Failed to stop WebSocket server during shutdown: {type(e).__name__}: {e}",
                    )
            if camera_server is not None:
                try:
                    camera_server.stop()
                except Exception as e:
                    shutdown_errors.append(f"WebXR server: {type(e).__name__}: {e}")
                    log_message(
                        logger,
                        f"Failed to stop WebXR server during shutdown: {type(e).__name__}: {e}",
                    )
            if not args.dummy and robot_connected and duo_robot is not None:
                try:
                    duo_robot.disconnect()
                except Exception as e:
                    shutdown_errors.append(f"robot: {type(e).__name__}: {e}")
                    log_message(
                        logger,
                        f"Failed to disconnect robot during shutdown: {type(e).__name__}: {e}",
                    )
            if d1b_ring is not None:
                dump_d1b_teleop_trace(
                    d1b_ring, teleop_device, runtime_dir="_runtime", logger=logger
                )
            if not shutdown_errors:
                log_message(logger, "✅ TeLeRobot shut down correctly. Recording, cameras, servers, and robot resources are released.")


if __name__ == "__main__":
    main()

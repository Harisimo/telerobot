"""WSL entry point for the real-browser teleop harness.

Runs the REAL backend stack against a REAL browser page over a REAL
websocket, with fake hardware only:

Real: ``WebSocketServer(use_ssl=False)`` (ownership, rearm, sequence,
runtime-settings accept, reset suppression,
stale-action suppression, loss transitions), ``SingleController`` with the
real ``build_vr_to_arm_processor`` + ``build_kinematics`` pipeline and the
real ``update_runtime_settings`` effective-mapping transaction, and the
real ``acknowledge_runtime_settings`` handshake.

Fake: :class:`FakeRobotActionSink` (records every outbound action; never
touches serial), logic-free wall-clock pacing (the browser drives frame
rate; only FRESH frames dispatch -- the same duplicate elision the
logic-clock harness documents).

Faithful minimum of the real teleop loop (``src/telerobot/cli.py``):
``last_runtime_settings`` -> ``controller.update_runtime_settings`` ->
``server.acknowledge_runtime_settings`` -> ``get_fresh_observation`` ->
``consume_input_loss_transition`` -> ``controller.release_teleop_input``
-> ``controller.process_vr_observation`` (one robot action per fresh
frame).  SHORTCUTS (documented): shared-file sync
(``runtime_settings.yaml`` read/write) and the result-file writer are
skipped; clamp updates are not exercised (clamps stay ``Off``); dataset /
capture / camera / telemetry / haptic paths are skipped; duplicate
dispatch of an already-consumed frame is elided; the reset callback
(``soft_reset`` trajectory) is NOT executed (reset is recorded +
suppressed + released, exactly like ``backend_stack``).

Every received frame, runtime transaction, dispatch, robot action, loss,
and reset is appended as JSONL to ``--log`` for the suite's invariant
checks.  Prints ``BROWSER-SERVE-READY port=<n>`` on stdout when serving;
handles SIGTERM/SIGINT for orchestrator cleanup.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.integration.teleop import no_hardware  # noqa: E402
from tests.integration.teleop.backend_stack import (  # noqa: E402
    arm_cfg,
    gripper_speed_scale_for_mode,
    normalize_gripper_speed_mode,
    normalize_wrist_roll_speed_mode,
    position_scales,
    run_server,
    teleop_cfg,
    wrist_roll_speed_scale_for_mode,
)
from tests.integration.teleop.fake_robot import FakeRobotActionSink  # noqa: E402

from telerobot.control_bindings import (  # noqa: E402
    effective_control_config,
    normalize_control_bindings,
    normalize_control_scheme,
    standard_control_bindings,
)
from telerobot.controller.controller import SingleController  # noqa: E402
from telerobot.server.websocket_server import WebSocketServer  # noqa: E402


def translate_path(raw):
    """Map a Windows ``C:\\...`` log path to its WSL ``/mnt/c/...`` form."""
    text = str(raw)
    if len(text) >= 3 and text[1] == ":" and text[2] in ("\\", "/"):
        drive = text[0].lower()
        rest = text[2:].replace("\\", "/")
        return f"/mnt/{drive}{rest}"
    return text


def freeze_settings(settings):
    try:
        return json.dumps(settings, sort_keys=True, default=str)
    except Exception:
        return repr(settings)


class JsonlLog:
    def __init__(self, path):
        self.handle = open(path, "a", encoding="utf-8", buffering=1)

    def write(self, entry):
        entry = dict(entry)
        entry.setdefault("t", time.time())
        self.handle.write(json.dumps(entry, default=str) + "\n")

    def close(self):
        try:
            self.handle.close()
        except Exception:
            pass


def packet_summary(packet):
    try:
        right = (packet or {}).get("right") or {}
        return {
            "enabled": bool(right.get("enabled")),
            "trigger": float(right.get("trigger", 0.5)),
            "joystickX": float(right.get("joystickX", 0.0)),
            "pos": [float(v) for v in (right.get("pos") or [0.0, 0.0, 0.0])],
        }
    except Exception:
        return {"unparseable": True}


async def serve_forever(args):
    log = JsonlLog(translate_path(args.log))
    shutdown = asyncio.Event()

    loop = asyncio.get_running_loop()
    for signame in ("SIGTERM", "SIGINT"):
        try:
            loop.add_signal_handler(
                getattr(signal, signame), shutdown.set
            )
        except Exception:
            pass

    with no_hardware.guard():
        server_ref = {}
        robot = FakeRobotActionSink(immediate_follow=True)
        cfg = SimpleNamespace(
            arms={"right": arm_cfg()},
            teleop=teleop_cfg(),
            joint_movement_clamp="Off",
            end_effector_movement_clamp="Off",
        )
        controller = SingleController(robot, cfg)
        stats = {
            "frames": 0, "accepted": 0, "rejected": 0,
            "dispatched": 0, "controller_rejected": 0,
            "resets": 0, "losses": 0, "releases": 0,
            "applies": 0, "acks": 0, "errors": 0,
        }

        original_release = controller.release_teleop_input

        def counted_release(*a, **k):
            stats["releases"] += 1
            robot.record_release(reason="controller_release")
            return original_release(*a, **k)

        controller.release_teleop_input = counted_release

        async def on_server(real):
            # Own the server's send-back loop (mirrors production's
            # _run_server_thread wiring, which is the only place _loop is
            # set): without this, acknowledge_runtime_settings returns True
            # but the ack is never transmitted to the page.
            real._loop = asyncio.get_running_loop()
            orig_store = real._store_controller_observation
            orig_accept = real._accept_runtime_settings
            orig_release = real._release_controller_input

            def wrapped_store(data, websocket):
                try:
                    seq = data.get("sequence") if isinstance(data, dict) else None
                    action = data.get("action") if isinstance(data, dict) else None
                except Exception:
                    seq, action = None, None
                accepted = orig_store(data, websocket)
                stats["frames"] += 1
                stats["accepted" if accepted else "rejected"] += 1
                try:
                    log.write({
                        "kind": "frame",
                        "seq": seq,
                        "action": action,
                        "accepted": bool(accepted),
                        "owner_id": id(websocket),
                        "is_owner": real._observation_owner is websocket,
                        "left": (data.get("left") if isinstance(data, dict) else None),
                        "right": (data.get("right") if isinstance(data, dict) else None),
                    })
                except Exception:
                    pass
                return accepted

            def wrapped_accept(data, websocket):
                accepted = orig_accept(data, websocket)
                try:
                    log.write({
                        "kind": "runtime",
                        "phase": "accepted" if accepted else "rejected",
                        "owner_id": id(websocket),
                        "packet": dict(data) if isinstance(data, dict) else data,
                    })
                except Exception:
                    pass
                return accepted

            def wrapped_release(websocket, intentional=False):
                result = orig_release(websocket, intentional=intentional)
                try:
                    log.write({
                        "kind": "socket_release",
                        "intentional": bool(intentional),
                        "released": bool(result),
                        "owner_id": id(websocket),
                    })
                except Exception:
                    pass
                return result

            real._store_controller_observation = wrapped_store
            real._accept_runtime_settings = wrapped_accept
            real._release_controller_input = wrapped_release
            server_ref["server"] = real

        faults = {}
        for item in args.fault or []:
            if "=" in item:
                key, _, value = item.partition("=")
                key, value = key.strip(), value.strip()
                try:
                    faults[key] = float(value) if "." in value else int(value)
                except ValueError:
                    faults[key] = value
            else:
                faults[item.strip()] = True

        ws_server, bound = await run_server(
            port=args.port, event_log_path=None,
            faults=faults, seed=args.seed, on_server=on_server,
        )
        real = server_ref["server"]
        log.write({"kind": "ready", "port": bound, "faults": faults, "seed": args.seed})
        print(f"BROWSER-SERVE-READY port={bound}", flush=True)

        last_key = None
        logged_records = 0

        async def pump_loop():
            nonlocal last_key, logged_records
            poll_s = max(0.001, float(args.poll_ms) / 1000.0)
            while not shutdown.is_set():
                try:
                    # -- runtime settings apply + ack (mirrors cli.py VR branch)
                    cur = real.last_runtime_settings
                    owner = real._observation_owner
                    if cur is not None and owner is not None:
                        key = (id(owner), freeze_settings(cur))
                        if key != last_key:
                            before = dict(real.last_runtime_settings or {})
                            position_scale, rotation_scale = position_scales(
                                cur.get("workspace_scale"))
                            speed_mode = normalize_gripper_speed_mode(
                                cur.get("gripper_speed_mode", "Normal"))
                            wrist_mode = normalize_wrist_roll_speed_mode(
                                cur.get("wrist_roll_speed_mode", "Normal"))
                            changed = controller.update_runtime_settings(
                                position_scale=position_scale,
                                rotation_scale=rotation_scale,
                                gripper_trigger_mode=cur.get(
                                    "gripper_trigger_mode", "Press Trigger to Open"),
                                motion_smoothing=cur.get("motion_smoothing", "Off"),
                                gripper_speed_scale=gripper_speed_scale_for_mode(speed_mode),
                                gripper_speed_mode=speed_mode,
                                wrist_roll_speed_scale=wrist_roll_speed_scale_for_mode(wrist_mode),
                                wrist_roll_speed_mode=wrist_mode,
                                control_scheme=normalize_control_scheme(
                                    cur.get("control_scheme", "Standard")),
                                control_bindings=(
                                    normalize_control_bindings(cur.get("control_bindings"))
                                    or standard_control_bindings()
                                ),
                            )
                            ok = real.acknowledge_runtime_settings(
                                websocket=owner, applied=True,
                                expected_settings=cur, reason=None,
                            )
                            stats["applies"] += 1
                            stats["acks"] += 1 if ok else 0
                            robot.record_settings(
                                before=before, after=dict(cur), changed=changed)
                            try:
                                eff = effective_control_config(
                                    cur.get("control_scheme", "Standard"),
                                    cur.get("control_bindings"),
                                )
                                effective = {"scheme": eff[0],
                                             "bindings": dict(eff[1]),
                                             "fallback": bool(eff[2])}
                            except Exception:
                                effective = {"error": True}
                            log.write({
                                "kind": "apply",
                                "changed": bool(changed),
                                "ack_ok": bool(ok),
                                "owner_id": id(owner),
                                "settings": dict(cur),
                                "effective": effective,
                            })
                            if ok:
                                last_key = (
                                    id(real._observation_owner),
                                    freeze_settings(real.last_runtime_settings),
                                )
                        elif key == last_key:
                            # Duplicate of the last applied packet from the
                            # same owner: nothing to mutate, but the server
                            # armed its one-in-flight guard on accept, so
                            # acknowledge the duplicate truthfully (it IS the
                            # applied state) to pop the guard. Skipping this
                            # ack latches the guard and the next distinct
                            # packet is rejected until disconnect. Mirrors
                            # production cli.py; no re-apply and no apply
                            # log entry (a repeat acknowledge finds no armed
                            # guard and sends nothing further).
                            try:
                                dup_ok = real.acknowledge_runtime_settings(
                                    websocket=owner, applied=True,
                                    expected_settings=cur, reason=None,
                                )
                            except Exception:
                                dup_ok = False
                            stats["acks"] += 1 if dup_ok else 0
                    # -- teleop dispatch (mirrors cli._fetch_controller_input)
                    vr_obs = real.get_fresh_observation()
                    if real.consume_input_loss_transition():
                        vr_obs = None
                        controller.release_teleop_input()
                        robot.record_release(reason="input_loss")
                        stats["losses"] += 1
                        log.write({"kind": "loss"})
                    if vr_obs is not None:
                        try:
                            meta = real.get_last_consumed_input_metadata() or {}
                        except Exception:
                            meta = {}
                        fresh = meta.get("fresh", True)
                        action_str = vr_obs.get("action", "none")
                        if action_str not in (None, "none"):
                            if fresh and action_str == "reset":
                                stats["resets"] += 1
                                robot.record_reset(
                                    sequence=vr_obs.get("sequence"), owner="browser")
                                real.begin_reset_suppression()
                                try:
                                    pass
                                finally:
                                    real.end_reset_suppression()
                                controller.release_teleop_input()
                                log.write({
                                    "kind": "reset_seen",
                                    "seq": vr_obs.get("sequence"),
                                })
                        elif fresh:
                            right = vr_obs.get("right") or {}
                            try:
                                robot.set_context(
                                    owner="browser", source="browser_loop",
                                    packet_enabled=bool(right.get("enabled")),
                                    packet_trigger=float(right.get("trigger", 0.5)),
                                    packet_joystickX=float(right.get("joystickX", 0.0)),
                                )
                            except Exception:
                                robot.set_context(owner="browser", source="browser_loop")
                            result = controller.process_vr_observation(
                                {"right": vr_obs["right"], "left": vr_obs["left"]})
                            if result is None:
                                stats["controller_rejected"] += 1
                                log.write({
                                    "kind": "dispatch",
                                    "outcome": "controller_rejected",
                                    "seq": vr_obs.get("sequence"),
                                    "packet": packet_summary(vr_obs),
                                })
                            else:
                                stats["dispatched"] += 1
                                log.write({
                                    "kind": "dispatch",
                                    "outcome": "dispatched",
                                    "seq": vr_obs.get("sequence"),
                                    "packet": packet_summary(vr_obs),
                                })
                    while logged_records < len(robot.records):
                        record = robot.records[logged_records]
                        logged_records += 1
                        log.write({"kind": "robot_action", "record": record})
                except Exception as exc:  # pump must never die mid-scenario
                    stats["errors"] += 1
                    try:
                        log.write({"kind": "pump_error", "error": repr(exc)})
                    except Exception:
                        pass
                await asyncio.sleep(poll_s)

        def _stdin_watcher():
            # Orchestrator stop: a single "quit" line on stdin.  EOF alone
            # is ignored (a devnull stdin reads EOF immediately).
            try:
                while not shutdown.is_set():
                    line = sys.stdin.readline()
                    if line == "":
                        return
                    if line.strip() == "quit":
                        loop.call_soon_threadsafe(shutdown.set)
                        return
            except Exception:
                pass

        import threading as _threading
        watcher = _threading.Thread(target=_stdin_watcher, daemon=True)
        pump_task = asyncio.create_task(pump_loop())
        try:
            watcher.start()
            await shutdown.wait()
        finally:
            pump_task.cancel()
            try:
                await pump_task
            except (asyncio.CancelledError, Exception):
                pass
            ws_server.close()
            try:
                await ws_server.wait_closed()
            except Exception:
                pass
            log.write({"kind": "summary", "stats": stats,
                       "robot_commands": len(robot.log)})
            log.close()
            print(f"BROWSER-SERVE-STOPPED stats={json.dumps(stats)}", flush=True)


def build_parser():
    parser = argparse.ArgumentParser(description="real-browser teleop backend server")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--log", required=True, help="JSONL log path (Windows or WSL form)")
    parser.add_argument("--fault", action="append", default=[],
                        help="fault injection key=value (repeatable)")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--poll-ms", type=float, default=5.0)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    # Guard active by default at the entry point (fail-closed before the
    # event loop starts); serve_forever() re-enters it around the stack.
    with no_hardware.guard():
        asyncio.run(serve_forever(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

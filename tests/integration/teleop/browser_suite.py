"""Native orchestrator for the real-browser teleop harness (stdlib only).

Runs each browser scenario end-to-end with a FRESH backend + page:

1. starts the WSL backend (``serve_browser.py``: real ``WebSocketServer`` +
   real ``SingleController`` + ``FakeRobotActionSink``, JSONL log);
2. serves the real ``src/telerobot/web_ui`` directory over local HTTP
   (no-cache, correct MIME; the page hardcodes
   ``ws(s)://<hostname>:8080``, so the page is served from ``127.0.0.1``
   and the backend binds 8080);
3. launches ``node browser_driver.mjs`` (which owns headless Chrome);
4. reads the driver JSON + server JSONL, runs the permanent
   ``invariants.py`` checks over the frame/action stream plus
   driver-vs-server agreement checks;
5. writes failure artifacts in the same
   ``_runtime/teleop_artifacts/...`` format as ``runner.py``;
6. cleans everything up (node, Chrome, WSL server, page server, temp
   profile) and exits nonzero on failure.

Usage: ``python tests/integration/teleop/browser_suite.py --scenario
browser_load`` (default: all scenarios in registry order).
``--list`` prints scenarios; ``--seed`` seeds both sides.
"""

from __future__ import annotations

import argparse
import http.server
import json
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.integration.teleop.runner import write_artifact  # noqa: E402 (stdlib-only module)
from tests.integration.teleop.scenarios_browser import (  # noqa: E402
    BACKEND_PORT,
    BROWSER_ORDER,
    BROWSER_SCENARIOS,
    WSL_VENV_PYTHON,
    browser_prereqs_available,
)

ARM_POS_KEYS = ["shoulder_pan.pos", "shoulder_lift.pos", "elbow_flex.pos", "wrist_flex.pos"]
ARM_HOLD_DEG = 1.0
ARM_MOVED_DEG = 0.5
GRIP_EPS = 1e-6
READY_TIMEOUT_S = 240
NODE_TIMEOUT_S = 600
THREAD_JOIN_S = 10


def win_to_wsl(win_path):
    text = str(win_path).replace("\\", "/")
    if len(text) >= 2 and text[1] == ":":
        return f"/mnt/{text[0].lower()}{text[2:]}"
    return text


def pick_free_port(host="127.0.0.1"):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind((host, 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def check_port_free(port, host="127.0.0.1"):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".js": "text/javascript",
        ".mjs": "text/javascript",
    }

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        super().end_headers()

    def log_message(self, *args):
        pass

    def do_GET(self):
        # Harness page-server stubs (documented mock boundary: the harness
        # has no camera/WebRTC backend by design). Each stub returns the
        # endpoint's DESIGNED empty state so the real panels render their
        # no-data UI with zero errors: video-panel shows "No cameras
        # available" for []; terminal-panel shows its waiting text for an
        # empty revision/lines payload. Any other console/network error
        # remains fatal.
        path = self.path.split("?", 1)[0]
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if path == "/cameras":
            body = json.dumps([]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/control-terminal":
            body = json.dumps({"revision": 0, "lines": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/api/"):
            body = json.dumps({"error": "no test API"}).encode()
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


def build_parser():
    parser = argparse.ArgumentParser(description="real-browser teleop suite")
    parser.add_argument("--scenario", action="append", default=None,
                        help="run a single named scenario (repeatable)")
    parser.add_argument("--seed", type=int, default=20260917)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--chrome", default=None)
    parser.add_argument("--swiftshader", action="store_true",
                        help="force --enable-unsafe-swiftshader on the first attempt")
    parser.add_argument("--backend-port", type=int, default=BACKEND_PORT)
    parser.add_argument("--artifacts-dir", default=None)
    parser.add_argument("--node-timeout", type=int, default=NODE_TIMEOUT_S)
    return parser


class ScenarioFailure(Exception):
    pass


def stream_reader(proc, out_queue, log_path):
    try:
        with open(log_path, "w", encoding="utf-8") as handle:
            for line in proc.stdout:
                handle.write(line)
                out_queue.put(line)
    except Exception:
        pass


def wait_for_line(out_queue, needle, timeout_s, seen_lines):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            line = out_queue.get(timeout=1.0)
        except queue.Empty:
            continue
        seen_lines.append(line)
        if needle in line:
            return line
    return None


class BrowserRun:
    def __init__(self, args, scenario, workdir):
        self.args = args
        self.scenario = scenario
        self.workdir = Path(workdir)
        self.server_log = self.workdir / "server.jsonl"
        self.driver_out = self.workdir / "driver_out.json"
        self.serve_stdout = self.workdir / "serve_stdout.txt"
        self.node_stdout = self.workdir / "node_stdout.txt"
        self.node_stderr = self.workdir / "node_stderr.txt"
        self.proc_server = None
        self.proc_node = None
        self.httpd = None
        self.http_thread = None
        self.server_queue = queue.Queue()
        self.swiftshader_used = False

    def start_backend(self):
        if not check_port_free(self.args.backend_port):
            raise ScenarioFailure(
                f"backend port {self.args.backend_port} is occupied on Windows; "
                "the production page hardcodes ws://<host>:8080 so a foreign "
                "listener would corrupt the run")
        wsl_repo = win_to_wsl(REPO_ROOT)
        wsl_serve = f"{wsl_repo}/tests/integration/teleop/serve_browser.py"
        cmd = ["wsl.exe", "-e", WSL_VENV_PYTHON, wsl_serve,
               "--port", str(self.args.backend_port),
               "--log", str(self.server_log)]
        self.proc_server = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE, text=True, bufsize=1)
        reader = threading.Thread(
            target=stream_reader,
            args=(self.proc_server, self.server_queue, self.serve_stdout),
            daemon=True)
        reader.start()
        seen = []
        line = wait_for_line(self.server_queue, "BROWSER-SERVE-READY",
                             READY_TIMEOUT_S, seen)
        if line is None:
            self.stop_backend()
            raise ScenarioFailure(
                "WSL backend never printed BROWSER-SERVE-READY; "
                f"serve output tail: {seen[-10:]}")

    def start_page_server(self):
        web_ui = REPO_ROOT / "src" / "telerobot" / "web_ui"
        handler = lambda *a, **k: QuietHandler(*a, directory=str(web_ui), **k)  # noqa: E731
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.page_port = self.httpd.server_address[1]
        self.http_thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.http_thread.start()

    def run_driver(self, swiftshader):
        debug_port = pick_free_port()
        node_cmd = shutil.which("node") or "node"
        cmd = [node_cmd, str(REPO_ROOT / "tests" / "integration" / "teleop" / "browser_driver.mjs"),
               "--url", f"http://127.0.0.1:{self.page_port}/index.html",
               "--scenario", self.scenario,
               "--seed", str(self.args.seed),
               "--out", str(self.driver_out),
               "--debug-port", str(debug_port)]
        if self.args.chrome:
            cmd += ["--chrome", self.args.chrome]
        if swiftshader:
            cmd += ["--swiftshader"]
            self.swiftshader_used = True
        with open(self.node_stdout, "w", encoding="utf-8") as out_h, \
                open(self.node_stderr, "w", encoding="utf-8") as err_h:
            self.proc_node = subprocess.Popen(cmd, stdout=out_h, stderr=err_h)
            try:
                code = self.proc_node.wait(timeout=self.args.node_timeout)
            except subprocess.TimeoutExpired:
                self.proc_node.kill()
                code = self.proc_node.wait()
                raise ScenarioFailure(
                    f"node driver timed out after {self.args.node_timeout}s")
            return code

    def stop_backend(self):
        if self.proc_server is not None and self.proc_server.poll() is None:
            try:
                self.proc_server.stdin.write("quit\n")
                self.proc_server.stdin.flush()
            except Exception:
                pass
            try:
                self.proc_server.wait(timeout=20)
            except subprocess.TimeoutExpired:
                try:
                    self.proc_server.terminate()
                    self.proc_server.wait(timeout=15)
                except Exception:
                    pass
        self.proc_server = None

    def stop_all(self):
        if self.proc_node is not None and self.proc_node.poll() is None:
            try:
                self.proc_node.kill()
            except Exception:
                pass
        self.stop_backend()
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
            self.httpd = None
        if self.http_thread is not None:
            self.http_thread.join(timeout=THREAD_JOIN_S)
            self.http_thread = None


# ---------------------------------------------------------------------------
# Analysis: driver JSON + server JSONL -> invariant/agreement checks.
# ---------------------------------------------------------------------------

def load_jsonl(path):
    entries = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


def accepted_frames(entries):
    frames = [e for e in entries
              if e.get("kind") == "frame" and e.get("accepted")
              and isinstance(e.get("right"), dict)]
    frames.sort(key=lambda e: (e.get("seq") if isinstance(e.get("seq"), int) else -1))
    return frames


def robot_actions(entries):
    # Entry-level "t" is wall-clock (comparable with frame "t"); the
    # record's "timestamp" is monotonic and must NOT be mixed with it.
    out = []
    for e in entries:
        if e.get("kind") == "robot_action" and isinstance(e.get("record"), dict):
            record = dict(e["record"])
            record["_log_t"] = e.get("t")
            out.append(record)
    return out


def check(name, condition, message, failures, context=None):
    if not condition:
        failures.append({"check": name, "message": message, "context": context})


def phase_window(frames, seq_start, seq_end, failures, phase_name,
                 epoch=1, span_reset=False):
    # Production resets controllerSequence to 0 on every (re)connect
    # (websocket-manager connect() + sendNeutralControllerHandshake), so a
    # scenario spanning a reconnect has two sequence epochs. Epoch-scoped
    # windows keep post-reset sequence numbers from contaminating
    # pre-reset windows and vice versa; span_reset unions the pre-reset
    # tail with the post-reset head. Defaults reproduce the original
    # single-epoch filter exactly.
    def _in_window(f):
        seq = f.get("seq")
        if not isinstance(seq, int):
            return False
        if span_reset:
            return ((f.get("_epoch", 1) == 1 and seq > seq_start)
                    or (f.get("_epoch", 1) == 2 and seq <= seq_end))
        return f.get("_epoch", 1) == epoch and seq_start < seq <= seq_end

    window = [f for f in frames if _in_window(f)]
    check(f"phase:{phase_name}:frames", len(window) >= 3,
          f"window too thin ({len(window)} frames)", failures,
          {"seqStart": seq_start, "seqEnd": seq_end})
    if len(window) < 3:
        return []
    times = [f["t"] for f in window if isinstance(f.get("t"), (int, float))]
    if len(times) >= 3:
        lo = min(times) + 0.15
        hi = max(times) - 0.15
        if hi > lo:
            trimmed = [f for f in window if lo <= f.get("t", lo) <= hi]
            if len(trimmed) >= 3:
                return trimmed
    return window


def actions_between(actions, t_start, t_end):
    return [a for a in actions
            if isinstance(a.get("_log_t"), (int, float))
            and t_start <= a["_log_t"] <= t_end]


def max_key_delta(first, second, keys):
    a = first["action"] if "action" in first else first
    b = second["action"] if "action" in second else second
    return max(abs(float(b[k]) - float(a[k])) for k in keys)


def analyze(scenario, driver, entries, failures):
    frames = accepted_frames(entries)
    actions = robot_actions(entries)
    applies = [e for e in entries if e.get("kind") == "apply"]
    acked = [e for e in applies if e.get("ack_ok")]
    stats = {
        "frames": len(frames),
        "accepted": len(frames),
        "rejected": len([e for e in entries if e.get("kind") == "frame" and not e.get("accepted")]),
        "robot_actions": len(actions),
        "applies": len(applies),
        "acks_ok": len(acked),
        "resets": len([e for e in entries if e.get("kind") == "reset_seen"]),
        "losses": len([e for e in entries if e.get("kind") == "loss"]),
    }

    check("driver:ok", driver.get("ok") is True, "driver reported failure", failures,
          {"driver_errors": driver.get("errors")})
    for err in driver.get("errors") or []:
        failures.append({"check": "driver:error", "message": err.get("message"), "context": err})
    # Fatal-only console/network checks: harness-environment noise
    # (camera-backend polls, favicon, /api/* on the bare page server) is
    # allow-listed driver-side; raw records stay in the output artifact.
    check("driver:console", not (driver.get("consoleFatal") or []),
          "fatal console errors/exceptions observed", failures,
          {"consoleFatal": driver.get("consoleFatal")})
    check("driver:pageErrors", not (driver.get("pageErrors") or []),
          "page window.onerror entries observed", failures,
          {"pageErrors": driver.get("pageErrors")})
    check("driver:network", not (driver.get("netFatal") or []),
          "fatal failed/empty network responses observed", failures,
          {"netFatal": driver.get("netFatal")})
    drift = ((driver.get("counters") or {}).get("listenerDrift"))
    check("driver:listenerDrift",
          isinstance(drift, (int, float)) and drift <= 20,
          "listener add/remove drift too large", failures, {"drift": drift})

    check("server:frames", len(frames) >= 5, "too few accepted frames", failures, stats)
    if frames:
        # The explicit post-connect handshake (sendNeutralControllerHandshake)
        # pins both hands at trigger 0.5, disabled; live frames after it
        # carry the real polled rest values instead (evidence: browser_load
        # server JSONL seq 0 vs seq 1+).
        first = frames[0].get("right") or {}
        check("server:handshake", first.get("enabled") is False
              and abs(float(first.get("trigger", -1)) - 0.5) < 1e-9,
              "first accepted frame is not the neutral handshake", failures,
              {"first": first})
    # Sequence epochs: production restarts controllerSequence at 0 on every
    # (re)connect (websocket-manager connect() + sendNeutralControllerHandshake),
    # so the smoke scenario (which reconnects mid-run) has two log-order
    # epochs. Tag accepted frames in log order; phase windows and the
    # monotonic-sequence check are scoped per epoch.
    if scenario == "full_stack_smoke":
        _epoch = 1
        _last_seq = None
        for _e in entries:
            if _e.get("kind") == "frame" and _e.get("accepted") \
                    and isinstance(_e.get("seq"), int):
                if _last_seq is not None and _e["seq"] <= _last_seq:
                    _epoch += 1
                _e["_epoch"] = _epoch
                _last_seq = _e["seq"]
        _by_epoch = {}
        for _e in entries:
            if _e.get("kind") == "frame" and _e.get("accepted") \
                    and isinstance(_e.get("seq"), int):
                _by_epoch.setdefault(_e.get("_epoch", 1), []).append(_e["seq"])
        _mono_ok = all(all(b > a for a, b in zip(s, s[1:]))
                       for s in _by_epoch.values() if s)
        check("invariant:sequence_numbers_monotonic", _mono_ok,
              "frame sequences not strictly monotonic within an epoch",
              failures, {"epochs": sorted(_by_epoch)})
    else:
        seqs = [f["seq"] for f in frames if isinstance(f.get("seq"), int)]
        check("invariant:sequence_numbers_monotonic",
              all(b > a for a, b in zip(seqs, seqs[1:])),
              "frame sequences not strictly monotonic", failures, {"seqs": seqs[:8]})

    meta = BROWSER_SCENARIOS[scenario]
    expects = meta.get("expects", {})
    if "applies_min" in expects:
        check("server:applies", len(acked) >= expects["applies_min"],
              "too few acked runtime applies", failures, stats)
    if expects.get("state_has"):
        states_ok = any(
            all(isinstance((a.get("settings") or {}).get(k), str)
                for k in expects["state_has"])
            for a in acked)
        check("server:state_fields", states_ok,
              f"no acked apply carries {expects['state_has']}", failures, {})

    # Driver-vs-server agreement on the effective config: the last
    # server-logged effective scheme must equal the driver's final panel
    # scheme (valid maps), or be the Standard fallback (invalid draft).
    final_scheme = ((driver.get("snapshots") or {}).get("final") or {}).get("scheme")
    scheme_applies = [a for a in acked if (a.get("settings") or {}).get("control_scheme")]
    if scheme_applies and final_scheme:
        last = scheme_applies[-1]
        eff = last.get("effective") or {}
        requested = (last.get("settings") or {}).get("control_scheme")
        if scenario == "browser_invalid_fallback":
            check("agree:fallback", eff.get("scheme") == "Standard" and eff.get("fallback") is True,
                  "invalid draft did not fall back server-side", failures, {"effective": eff})
            std_bindings = (driver.get("snapshots") or {}).get("fallback", {}).get("effective", {}).get("bindings")
            check("agree:fallback-bindings", eff.get("bindings") == std_bindings,
                  "server/driver Standard fallback bindings disagree", failures,
                  {"server": eff.get("bindings"), "driver": std_bindings})
        else:
            check("agree:effective-scheme", eff.get("scheme") == final_scheme,
                  "server/driver effective scheme disagree", failures,
                  {"server": eff, "driver_final": final_scheme, "requested": requested})

    # Phase windows: transmitted packet fields must match the browser
    # resolver's effective logical output; motion/hold from robot actions.
    for phase in driver.get("phases") or []:
        name = phase.get("name", "?")
        window = phase_window(frames, phase.get("seqStart"), phase.get("seqEnd"),
                              failures, name,
                              epoch=phase.get("epoch", 1),
                              span_reset=phase.get("spanReset", False))
        if not window:
            continue
        expect = phase.get("expect") or {}
        rights = [f["right"] for f in window]
        if "enabled" in expect:
            bad = [i for i, r in enumerate(rights) if r.get("enabled") is not expect["enabled"]]
            check(f"phase:{name}:enabled", not bad,
                  f"{len(bad)}/{len(rights)} frames disagree on enabled", failures,
                  {"expect": expect["enabled"]})
        if "trigger" in expect:
            bad = [r.get("trigger") for r in rights
                   if abs(float(r.get("trigger", -1)) - expect["trigger"]) > 1e-9]
            check(f"phase:{name}:trigger", not bad,
                  f"{len(bad)}/{len(rights)} frames disagree on trigger", failures,
                  {"expect": expect["trigger"], "sample": bad[:3]})
        if "joystickX" in expect:
            bad = [r.get("joystickX") for r in rights
                   if abs(float(r.get("joystickX", 999)) - expect["joystickX"]) > 1e-9]
            check(f"phase:{name}:joystickX", not bad,
                  f"{len(bad)}/{len(rights)} frames disagree on joystickX", failures,
                  {"expect": expect["joystickX"], "sample": bad[:3]})
        # Action-window tail (evidence, browser_standard sweep trace):
        # frame-to-action latency is one pump iteration (~5ms) plus
        # socket/CDP latency (~10-50ms); a +1.0s tail bled the NEXT
        # phase's opposite motion into this window (open+close mixed).
        # +0.2s covers the latency without cross-phase contamination.
        t0 = min(f["t"] for f in window)
        t1 = max(f["t"] for f in window) + 0.2
        win_actions = actions_between(actions, t0, t1)
        if expect.get("moved") or expect.get("hold") or expect.get("gripHold") \
                or expect.get("rollNegative") or name.startswith("alt_") \
                or name == "trigger_sweep":
            check(f"phase:{name}:actions", len(win_actions) >= 2,
                  "too few robot actions in window", failures,
                  {"count": len(win_actions)})
        if expect.get("moved") and len(win_actions) >= 2:
            travel = max_key_delta(win_actions[0], win_actions[-1], ARM_POS_KEYS)
            check(f"phase:{name}:moved", travel > ARM_MOVED_DEG,
                  f"engaged motion missing (travel={travel:.3f})", failures, {})
        if expect.get("hold") and len(win_actions) >= 2:
            delta = max_key_delta(win_actions[0], win_actions[-1], ARM_POS_KEYS)
            check(f"phase:{name}:hold", delta < ARM_HOLD_DEG,
                  f"motion while held (delta={delta:.3f})", failures, {})
        if expect.get("gripHold") and len(win_actions) >= 2:
            steps = [abs(float(b["action"]["gripper.pos"]) - float(a["action"]["gripper.pos"]))
                     for a, b in zip(win_actions, win_actions[1:])]
            total = abs(float(win_actions[-1]["action"]["gripper.pos"])
                        - float(win_actions[0]["action"]["gripper.pos"]))
            check(f"phase:{name}:gripHold",
                  total < 1e-6 and (not steps or max(steps) < 1e-6),
                  "trigger-clutch moved the gripper", failures,
                  {"total": total, "maxStep": max(steps) if steps else 0.0})
        if expect.get("rollNegative") and len(win_actions) >= 2:
            roll = (float(win_actions[-1]["action"]["wrist_roll.pos"])
                    - float(win_actions[0]["action"]["wrist_roll.pos"]))
            check(f"phase:{name}:roll", roll < -1e-4,
                  f"sustained +X roll did not move wrist_roll ({roll:.4f})",
                  failures, {})

    # Gripper direction metric (evidence, browser_standard sweep trace):
    # the gripper travels ~20 units/frame, so a window's first->last delta
    # is contaminated by the previous phase's transient AND the next
    # phase's onset. The direction signal is the excursion from the entry
    # value while the trigger is held constant (frames confirm): open
    # proves via max-entry, close via entry-min. Threshold 5 units (5% of
    # the 0..100 range) is far above float noise and far below the
    # observed full travels (80-100).
    def gripper_series(window):
        acts = actions_between(
            actions, min(f["t"] for f in window), max(f["t"] for f in window) + 0.2)
        return [float(a["action"]["gripper.pos"]) for a in acts]

    def gripper_series_raw(seq_start, seq_end, epoch=1):
        # UNTRIMMED seq window (evidence, browser_alternative): the gripper
        # saturates in ~70ms while phase_window trims 150ms per edge, so a
        # trimmed window can hold only the saturated plateau and the
        # excursion vanishes. The excursion metric is inherently
        # edge-robust (trigger constancy is proven separately on trimmed
        # windows), so raw windows are correct here. Epoch-scoped like
        # phase_window so a reconnect sequence reset cannot contaminate.
        window = [f for f in frames
                  if isinstance(f.get("seq"), int) and f.get("_epoch", 1) == epoch
                  and seq_start < f["seq"] <= seq_end]
        if len(window) < 3:
            return []
        return gripper_series(window)

    # Scenario-specific server-side effects.
    if scenario == "browser_standard":
        sweep = ((driver.get("snapshots") or {}).get("sweep") or [])
        excursions = {}
        for bound in sweep:
            series = gripper_series_raw(bound["seqStart"], bound["seqEnd"])
            if len(series) >= 2:
                excursions[bound["value"]] = {
                    "open_excursion": max(series) - series[0],
                    "close_excursion": series[0] - min(series),
                }
        check("standard:sweep-open",
              excursions.get(1.0, {}).get("open_excursion", 0) > 5,
              "trigger 1.0 did not open the gripper", failures,
              {"excursions": excursions})
        check("standard:sweep-close",
              excursions.get(0.0, {}).get("close_excursion", 0) > 5,
              "trigger 0.0 did not close the gripper", failures,
              {"excursions": excursions})
    if scenario == "browser_alternative":
        # Same excursion metric as the standard sweep (fast gripper +
        # contiguous windows). Neutral windows are judged on their SECOND
        # half only, so the previous phase's entry transient cannot fail
        # them; the held digital synthesis (frames confirm trigger 0.5)
        # must then be perfectly steady.
        wants = {"alt_close_A": "close", "alt_open_B": "open",
                 "alt_both_neutral": "neutral", "alt_none_neutral": "neutral"}
        for phase in driver.get("phases") or []:
            name = phase.get("name")
            if name not in wants:
                continue
            series = gripper_series_raw(phase.get("seqStart"), phase.get("seqEnd"))
            if len(series) < 2:
                failures.append({"check": f"phase:{name}:dir",
                                 "message": "too few actions for direction check",
                                 "context": {}})
                continue
            kind = wants[name]
            if kind == "close":
                excursion = series[0] - min(series)
                check(f"phase:{name}:dir", excursion > 5,
                      f"A did not close the gripper (excursion={excursion:.2f})",
                      failures, {})
            elif kind == "open":
                excursion = max(series) - series[0]
                check(f"phase:{name}:dir", excursion > 5,
                      f"B did not open the gripper (excursion={excursion:.2f})",
                      failures, {})
            else:
                half = series[len(series) // 2:]
                wobble = max(half) - min(half)
                check(f"phase:{name}:dir", wobble < 5,
                      f"neutral gripper not steady (wobble={wobble:.2f})",
                      failures, {})
    if scenario == "browser_scheme_switch":
        schemes = [(a.get("settings") or {}).get("control_scheme") for a in acked]
        check("switch:applies", len(acked) >= 3 and "Alternative" in schemes
              and schemes.count("Standard") >= 1,
              "scheme apply sequence incomplete", failures, {"schemes": schemes})
        arcs = {(a.get("settings") or {}).get("natural_wrist_arc")
                for a in acked}
        pivots = {(a.get("settings") or {}).get("wrist_pivot_compensation")
                  for a in acked}
        check("switch:arc-pivot", len(arcs) == 1 and len(pivots) == 1,
              "Arc/Pivot values changed across switches", failures,
              {"arcs": sorted(arcs), "pivots": sorted(pivots)})
    if scenario == "full_stack_smoke":
        schemes = [(a.get("settings") or {}).get("control_scheme") for a in acked]
        check("smoke:schemes", "Alternative" in schemes and "Custom" in schemes,
              "smoke did not apply both Alternative and Custom schemes", failures,
              {"schemes": schemes})
        wants = {"smoke_alt_close": "close", "smoke_alt_neutral": "neutral"}
        for phase in driver.get("phases") or []:
            name = phase.get("name")
            if name not in wants:
                continue
            series = gripper_series_raw(phase.get("seqStart"), phase.get("seqEnd"))
            if len(series) < 2:
                failures.append({"check": f"phase:{name}:dir",
                                 "message": "too few actions for direction check",
                                 "context": {}})
                continue
            if wants[name] == "close":
                excursion = series[0] - min(series)
                check(f"phase:{name}:dir", excursion > 5,
                      f"smoke A/X did not close the gripper (excursion={excursion:.2f})",
                      failures, {})
            else:
                half = series[len(series) // 2:]
                wobble = max(half) - min(half)
                check(f"phase:{name}:dir", wobble < 5,
                      f"smoke neutral gripper not steady (wobble={wobble:.2f})",
                      failures, {})
    if scenario == "browser_ui_precedence":
        reengaged = [p for p in driver.get("phases") or [] if p.get("name", "").endswith("_reengaged")]
        check("precedence:reengaged", len(reengaged) == 4,
              "expected 4 engage-source cases", failures,
              {"cases": [p.get("name") for p in driver.get("phases") or []]})
        for phase in driver.get("phases") or []:
            if not phase.get("name", "").endswith("_reengaged"):
                continue
            window = phase_window(frames, phase.get("seqStart"), phase.get("seqEnd"),
                                  failures, phase["name"] + ":exists")
            if window:
                any_on = any(f["right"].get("enabled") is True for f in window)
                check(f"phase:{phase['name']}:anyEnabled", any_on,
                      "never re-engaged after fresh press", failures, {})

    return stats


# Canonical smoke step names owned by the orchestrator / server side (the
# page-side steps live in browser_driver.mjs result["steps"]).
SMOKE_ORCHESTRATOR_STEPS = {
    1: "start hardwareless backend (real controller/pipeline + fake robot sink)",
    2: "fake robot ready",
    7: "real action reaches fake robot and moves the position path",
    9: "robot holds after Grip release (no further position motion)",
    11: "no action produced solely by the scheme switch",
    16: "no motion while the UI interaction is active (clutch suppressed)",
    20: "clean shutdown of browser/backend with no leaked processes",
}

# Suite-side evidence mapping: smoke step -> driver phase check prefixes
# whose absence of failures proves the step.
SMOKE_SERVER_EVIDENCE = {
    7: ("phase:smoke_engaged_move:",),
    9: ("phase:smoke_released_hold:",),
    11: ("phase:smoke_switch_hold:",),
    16: ("phase:smoke_ui_suppressed:",),
}


def run_one(args, scenario, artifacts_root):
    started = time.monotonic()
    workdir = Path(tempfile.mkdtemp(prefix=f"teleop-browser-{scenario}-"))
    run = BrowserRun(args, scenario, workdir)
    failures = []
    driver = {}
    entries = []
    stats = {}
    orch_steps = []
    try:
        run.start_backend()
        if scenario == "full_stack_smoke":
            orch_steps.append({"n": 1, "name": SMOKE_ORCHESTRATOR_STEPS[1],
                               "pass": True,
                               "detail": {"port": args.backend_port}})
        run.start_page_server()
        code = run.run_driver(swiftshader=args.swiftshader)
        # Retry once with SwiftShader when the page never became ready
        # (A-Frame/WebGL failure under --disable-gpu), on a fresh backend.
        if code != 0 and not args.swiftshader:
            try:
                with open(run.driver_out, encoding="utf-8") as handle:
                    probe = json.load(handle)
            except Exception:
                probe = {}
            if probe.get("category") == "load" or not probe:
                # Preserve first-attempt evidence, then retry on fully
                # fresh files + backend (appending would mix two backends).
                for name in ("driver_out.json", "server.jsonl", "serve_stdout.txt",
                             "node_stdout.txt", "node_stderr.txt"):
                    src = workdir / name
                    try:
                        if src.exists():
                            shutil.copy(src, workdir / (src.stem + "-first" + src.suffix))
                    except Exception:
                        pass
                run.stop_all()
                run2 = BrowserRun(args, scenario, workdir)
                run2.server_log = workdir / "server_retry.jsonl"
                run2.driver_out = workdir / "driver_out_retry.json"
                run2.serve_stdout = workdir / "serve_stdout_retry.txt"
                run2.node_stdout = workdir / "node_stdout_retry.txt"
                run2.node_stderr = workdir / "node_stderr_retry.txt"
                run2.swiftshader_used = True
                try:
                    run2.start_backend()
                    run2.start_page_server()
                    code = run2.run_driver(swiftshader=True)
                finally:
                    run.proc_server = run2.proc_server
                    run.proc_node = run2.proc_node
                    run.httpd = run2.httpd
                    run.http_thread = run2.http_thread
                    run.server_queue = run2.server_queue
                    run.server_log = run2.server_log
                    run.driver_out = run2.driver_out
                run.swiftshader_used = True
        try:
            with open(run.driver_out, encoding="utf-8") as handle:
                driver = json.load(handle)
        except Exception as exc:
            failures.append({"check": "driver:out",
                             "message": f"driver output unreadable: {exc!r}",
                             "context": None})
            driver = {"ok": False, "errors": [], "phases": []}
        try:
            entries = load_jsonl(run.server_log)
        except Exception as exc:
            failures.append({"check": "server:log",
                             "message": f"server JSONL unreadable: {exc!r}",
                             "context": None})
        if entries and driver:
            stats = analyze(scenario, driver, entries, failures)
        if scenario == "full_stack_smoke":
            ready_entries = [e for e in entries if e.get("kind") == "ready"]
            orch_steps.append({"n": 2, "name": SMOKE_ORCHESTRATOR_STEPS[2],
                               "pass": bool(ready_entries),
                               "detail": {"ready_entries": len(ready_entries)}})
            if not ready_entries:
                failures.append({"check": "smoke:step2",
                                 "message": "no server ready entry (fake robot not proven up)",
                                 "context": None})
            for step_n, prefixes in SMOKE_SERVER_EVIDENCE.items():
                ok = not any(
                    any(f.get("check", "").startswith(p) for p in prefixes)
                    for f in failures)
                # A missing phase window also fails the step (an absent
                # window with zero failures must not pass silently).
                phase_names = {p.get("name") for p in driver.get("phases") or []}
                expected = {p[len("phase:"):].rstrip(":") for p in prefixes}
                if ok and not expected & phase_names:
                    ok = False
                orch_steps.append({"n": step_n,
                                   "name": SMOKE_ORCHESTRATOR_STEPS[step_n],
                                   "pass": bool(ok), "detail": None})
                if not ok:
                    failures.append({"check": f"smoke:step{step_n}",
                                     "message": SMOKE_ORCHESTRATOR_STEPS[step_n] + " -- FAILED",
                                     "context": None})
    except ScenarioFailure as exc:
        failures.append({"check": "orchestrator", "message": str(exc), "context": None})
        stats = stats or {}
    except Exception as exc:  # noqa: BLE001 - orchestrator must capture anything
        failures.append({"check": "orchestrator",
                         "message": f"unexpected: {exc!r}", "context": None})
        stats = stats or {}
    finally:
        run.stop_all()
        if scenario == "full_stack_smoke":
            # Step 20: clean shutdown with no leaked processes (the driver
            # owns headless Chrome and removes its own profile in `finally`).
            server_dead = run.proc_server is None or run.proc_server.poll() is not None
            node_dead = run.proc_node is None or run.proc_node.poll() is not None
            http_dead = run.httpd is None and run.http_thread is None
            step20_ok = bool(server_dead and node_dead and http_dead)
            orch_steps.append({"n": 20, "name": SMOKE_ORCHESTRATOR_STEPS[20],
                               "pass": step20_ok,
                               "detail": {"server_dead": bool(server_dead),
                                          "node_dead": bool(node_dead),
                                          "http_dead": bool(http_dead)}})
            if not step20_ok:
                failures.append({"check": "smoke:step20",
                                 "message": "shutdown leaked a process/thread",
                                 "context": None})
    elapsed = time.monotonic() - started

    merged_steps = list(driver.get("steps") or []) + list(orch_steps)
    merged_steps.sort(key=lambda s: s.get("n", 999))
    ok = not failures and driver.get("ok") is True
    # A page-side smoke step failure is fatal even if the suite derived no
    # failure from it (belt and suspenders: steps are the smoke contract).
    if scenario == "full_stack_smoke":
        bad = [s for s in merged_steps if not s.get("pass")]
        if bad and ok:
            ok = False
            failures.append({"check": "smoke:steps",
                             "message": f"{len(bad)} smoke step(s) failed",
                             "context": {"failed": [s.get("n") for s in bad]}})
    artifact_path = None
    if not ok:
        ownership = {}
        try:
            ownership = {
                "frames": stats.get("frames"),
                "robot_commands": stats.get("robot_actions"),
                "applies": stats.get("applies"),
            }
        except Exception:
            pass
        artifact_path = write_artifact(
            root=args.artifacts_dir, scenario=scenario, seed=args.seed,
            stack=None, events=tuple(driver.get("phases") or ()),
            settings={}, ownership=ownership,
            packets=tuple(entries[-50:] if entries else ()),
            commands=tuple(robot_actions(entries)[-50:] if entries else ()),
            exception_text=json.dumps(
                {"failures": failures, "smoke_steps": merged_steps},
                indent=2, default=str))
        for name in ("driver_out.json", "server.jsonl", "serve_stdout.txt",
                     "node_stdout.txt", "node_stderr.txt",
                     "driver_out-first.json", "server-first.jsonl",
                     "serve_stdout-first.txt", "node_stdout-first.txt",
                     "node_stderr-first.txt", "driver_out_retry.json",
                     "server_retry.jsonl"):
            src = workdir / name
            try:
                if src.exists():
                    shutil.copy(src, Path(artifact_path) / name)
            except Exception:
                pass
        shutil.rmtree(workdir, ignore_errors=True)
    else:
        shutil.rmtree(workdir, ignore_errors=True)
    return {"scenario": scenario, "ok": bool(ok), "failures": failures,
            "stats": stats, "elapsed_s": elapsed,
            "swiftshader": run.swiftshader_used,
            "artifact": str(artifact_path) if artifact_path else None,
            "steps": merged_steps}


def main(argv=None):
    from tests.integration.teleop import no_hardware

    args = build_parser().parse_args(argv)
    # Guard active by default in the browser entry point too: the native
    # orchestrator never touches hardware itself, but fail-closed env-port
    # rejection applies here as well (the WSL backend guards separately in
    # serve_browser.py).
    with no_hardware.guard():
        return _main_guarded(args)


def _main_guarded(args):
    if args.list:
        for name in BROWSER_ORDER:
            print(f"{name} [browser] {BROWSER_SCENARIOS[name]['description']}")
        return 0
    if args.artifacts_dir is None:
        args.artifacts_dir = str(REPO_ROOT / "_runtime" / "teleop_artifacts")

    ok, details = browser_prereqs_available()
    if args.chrome:
        details["chrome"] = args.chrome
        ok = ok and Path(args.chrome).is_file()
    if not ok:
        print("SKIP: real-browser harness prereqs unavailable: "
              + json.dumps(details, indent=1))
        return 0

    selection = args.scenario or list(BROWSER_ORDER)
    unknown = [name for name in selection if name not in BROWSER_SCENARIOS]
    if unknown:
        print(f"unknown scenario(s): {unknown}")
        return 2
    results = []
    for name in selection:
        print(f"--- browser {name} (seed {args.seed}) ---", flush=True)
        res = run_one(args, name, args.artifacts_dir)
        results.append(res)
        stats = res["stats"] or {}
        status = "PASS" if res["ok"] else "FAIL"
        print(f"{status} {name} frames={stats.get('frames', '?')} "
              f"actions={stats.get('robot_actions', '?')} "
              f"applies={stats.get('applies', '?')}/{stats.get('acks_ok', '?')} "
              f"elapsed_s={res['elapsed_s']:.1f} "
              f"swiftshader={res['swiftshader']}"
              + (f" artifact={res['artifact']}" if res["artifact"] else ""),
              flush=True)
        for failure in res["failures"]:
            print(f"  - [{failure['check']}] {failure['message']}", flush=True)
        if res.get("steps"):
            print(f"  smoke steps ({name}):", flush=True)
            for step in res["steps"]:
                mark = "PASS" if step.get("pass") else "FAIL"
                print(f"    step {step.get('n'):>2}: {mark} {step.get('name')}",
                      flush=True)
        if not res["ok"]:
            break
    failed = [r for r in results if not r["ok"]]
    print(f"browser suite: {len(results) - len(failed)}/{len(results)} passed",
          flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

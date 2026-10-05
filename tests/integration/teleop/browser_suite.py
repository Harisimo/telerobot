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
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import warnings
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
# Log-order tail for the excursion-series selectors below: the wall-clock
# +0.2s tail's log-order equivalent (~0.2s of pump/frame traffic at the
# observed ~65 log lines/s). Covers the one-tick pump lag between the last
# window frame and its action without reaching the next phase (inter-phase
# sleeps are 200-450ms of log traffic).
LOG_TAIL_ENTRIES = 16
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
        if path in ("/", "/index.html"):
            # Production parity: the real WebXR server injects
            # window.telerobotConfig per GET from its own process env
            # (see webxr_server.index: TELEROBOT_D1B_DIAGNOSTICS=1 turns the
            # Debug-only Testing/Teleop-Trace pages on). The bare static
            # server would otherwise always render Debug OFF, so mirror
            # that injection here, read from THIS process env. The injected
            # script is inert JSON assignment; with the flag unset the page
            # behaves exactly as before (flag reads false instead of
            # undefined, both falsy).
            try:
                web_ui = Path(self.directory) if getattr(self, "directory", None) else None
                html_path = (web_ui / "index.html") if web_ui is not None else None
                html = Path(str(html_path)).read_text(encoding="utf-8")
                flag = "true" if os.environ.get("TELEROBOT_D1B_DIAGNOSTICS", "0") == "1" else "false"
                config_script = (
                    "<script>window.telerobotConfig = "
                    '{"datasetConfigured": false, '
                    f'"d1bDiagnosticsEnabled": {flag}}};</script>\n'
                )
                html, count = re.subn(
                    r'<script src="js/websocket-manager\.js(\?[^"]*)?"></script>',
                    config_script + r'    <script src="js/websocket-manager.js\1"></script>',
                    html)
                if not count:
                    raise ValueError("websocket-manager script tag not found")
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                body = f"harness index injection failed: {exc!r}".encode()
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            return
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
        self.visual_dir = self.workdir / "visual"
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
        # Port gate with TIME_WAIT grace: rapid sequential runs leave the
        # closed page<->backend socket in TIME_WAIT, which fails a plain
        # bind on Windows without SO_REUSEADDR for a while. Distinguish
        # residue (connect refused: nobody listening) from a REAL foreign
        # listener (connect succeeds: fail fast, it would corrupt the run
        # since the production page hardcodes ws://<host>:8080).
        deadline = time.monotonic() + 120
        while True:
            if check_port_free(self.args.backend_port):
                break
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.settimeout(3)
            try:
                probe.connect(("127.0.0.1", self.args.backend_port))
            except OSError:
                is_listener = False
            else:
                is_listener = True
            finally:
                try:
                    probe.close()
                except Exception:
                    pass
            if is_listener:
                raise ScenarioFailure(
                    f"backend port {self.args.backend_port} is occupied on Windows; "
                    "the production page hardcodes ws://<host>:8080 so a foreign "
                    "listener would corrupt the run")
            if time.monotonic() >= deadline:
                raise ScenarioFailure(
                    f"backend port {self.args.backend_port} never freed "
                    "(TIME_WAIT residue did not expire within 120s)")
            time.sleep(5)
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
        # Hygiene: a previous load-failure attempt in this same workdir
        # (the SwiftShader retry reuses workdir/visual_dir) can leave a
        # stale failure-current.png that a later green run must not carry
        # (it is not in the manifest, so it reads as a misleading failure
        # image). Drop it at driver start; the real failure capture in the
        # driver finish() path is unchanged and rewrites it on failure.
        try:
            stale = self.visual_dir / "failure-current.png"
            if stale.exists():
                stale.unlink()
        except Exception:
            pass
        debug_port = pick_free_port()
        node_cmd = shutil.which("node") or "node"
        cmd = [node_cmd, str(REPO_ROOT / "tests" / "integration" / "teleop" / "browser_driver.mjs"),
               "--url", f"http://127.0.0.1:{self.page_port}/index.html",
               "--scenario", self.scenario,
               "--seed", str(self.args.seed),
               "--out", str(self.driver_out),
               "--visual-dir", str(self.visual_dir),
               "--debug-port", str(debug_port)]
        # Grip-probe opt-in (pre-load injection) for the sweep scenarios
        # only: the production snapshot accessor is exposed at component
        # init when the flag is set. Every other scenario runs with the
        # production default-OFF silence.
        if self.scenario in ("browser_custom_matrix", "browser_custom_clutch"):
            cmd += ["--grip-probe"]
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


# Objective visual-framing invariants (b7_visual inspection captures; no
# pixel diffs). Thresholds are calibrated from the green straight-on run
# and guardbanded so ordinary layout growth does not flake the suite,
# while a genuinely oblique, off-center, or postage-stamp capture still
# fails: facing dot is 1.0, center offset ~0, min row height 38px+,
# corner margin 43px+. Occupancy floor is 22% (NOT 30/35%: the real
# panels are tall and narrow -- content aspect ~0.41-0.47 in a 1280x900
# viewport -- so even a perfect margin-hugging close-up is height-capped
# at ~24-29% area; controls-standard caps at ~28.8% even full-bleed at
# zero margin, proven geometrically. Green straight-on close-ups with
# 38-41px rows measure 23.7-26.6%; the old oblique captures measured
# 15-20.3%. The framing numbers are pure projection math on a
# deterministic seeded layout, so run-to-run variance is sub-pp and the
# floor separates good from bad with margin on both sides; row height,
# corners, facing, and centering gate readability redundantly).
VISUAL_FRAMING_FACING_DOT_MIN = 0.995
VISUAL_FRAMING_CENTER_DIAG_MAX = 0.05
VISUAL_FRAMING_OCCUPANCY_MIN_PCT = 22.0
VISUAL_FRAMING_OCCUPANCY_MAX_PCT = 85.0
VISUAL_FRAMING_ROW_HEIGHT_MIN_PX = 24.0
VISUAL_FRAMING_CORNER_MARGIN_MIN_PX = 24.0
VISUAL_FRAMING_CLIP_TOLERANCE_PX = 2.0


def _framing_entries(visual):
    visual = visual or {}
    entries = visual.get("entries") or visual.get("screenshots") or []
    return [e for e in entries if isinstance(e, dict)]


def analyze_visual_framing(visual, failures, expected_names=None,
                           manifest_path=None):
    """Objective framing invariants over inspection captures.

    Same check() style as analyze(). Marks offending in-memory entries with
    recapture=True and, when manifest_path points at a visual_manifest.json,
    persists top-level recaptureRequired plus per-entry recapture flags.
    Returns True when recapture is required (a simple flag the
    orchestrator/visual analyst must honor, not a protocol).
    """
    entries = _framing_entries(visual)
    by_name = {e.get("name"): e for e in entries}
    names = sorted(expected_names) if expected_names else sorted(by_name)
    offenders = {name: [] for name in names}
    details = {}

    def _num(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if number == number else None  # reject NaN

    for name in names:
        entry = by_name.get(name) or {}
        framing = entry.get("framing") or {}
        capture = framing.get("capture") or {}
        clip = capture.get("clip") or {}
        fallback = capture.get("fallback") or framing.get("fallback")
        detail = {"view": entry.get("view") or framing.get("view"),
                  "fallback": fallback}
        details[name] = detail
        if not framing.get("ok") or fallback:
            offenders[name].append("framing-ok")
            detail["ok"] = framing.get("ok")
        if (entry.get("view") or framing.get("view")) != "inspection":
            offenders[name].append("framing-ok")
            detail["view_ok"] = False
        dot = _num(framing.get("facingDot"))
        detail["facingDot"] = dot
        if dot is None or dot < VISUAL_FRAMING_FACING_DOT_MIN:
            offenders[name].append("framing-facing")
        offset = _num(framing.get("centerOffsetDiag"))
        detail["centerOffsetDiag"] = offset
        if offset is None or offset > VISUAL_FRAMING_CENTER_DIAG_MAX:
            offenders[name].append("framing-centered")
        occupancy = _num(framing.get("occupancyPct"))
        detail["occupancyPct"] = occupancy
        if (occupancy is None
                or occupancy < VISUAL_FRAMING_OCCUPANCY_MIN_PCT
                or occupancy > VISUAL_FRAMING_OCCUPANCY_MAX_PCT):
            offenders[name].append("framing-occupancy")
        row_height = _num(framing.get("minRowHeightPx"))
        detail["minRowHeightPx"] = row_height
        if row_height is None or row_height < VISUAL_FRAMING_ROW_HEIGHT_MIN_PX:
            offenders[name].append("framing-row-height")
        margin = _num(framing.get("cornerMarginPx"))
        detail["cornerMarginPx"] = margin
        if (not framing.get("cornersInside")
                or margin is None
                or margin < VISUAL_FRAMING_CORNER_MARGIN_MIN_PX):
            offenders[name].append("framing-corners")
        out_w = _num(capture.get("outputWidth"))
        out_h = _num(capture.get("outputHeight"))
        clip_w = _num(clip.get("width"))
        clip_h = _num(clip.get("height"))
        scale = _num(clip.get("scale")) or 1.0
        detail["clip"] = {"output": [out_w, out_h],
                          "clip": [clip_w, clip_h], "scale": scale}
        if (out_w is None or out_h is None or clip_w is None
                or clip_h is None
                or abs(out_w - clip_w * scale) > VISUAL_FRAMING_CLIP_TOLERANCE_PX
                or abs(out_h - clip_h * scale) > VISUAL_FRAMING_CLIP_TOLERANCE_PX):
            offenders[name].append("framing-clip")

    for short in ("framing-ok", "framing-facing", "framing-centered",
                  "framing-occupancy", "framing-row-height",
                  "framing-corners", "framing-clip"):
        bad = sorted(n for n in names if short in offenders[n])
        check(f"visual:{short}", not bad,
              f"inspection framing invariant failed ({short})", failures,
              {"offenders": bad,
               "details": {n: details[n] for n in bad}})

    recapture_required = any(offenders[n] for n in names)
    for name in names:
        if offenders[name] and by_name.get(name) is not None:
            by_name[name]["recapture"] = True
    if recapture_required:
        check("visual:recapture-required", False,
              "framing invariant failed: recapture the inspection views",
              failures, {"offenders": {n: offenders[n] for n in names
                                       if offenders[n]}})
        for name in names:
            if by_name.get(name) is not None:
                by_name[name]["recapture"] = True
    if manifest_path is not None:
        propagate_recapture_required(manifest_path, entries,
                                     recapture_required)
    return recapture_required


def propagate_recapture_required(manifest_path, entries,
                                 recapture_required=None):
    """Persist RECAPTURE_REQUIRED into a visual_manifest.json on disk.

    Simple flag only: sets top-level recaptureRequired and per-entry
    recapture for the offending (or, when unknown, all inspection) entries.
    Never raises; reports what it did.
    """
    from pathlib import Path as _Path
    path = _Path(str(manifest_path))
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"persisted": False, "error": repr(exc)}
    items = manifest.get("entries")
    if not isinstance(items, list):
        items = manifest.get("screenshots") or []
    flagged = set()
    if recapture_required is None:
        recapture_required = bool(manifest.get("recaptureRequired"))
    if recapture_required:
        for item in items:
            if not isinstance(item, dict):
                continue
            memory = next((e for e in (entries or [])
                           if isinstance(e, dict)
                           and e.get("name") == item.get("name")), None)
            if memory is not None:
                if memory.get("recapture"):
                    item["recapture"] = True
                    flagged.add(item.get("name"))
            elif (item.get("view") or (item.get("framing") or {}).get("view")) == "inspection":
                item["recapture"] = True
                flagged.add(item.get("name"))
        manifest["recaptureRequired"] = True
        if isinstance(manifest.get("entries"), list):
            manifest["entries"] = items
        if isinstance(manifest.get("screenshots"), list):
            for item in manifest["screenshots"]:
                if isinstance(item, dict) and item.get("name") in flagged:
                    item["recapture"] = True
    else:
        manifest.setdefault("recaptureRequired", False)
    try:
        path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    except Exception as exc:
        return {"persisted": False, "error": repr(exc)}
    return {"persisted": True,
            "recaptureRequired": bool(manifest.get("recaptureRequired")),
            "flagged": sorted(flagged)}


TESTING_VISUAL_ON_NAMES = {
    "testing-debug-on-controls",
    "testing-clamps-high",
    "testing-clamps-custom",
    "testing-clamps-custom-long-values",
    "testing-clamps-custom-scheme",
    "testing-clamps-custom-narrow",
    "testing-clamps-mixed",
    "testing-page",
    "testing-trace-stopped",
    "testing-trace-section",
    "testing-trace-recording",
    "testing-trace-save-blocked",
    "testing-perf-live-values",
    "testing-capture-stopped",
    "testing-capture-recording",
    "testing-capture-short-name",
    "testing-capture-long-name",
    "testing-trace-long-save",
    "testing-narrow",
    "testing-back-to-controls",
}
TESTING_VISUAL_OFF_NAMES = {
    "testing-debug-off-controls",
}


def _analyze_testing_visual(driver, failures, expects):
    """Suite-side checks for the Debug Testing-tab visual scenario.

    Name/set/state-pin gates only (no pixel diffs, no framing invariants:
    the framing thresholds are calibrated for the mapping-page captures and
    visualAudit's element inventory is mapping/tab-oriented, so the Testing
    renders are human-review evidence via visual_report.html, not gated
    captures). The driver pins activeTab/testingOpen/status/perf/capture
    per capture in snapshots.testingStates (activeTab-derived tab model:
    Testing is a 4th peer tab, the trace is embedded, and no modal ever
    opens, so d1bOpen reads False on every pin).
    Clamp cases pin the unified row label + custom-row visibility via
    snapshots.testingClamps (clampAudit probe); the trace section pins the
    visible embedded rows via snapshots.testingTraceSection; telemetry
    fixtures pin perf/captureStatus strings. Every manifest entry must say
    how it was produced (real vs injected-fixture).
    """
    visual = driver.get("visual") or {}
    entries = visual.get("entries") or []
    dbg = ((driver.get("snapshots") or {}).get("testingDebug")) or {}
    minimum = 1 if dbg.get("debug") is False else expects.get("visual_min", 1)
    check("visual:manifest-captures", len(entries) >= minimum,
          "testing visual scenario captured too few screenshots", failures,
          {"captured": len(entries), "minimum": minimum})
    warnings = visual.get("warnings") or []
    check("visual:layout-sanity", not warnings,
          "visual layout sanity warnings observed", failures,
          {"warnings": warnings[:20]})
    by_name = {entry.get("name"): entry for entry in entries}
    expected_names = (TESTING_VISUAL_OFF_NAMES
                      if dbg.get("debug") is False
                      else TESTING_VISUAL_ON_NAMES)
    check("visual:exact-capture-names", set(by_name) == expected_names,
          "testing visual scenario did not produce the exact named capture set",
          failures, {"expected": sorted(expected_names),
                     "actual": sorted(by_name),
                     "debug": dbg.get("debug")})
    if dbg.get("debug") is False:
        return
    pins = ((driver.get("snapshots") or {}).get("testingStates")) or {}

    def state_is(name, *, active_tab=None, testing_open=None):
        pin = pins.get(name) or {}
        ok = True
        if active_tab is not None:
            ok = ok and pin.get("activeTab") == active_tab
        if testing_open is not None:
            ok = ok and pin.get("testingOpen") is testing_open
        # The trace is embedded in the Testing tab: no modal ever opens.
        ok = ok and pin.get("d1bOpen") is False
        return ok

    for name, tab, t_open in (
        ("testing-debug-on-controls", "general", False),
        ("testing-clamps-high", "control", False),
        ("testing-clamps-custom", "control", False),
        ("testing-clamps-custom-long-values", "control", False),
        ("testing-clamps-custom-scheme", "control", False),
        ("testing-clamps-custom-narrow", "control", False),
        ("testing-clamps-mixed", "control", False),
        ("testing-page", "testing", True),
        ("testing-trace-stopped", "testing", True),
        ("testing-trace-section", "testing", True),
        ("testing-trace-recording", "testing", True),
        ("testing-trace-save-blocked", "testing", True),
        ("testing-perf-live-values", "testing", True),
        ("testing-capture-stopped", "testing", True),
        ("testing-capture-recording", "testing", True),
        ("testing-capture-short-name", "testing", True),
        ("testing-capture-long-name", "testing", True),
        ("testing-trace-long-save", "testing", True),
        ("testing-narrow", "testing", True),
        ("testing-back-to-controls", "general", False),
    ):
        check(f"visual:state:{name}",
              state_is(name, active_tab=tab, testing_open=t_open),
              f"{name} has the wrong Testing tab state", failures,
              pins.get(name))
    stopped = (pins.get("testing-trace-stopped") or {}).get("status") or ""
    check("visual:trace-stopped-status",
          stopped.startswith("Stopped"),
          "embedded trace does not read Stopped on the Testing tab", failures,
          {"status": stopped})
    recording = (pins.get("testing-trace-recording") or {}).get("status") or ""
    check("visual:trace-recording-status",
          recording.startswith("Recording"),
          "embedded trace does not read Recording after Start", failures,
          {"status": recording})
    # The fake stack cannot inject trace records (records come only from
    # real connected sends), so with zero records Save stays disabled by
    # production convention (vr-button swallows disabled presses): the
    # scenario pins the disabled affordance instead of clicking it.
    save_pin = pins.get("testing-trace-save-blocked") or {}
    check("visual:trace-save-blocked",
          save_pin.get("saveDisabled") is True,
          "Save Trace to PC is not disabled at 0 records", failures,
          save_pin)
    # No backend is connected in this visual-only scenario, so no telemetry
    # push ever arrives: performance stays unavailable and the Diagnostic
    # Capture status stays truthfully Stopped (the harness-safe Start press
    # no-ops in the relay and the disabled Stop press is never clicked).
    page_pin = pins.get("testing-page") or {}
    check("visual:trace-perf-unavailable",
          (page_pin.get("perfStatus") or page_pin.get("perf") or "") == "unavailable",
          "performance line claims live values with no backend push",
          failures, {"perf": page_pin.get("perfStatus", page_pin.get("perf"))})
    capture_status = save_pin.get("captureStatus") or ""
    check("visual:capture-stopped-status",
          capture_status == "Stopped",
          "diagnostic capture status is not truthfully Stopped without a backend push",
          failures, {"captureStatus": capture_status})
    # Movement Clamps pins (Control tab): High via one real unified-row
    # press, Custom with both custom rows visible via a second real press,
    # Mixed from a synthetic runtime_settings joint!=EE adoption.
    clamps = ((driver.get("snapshots") or {}).get("testingClamps")) or {}
    high = clamps.get("testing-clamps-high") or {}
    check("visual:clamps-high-label",
          high.get("clampLabel") == "Movement Clamps: High",
          "clamp row does not read High after the real press", failures,
          high)
    custom = clamps.get("testing-clamps-custom") or {}
    check("visual:clamps-custom-rows",
          custom.get("clampLabel") == "Movement Clamps: Custom"
          and custom.get("jointCustomVisible") is True
          and custom.get("eeCustomVisible") is True,
          "Custom clamps do not show both custom rows", failures,
          custom)
    long_values = clamps.get("testing-clamps-custom-long-values") or {}
    check("visual:clamps-custom-long-values",
          long_values.get("clampLabel") == "Movement Clamps: Custom"
          and long_values.get("jointCustomText") == "Joint Custom: 87.5 degrees"
          and long_values.get("eeCustomText") == "EE Custom: 875 mm",
          "long Custom values did not adopt via state adoption", failures,
          long_values)
    scheme_custom = clamps.get("testing-clamps-custom-scheme") or {}
    check("visual:clamps-custom-scheme",
          scheme_custom.get("clampLabel") == "Movement Clamps: Custom"
          and scheme_custom.get("scheme") == "Custom"
          and scheme_custom.get("jointCustomVisible") is True
          and scheme_custom.get("eeCustomVisible") is True,
          "Custom clamps + Custom scheme did not adopt", failures,
          scheme_custom)
    narrow = clamps.get("testing-clamps-custom-narrow") or {}
    check("visual:clamps-custom-narrow-rows",
          narrow.get("clampLabel") == "Movement Clamps: Custom"
          and narrow.get("jointCustomVisible") is True
          and narrow.get("eeCustomVisible") is True,
          "Custom clamp rows missing in the constrained layout", failures,
          narrow)
    # Custom-stack geometry gating from the clampAudit probe: the four
    # adjacencies must each keep a strict >= 0.005 m edge gap
    # (buttonHalf 0.033 pairs, textHalf 0.020 pairs). A capture whose
    # probe carries no geometry at all is skipped with a warning (a
    # driver older than the geometry probe); a present-but-incomplete
    # probe is a hard failure.
    def _clamp_geom_ok(name):
        audit = clamps.get(name) or {}
        geom = audit.get("geometry") if isinstance(audit, dict) else None
        if not isinstance(geom, dict) or not isinstance(geom.get("entities"), list):
            return None, {"reason": "clamp geometry probe unavailable"}
        by_name = {e.get("name"): e for e in geom["entities"] if isinstance(e, dict) and e.get("name")}
        needed = ("jointCustom", "endEffectorCustom", "controlScheme",
                  "mappingNav", "help1", "help2", "help3", "precision")
        missing = [n for n in needed
                   if n not in by_name or by_name[n].get("y") is None]
        if missing:
            return False, {"missing": missing}
        for upper, lower in (("jointCustom", "endEffectorCustom"),
                             ("endEffectorCustom", "controlScheme"),
                             ("mappingNav", "help1"),
                             ("help3", "precision")):
            try:
                gap = float(by_name[upper].get("bottom")) - float(by_name[lower].get("top"))
            except (TypeError, ValueError):
                return False, {"missingEdge": (upper, lower)}
            if not gap >= 0.005 - 1e-9:
                return False, {"overlap": (upper, lower, gap)}
        return True, {"entities": len(by_name)}
    for _name in ("testing-clamps-custom", "testing-clamps-custom-long-values",
                  "testing-clamps-custom-scheme", "testing-clamps-custom-narrow"):
        _ok, _ctx = _clamp_geom_ok(_name)
        if _ok is None:
            warnings.warn(f"visual:clamp-geometry-no-overlap:{_name} skipped ({_ctx.get('reason')})",
                          RuntimeWarning)
            continue
        check(f"visual:clamp-geometry-no-overlap:{_name}", _ok,
              f"{_name} Custom clamp stack overlaps or misses probes",
              failures, dict({"pin": _name}, **_ctx))
    mixed = clamps.get("testing-clamps-mixed") or {}
    check("visual:clamps-mixed-label",
          mixed.get("clampLabel") == "Movement Clamps: Mixed",
          "clamp row does not read Mixed for the joint!=EE split",
          failures, mixed)
    # Trace-section inventory: the embedded Start/Stop/Save rows are
    # visible on the Testing tab while the trace reads Stopped.
    section = ((driver.get("snapshots") or {}).get("testingTraceSection")) or {}
    check("visual:trace-section-rows",
          (section.get("status") or "").startswith("Stopped")
          and all(row in (section.get("labels") or [])
                  for row in ("Start Trace", "Stop Trace",
                              "Save Trace to PC")),
          "trace section misses embedded rows", failures, section)
    # Synthetic telemetry fixtures (same window event the manager emits):
    # live numeric performance rows, stopped capture on a completed sample
    # with retained last-valid perf, a recording capture line (both
    # telemetry + capture populated), short/long basename captures, and a
    # long save-error reservation.
    def _row(pin, key):
        for row in (pin.get("perfRows") or []):
            if row.get("key") == key:
                return row.get("value")
        return None
    live = pins.get("testing-perf-live-values") or {}
    check("visual:perf-live-values",
          (live.get("perfStatus") or "") == "Active"
          and (_row(live, "actual") or "").find("90.0 Hz") != -1
          and (_row(live, "work") or "").find("ms") != -1
          and (_row(live, "command_path") or "").find("ms") != -1,
          "performance does not show the injected live values",
          failures, {"perfStatus": live.get("perfStatus"),
                     "actual": _row(live, "actual")})
    stopped_cap = pins.get("testing-capture-stopped") or {}
    check("visual:capture-stopped-fixture",
          stopped_cap.get("captureStatus") == "Stopped"
          and (stopped_cap.get("perfStatus") or stopped_cap.get("perf") or "")
          == "Last session (completed)",
          "stopped capture fixture lacks Stopped status + retained perf",
          failures, {"captureStatus": stopped_cap.get("captureStatus"),
                     "perfStatus": stopped_cap.get("perfStatus")})
    recording_cap = pins.get("testing-capture-recording") or {}
    check("visual:capture-recording-fixture",
          (recording_cap.get("captureStatus") or "").startswith("Recording")
          and (recording_cap.get("perfStatus") or "") == "Active"
          and (_row(recording_cap, "actual") or "").find("90.0 Hz") != -1,
          "capture recording fixture lacks Recording status + live rows (both populated)",
          failures,
          {"captureStatus": recording_cap.get("captureStatus"),
           "perfStatus": recording_cap.get("perfStatus")})
    short_cap = pins.get("testing-capture-short-name") or {}
    check("visual:capture-short-name-fixture",
          short_cap.get("captureName") == "Last capture: quest_motion_20261005_081630"
          and short_cap.get("captureStatus") == "Stopped"
          and "/" not in (short_cap.get("captureName") or ""),
          "short capture name is not basename-only",
          failures, {"captureName": short_cap.get("captureName")})
    long_cap = pins.get("testing-capture-long-name") or {}
    check("visual:capture-long-name-fixture",
          long_cap.get("captureName")
          == "Last capture: quest_motion_20261005_081630_extra_long_identifier_12345"
          and long_cap.get("captureStatus") == "Stopped"
          and "/" not in (long_cap.get("captureName") or "")
          and "data" not in (long_cap.get("captureName") or ""),
          "long capture name is not basename-only",
          failures, {"captureName": long_cap.get("captureName")})
    long_save = pins.get("testing-trace-long-save") or {}
    check("visual:trace-long-save-fixture",
          isinstance(long_save.get("saveResult"), str)
          and len(long_save.get("saveResult")) > 42,
          "long save-error fixture not pinned",
          failures, {"saveResult": long_save.get("saveResult")})
    # Full path must never appear in any in-headset Testing text.
    for _name in ("testing-perf-live-values", "testing-capture-stopped",
                  "testing-capture-recording", "testing-capture-short-name",
                  "testing-capture-long-name", "testing-trace-long-save"):
        _pin = pins.get(_name) or {}
        _texts = [str(_pin.get("captureStatus") or ""),
                  str(_pin.get("captureName") or ""),
                  str(_pin.get("perfStatus") or _pin.get("perf") or "")]
        for _row2 in (_pin.get("perfRows") or []):
            _texts.append(str(_row2.get("value") or ""))
        check(f"visual:no-full-path:{_name}",
              not any(("captures/" in t and "Last capture: quest_motion" not in t)
                      or "/data/" in t for t in _texts),
              f"{_name} renders a full capture path in-headset",
              failures, {"texts": _texts[:6]})
    # Geometry overlap gating from the probe (where feasible): sequential
    # entities must not overlap vertically (0.005 m), metric label/value
    # pairs share Y with horizontal separation instead. Adjacent full-width
    # buttons are the one exception: they sit at the Control-proven 0.070 m
    # pitch with the shared 0.066 m button height (0.004 m edge gap by
    # design, asserted exactly in test_b4_webxr_panel_hit_testing.js), so a
    # 0.005 m readability gap can never hold between two buttons. Those
    # pairs gate on strict non-overlap only (a real overlap still fails);
    # every text/button adjacency keeps the full 0.005 m gap.
    _BUTTON_PAIR_NAMES = {"traceStart", "traceStop", "traceSavePc",
                          "traceDownload", "captureStart", "captureStop"}
    def _geom_ok(name):
        pin = pins.get(name) or {}
        geom = pin.get("geometry") or {}
        ents = geom.get("entities") or []
        if len(ents) < 10:
            return False, {"entities": len(ents)}
        by_name = {e.get("name"): e for e in ents if e.get("name")}
        # Title/tab band gap.
        title = by_name.get("testingTitle")
        if not title or title.get("y") is None:
            return False, {"missing": "testingTitle"}
        if abs(float(title.get("y")) - 0.135) > 1e-6:
            return False, {"titleY": title.get("y")}
        if float(geom.get("tabBottom", 0.192)) - float(title.get("top")) < 0.03 - 1e-9:
            return False, {"tabGap": float(geom.get("tabBottom", 0.192)) - float(title.get("top"))}
        order = [e.get("name") for e in ents]
        for i in range(len(ents) - 1):
            a, b = ents[i], ents[i + 1]
            if a.get("y") is None or b.get("y") is None:
                return False, {"missingY": (a.get("name"), b.get("name"))}
            an, bn = a.get("name") or "", b.get("name") or ""
            if an.startswith("perfRowLabel:") and bn == "perfRowValue:" + an.split(":", 1)[1]:
                if abs(float(a.get("y")) - float(b.get("y"))) > 1e-9:
                    return False, {"metricY": (an, bn)}
                ax = float(a.get("x") if a.get("x") is not None else -0.30)
                bx = float(b.get("x") if b.get("x") is not None else 0.30)
                aw = float(a.get("width") if a.get("width") is not None else 0.28)
                bw = float(b.get("width") if b.get("width") is not None else 0.28)
                # Label right edge (ax+aw = -0.02) clears value left (bx-bw = +0.02).
                if not ((ax + aw) <= (bx - bw) - 0.03 + 1e-9):
                    return False, {"metricGap": (an, ax + aw, bx - bw)}
                continue
            # Save reservation uses 2 lines worst case.
            a_bottom = float(a.get("bottom"))
            b_top = float(b.get("top"))
            if a.get("name") == "traceSave":
                a_bottom = min(a_bottom, float(a.get("y")) - 0.040 - 0.02)
            if an in _BUTTON_PAIR_NAMES and bn in _BUTTON_PAIR_NAMES:
                if not (b_top <= a_bottom + 1e-9):
                    return False, {"overlap": (an, bn, a_bottom, b_top), "order": order}
                continue
            if not (b_top + 0.005 <= a_bottom + 1e-9):
                return False, {"overlap": (an, bn, a_bottom, b_top), "order": order}
        return True, {"entities": len(ents)}
    for _name in ("testing-page", "testing-trace-recording",
                  "testing-perf-live-values", "testing-capture-recording",
                  "testing-capture-short-name", "testing-capture-long-name",
                  "testing-trace-long-save", "testing-narrow"):
        _ok, _ctx = _geom_ok(_name)
        check(f"visual:geometry-no-overlap:{_name}", _ok,
              f"{_name} Testing geometry overlaps or misses probes",
              failures, dict({"pin": _name}, **_ctx))
    # Manifest honesty: every capture says how its state was produced
    # (real interaction vs injected fixture) so the visual report cannot
    # mislead the analyst.
    for entry in entries:
        meta = entry.get("metadata") or {}
        check(f"visual:manifest-how:{entry.get('name')}",
              meta.get("producedBy") in ("real", "injected-fixture")
              and isinstance(meta.get("how"), str) and len(meta["how"]) > 0,
              "capture manifest entry does not say how it was produced",
              failures, {"name": entry.get("name"),
                         "producedBy": meta.get("producedBy")})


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
    # Log-order causality map (evidence, 20260919 full_stack_smoke
    # artifacts 021453/021843): the server JSONL wall clock stepped
    # backwards 1.5-2.3s exactly once per run inside the alt-close
    # measurement area (every 20260919 log shows such steps; no
    # 20260917-18 log does: environmental WSL/host clock behavior, not
    # product). Wall-clock action windows then pull in unrelated actions
    # and the entry-anchored excursion metric collapses to 0. Log
    # position is the causal signal: each robot_action is logged in the
    # same pump iteration as its dispatch, strictly after the frame it
    # consumed. The excursion-series selectors below therefore window by
    # log position, not wall clock.
    _entry_idx = {id(e): i for i, e in enumerate(entries)}
    _action_entry_idx = [i for i, e in enumerate(entries)
                         if e.get("kind") == "robot_action"
                         and isinstance(e.get("record"), dict)]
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

    meta = BROWSER_SCENARIOS[scenario]
    expects = meta.get("expects", {})
    # Visual-only scenarios (b7_testing_visual) capture pure client-side UI
    # through the same captureVisual/CDP path without ever connecting: the
    # Testing tab (embedded Teleop Trace) renders with zero backend traffic, so the
    # frame/handshake gates below do not apply. driver:ok + fatal
    # console/page/network + drift gates above still apply to every
    # scenario.
    if not expects.get("visual_only"):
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

    if "applies_min" in expects:
        check("server:applies", len(acked) >= expects["applies_min"],
              "too few acked runtime applies", failures, stats)
    if expects.get("testing_visual"):
        _analyze_testing_visual(driver, failures, expects)
    elif "visual_min" in expects:
        visual = driver.get("visual") or {}
        entries = visual.get("entries") or []
        check("visual:manifest-captures", len(entries) >= expects["visual_min"],
              "visual scenario captured too few screenshots", failures,
              {"captured": len(entries), "minimum": expects["visual_min"]})
        warnings = visual.get("warnings") or []
        check("visual:layout-sanity", not warnings,
              "visual layout sanity warnings observed", failures,
              {"warnings": warnings[:20]})
        by_name = {entry.get("name"): entry for entry in entries}
        expected_names = {
            "controls-standard",
            "mapping-valid", "mapping-two-clutch",
            "mapping-duplicate-analog", "mapping-mixed-wrist",
            "arc-on-legacy-absent",
        }
        check("visual:exact-capture-names", set(by_name) == expected_names,
              "visual scenario did not produce the exact named capture set",
              failures, {"expected": sorted(expected_names), "actual": sorted(by_name)})

        def element(entry, name):
            return next((item for item in (entry.get("layout", {}).get("elements") or [])
                         if item.get("name") == name), None)

        def state_is(name, *, scheme=None, mapping_open=None, arc=None):
            entry = by_name.get(name) or {}
            state = entry.get("state") or {}
            ok = True
            if scheme is not None:
                ok = ok and state.get("scheme") == scheme
            if mapping_open is not None:
                ok = ok and state.get("mappingOpen") is mapping_open
            if arc is not None:
                ok = ok and str(state.get("naturalArc", "")).lower() == arc.lower()
            return ok

        for name, scheme, mapping_open in (
            ("controls-standard", "Standard", False),
            ("mapping-valid", "Custom", True),
            ("mapping-two-clutch", "Custom", True),
            ("mapping-duplicate-analog", "Custom", True),
            ("mapping-mixed-wrist", "Custom", True),
        ):
            check(f"visual:state:{name}", state_is(name, scheme=scheme, mapping_open=mapping_open),
                  f"{name} has the wrong scheme/mapping page state", failures,
                  (by_name.get(name) or {}).get("state"))

        # Forbidden strings scene-wide: no removed Quest title, no retired
        # transfer/draft narration, no selector text, no internal ids.
        forbidden = ("Teleoperation", "Clutch moved", "Draft scheme",
                      "Apply to send", "Clutch Input:")
        for name in sorted(expected_names):
            entry = by_name.get(name) or {}
            texts = [(item.get("text") or "")
                     for item in ((entry.get("layout") or {}).get("elements") or [])]
            texts.append(str(((entry.get("state") or {}).get("status")) or ""))
            texts.append(str(((entry.get("state") or {}).get("notice")) or ""))
            pins = ((driver.get("snapshots") or {}).get("visualStates") or {}).get(name) or {}
            texts.append(str(pins.get("status") or ""))
            texts.append(str(pins.get("notice") or ""))
            hit = [t for t in texts if any(f in t for f in forbidden)]
            check(f"visual:no-forbidden:{name}", not hit,
                  f"{name} exposes a removed/retired string", failures, hit[:4])

        # (A) main Controls: no Teleoperation (covered above), and the nav
        # row reads 'Custom Controller Mapping  >'.
        nav_el = element(by_name.get("controls-standard") or {}, "mapping-nav")
        check("visual:A-nav-label",
              bool(nav_el and nav_el.get("visible")
                   and nav_el.get("text") == "Custom Controller Mapping  >"),
              "main Controls nav is not 'Custom Controller Mapping  >'", failures, nav_el)

        # (B) mapping page: title, six rows, valid dirty draft, concise
        # unsaved status,Apply enabled, title seated above the rows.
        pins_b = ((driver.get("snapshots") or {}).get("visualStates") or {}).get("mapping-valid") or {}
        layout_b = pins_b.get("layout") or {}
        check("visual:B-title",
              layout_b.get("title") == "Custom Controller Mapping",
              "mapping page title is wrong", failures, layout_b.get("title"))
        rows_b = [r for r in (layout_b.get("rows") or []) if r.get("visible", True)]
        check("visual:B-six-rows", len(rows_b) == 6,
              "mapping page does not show six rows", failures, rows_b)
        try:
            title_y = layout_b.get("titleY")
            top_row_y = max(r.get("y") for r in rows_b
                            if isinstance(r.get("y"), (int, float)))
            gap_ok = (isinstance(title_y, (int, float))
                      and title_y - top_row_y >= 0.04)
        except Exception:
            gap_ok = False
        check("visual:B-title-gap", gap_ok,
              "title/row spacing is missing", failures, layout_b)
        status_b = (by_name.get("mapping-valid") or {}).get("state", {}).get("status") or ""
        check("visual:B-status",
              status_b in ("Unsaved changes — Apply to save", "No unsaved changes")
              and len(status_b) <= 80,
              "valid draft status is not the concise unsaved/quiet line",
              failures, {"status": status_b})
        check("visual:B-apply-enabled",
              bool(pins_b.get("afford") and pins_b["afford"].get("disabled") is False),
              "Apply is not enabled on the valid draft", failures, pins_b.get("afford"))

        # (C) two Clutches: red block + Apply visibly disabled.
        pins_c = ((driver.get("snapshots") or {}).get("visualStates") or {}).get("mapping-two-clutch") or {}
        layout_c = pins_c.get("layout") or {}
        check("visual:C-block",
              isinstance(pins_c.get("status"), str)
              and "Clutch is assigned to multiple controls" in pins_c["status"],
              "two-Clutch draft lacks the red block line", failures, pins_c.get("status"))
        check("visual:C-block-red",
              (layout_c.get("statusColor") or "").lower() == "#ef9a9a",
              "two-Clutch block line is not the red style", failures,
              layout_c.get("statusColor"))
        check("visual:C-apply-disabled",
              bool(pins_c.get("afford") and pins_c["afford"].get("disabled") is True),
              "Apply is not disabled on the two-Clutch draft", failures,
              pins_c.get("afford"))

        # (D) duplicate Gripper Analog: amber warning + Apply enabled.
        pins_d = ((driver.get("snapshots") or {}).get("visualStates") or {}).get("mapping-duplicate-analog") or {}
        layout_d = pins_d.get("layout") or {}
        check("visual:D-warning",
              isinstance(pins_d.get("notice"), str)
              and "Warning" in pins_d["notice"]
              and "multiple controls" in pins_d["notice"],
              "duplicate draft lacks the amber warning", failures, pins_d.get("notice"))
        check("visual:D-warning-amber",
              (layout_d.get("noticeColor") or "").lower() == "#ffe082",
              "duplicate warning line is not the amber style", failures,
              layout_d.get("noticeColor"))
        check("visual:D-apply-enabled",
              bool(pins_d.get("afford") and pins_d["afford"].get("disabled") is False),
              "Apply is not enabled on the duplicate warning draft", failures,
              pins_d.get("afford"))

        # (E) mixed digital+analog wrist roll: amber warning + Apply enabled.
        pins_e = ((driver.get("snapshots") or {}).get("visualStates") or {}).get("mapping-mixed-wrist") or {}
        layout_e = pins_e.get("layout") or {}
        check("visual:E-warning",
              isinstance(pins_e.get("notice"), str)
              and "Wrist Roll has both analog and button controls" in pins_e["notice"],
              "mixed-wrist draft lacks the analog+button warning",
              failures, pins_e.get("notice"))
        check("visual:E-warning-amber",
              (layout_e.get("noticeColor") or "").lower() == "#ffe082",
              "mixed-wrist warning line is not the amber style", failures,
              layout_e.get("noticeColor"))
        check("visual:E-apply-enabled",
              bool(pins_e.get("afford") and pins_e["afford"].get("disabled") is False),
              "Apply is not enabled on the mixed-wrist warning draft", failures,
              pins_e.get("afford"))

        # Warning vs error styles are distinct (amber notice vs red status).
        check("visual:warning-vs-error-style",
              (layout_d.get("noticeColor") or "").lower() != (layout_c.get("statusColor") or "").lower()
              and (layout_e.get("noticeColor") or "").lower() != (layout_c.get("statusColor") or "").lower(),
              "warning and error line styles are not distinct", failures,
              {"warning": layout_d.get("noticeColor"), "error": layout_c.get("statusColor")})

        # Disabled Apply is distinguishable from the enabled one.
        apply_b = element(by_name.get("mapping-valid") or {}, "mapping-apply")
        apply_c = element(by_name.get("mapping-two-clutch") or {}, "mapping-apply")
        check("visual:disabled-apply-distinct",
              bool(apply_b and apply_c
                   and apply_c.get("disabled") is True and apply_b.get("disabled") is False
                   and (apply_b.get("style") or {}).get("materialColor")
                   != (apply_c.get("style") or {}).get("materialColor")),
              "disabled Apply is not distinguishable from enabled Apply",
              failures, {"enabled": apply_b, "disabled": apply_c})

        # (F) Arc ON, retired-row-free page: the removed wrist-compensation
        # row is absent from both captures (page-side visualAudit scans live
        # button labels for the retired wording and exposes retiredRows);
        # Natural Arc still reads On with the editor closed.
        def retired_rows(name):
            return ((by_name.get(name) or {}).get("layout", {}) or {}).get("retiredRows") or []
        std_retired = retired_rows("controls-standard")
        arc_retired = retired_rows("arc-on-legacy-absent")
        check("visual:F-no-legacy-row",
              state_is("arc-on-legacy-absent", scheme="Standard", mapping_open=False, arc="On")
              and not std_retired and not arc_retired,
              "retired wrist-compensation row resurfaced on the Controls page",
              failures, {"std": std_retired, "arc_on": arc_retired})
        selected_tab = element(by_name.get("controls-standard") or {}, "tab-control")
        normal_tab = element(by_name.get("controls-standard") or {}, "tab-general")
        if selected_tab and normal_tab:
            check("visual:selected-tab-style-distinct",
                  (selected_tab.get("style") or {}).get("materialColor")
                  != (normal_tab.get("style") or {}).get("materialColor"),
                  "selected Control tab style must differ from an unselected tab", failures,
                  {"selected": selected_tab.get("style"), "normal": normal_tab.get("style")})

        ROW_ELEMENTS = ("mapping-grip", "mapping-trigger",
                        "mapping-face_primary", "mapping-face_secondary",
                        "mapping-thumbstick_y", "mapping-thumbstick_x")

        def row_elements(entry):
            layout = (entry.get("layout") or {}).get("elements") or []
            return [item for item in layout if item.get("name") in ROW_ELEMENTS]

        def holders(entry):
            return [item for item in row_elements(entry)
                    if isinstance(item.get("text"), str)
                    and item.get("text", "").endswith("— Clutch")]

        # 6-row Clutch layout per mapping state: exactly 6 visible rows,
        # the `<base> — Clutch` suffix on the expected (first-holder) row,
        # the draft-level engage count per state (two for the red
        # two-Clutch block: only the first holder carries the suffix, the
        # second renders '<base>: Clutch'), no `Clutch Input:` selector
        # text, and page-side pin agreement from the manifest.
        CLUTCH_STATES = {
            "mapping-valid": ("mapping-grip", "Grip — Clutch", 1),
            "mapping-two-clutch": ("mapping-grip", "Grip — Clutch", 2),
            "mapping-duplicate-analog": ("mapping-grip", "Grip — Clutch", 1),
            "mapping-mixed-wrist": ("mapping-grip", "Grip — Clutch", 1),
        }
        for name, (row, label, want) in CLUTCH_STATES.items():
            entry = by_name.get(name) or {}
            rows = row_elements(entry)
            seen = holders(entry)
            holder = element(entry, row)
            draft_bindings = ((entry.get("state") or {}).get("draft") or {}).get("bindings") or {}
            engages = [k for k, v in draft_bindings.items() if v == "engage"]
            check(f"visual:rows:{name}",
                  len(rows) == 6 and all(r.get("visible") for r in rows),
                  f"{name} does not show exactly 6 visible mapping rows", failures,
                  [{"name": r.get("name"), "text": r.get("text"),
                    "visible": r.get("visible")} for r in rows])
            check(f"visual:clutch:{name}",
                  len(seen) == 1
                  and holder is not None and holder.get("visible")
                  and holder.get("text") == label
                  and len(engages) == want,
                  f"{name} does not show the holder suffix with {want} draft clutch(es)",
                  failures, {"holders": [(h.get("name"), h.get("text")) for h in seen],
                             "engages": engages, "expected": (row, label)})
            texts = [(item.get("text") or "")
                     for item in ((entry.get("layout") or {}).get("elements") or [])]
            check(f"visual:no-selector:{name}",
                  not any("Clutch Input:" in text for text in texts),
                  f"{name} still exposes a Clutch Input selector", failures, texts)
            pins = ((driver.get("snapshots") or {}).get("visualStates") or {}).get(name) or {}
            pin_rows = pins.get("rows") or []
            check(f"visual:pins:{name}",
                  pins.get("holdersOk") is True
                  and pins.get("selectorAbsent") is True
                  and not (pins.get("oldDirectionLabels") or [])
                  and len(pin_rows) == 6 and all(r.get("label") for r in pin_rows)
                  and pins.get("holder") == row.replace("mapping-", ""),
                  f"{name} page-side pins disagree with the manifest", failures, pins)
        # (D) draft bindings: Grip clutch, Trigger + U/D both Gripper
        # Analog (the duplicate), L/R untouched.
        dup_state = (by_name.get("mapping-duplicate-analog") or {}).get("state") or {}
        dup_bindings = (dup_state.get("draft") or {}).get("bindings") or {}
        check("visual:D-draft",
              dup_bindings.get("grip") == "engage"
              and dup_bindings.get("trigger") == "gripper_analog"
              and dup_bindings.get("thumbstick_y") == "gripper_analog",
              "duplicate draft does not carry Grip clutch + Trigger/U/D analog",
              failures, dup_bindings)
        # (E) draft bindings: Grip clutch, L/R Wrist Roll Analog, A/X
        # Wrist Roll Right (the mixed pair).
        mixed_state = (by_name.get("mapping-mixed-wrist") or {}).get("state") or {}
        mixed_bindings = (mixed_state.get("draft") or {}).get("bindings") or {}
        check("visual:E-draft",
              mixed_bindings.get("grip") == "engage"
              and mixed_bindings.get("thumbstick_x") == "wrist_roll_analog"
              and mixed_bindings.get("face_primary") == "wrist_roll_right",
              "mixed draft does not carry Grip clutch + analog/digital wrist",
              failures, mixed_bindings)
        # Grip compatibility pin: no mapping state's grip row may show
        # Gripper Open/Close (grip offers only None/Clutch/Gripper Analog).
        for map_name in ("mapping-valid", "mapping-two-clutch",
                         "mapping-duplicate-analog", "mapping-mixed-wrist"):
            grip_el = element(by_name.get(map_name) or {}, "mapping-grip")
            grip_text = (grip_el or {}).get("text") or ""
            check(f"visual:grip-no-open-close:{map_name}",
                  "Gripper Open" not in grip_text
                  and "Gripper Close" not in grip_text,
                  f"{map_name} grip row shows Open/Close", failures,
                  {"text": grip_text})
        discard = (driver.get("snapshots") or {}).get("draftDiscard") or {}
        check("visual:draft-discard", discard.get("mappingOpen") is False
              and discard.get("appliedUnchanged") is True,
              "Back must discard the draft without changing applied bindings", failures, discard)
        # Straight-on inspection framing invariants (no pixel diffs); a
        # failure here sets visual:recapture-required plus per-entry
        # recapture flags the orchestrator/visual analyst must honor.
        analyze_visual_framing(visual, failures,
                               expected_names=expected_names)
    if expects.get("state_has"):
        states_ok = any(
            all(isinstance((a.get("settings") or {}).get(k), str)
                for k in expects["state_has"])
            for a in acked)
        check("server:state_fields", states_ok,
              f"no acked apply carries {expects['state_has']}", failures, {})

    # NON-DESTRUCTIVE Custom editing (browser_invalid_fallback, 6-row
    # model): Clutch is a normal action on eligible rows (no `Clutch Input:`
    # selector); the editor shows exactly 6 rows with a single '— Clutch'
    # holder on open; a single-tap-per-row cycling walk changes ONLY the
    # tapped row at every step (transient 0/2-Clutch drafts included);
    # two-Clutch red-blocks with Apply disabled and zero sends; zero-Clutch
    # asks for a Clutch with Apply disabled and zero sends; repair + Apply
    # commits exactly once with the map effective; tab discard x3 sends
    # nothing and keeps the applied mapping. Status lines are the concise
    # quiet/unsaved/applied/blocked strings (no retired narration).
    # Layout seats follow title 0.08 / inputs from 0.015 / dynamic
    # notice/status/Apply/Back with no overlap. Zero backend traffic until
    # Apply (the driver proves this page-side via frozen ack/state counts);
    # the server JSONL must show no fallback-inducing apply at all.
    if expects.get("mapping_clutch"):
        clutch = ((driver.get("snapshots") or {}).get("clutchEnforced") or {})
        nav = clutch.get("navAudit") or {}
        check("nav:single-entry", nav.get("navCount") == 1,
              "mapping nav entry is not exactly one", failures, nav)
        check("nav:no-edit-mapping", not (nav.get("editMappingHits") or []),
              "'Edit Mapping' text still present", failures, nav)
        check("nav:no-teleoperation", not (nav.get("teleopHits") or []),
              "'Teleoperation' text still present", failures, nav)
        inv = clutch.get("inventory") or {}
        rows = inv.get("rows") or []
        check("editor:six-rows",
              inv.get("open") is True and len(rows) == 6
              and all(r.get("label") for r in rows),
              "mapping editor is not exactly 6 labeled rows", failures, inv)
        check("editor:no-selector", clutch.get("selectorAbsent") is True,
              "'Clutch Input:' selector still present", failures, inv)
        check("editor:no-old-directions", not (clutch.get("oldDirectionLabels") or []),
              "old thumbstick-direction rows still present", failures,
              {"old": clutch.get("oldDirectionLabels")})
        check("clutch:single-holder", clutch.get("singleHolder") is True,
              "editor does not show exactly one Clutch holder", failures,
              {"holders": clutch.get("holderLabels"),
               "holder": clutch.get("holderStart")})
        check("editor:pristine-status",
              clutch.get("pristineStatus") == "No unsaved changes",
              "pristine draft status is not the quiet line", failures,
              {"status": clutch.get("pristineStatus")})
        transitions = clutch.get("transitions") or []
        check("clutch:walk-non-destructive",
              len(transitions) >= 6
              and all(t.get("onlyTappedChanged") for t in transitions),
              "cycling walk changed a row it did not tap",
              failures, {"transitions": transitions})
        two = clutch.get("twoClutchProbe") or {}
        check("clutch:two-blocked", clutch.get("twoClutchBlocked") is True,
              "two-Clutch draft did not red-block with Apply disabled",
              failures, two)
        repaired = clutch.get("twoClutchRepairedDraft") or {}
        check("clutch:two-repaired",
              repaired.get("grip") == "engage" and repaired.get("trigger") != "engage",
              "cycling Trigger away did not leave Grip as the only Clutch",
              failures, repaired)
        probe = clutch.get("invalidProbe") or {}
        check("clutch:zero-blocked", clutch.get("invalidBlocked") is True,
              "zero-Clutch draft did not block Apply with the choose-one line",
              failures, probe)
        # Silence is proven only when the driver reached the snapshot (an
        # early throw leaves no snapshot; the cascade below already fails
        # the run, so a missing snapshot must not add a misleading probe
        # failure). The driver also fails page-side if exposed.
        if clutch.get("probeSilence") is not None:
            silence = clutch.get("probeSilence") or {}
            check("probe:silence", silence.get("present") is False,
                  "grip probe exposed without opt-in (production must be silent)",
                  failures, silence)
        discards = clutch.get("tabDiscard") or []
        check("tab:discard-x3",
              len(discards) == 3
              and all(d.get("mappingOpen") is False for d in discards)
              and all(d.get("acksSame") is True and d.get("statesSame") is True
                      for d in discards)
              and all(d.get("appliedUnchanged") is True for d in discards),
              "tab discard did not drop the draft with zero applies intact",
              failures, {"discards": discards})
        check("tab:reopened-pristine",
              clutch.get("reopenedStatus") == "No unsaved changes",
              "reopened editor is not pristine", failures,
              {"status": clutch.get("reopenedStatus")})
        layout = clutch.get("layout") or {}
        status = layout.get("status") or ""
        notice = layout.get("notice") or ""
        check("layout:concise-text",
              layout.get("open") is True
              and len(status) <= 80 and len(notice) <= 80,
              "mapping status/notice text is not concise", failures,
              {"status": status, "notice": notice})
        try:
            title_y = layout.get("titleY")
            first_y = None
            for row in (layout.get("rows") or []):
                if isinstance(row.get("y"), (int, float)):
                    first_y = row.get("y") if first_y is None else max(first_y, row.get("y"))
            seats = (isinstance(title_y, (int, float)) and abs(title_y - 0.08) < 1e-9
                     and isinstance(first_y, (int, float)) and abs(first_y - 0.015) < 1e-9)
        except Exception:
            seats = False
        check("layout:new-seats", seats,
              "mapping title/inputs are not at the 0.08/0.015 seats", failures, layout)
        try:
            status_y = layout.get("statusY")
            apply_y = layout.get("applyY")
            back_y = layout.get("backY")
            notice_y = layout.get("noticeY")
            last_row_y = None
            for row in (layout.get("rows") or []):
                if isinstance(row.get("y"), (int, float)):
                    last_row_y = row.get("y") if last_row_y is None else min(last_row_y, row.get("y"))
            ordered = (isinstance(last_row_y, (int, float))
                       and isinstance(apply_y, (int, float))
                       and isinstance(back_y, (int, float))
                       and isinstance(status_y, (int, float))
                       and last_row_y - status_y >= 0.05
                       and status_y - apply_y >= 0.05
                       and apply_y - back_y >= 0.05)
            if isinstance(notice_y, (int, float)) and isinstance(notice, str) and notice:
                ordered = ordered and last_row_y - notice_y >= 0.05 \
                    and notice_y - status_y >= -1e-9
        except Exception:
            ordered = False
        check("layout:apply-back-ordered", ordered,
              "notice/status/Apply/Back overlap the rows or each other", failures, layout)
        try:
            # All 6 rows stay visible in every draft; seats are dynamic, so
            # every row + status + Apply + Back Y must be distinct.
            ys = [r.get("y") for r in (layout.get("rows") or [])
                  if r.get("visible", True) and isinstance(r.get("y"), (int, float))]
            ys += [y for y in (notice_y, status_y, apply_y, back_y)
                   if isinstance(y, (int, float))]
            distinct = len(ys) == len({round(y, 3) for y in ys})
            spread = (max(ys) - min(ys)) if ys else 0
            no_clip = distinct and spread > 0.3 and all(
                (back_y is None or not isinstance(y, (int, float)) or y >= back_y - 1e-9)
                for y in ys)
        except Exception:
            no_clip = False
        check("layout:no-overlap-or-clip", no_clip,
              "mapping rows overlap or are clipped", failures, layout)
        check("clutch:zero-apply-until-apply",
              clutch.get("acksAfterEdits") is not None
              and clutch.get("acksAfterEdits") == clutch.get("acksBefore")
              and clutch.get("statesAfterEdits") is not None
              and clutch.get("statesAfterEdits") == clutch.get("statesBefore"),
              "clutch edits reached the backend", failures, clutch)
        check("clutch:exactly-one-apply",
              (clutch.get("applyAcksAfter") or -1) == (clutch.get("applyAcksBefore") or -1) + 1,
              "Apply did not produce exactly one apply", failures, clutch)
        no_fallback = all(not (a.get("effective") or {}).get("fallback") for a in acked)
        check("clutch:no-fallback-apply", no_fallback,
              "an invalid draft fell back server-side", failures,
              {"applies": len(acked)})

    # Driver-vs-server agreement on the effective config: the last
    # server-logged effective scheme must equal the driver's final panel
    # scheme. (Invalid drafts never reach the server under the draft UX, so
    # no fallback branch is needed; backend fallback-on-invalid-external
    # input stays covered by the fast b7_invalid_fallback scenario.)
    final_scheme = ((driver.get("snapshots") or {}).get("final") or {}).get("scheme")
    scheme_applies = [a for a in acked if (a.get("settings") or {}).get("control_scheme")]
    if scheme_applies and final_scheme:
        last = scheme_applies[-1]
        eff = last.get("effective") or {}
        requested = (last.get("settings") or {}).get("control_scheme")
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
        if expect.get("rollPositive") and len(win_actions) >= 2:
            roll = (float(win_actions[-1]["action"]["wrist_roll.pos"])
                    - float(win_actions[0]["action"]["wrist_roll.pos"]))
            check(f"phase:{name}:roll", roll > 1e-4,
                  f"sustained -X roll did not move wrist_roll ({roll:.4f})",
                  failures, {})

    # Gripper direction metric (evidence, browser_standard sweep trace):
    # the gripper travels ~20 units/frame, so a window's first->last delta
    # is contaminated by the previous phase's transient AND the next
    # phase's onset. The direction signal is the excursion from the entry
    # value while the trigger is held constant (frames confirm): open
    # proves via max-entry, close via entry-min. Threshold 5 units (5% of
    # the 0..100 range) is far above float noise and far below the
    # observed full travels (80-100).
    def gripper_series_raw(seq_start, seq_end, epoch=1):
        # UNTRIMMED seq window (evidence, browser_alternative): the gripper
        # saturates in ~70ms while phase_window trims 150ms per edge, so a
        # trimmed window can hold only the saturated plateau and the
        # excursion vanishes. The excursion metric is inherently
        # edge-robust (trigger constancy is proven separately on trimmed
        # windows), so raw windows are correct here. Epoch-scoped like
        # phase_window so a reconnect sequence reset cannot contaminate.
        # LOG-ORDER action selection (evidence, 20260919 full_stack_smoke):
        # the server wall clock stepped backwards ~2s mid-run, so a
        # wall-clock action window pulls in unrelated earlier actions and
        # the entry-anchored excursion collapses to 0 even though the
        # log-order transient (open 0->100, close 100->0) is complete.
        # Actions are selected by log position between the window's first
        # and last frame logs plus a LOG_TAIL_ENTRIES pump-lag tail.
        window = [f for f in frames
                  if isinstance(f.get("seq"), int) and f.get("_epoch", 1) == epoch
                  and seq_start < f["seq"] <= seq_end]
        if len(window) < 3:
            return []
        lo = min(_entry_idx[id(f)] for f in window)
        hi = max(_entry_idx[id(f)] for f in window) + LOG_TAIL_ENTRIES
        sel = [a for a_i, a in zip(_action_entry_idx, actions) if lo <= a_i <= hi]
        return [float(a["action"]["gripper.pos"]) for a in sel]

    def joint_series_raw(key, seq_start, seq_end, epoch=1):
        # Same raw-window excursion source as the gripper metric, but for an
        # arbitrary action joint (wrist_roll.pos for the matrix roll phases).
        # Log-order selection for the same wall-clock-step reason as above.
        window = [f for f in frames
                  if isinstance(f.get("seq"), int) and f.get("_epoch", 1) == epoch
                  and seq_start < f["seq"] <= seq_end]
        if len(window) < 3:
            return []
        lo = min(_entry_idx[id(f)] for f in window)
        hi = max(_entry_idx[id(f)] for f in window) + LOG_TAIL_ENTRIES
        sel = [a for a_i, a in zip(_action_entry_idx, actions) if lo <= a_i <= hi]
        return [float(a["action"][key]) for a in sel]

    def roll_series_raw(seq_start, seq_end, epoch=1):
        return joint_series_raw("wrist_roll.pos", seq_start, seq_end, epoch)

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
        legacy_keys = [a for a in acked
                       if any("wrist" in str(k) and "compensation" in str(k)
                              for k in (a.get("settings") or {}))]
        check("switch:arc-survive", len(arcs) == 1 and not legacy_keys,
              "Arc values changed across switches or a retired wrist key resurfaced", failures,
              {"arcs": sorted(arcs), "legacy_keys": legacy_keys})
        check("switch:no-auto-open",
              ((driver.get("snapshots") or {}).get("schemeNoAutoOpen") is True),
              "scheme cycling auto-opened the mapping editor", failures,
              {"schemeNoAutoOpen": (driver.get("snapshots") or {}).get("schemeNoAutoOpen")})
    if scenario == "browser_custom_clutch":
        probe = ((driver.get("snapshots") or {}).get("gripProbe") or {})
        check("probe:present", probe.get("present") is True,
              "window.__telerobotGripProbe is not exposed", failures, probe)
        right = probe.get("right") or {}
        check("probe:snapshot-shape",
              all(k in right for k in ("min", "cur", "max", "changes")),
              "grip probe snapshot lacks min/cur/max/changes", failures,
              {"right": right})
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
    if scenario == "browser_mapping_suppression":
        sup = ((driver.get("snapshots") or {}).get("mappingSuppression") or {})
        # A: opening the editor with the Standard clutch held releases
        # immediately and pins the wire neutral (generic phase loop proves
        # mapping_open_hold: enabled false, trigger 0.5, joystickX 0, hold).
        opener = sup.get("openRelease") or {}
        check("suppression:open-release",
              opener.get("mappingOpen") is True
              and opener.get("engaged") is False
              and abs(float(opener.get("trigger", -1)) - 0.5) < 1e-9
              and opener.get("joystickX") == 0,
              "editor open did not release + pin neutral", failures, opener)
        # B: every motion source held at once while open, still suppressed
        # (mapping_open_inputs_blocked window in the generic loop).
        blocked = sup.get("inputsBlocked") or {}
        check("suppression:inputs-blocked",
              blocked.get("engaged") is False
              and abs(float(blocked.get("trigger", -1)) - 0.5) < 1e-9
              and blocked.get("joystickX") == 0,
              "held inputs moved the robot while open", failures, blocked)
        # C + D: all four exits (Back, Control, General, Recording) close
        # the editor with the clutch held, send nothing, keep the applied
        # map, and stay disengaged until release + fresh press.
        exits = sup.get("exits") or []
        check("suppression:exits",
              len(exits) == 4
              and sorted(e.get("route") for e in exits)
              == ["Control", "General", "Recording", "back"],
              "expected Back + 3 tab exits", failures,
              {"routes": [e.get("route") for e in exits]})
        for ex in exits:
            check(f"suppression:exit:{ex.get('route')}:closed",
                  ex.get("mappingOpen") is False,
                  "exit left the editor open", failures, ex)
            check(f"suppression:exit:{ex.get('route')}:held",
                  ex.get("engaged") is False,
                  "exit auto-engaged while held", failures, ex)
            check(f"suppression:exit:{ex.get('route')}:silent",
                  ex.get("acksSame") is True and ex.get("statesSame") is True
                  and ex.get("appliedUnchanged") is True,
                  "exit reached the backend or changed the map",
                  failures, ex)
        reengaged = [p for p in driver.get("phases") or []
                     if p.get("name", "").startswith("mapping_")
                     and p.get("name", "").endswith("_reengaged")]
        check("suppression:reengaged", len(reengaged) == 4,
              "expected 4 editor-exit re-engagements", failures,
              {"cases": [p.get("name") for p in driver.get("phases") or []]})
        for phase in reengaged:
            window = phase_window(frames, phase.get("seqStart"), phase.get("seqEnd"),
                                  failures, phase["name"] + ":exists")
            if window:
                any_on = any(f["right"].get("enabled") is True for f in window)
                check(f"phase:{phase['name']}:anyEnabled", any_on,
                      "never re-engaged after fresh press", failures, {})
        # E: the analog + digital combo map is Custom-effective with the
        # intended bindings, stayed neutral while open (generic
        # mapping_editor_gripper_neutral window + excursion wobble below),
        # and resumed after exit + fresh press.
        ms_maps = [m for m in ((driver.get("snapshots") or {}).get("mx_maps") or [])
                   if m.get("name") == "MS-A"]
        check("suppression:msa-map", len(ms_maps) == 1,
              "MS-A map record missing", failures,
              {"maps": len(((driver.get("snapshots") or {}).get("mx_maps") or []))})
        if ms_maps:
            m = ms_maps[0]
            eff = m.get("effective") or {}
            b = eff.get("bindings") or {}
            check("suppression:msa-effective",
                  eff.get("scheme") == "Custom" and not m.get("fallback"),
                  "MS-A not Custom-effective without fallback", failures, m)
            check("suppression:msa-bindings",
                  b.get("grip") == "engage"
                  and b.get("trigger") == "gripper_analog"
                  and b.get("face_primary") == "gripper_open",
                  "MS-A is not Grip-clutch + Trigger-analog + A/X-Open",
                  failures, {"MS-A": b})
            check("suppression:msa-dirty-valid",
                  m.get("preStatus") == "Unsaved changes — Apply to save"
                  and m.get("applyEnabled") is True,
                  "MS-A was not applied from the dirty-valid gate",
                  failures, m)
        check("suppression:msa-neutral",
              (sup.get("gripperNeutral") or {}).get("engaged") is False
              and abs(float((sup.get("gripperNeutral") or {}).get("trigger", -1)) - 0.5) < 1e-9,
              "combo map not neutral while open", failures,
              sup.get("gripperNeutral"))
        check("suppression:msa-resumed",
              (sup.get("gripperResumed") or {}).get("engaged") is True
              and abs(float((sup.get("gripperResumed") or {}).get("trigger", -1)) - 0.75) < 1e-9,
              "analog did not resume after exit + fresh press", failures,
              sup.get("gripperResumed"))
        check("suppression:one-apply", (sup.get("applyDelta") or -1) == 1,
              "scenario did not produce exactly 1 Apply", failures, sup)
        check("suppression:no-fallback-apply",
              all(not (a.get("effective") or {}).get("fallback") for a in acked),
              "an apply fell back server-side", failures,
              {"applies": len(acked)})
        # The gripper-neutral hold window must be perfectly steady
        # server-side (same excursion metric as browser_alternative).
        for phase in driver.get("phases") or []:
            if phase.get("name") != "mapping_editor_gripper_neutral":
                continue
            series = gripper_series_raw(phase.get("seqStart"), phase.get("seqEnd"))
            if len(series) < 2:
                failures.append({"check": "phase:mapping_editor_gripper_neutral:dir",
                                 "message": "too few actions for direction check",
                                 "context": {}})
                continue
            half = series[len(series) // 2:]
            wobble = max(half) - min(half)
            check("phase:mapping_editor_gripper_neutral:dir", wobble < 5,
                  f"neutral gripper not steady (wobble={wobble:.2f})",
                  failures, {})
    if scenario == "browser_gripper_precedence":
        gp_maps = [m for m in ((driver.get("snapshots") or {}).get("mx_maps") or [])
                   if str(m.get("name") or "").startswith("GP-")]
        check("precedence:maps", len(gp_maps) == 4,
              "expected 4 precedence maps (GP-A/B/C/D)", failures,
              {"maps": len(gp_maps)})
        for m in gp_maps:
            eff = m.get("effective") or {}
            check(f"precedence:map:{m.get('name')}:effective",
                  eff.get("scheme") == "Custom" and not m.get("fallback"),
                  "map not Custom-effective without fallback", failures, m)
            b = eff.get("bindings") or {}
            holders = [inp for inp, act in b.items() if act == "engage"]
            check(f"precedence:map:{m.get('name')}:one-clutch",
                  len(holders) == 1 and holders[0] in ("grip", "trigger"),
                  "map does not carry exactly one grip/trigger clutch",
                  failures, b)
            check(f"precedence:map:{m.get('name')}:dirty-valid",
                  m.get("preStatus") == "Unsaved changes — Apply to save"
                  and m.get("applyEnabled") is True,
                  "map was not applied from the dirty-valid gate",
                  failures, m)
        by_name = {m.get("name"): ((m.get("effective") or {}).get("bindings") or {})
                   for m in gp_maps}
        check("precedence:A-bindings",
              by_name.get("GP-A", {}).get("grip") == "engage"
              and by_name.get("GP-A", {}).get("trigger") == "gripper_analog"
              and by_name.get("GP-A", {}).get("face_primary") == "gripper_open",
              "GP-A is not Grip-clutch + Trigger-analog + A/X-Open",
              failures, {"GP-A": by_name.get("GP-A")})
        check("precedence:B-bindings",
              by_name.get("GP-B", {}).get("grip") == "engage"
              and by_name.get("GP-B", {}).get("face_secondary") == "gripper_close"
              and by_name.get("GP-B", {}).get("thumbstick_y") == "gripper_analog",
              "GP-B is not Grip-clutch + B/Y-Close + U/D-analog",
              failures, {"GP-B": by_name.get("GP-B")})
        check("precedence:C-bindings",
              by_name.get("GP-C", {}).get("trigger") == "engage"
              and by_name.get("GP-C", {}).get("grip") == "gripper_analog"
              and by_name.get("GP-C", {}).get("face_primary") == "gripper_open",
              "GP-C is not Trigger-clutch + Grip-analog + A/X-Open",
              failures, {"GP-C": by_name.get("GP-C")})
        check("precedence:D-bindings",
              by_name.get("GP-D", {}).get("trigger") == "engage"
              and by_name.get("GP-D", {}).get("grip") == "gripper_analog"
              and by_name.get("GP-D", {}).get("thumbstick_y") == "gripper_analog"
              and by_name.get("GP-D", {}).get("face_primary") == "gripper_open"
              and by_name.get("GP-D", {}).get("face_secondary") == "gripper_close",
              "GP-D is not Trigger-clutch + Grip/U/D-analog + A/X-Open + B/Y-Close",
              failures, {"GP-D": by_name.get("GP-D")})
        check("precedence:no-fallback-apply",
              all(not (a.get("effective") or {}).get("fallback") for a in acked),
              "a precedence apply fell back server-side", failures,
              {"applies": len(acked)})
        check("precedence:four-applies",
              ((driver.get("snapshots") or {}).get("gripperPrecedence") or {}).get("applyDelta") == 4,
              "scenario did not produce exactly 4 Applies", failures,
              driver.get("snapshots") or {})
        # Direction proof from the server JSONL excursion (same metric as
        # browser_alternative): digitals move the gripper, post-digital
        # releases hold neutral (no analog resume), and deliberate re-moves
        # reacquire and move the gripper again. The backend gripper is
        # velocity-driven, so every open window is preceded by a close-drive
        # in the driver. The neutral-hold windows use a tail-free selector:
        # post-window re-moves legitimately move the gripper again, so the
        # pump-lag tail (which exists to catch lagging actions) would
        # contaminate the steadiness metric; actions strictly inside the
        # window prove the hold itself.
        wants = {"prec_trig_open": "open", "prec_stick_close": "close",
                 "prec_grip_close": "close", "prec_grip_open": "open",
                 "prec_multi_grip": "close", "prec_multi_stick": "open",
                 "prec_multi_regrip": "close", "prec_multi_open": "open",
                 "prec_trig_release": "neutral-hold",
                 "prec_stick_release": "neutral-hold",
                 "prec_grip_release": "neutral-hold",
                 "prec_multi_release": "neutral-hold",
                 "prec_multi_final_release": "neutral-hold",
                 "prec_trig_reacquire_close": "close",
                 "prec_stick_reacquire_open": "open",
                 "prec_grip_reacquire_close": "close",
                 "prec_multi_reacquire": "close",
                 "prec_multi_final_reacquire": "close",
                 "prec_multi_both": "neutral-hold"}
        for phase in driver.get("phases") or []:
            name = phase.get("name")
            if name not in wants:
                continue
            if wants[name] == "neutral-hold":
                window = [f for f in frames
                          if isinstance(f.get("seq"), int) and f.get("_epoch", 1) == 1
                          and phase.get("seqStart") < f["seq"] <= phase.get("seqEnd")]
                if len(window) < 3:
                    failures.append({"check": f"phase:{name}:dir",
                                     "message": "too few actions for direction check",
                                     "context": {}})
                    continue
                lo = min(_entry_idx[id(f)] for f in window)
                hi = max(_entry_idx[id(f)] for f in window)
                sel = [a for a_i, a in zip(_action_entry_idx, actions) if lo <= a_i <= hi]
                series = [float(a["action"]["gripper.pos"]) for a in sel]
                if len(series) < 2:
                    failures.append({"check": f"phase:{name}:dir",
                                     "message": "too few actions for direction check",
                                     "context": {}})
                    continue
                half = series[len(series) // 2:]
                wobble = max(half) - min(half)
                check(f"phase:{name}:dir", wobble < 5,
                      f"both-digital gripper not steady (wobble={wobble:.2f})",
                      failures, {})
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
                      f"close did not move the gripper (excursion={excursion:.2f})",
                      failures, {})
            elif kind == "open":
                excursion = max(series) - series[0]
                check(f"phase:{name}:dir", excursion > 5,
                      f"open did not move the gripper (excursion={excursion:.2f})",
                      failures, {})
            else:
                half = series[len(series) // 2:]
                wobble = max(half) - min(half)
                check(f"phase:{name}:dir", wobble < 5,
                      f"both-digital gripper not steady (wobble={wobble:.2f})",
                      failures, {})
    if scenario == "browser_custom_matrix":
        maps = ((driver.get("snapshots") or {}).get("mx_maps") or [])
        check("matrix:maps", len(maps) >= 9,
              "expected 9 Custom maps (MX-A/B/C/D/E/G/J/H/I)", failures, {"maps": len(maps)})
        for m in maps:
            eff = m.get("effective") or {}
            check(f"matrix:map:{m.get('name')}:effective",
                  eff.get("scheme") == "Custom" and not m.get("fallback"),
                  "map not Custom-effective without fallback", failures, m)
        check("matrix:no-fallback-apply",
              all(not (a.get("effective") or {}).get("fallback") for a in acked),
              "a matrix apply fell back server-side", failures,
              {"applies": len(acked)})
        stats["mx_maps"] = len(maps)
        # Row-based model: exactly one clutch on an eligible row
        # (grip/trigger/faces — never an axis) per map, and at most one
        # holder per analog action. Axis rows carry only none/analog
        # actions; grip carries only None/Clutch/Gripper Analog (it offers
        # analog, never Open/Close).
        eligible = {"grip", "trigger", "face_primary", "face_secondary"}
        for m in maps:
            b = ((m.get("effective") or {}).get("bindings") or {})
            holders = [inp for inp, act in b.items() if act == "engage"]
            check(f"matrix:map:{m.get('name')}:one-clutch",
                  len(holders) == 1 and holders[0] in eligible,
                  "map does not carry exactly one eligible clutch", failures, b)
            for axis in ("thumbstick_y", "thumbstick_x"):
                check(f"matrix:map:{m.get('name')}:{axis}-no-digital",
                      b.get(axis) in ("none", "gripper_analog", "wrist_roll_analog"),
                      "axis row carries a non-analog action", failures, b)
            check(f"matrix:map:{m.get('name')}:grip-compatible",
                  b.get("grip") in ("none", "engage", "gripper_analog"),
                  "grip row carries an incompatible action (never Open/Close/digital/roll)",
                  failures, b)
        by_name = {m.get("name"): ((m.get("effective") or {}).get("bindings") or {})
                   for m in maps}
        check("matrix:A-bindings",
              by_name.get("MX-A", {}).get("grip") == "engage"
              and by_name.get("MX-A", {}).get("thumbstick_x") == "wrist_roll_analog",
              "MX-A is not Grip-clutch + L/R roll analog", failures,
              {"MX-A": by_name.get("MX-A")})
        check("matrix:D-bindings",
              by_name.get("MX-D", {}).get("thumbstick_y") == "gripper_analog",
              "MX-D is not U/D gripper analog", failures,
              {"MX-D": by_name.get("MX-D")})
        check("matrix:E-bindings",
              by_name.get("MX-E", {}).get("thumbstick_x") == "wrist_roll_analog",
              "MX-E is not L/R roll analog", failures,
              {"MX-E": by_name.get("MX-E")})
        # Every applied map went through the dirty-valid gate: the amber
        # 'Unsaved changes — Apply to save' status with Apply enabled
        # (duplicates / mixed analog+button included — warnings never block).
        for m in maps:
            check(f"matrix:map:{m.get('name')}:dirty-valid",
                  m.get("preStatus") == "Unsaved changes — Apply to save"
                  and m.get("applyEnabled") is True,
                  "map was not applied from the dirty-valid gate", failures, m)
        # B (regression a): Trigger None -> Clutch -> Gripper Analog with
        # Grip untouched and all other rows byte-identical at every step;
        # the middle step is the transient two-Clutch red block.
        cycle_b = ((driver.get("snapshots") or {}).get("mx_trigger_cycle") or {})
        check("matrix:B-non-destructive",
              cycle_b.get("gripUntouched") is True
              and cycle_b.get("othersUntouched") is True
              and cycle_b.get("twoClutchMiddle") is True
              and all(t.get("onlyTappedChanged")
                      for t in (cycle_b.get("transitions") or [])),
              "B: Trigger cycle changed a row it did not tap", failures, cycle_b)
        check("matrix:B-two-blocked",
              isinstance((cycle_b.get("affords") or [{}])[0], dict)
              and (cycle_b.get("affords") or [{}])[0].get("disabled") is True
              and "Clutch is assigned to multiple controls"
              in str((cycle_b.get("affords") or [{}])[0].get("status") or ""),
              "B: two-Clutch middle step is not red-blocked with Apply disabled",
              failures, cycle_b.get("affords"))
        check("matrix:B-bindings",
              by_name.get("MX-B", {}).get("trigger") == "engage"
              and by_name.get("MX-B", {}).get("grip") == "none"
              and by_name.get("MX-B", {}).get("face_primary") == "gripper_close"
              and by_name.get("MX-B", {}).get("face_secondary") == "gripper_open",
              "MX-B is not Trigger-clutch + digital A/B", failures,
              {"MX-B": by_name.get("MX-B")})
        # C: Grip->Trigger->A/X->B/Y walk changes ONLY the tapped row at
        # every single tap (transient 0/2-Clutch drafts included).
        walk = ((driver.get("snapshots") or {}).get("mx_clutch_walk") or [])
        check("matrix:C-walk-non-destructive",
              len(walk) >= 3 and all(t.get("onlyTappedChanged") for t in walk),
              "C: clutch walk tap changed a row it did not tap",
              failures, {"walk": walk})
        # F: grip cycle is exactly None/Clutch/Gripper Analog (Open/Close
        # absent, analog present); no selector anywhere.
        cycle = ((driver.get("snapshots") or {}).get("mx_grip_cycle") or {})
        check("matrix:F-grip-cycle",
              cycle.get("cycle") == ["Grip — Clutch", "Grip: Gripper Analog",
                                     "Grip: None"]
              and cycle.get("hasGripperAnalog") is True
              and cycle.get("hasOpenClose") is False,
              "F: grip row cycle is not exactly None/Clutch/Gripper Analog",
              failures, cycle)
        check("matrix:F-no-selector", cycle.get("selectorAbsent") is True,
              "F: Clutch Input selector still present", failures, cycle)
        # G (regression b): zero-Clutch asks for a Clutch; two Clutches
        # (Grip+Trigger) red-block with Apply disabled and zero sends;
        # cycling Trigger away repairs immediately with Grip still Clutch;
        # repair applies exactly once as MX-G.
        zero = ((driver.get("snapshots") or {}).get("mx_zero_probe") or {})
        check("matrix:G-zero-blocked",
              zero.get("acksSame") is True
              and zero.get("statesSame") is True and zero.get("stillOpen") is True
              and zero.get("applyDisabled") is True
              and isinstance(zero.get("status"), str)
              and "Choose one Clutch before applying" in zero.get("status"),
              "G: zero-Clutch draft did not block Apply with the choose-one line",
              failures, zero)
        two = ((driver.get("snapshots") or {}).get("mx_two_probe") or {})
        check("matrix:G-two-blocked",
              two.get("acksSame") is True
              and two.get("statesSame") is True and two.get("stillOpen") is True
              and two.get("applyDisabled") is True
              and isinstance(two.get("status"), str)
              and "Clutch is assigned to multiple controls" in two.get("status"),
              "G: two-Clutch draft did not red-block with Apply disabled",
              failures, two)
        two_fixed = ((driver.get("snapshots") or {}).get("mx_two_repaired") or {}).get("draft") or {}
        check("matrix:G-two-repaired",
              two_fixed.get("grip") == "engage" and two_fixed.get("trigger") != "engage",
              "G: cycling Trigger away did not leave Grip as the only Clutch",
              failures, two_fixed)
        check("matrix:MX-G-bindings",
              by_name.get("MX-G", {}).get("grip") == "engage"
              and by_name.get("MX-G", {}).get("trigger") == "gripper_analog",
              "MX-G is not Grip-clutch + Trigger-analog", failures,
              {"MX-G": by_name.get("MX-G")})
        # H (regression c): duplicate non-Clutch (Grip + L/R both Gripper
        # Analog under a Trigger clutch) warns amber with Apply enabled and
        # applies successfully. J: mixed analog+button wrist roll warns
        # amber with Apply enabled and applies successfully.
        mx_h = next((m for m in maps if m.get("name") == "MX-H"), {})
        check("matrix:H-warning-apply",
              isinstance(mx_h.get("preNotice"), str)
              and "Warning: Gripper Analog is mapped to multiple controls" in mx_h["preNotice"]
              and mx_h.get("applyEnabled") is True,
              "H: duplicate draft did not warn amber with Apply enabled",
              failures, mx_h)
        mx_j = next((m for m in maps if m.get("name") == "MX-J"), {})
        check("matrix:J-warning-apply",
              isinstance(mx_j.get("preNotice"), str)
              and "Warning: Wrist Roll has both analog and button controls" in mx_j["preNotice"]
              and mx_j.get("applyEnabled") is True,
              "J: mixed-wrist draft did not warn amber with Apply enabled",
              failures, mx_j)
        # H/I maps: MX-H is Trigger-clutch + Grip-analog (+ L/R duplicate);
        # MX-I is the Grip-clutch + Trigger-analog reference; MX-J is Grip
        # clutch + mixed wrist (A/X digital + L/R analog).
        check("matrix:MX-H-bindings",
              by_name.get("MX-H", {}).get("trigger") == "engage"
              and by_name.get("MX-H", {}).get("grip") == "gripper_analog"
              and by_name.get("MX-H", {}).get("thumbstick_x") == "gripper_analog",
              "MX-H is not Trigger-clutch + Grip/LR-analog duplicate", failures,
              {"MX-H": by_name.get("MX-H")})
        check("matrix:MX-I-bindings",
              by_name.get("MX-I", {}).get("grip") == "engage"
              and by_name.get("MX-I", {}).get("trigger") == "gripper_analog",
              "MX-I is not Grip-clutch + Trigger-analog", failures,
              {"MX-I": by_name.get("MX-I")})
        check("matrix:MX-J-bindings",
              by_name.get("MX-J", {}).get("grip") == "engage"
              and by_name.get("MX-J", {}).get("face_primary") == "wrist_roll_right"
              and by_name.get("MX-J", {}).get("thumbstick_x") == "wrist_roll_analog",
              "MX-J is not Grip-clutch + mixed wrist", failures,
              {"MX-J": by_name.get("MX-J")})
        # E vs I: the grip-analog wire series must match the trigger-analog
        # reference series exactly (same values, same sanitizer band,
        # malformed 2.5 -> 0.5 neutral). Per-value server frames are proven
        # separately by the generic phase-window trigger checks.
        grip_series = ((driver.get("snapshots") or {}).get("mx_grip_series") or [])
        trig_series = ((driver.get("snapshots") or {}).get("mx_trig_series") or [])
        expected_wires = [0.0, 0.25, 0.5, 0.75, 1.0, 0.5]
        grip_wires = [g.get("wire") for g in grip_series]
        trig_wires = [g.get("wire") for g in trig_series]
        check("matrix:E-grip-analog-series",
              [g.get("value") for g in grip_series] == [0.0, 0.25, 0.5, 0.75, 1.0, 2.5]
              and all(isinstance(w, (int, float)) and abs(w - e) < 1e-9
                      for w, e in zip(grip_wires, expected_wires)),
              "E: grip-analog wire series does not follow the driven values",
              failures, {"series": grip_series})
        check("matrix:I-trig-analog-series",
              [g.get("value") for g in trig_series] == [0.0, 0.25, 0.5, 0.75, 1.0, 2.5]
              and all(isinstance(w, (int, float)) and abs(w - e) < 1e-9
                      for w, e in zip(trig_wires, expected_wires)),
              "I: trigger-analog wire series does not follow the driven values",
              failures, {"series": trig_series})
        check("matrix:E-matches-reference",
              len(grip_wires) == len(trig_wires) == 6
              and all(isinstance(a, (int, float)) and isinstance(b, (int, float))
                      and abs(a - b) < 1e-9
                      for a, b in zip(grip_wires, trig_wires)),
              "E: grip-analog series does not match the trigger-analog reference",
              failures, {"grip": grip_wires, "trig": trig_wires})
        # F: Grip-clutch sweep never leaks: every wire reads the 0.5
        # neutral while genuinely engaged, and the grip-probe spread proves
        # the physical squeeze really swept 0.0..1.0.
        clutch_sweep = ((driver.get("snapshots") or {}).get("mx_clutch_sweep") or {})
        sweep_values = clutch_sweep.get("values") or []
        probe_after = clutch_sweep.get("probeAfter") or {}
        try:
            probe_spread = float(probe_after.get("max", 0)) - float(probe_after.get("min", 0))
        except (TypeError, ValueError):
            probe_spread = 0.0
        check("matrix:F-no-analog-leak",
              len(sweep_values) == 5
              and all(isinstance(v.get("wire"), (int, float))
                      and abs(v["wire"] - 0.5) < 1e-9 for v in sweep_values)
              and all(v.get("engaged") is True for v in sweep_values),
              "F: wire trigger followed the grip-analog sweep or dropped engage",
              failures, {"values": sweep_values})
        check("matrix:F-sweep-physical",
              probe_spread >= 0.99,
              "F: grip-probe spread does not prove a 0.0..1.0 squeeze sweep",
              failures, {"probeAfter": probe_after})
        # F probe silence: production emits no grip-probe console text
        # while the probe is disabled (default); the sweep opt-in is
        # explicit and runtime-scoped.
        silence = ((driver.get("snapshots") or {}).get("mx_probe_silence") or {})
        check("matrix:F-probe-silence", not (silence.get("hits") or []),
              "grip probe emitted while disabled", failures, silence)
        # H/I: the pre-existing axis-analog drive phases (D = U/D gripper
        # analog, E = L/R roll analog) must still be present; their wire
        # direction is proven by the excursion checks below.
        phase_names = {p.get("name") for p in driver.get("phases") or []}
        check("matrix:HI-axis-phases",
              {"mx_d_open_up", "mx_d_close_down",
               "mx_e_roll_left", "mx_e_roll_right"} <= phase_names,
              "H/I: axis-analog drive phases are missing", failures,
              {"phases": sorted(phase_names)})
        # J: ack delta is exactly the 9 Applies; no invalid-bindings noise.
        edit_walk = ((driver.get("snapshots") or {}).get("mx_edit_walk") or {})
        check("matrix:J-apply-atomicity", edit_walk.get("applyDelta") == 9,
              "J: ack delta is not exactly the 9 Applies", failures, edit_walk)
        check("matrix:J-no-console-warnings",
              not (edit_walk.get("consoleInvalidBindingHits") or []),
              "J: console mentions invalid control bindings", failures, edit_walk)
        gripper_wants = {
            "mx_a_open_B": "open", "mx_a_close_A": "close",
            "mx_b_open_B": "open", "mx_b_close_A": "close",
            "mx_d_open_up": "open", "mx_d_close_down": "close",
        }
        for phase in driver.get("phases") or []:
            name = phase.get("name")
            if name not in gripper_wants:
                continue
            series = gripper_series_raw(phase.get("seqStart"), phase.get("seqEnd"))
            if len(series) < 2:
                failures.append({"check": f"phase:{name}:dir",
                                 "message": "too few actions for direction check",
                                 "context": {}})
                continue
            if gripper_wants[name] == "close":
                excursion = series[0] - min(series)
                check(f"phase:{name}:dir", excursion > 5,
                      f"close excursion missing (excursion={excursion:.2f})",
                      failures, {})
            else:
                excursion = max(series) - series[0]
                check(f"phase:{name}:dir", excursion > 5,
                      f"open excursion missing (excursion={excursion:.2f})",
                      failures, {})
        # Stick-left (x=-1) synthesizes joystickX -1 which the backend reads
        # as a positive wrist_roll excursion; stick-right mirrors it
        # (backend sign convention, same as the Standard roll_hold check).
        roll_wants = {
            "mx_a_roll_left": "positive", "mx_a_roll_right": "negative",
            "mx_e_roll_left": "positive", "mx_e_roll_right": "negative",
        }
        for phase in driver.get("phases") or []:
            name = phase.get("name")
            if name not in roll_wants:
                continue
            series = roll_series_raw(phase.get("seqStart"), phase.get("seqEnd"))
            if len(series) < 2:
                failures.append({"check": f"phase:{name}:rolldir",
                                 "message": "too few actions for roll direction check",
                                 "context": {}})
                continue
            if roll_wants[name] == "positive":
                excursion = max(series) - series[0]
                check(f"phase:{name}:rolldir", excursion > 1e-4,
                      f"positive roll excursion missing (excursion={excursion:.5f})",
                      failures, {})
            else:
                excursion = series[0] - min(series)
                check(f"phase:{name}:rolldir", excursion > 1e-4,
                      f"negative roll excursion missing (excursion={excursion:.5f})",
                      failures, {})
    if scenario == "browser_clutch_stress":
        st = ((driver.get("snapshots") or {}).get("stress") or {})
        maps = ((driver.get("snapshots") or {}).get("mx_maps") or [])
        check("stress:map", len(maps) >= 1
              and all((m.get("effective") or {}).get("scheme") == "Custom"
                      and not m.get("fallback") for m in maps),
              "stress Custom clutch map not Custom-effective without fallback",
              failures, {"maps": maps})
        for part in ("alt", "custom"):
            p = st.get(part) or {}
            att = p.get("attempted", 0)
            check(f"stress:{part}:engage", att > 0 and p.get("engaged") == att,
                  f"{p.get('engaged')}/{att} engages succeeded", failures, p)
            check(f"stress:{part}:release", att > 0 and p.get("released") == att,
                  f"{p.get('released')}/{att} releases succeeded", failures, p)
        sup = st.get("suppressed") or {}
        check("stress:suppressed",
              sup.get("attempted", 0) >= 4
              and sup.get("suppressed") == sup.get("attempted"),
              f"{sup.get('suppressed')}/{sup.get('attempted')} suppression windows held",
              failures, sup)
        pd = st.get("postdrain") or {}
        check("stress:postdrain",
              pd.get("attempted", 0) >= 4 and pd.get("ok") == pd.get("attempted"),
              f"{pd.get('ok')}/{pd.get('attempted')} post-drain re-engages worked",
              failures, pd)
        exempt = [p for p in driver.get("phases") or []
                  if p.get("name", "").startswith("st_alt_exempt_")]
        check("stress:exempt-windows", len(exempt) == 4,
              "expected 4 Alternative exempt windows under genuine UI holds",
              failures, {"windows": [p.get("name") for p in exempt]})
        suppressed_windows = [p for p in driver.get("phases") or []
                              if p.get("name", "").startswith("st_custom_suppressed_")]
        check("stress:suppressed-windows", len(suppressed_windows) >= 4,
              "expected >=4 genuine suppression windows",
              failures, {"windows": [p.get("name") for p in suppressed_windows]})
        fmt = lambda d: f"{d.get('engaged', d.get('ok', d.get('suppressed')))}/{d.get('attempted')}"
        stats["stress"] = (
            f"alt={fmt(st.get('alt', {}))} custom={fmt(st.get('custom', {}))} "
            f"suppressed={fmt(st.get('suppressed', {}))} "
            f"postdrain={fmt(st.get('postdrain', {}))}")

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


def count_invalid_binding_warnings(workdir):
    # Smallest possible backend-log capture (count only): the production
    # Python resolver logs exactly one warning per distinct invalid
    # signature to stderr, which the suite merges into serve_stdout.txt.
    # Each browser scenario runs a FRESH backend, so any occurrence is
    # attributable to that scenario's UI flow (intermediate drafts must
    # never be sent, so the count must stay zero everywhere).
    total = 0
    for name in ("serve_stdout.txt", "serve_stdout_retry.txt"):
        path = Path(workdir) / name
        try:
            if path.exists():
                total += path.read_text(encoding="utf-8", errors="replace").count(
                    "invalid control bindings")
        except Exception:
            pass
    return total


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
        # Backend warning-spam proof (all scenarios): intermediate drafts
        # are never sent, so the backend must never log an invalid-bindings
        # fallback warning during any browser UI flow.
        warn_total = count_invalid_binding_warnings(workdir)
        stats = stats or {}
        stats["invalid_binding_warnings"] = warn_total
        check("server:no-invalid-binding-warnings", warn_total == 0,
              "backend logged invalid-control-bindings warnings", failures,
              {"count": warn_total})
        if scenario == "b7_visual":
            # Persist RECAPTURE_REQUIRED into the retained manifest BEFORE
            # the visual directory is copied to the artifact store, so the
            # stored visual_manifest.json carries top-level
            # recaptureRequired plus per-entry recapture flags.
            try:
                manifest_file = run.visual_dir / "visual_manifest.json"
                if manifest_file.exists():
                    framing_failed = any(
                        (f.get("check") or "").startswith("visual:framing")
                        for f in failures)
                    propagate_recapture_required(
                        manifest_file,
                        ((driver or {}).get("visual") or {}).get("entries") or [],
                        framing_failed or None)
            except Exception as exc:
                failures.append({"check": "artifact:recapture-propagate",
                                 "message": f"failed to persist recapture flags: {exc!r}",
                                 "context": None})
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
    visual_artifact = None
    cleanup_workdir = True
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
        if run.visual_dir.exists():
            try:
                visual_artifact = Path(artifact_path) / "visual"
                shutil.copytree(run.visual_dir, visual_artifact, dirs_exist_ok=False)
            except Exception as exc:
                failures.append({"check": "artifact:visual-copy",
                                 "message": f"failed to preserve visual evidence: {exc!r}",
                                 "context": {"source": str(run.visual_dir),
                                             "artifact": str(visual_artifact)}})
                visual_artifact = run.visual_dir
                cleanup_workdir = False
    elif scenario in ("b7_visual", "b7_testing_visual") and run.visual_dir.exists():
        # Successful visual runs are retained as first-class test artifacts;
        # ordinary functional scenarios continue to use the compact temp
        # workdir lifecycle below.
        try:
            root = Path(artifacts_root)
            root.mkdir(parents=True, exist_ok=True)
            for _ in range(8):
                candidate = root / (
                    f"{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}-{scenario}-"
                    f"{args.seed}-{secrets.token_hex(4)}")
                if not candidate.exists():
                    candidate.mkdir(parents=False, exist_ok=False)
                    visual_artifact = candidate / "visual"
                    shutil.copytree(run.visual_dir, visual_artifact, dirs_exist_ok=False)
                    break
            else:
                raise FileExistsError("could not allocate a unique visual artifact directory")
        except Exception as exc:
            failures.append({"check": "artifact:visual-copy",
                             "message": f"failed to preserve successful visual evidence: {exc!r}",
                             "context": {"source": str(run.visual_dir),
                                         "artifact": str(visual_artifact) if visual_artifact else None}})
            visual_artifact = run.visual_dir
            cleanup_workdir = False
            ok = False
    if cleanup_workdir:
        shutil.rmtree(workdir, ignore_errors=True)
    return {"scenario": scenario, "ok": bool(ok), "failures": failures,
            "stats": stats, "elapsed_s": elapsed,
            "swiftshader": run.swiftshader_used,
            "artifact": str(artifact_path) if artifact_path else None,
            "visual_artifact": str(visual_artifact) if visual_artifact else None,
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
        extra = ""
        if isinstance(stats.get("stress"), str):
            extra += f" stress=[{stats['stress']}]"
        if isinstance(stats.get("mx_maps"), int):
            extra += f" mx_maps={stats['mx_maps']}"
        print(f"{status} {name} frames={stats.get('frames', '?')} "
              f"actions={stats.get('robot_actions', '?')} "
              f"applies={stats.get('applies', '?')}/{stats.get('acks_ok', '?')} "
              f"elapsed_s={res['elapsed_s']:.1f} "
              f"swiftshader={res['swiftshader']}{extra}"
              + (f" artifact={res['artifact']}" if res["artifact"] else "")
              + (f" visual_artifact={res['visual_artifact']}"
                 if res.get("visual_artifact") else ""),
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

"""CLI runner for the hardwareless teleop harness.

Fast mode is CI-friendly (minutes or less); soak is explicit opt-in, stops
on the first violation, and exits nonzero.  On failure a compact artifact
directory is written under a gitignored path
(``_runtime/teleop_artifacts/<timestamp>-<scenario>-<seed>/``) and printed.

The real-browser set (``browser_suite.py``, including ``full_stack_smoke``)
is opt-in via ``--browser`` (or ``TELEROBOT_BROWSER_INTEGRATION=1``) and
skips cleanly when Node/Chrome/WSL are unavailable, so CI stays on the
backend fast path by default.
"""

from __future__ import annotations

import argparse
import datetime as _datetime
import json
import os
import sys
import time
import traceback
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

DEFAULT_ARTIFACTS_ROOT = PROJECT_ROOT / "_runtime" / "teleop_artifacts"
LAST_N = 50


def build_parser():
    parser = argparse.ArgumentParser(description="hardwareless teleop integration runner")
    parser.add_argument("--fast", action="store_true", help="run the CI-friendly fast scenario set")
    parser.add_argument("--scenario", default=None, help="run a single named scenario")
    parser.add_argument("--seed", type=int, default=20260917)
    parser.add_argument("--frames", type=int, default=0, help="frame budget for the long-run scenario")
    parser.add_argument("--soak", action="store_true", help="run the soak (long-run) scenario")
    parser.add_argument("--minutes", type=float, default=0.0, help="soak time budget (informational)")
    parser.add_argument("--artifacts-dir", default=str(DEFAULT_ARTIFACTS_ROOT))
    parser.add_argument("--list", action="store_true", help="list scenarios and exit")
    parser.add_argument("--inject-violation", action="store_true",
                        help="force a violation to prove artifact output (test flag)")
    parser.add_argument("--browser", action="store_true",
                        help="also run the real-browser scenario set (incl. full_stack_smoke); "
                             "opt-in, skips cleanly when Node/Chrome/WSL are unavailable. "
                             "Same as setting TELEROBOT_BROWSER_INTEGRATION=1")
    return parser


def write_artifact(*, root, scenario, seed, stack=None, events=(), settings=None,
                   ownership=None, packets=(), commands=(), exception_text=""):
    stamp = _datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = Path(root) / f"{stamp}-{scenario}-{seed}"
    path.mkdir(parents=True, exist_ok=True)
    bundle = {
        "scenario": scenario,
        "seed": seed,
        "timestamp": stamp,
        "ownership": ownership or (stack.snapshot() if stack is not None else {}),
        "effective_settings": settings if settings is not None
        else (dict(stack.server.last_runtime_settings or {}) if stack is not None else {}),
        "last_input_events": list(events)[-LAST_N:],
        "last_outbound_packets": list(packets)[-LAST_N:],
        "last_robot_commands": list(commands)[-LAST_N:],
        "exception": exception_text,
    }
    (path / "artifact.json").write_text(json.dumps(bundle, indent=2, default=str), encoding="utf-8")
    (path / "exception.txt").write_text(exception_text, encoding="utf-8")
    return path


def _resolve_selection(args, registry, meta):
    if args.scenario:
        if args.scenario not in registry:
            raise SystemExit(f"unknown scenario: {args.scenario}")
        return [args.scenario]
    if args.fast:
        return [name for name in sorted(registry) if meta[name]["fast"]]
    if args.soak:
        return ["b7_long_run"]
    return [name for name in sorted(registry) if meta[name]["fast"]]


def main(argv=None):
    from tests.integration.teleop import no_hardware, scenarios_b7  # noqa: F401  (registers scenarios)
    from tests.integration.teleop.backend_stack import guarded_stack
    from tests.integration.teleop.scenarios import SCENARIO_META, SCENARIO_REGISTRY, ScenarioContext, Violation

    args = build_parser().parse_args(argv)
    if args.list:
        for name in sorted(SCENARIO_REGISTRY):
            flag = "fast" if SCENARIO_META[name]["fast"] else "soak/placeholder"
            print(f"{name} [{flag}] {SCENARIO_META[name]['description']}")
        return 0

    try:
        import tests.support as _support

        missing = [m for m in ("lerobot", "numpy", "torch", "placo")
                   if not _support.module_available(m)]
        if missing and (args.fast or args.soak or args.scenario):
            print(f"SKIP: backend harness needs missing modules: {', '.join(missing)}")
            return 0
    except Exception:
        pass

    selection = _resolve_selection(args, SCENARIO_REGISTRY, SCENARIO_META)
    failures = 0
    started = time.monotonic()
    # Guard active by default for the whole runner lifetime (fast + soak +
    # single-scenario): nested guarded_stack() contexts re-enter safely.
    with no_hardware.guard():
        for name in selection:
            frames = args.frames or (200000 if (args.soak and name == "b7_long_run") else 0)
            seed = args.seed
            if args.inject_violation and name == selection[0]:
                seed = "INJECTED"
            try:
                with guarded_stack() as stack:
                    if args.inject_violation and name == selection[0]:
                        raise Violation("injected violation (artifact self-test)",
                                        context={"scenario": name, "seed": seed})
                    func = SCENARIO_REGISTRY[name]
                    ctx = ScenarioContext(stack, name=name, seed=args.seed)
                    ctx.frames_target = frames or (6000 if name == "b7_long_run" else 0)
                    result = func(ctx)
                    if isinstance(result, dict) and result.get("placeholder"):
                        print(f"PLACEHOLDER {name}: {result.get('note')}")
                        continue
                    elapsed = time.monotonic() - started
                    print(f"PASS {name} frames={stack.logical_frames} seed={args.seed} "
                          f"elapsed_s={elapsed:.1f} result={result}")
            except Exception as exc:  # noqa: BLE001 - runner must capture + artifact anything
                failures += 1
                text = "".join(traceback.format_exception(exc))
                stack_ref = None
                events: tuple = ()
                packets: tuple = ()
                commands: tuple = ()
                try:
                    stack_ref = stack  # type: ignore[possibly-used-before-assignment]
                    events = tuple(getattr(ctx, "events", ()))  # type: ignore[name-defined]
                    packets = tuple(getattr(stack_ref, "pump_log", ()))
                    commands = tuple(getattr(getattr(stack_ref, "robot", None), "records", ()))
                except Exception:
                    stack_ref = None
                path = write_artifact(root=args.artifacts_dir, scenario=name, seed=seed,
                                      stack=stack_ref, events=events, packets=packets,
                                      commands=commands, exception_text=text)
                elapsed = time.monotonic() - started
                frames_reached = (getattr(stack_ref, "logical_frames", "?")
                                  if stack_ref is not None else "?")
                print(f"FAIL {name} seed={seed} elapsed_s={elapsed:.1f} "
                      f"frames={frames_reached}\n{text}\nartifact: {path}")
                break  # soak + fast both stop on the first violation
        if args.soak and not args.frames:
            print(f"soak note: default frame budget applied (200000); "
                  f"--minutes {args.minutes} is informational (logic-clock mode has no wall budget)")
        browser_fail = 0
        browser_wanted = bool(args.browser) or os.environ.get(
            "TELEROBOT_BROWSER_INTEGRATION", "") in ("1", "true", "yes")
        if browser_wanted and not failures:
            # Opt-in real-browser set (native orchestrator: real page + real
            # backend + fake robot). Under WSL, or without Node/Chrome, the
            # suite skips cleanly (exit 0) instead of failing CI.
            from tests.integration.teleop import browser_suite
            print("runner: browser integration opted in (--browser / "
                  "TELEROBOT_BROWSER_INTEGRATION=1)", flush=True)
            browser_fail = browser_suite.main(["--seed", str(args.seed)])
            print(f"runner: browser suite exit={browser_fail}", flush=True)
        elif browser_wanted and failures:
            print("runner: skipping opted-in browser set (backend failures first)",
                  flush=True)
    return 1 if (failures or browser_fail) else 0


if __name__ == "__main__":
    raise SystemExit(main())

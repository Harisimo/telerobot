"""Thin pytest wrapper: fast hardwareless teleop integration suite.

Backend fast scenarios run by default; the real-browser set (including
``full_stack_smoke``) is opt-in via ``TELEROBOT_BROWSER_INTEGRATION=1``
(``TELEROBOT_BROWSER_SCENARIO`` optionally selects one browser scenario)
and skips cleanly when Node/Chrome/WSL are unavailable, so CI never depends
on flaky browser runs.  Non-interactive and deterministic.
"""

import os
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

try:
    from tests.support import skip_unless_modules
    import tests.support as _support_module

    _support_file = Path(getattr(_support_module, "__file__", "") or "")
    if _support_file.resolve() != (PROJECT_ROOT / "tests" / "support.py").resolve():
        raise ImportError("shadowed tests.support")
except Exception:
    import importlib.util as _importlib_util

    _support_spec = _importlib_util.spec_from_file_location(
        "telerobot_repo_test_support", str(PROJECT_ROOT / "tests" / "support.py")
    )
    _support_module = _importlib_util.module_from_spec(_support_spec)
    _support_spec.loader.exec_module(_support_module)
    skip_unless_modules = _support_module.skip_unless_modules

needs_backend = skip_unless_modules(
    "lerobot", "numpy", "torch", "placo",
    purpose="teleop hardwareless backend integration",
)

_BACKEND_DEPS_UNAVAILABLE = "deps unavailable"


def backend_available():
    """Run-time re-probe of the backend harness import state.

    The collection-time :func:`skip_unless_modules` gate only proves the
    modules are findable.  Under full-suite ordering an earlier suite may
    have executed ``telerobot.controller.vr_processor`` (permanently
    registering its step in lerobot's ``ProcessorStepRegistry``) and a later
    teardown may have evicted ``telerobot.*`` from ``sys.modules`` for stub
    hygiene; the harness re-import then fails with "already registered"
    even though every dependency is installed.  Returns ``(ok, reason)`` so
    callers SKIP cleanly instead of SUBFAILing on that state.
    """
    try:
        from tests.integration.teleop import backend_stack as _backend_stack
    except Exception as exc:  # noqa: BLE001 - probe must never raise
        return False, f"teleop backend harness unimportable: {exc!r}"
    if (_backend_stack.WebSocketServer is None
            or _backend_stack.SingleController is None):
        return False, (
            "teleop backend deps unavailable at run time "
            "(lerobot/torch/placo import failed inside the harness; "
            "e.g. full-suite ordering evicted telerobot.* after lerobot's "
            "ProcessorStepRegistry kept its step registration)"
        )
    return True, ""


@needs_backend
class TeleopIntegrationFastTests(unittest.TestCase):
    """Fast scenario set under the no-hardware guard; asserts no violations."""

    def test_fast_scenarios_green(self):
        from tests.integration.teleop import scenarios_b7  # noqa: F401 (register)
        from tests.integration.teleop.backend_stack import guarded_stack
        from tests.integration.teleop.scenarios import (
            SCENARIO_META,
            SCENARIO_REGISTRY,
            ScenarioContext,
        )

        ok, reason = backend_available()
        if not ok:
            self.skipTest(reason)
        fast_names = [name for name in sorted(SCENARIO_REGISTRY) if SCENARIO_META[name]["fast"]]
        self.assertGreater(len(fast_names), 0, "fast scenario set must not be empty")
        failures = []
        for name in fast_names:
            if name == "b7_real_socket":
                try:
                    import websockets  # noqa: F401
                    try:
                        from websockets.asyncio.server import serve  # noqa: F401
                    except ImportError:
                        self.skipTest("websockets v16 asyncio API required")
                except ImportError:
                    continue
            with self.subTest(scenario=name):
                # NOTE: guarded_stack() only builds on __enter__, so the
                # whole with-block sits inside the try: a deps-unavailable
                # RuntimeError from entry must SKIP, never SUBFAIL.
                try:
                    with guarded_stack() as stack:
                        ctx = ScenarioContext(stack, name=name, seed=20260917)
                        ctx.frames_target = 0
                        try:
                            result = SCENARIO_REGISTRY[name](ctx)
                        except Exception as exc:
                            failures.append(f"{name}: {exc!r}")
                            raise
                        self.assertFalse(isinstance(result, dict) and result.get("placeholder"),
                                         f"{name} must not be a placeholder in the fast set")
                except RuntimeError as exc:
                    # sys.modules state may have changed mid-run (see
                    # backend_available): SKIP, never SUBFAIL.
                    if _BACKEND_DEPS_UNAVAILABLE in str(exc):
                        self.skipTest(f"teleop backend unavailable: {exc}")
                    raise
        self.assertEqual(failures, [])

    def test_no_hardware_guard_trips(self):
        from tests.integration.teleop.no_hardware import self_test

        results = self_test()
        self.assertTrue(results)


class TeleopBrowserIntegrationTests(unittest.TestCase):
    """Opt-in real-browser set. Skips unless explicitly enabled AND runnable."""

    def test_browser_suite_opt_in(self):
        if os.environ.get("TELEROBOT_BROWSER_INTEGRATION", "") not in ("1", "true", "yes"):
            self.skipTest("browser integration opt-in only "
                          "(TELEROBOT_BROWSER_INTEGRATION=1)")
        try:
            from tests.integration.teleop.scenarios_browser import (
                browser_prereqs_available,
            )
        except Exception as exc:
            self.skipTest(f"browser pack unimportable: {exc!r}")
        ok, details = browser_prereqs_available()
        if not ok:
            self.skipTest(f"browser prereqs unavailable: {details}")
        from tests.integration.teleop import browser_suite

        argv = []
        only = os.environ.get("TELEROBOT_BROWSER_SCENARIO", "").strip()
        if only:
            argv += ["--scenario", only]
        self.assertEqual(browser_suite.main(argv), 0, "browser suite failed")


if __name__ == "__main__":
    unittest.main()

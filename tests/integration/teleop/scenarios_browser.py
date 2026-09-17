"""Permanent real-browser scenario pack for the hardwareless teleop harness.

Each scenario runs the REAL production page in headless Chrome against the
REAL backend stack over a REAL websocket (see ``browser_suite.py``); only
the XR hardware is synthetic (fake gamepads, synthetic poses, synthetic
ray/trigger events shaped like the A-Frame events the real components
emit).  Scenario page-side actions live in ``browser_driver.mjs``;
server-side expectations and invariant mapping live here.

Skip gating: :func:`browser_prereqs_available` reports missing pieces
(node, system Chrome/Chromium, WSL + the venv python); the suite skips
cleanly (exit 0) when they are unavailable.

Scenarios are ALSO registered in the harness ``SCENARIO_REGISTRY`` (as
non-fast placeholders) so ``runner --list`` shows the full seam; they run
only via ``browser_suite.py``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

CHROME_EXE = (
    r"C:\Users\pavlo\AppData\Local\ms-playwright\chromium-1228\chrome-win64\chrome.exe"
)
WSL_VENV_PYTHON = "/home/pavlo/telerobot-venv-0.6/bin/python"
BACKEND_PORT = 8080  # the production page hardcodes ws(s)://<host>:8080

BROWSER_ORDER = [
    "browser_load",
    "browser_standard",
    "browser_alternative",
    "browser_custom_clutch",
    "browser_scheme_switch",
    "browser_invalid_fallback",
    "browser_ui_precedence",
    "full_stack_smoke",
]

BROWSER_SCENARIOS = {
    "browser_load": {
        "description": "page + CDN load; UI connect; neutral handshake; arc state; scheme row",
        "expects": {
            "applies_min": 1,
            "ack_ok": True,
            "state_has": ["natural_wrist_arc"],
        },
        "invariants": ["no_motion_without_valid_fresh_engage"],
    },
    "browser_standard": {
        "description": "grip engage + pose deltas; release hold; trigger sweep; stick roll",
        "expects": {
            "sweep_signs": True,
            "clutch_pin_none": True,
        },
        "invariants": [
            "no_motion_without_valid_fresh_engage",
            "no_stale_gripper_command",
            "no_stale_wrist_roll_command",
            "no_duplicate_engage_rising_edge",
            "sequence_numbers_monotonic",
        ],
    },
    "browser_alternative": {
        "description": "Alternative digital gripper via real UI: A/B/both/neutral + trigger 0.5",
        "expects": {
            "digital_directions": True,
        },
        "invariants": [
            "no_stale_gripper_command",
            "sequence_numbers_monotonic",
        ],
    },
    "browser_custom_clutch": {
        "description": "trigger-engage Custom map via real Edit Mapping modal",
        "expects": {
            "clutch_pin": True,
        },
        "invariants": [
            "trigger_as_clutch_keeps_gripper_neutral",
            "no_duplicate_engage_rising_edge",
            "sequence_numbers_monotonic",
        ],
    },
    "browser_scheme_switch": {
        "description": "Standard->Alternative->Custom->Standard via real UI, engaged + disengaged",
        "expects": {
            "applies_min": 3,
            "arc_pivot_survive": True,
        },
        "invariants": [
            "mapping_change_alone_causes_no_motion",
            "no_duplicate_engage_rising_edge",
            "sequence_numbers_monotonic",
        ],
    },
    "browser_invalid_fallback": {
        "description": "invalid Custom draft via real UI: fallback display + Standard behavior",
        "expects": {
            "fallback_standard": True,
        },
        "invariants": [
            "invalid_custom_full_standard_fallback",
            "mapping_change_alone_causes_no_motion",
        ],
    },
    "browser_ui_precedence": {
        "description": "UI-interaction engage suppression for trigger/A-X/stick/grip sources",
        "expects": {
            "suppression": True,
        },
        "invariants": [
            "no_motion_without_valid_fresh_engage",
            "sequence_numbers_monotonic",
        ],
    },
    # Canonical full-stack smoke (see docs/TELEOP_TEST_HARNESS.md): the one
    # scenario that chains Standard engage/move/hold, an Alternative A/X
    # close, a Trigger-as-Clutch Custom map, UI suppression, and
    # disconnect/reconnect freshness in a single backend + page lifetime.
    # Page-side steps live in browser_driver.mjs (result["steps"]);
    # orchestrator/server-side steps are asserted in browser_suite.analyze().
    "full_stack_smoke": {
        "description": "canonical smoke: Standard move/hold, Alternative close, Custom clutch, UI suppression, reconnect freshness",
        "expects": {
            "applies_min": 3,
            "smoke": True,
        },
        "invariants": [
            "no_motion_without_valid_fresh_engage",
            "no_stale_gripper_command",
            "mapping_change_alone_causes_no_motion",
            "trigger_as_clutch_keeps_gripper_neutral",
            "no_duplicate_engage_rising_edge",
            "sequence_numbers_monotonic",
        ],
    },
}


def browser_prereqs_available():
    """Check node + Chrome + WSL prereqs. Returns (ok, details dict)."""
    details = {}
    node = shutil.which("node")
    details["node"] = node or "missing"
    try:
        proc = subprocess.run(
            ["node", "--version"], capture_output=True, text=True, timeout=30,
        )
        details["node_version"] = (proc.stdout or proc.stderr).strip()
        node_ok = proc.returncode == 0
    except Exception as exc:
        details["node_version"] = f"probe failed: {exc!r}"
        node_ok = False
    chrome = os.environ.get("TELEOP_CHROME_EXE", CHROME_EXE)
    details["chrome"] = chrome
    chrome_ok = os.path.isfile(chrome)
    wsl = shutil.which("wsl.exe") or shutil.which("wsl")
    details["wsl"] = wsl or "missing"
    wsl_ok = False
    if wsl:
        try:
            proc = subprocess.run(
                [wsl, "-e", WSL_VENV_PYTHON, "--version"],
                capture_output=True, text=True, timeout=120,
            )
            details["wsl_python"] = ((proc.stdout or "") + (proc.stderr or "")).strip()
            wsl_ok = proc.returncode == 0
        except Exception as exc:
            details["wsl_python"] = f"probe failed: {exc!r}"
    ok = bool(node_ok and chrome_ok and wsl_ok)
    return ok, details


def _register_placeholders():
    try:
        from tests.integration.teleop.scenarios import scenario as _scenario
    except Exception:
        return

    for _name in BROWSER_ORDER:
        _meta = BROWSER_SCENARIOS[_name]

        def _stub(ctx, _name=_name, _meta=_meta):
            return {
                "placeholder": True,
                "note": (
                    f"real-browser scenario {_name}: "
                    "run via tests/integration/teleop/browser_suite.py "
                    f"--scenario {_name} ({_meta['description']})"
                ),
            }

        _stub.__name__ = f"browser_stub_{_name}"
        _scenario(_name, fast=False, description="[browser] " + _meta["description"])(_stub)


_register_placeholders()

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
    "b7_visual",
    "b7_testing_visual",
    "browser_load",
    "browser_standard",
    "browser_alternative",
    "browser_custom_clutch",
    "browser_scheme_switch",
    "browser_invalid_fallback",
    "browser_ui_precedence",
    "browser_gripper_precedence",
    "browser_mapping_suppression",
    "browser_custom_matrix",
    "browser_clutch_stress",
    "full_stack_smoke",
]

BROWSER_SCENARIOS = {
    "b7_visual": {
        "description": "real production-page B7 visual inspection: (A) Controls without Teleoperation, (B) valid mapping draft, (C) two-clutch block, (D) duplicate-analog warning, (E) mixed-wrist warning, (F) Arc-On with no retired wrist row, plus layout metadata",
        "expects": {
            "visual_min": 6,
        },
        "invariants": [
            "mapping_change_alone_causes_no_motion",
            "sequence_numbers_monotonic",
        ],
    },
    "b7_testing_visual": {
        "description": "real production-page Debug Testing-page visual inspection (visual-only, no backend connect): Debug ON controls with Testing nav, Movement Clamps High/Custom/Mixed, Testing page, Teleop Trace stopped + section + recording + save-blocked + long-save, live/stopped/recording telemetry fixtures, short/long capture basenames, narrow Testing, back to controls; Debug OFF captures the plain controls page",
        "expects": {
            "visual_min": 17,
            "visual_only": True,
            "testing_visual": True,
        },
        "invariants": [
            "sequence_numbers_monotonic",
        ],
    },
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
        "description": "trigger-engage Custom map via real Controller Mapping nav + grip probe readout",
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
        "description": "Standard->Alternative->Custom->Standard via real UI, engaged + disengaged; scheme taps never auto-open the editor",
        "expects": {
            "applies_min": 3,
            "arc_survive": True,
        },
        "invariants": [
            "mapping_change_alone_causes_no_motion",
            "no_duplicate_engage_rising_edge",
            "sequence_numbers_monotonic",
        ],
    },
    "browser_invalid_fallback": {
        "description": "NON-DESTRUCTIVE Custom editing: single holder suffix, "
        "6 rows with no selector, single-tap-per-row cycling walk where "
        "only the tapped row changes (transient 0/2-Clutch included), "
        "two-Clutch red block + zero-Clutch choose-one line (Apply "
        "disabled, zero sends), repair + single Apply, tab discard x3 "
        "(General/Recording/Control, zero applies, applied unchanged), "
        "quiet/unsaved/blocked status lines, no Teleoperation text, "
        "new-seat layout, zero backend traffic until Apply",
        "expects": {
            "mapping_clutch": True,
        },
        "invariants": [
            "mapping_change_alone_causes_no_motion",
            "sequence_numbers_monotonic",
        ],
    },
    "browser_ui_precedence": {
        "description": "UI-interaction engage suppression for trigger/A-X/B-Y sources; "
        "grip-engage exemption (stays engaged + moving during UI holds); "
        "stale-interaction poll-lease drain + grip re-engage",
        "expects": {
            "suppression": True,
        },
        "invariants": [
            "no_motion_without_valid_fresh_engage",
            "sequence_numbers_monotonic",
        ],
    },
    "browser_gripper_precedence": {
        "description": "gripper arbitration precedence via real gamepad "
        "injection (4 Custom maps, exactly 4 Applies): digital Open/Close "
        "wins over analog holders while held, the press interrupts analog "
        "ownership, release falls to neutral 0.5 with no resume, and only "
        "a deliberate post-release re-move reacquires; both digitals hold "
        "neutral; Grip-analog feed proven end-to-end",
        "expects": {
            "applies_min": 4,
            "gripper_precedence": True,
        },
        "invariants": [
            "no_motion_without_valid_fresh_engage",
            "no_stale_gripper_command",
            "trigger_as_clutch_keeps_gripper_neutral",
            "no_duplicate_engage_rising_edge",
            "mapping_change_alone_causes_no_motion",
            "sequence_numbers_monotonic",
        ],
    },
    "browser_mapping_suppression": {
        "description": "mapping-editor suspension under Standard (exactly "
        "1 Apply): engage -> open editor -> immediate release + neutral "
        "hold; all inputs while open -> zero output; Back + Control + "
        "General + Recording exits with clutch held -> no motion until "
        "release + fresh press; analog + digital gripper combo neutral "
        "while open",
        "expects": {
            "applies_min": 1,
            "mapping_suppression": True,
        },
        "invariants": [
            "no_motion_without_valid_fresh_engage",
            "mapping_change_alone_causes_no_motion",
            "sequence_numbers_monotonic",
        ],
    },
    "browser_custom_matrix": {
        "description": "Custom clutch matrix via real Custom Controller "
        "Mapping nav (6-row model, NON-DESTRUCTIVE row cycling + Apply; "
        "exactly-one-Clutch is the only hard rule, duplicate non-Clutch "
        "and mixed analog+button are amber warnings with Apply enabled): "
        "A Grip clutch + A/B + L/R roll analog; B Trigger None->Clutch->"
        "Analog cycle with Grip + other rows untouched, then Trigger "
        "clutch + digital A/B; C Grip->Trigger->A/X->B/Y walk changing "
        "only the tapped row per tap; D U/D gripper analog; E L/R roll "
        "analog; F probe silence-while-disabled + runtime opt-in, "
        "Grip-clutch analog isolation (no wire leak) + grip cycle exactly "
        "None/Clutch/Gripper Analog, no Open/Close, no selector, Back "
        "discards; G zero-Clutch choose-one line + two-Clutch "
        "(Grip+Trigger) red block (Apply disabled, zero sends), cycle-away "
        "repair + Apply; J mixed analog+button wrist warning + Apply; H "
        "duplicate Grip+L/R Grip-analog warning + Apply, Trigger-clutch + "
        "Grip-analog sweep incl. malformed 2.5->0.5; I Trigger-analog "
        "reference series match; ack delta exactly 9 Applies (A/B/C/D/E/"
        "G/J/H/I); every map Custom-effective, no fallback",
        "expects": {
            "applies_min": 9,
            "matrix": True,
        },
        "invariants": [
            "no_motion_without_valid_fresh_engage",
            "no_stale_gripper_command",
            "no_stale_wrist_roll_command",
            "trigger_as_clutch_keeps_gripper_neutral",
            "no_duplicate_engage_rising_edge",
            "mapping_change_alone_causes_no_motion",
            "sequence_numbers_monotonic",
        ],
    },
    "browser_clutch_stress": {
        "description": "resolver-state stress: 60 Alternative grip cycles + 60 Custom "
        "trigger cycles interleaved with genuinely-active UI holds; 100% "
        "engage/release rate, zero motion while suppressed, lease drain + "
        "post-drain re-engage",
        "expects": {
            "applies_min": 2,
            "stress": True,
        },
        "invariants": [
            "no_motion_without_valid_fresh_engage",
            "no_duplicate_engage_rising_edge",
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

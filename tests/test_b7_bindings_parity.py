"""B7 Python/JS parity: canonical rules vs the real browser bindings module.

Runs the production ``src/telerobot/web_ui/js/bindings.js`` under node
(via subprocess, skipped cleanly when node is unavailable -- the same
convention as the existing dashboard harnesses) over a fixture matrix of
valid maps, every invalid map shape, and effective-resolution cases, and
asserts the Python canonical module agrees on validity, error inputs,
effective scheme, fallback flag, and effective bindings.
"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from launcher.control_bindings import (
    effective_control_config,
    validate_control_bindings,
)

BINDINGS_JS = PROJECT_ROOT / "src" / "telerobot" / "web_ui" / "js" / "bindings.js"

RUNNER_CJS = r"""
const fs = require('node:fs');
const [bindingsPath, matrixPath, outPath] = process.argv.slice(2);
// Fallback warnings are once-per-signature by design; silence them here so
// the harness output stays a single success line.
console.warn = () => {};
const Bindings = require(bindingsPath);
const matrix = JSON.parse(fs.readFileSync(matrixPath, 'utf8'));
const results = matrix.map(({ scheme, bindings }) => {
  const validated = Bindings.validateBindings(bindings);
  const resolved = Bindings.resolveEffectiveConfig(scheme, bindings);
  return {
    valid: validated.valid,
    errorInputs: validated.errors.map((entry) => entry.input),
    scheme: resolved.scheme,
    fallback: resolved.fallback,
    bindings: resolved.bindings,
  };
});
fs.writeFileSync(outPath, JSON.stringify(results));
console.log('B7-PARITY PASS cases=' + results.length);
"""


def _valid_custom():
    return {
        "grip": "engage",
        "trigger": "none",
        "face_primary": "gripper_close",
        "face_secondary": "gripper_open",
        "thumbstick_y": "none",
        "thumbstick_x": "wrist_roll_analog",
    }


def _trigger_engage():
    return {
        "grip": "none",
        "trigger": "engage",
        "face_primary": "none",
        "face_secondary": "none",
        "thumbstick_y": "none",
        "thumbstick_x": "none",
    }


def _axis_gripper_custom():
    return {
        "grip": "engage",
        "trigger": "none",
        "face_primary": "none",
        "face_secondary": "none",
        "thumbstick_y": "gripper_analog",
        "thumbstick_x": "wrist_roll_analog",
    }


def _grip_analog_custom():
    """Valid Custom map with the Grip squeeze driving the analog gripper."""
    return {
        "grip": "gripper_analog",
        "trigger": "engage",
        "face_primary": "none",
        "face_secondary": "none",
        "thumbstick_y": "none",
        "thumbstick_x": "none",
    }


def _standard():
    return {
        "grip": "engage",
        "trigger": "gripper_analog",
        "face_primary": "none",
        "face_secondary": "none",
        "thumbstick_y": "none",
        "thumbstick_x": "wrist_roll_analog",
    }


def _alternative():
    return {
        "grip": "engage",
        "trigger": "none",
        "face_primary": "gripper_close",
        "face_secondary": "gripper_open",
        "thumbstick_y": "none",
        "thumbstick_x": "wrist_roll_analog",
    }


def _matrix():
    valid = _valid_custom()
    return [
        {"scheme": "Standard", "bindings": None},
        {"scheme": "Standard", "bindings": {"nonsense": True}},
        {"scheme": "Alternative", "bindings": None},
        {"scheme": "Custom", "bindings": _valid_custom()},
        {"scheme": "Custom", "bindings": _trigger_engage()},
        {"scheme": "Custom", "bindings": _standard()},
        {"scheme": "Custom", "bindings": _alternative()},
        {"scheme": "Custom", "bindings": dict(valid, jetpack="engage")},
        {"scheme": "Custom", "bindings": dict(valid, grip="fly")},
        {"scheme": "Custom", "bindings": dict(valid, trigger="gripper_open")},
        {"scheme": "Custom", "bindings": dict(valid, face_primary="gripper_analog")},
        {"scheme": "Custom", "bindings": _grip_analog_custom()},
        {"scheme": "Custom", "bindings": dict(valid, grip="gripper_open")},
        {"scheme": "Custom", "bindings": dict(valid, grip="gripper_close")},
        {
            "scheme": "Custom",
            "bindings": dict(
                _grip_analog_custom(), trigger="gripper_analog",
                face_primary="engage",
            ),
        },
        {"scheme": "Custom", "bindings": dict(valid, thumbstick_x="engage")},
        {"scheme": "Custom", "bindings": dict(valid, thumbstick_y="gripper_open")},
        {
            "scheme": "Custom",
            "bindings": {k: v for k, v in valid.items() if k != "grip"},
        },
        {
            "scheme": "Custom",
            "bindings": {k: v for k, v in valid.items() if k != "thumbstick_y"},
        },
        {"scheme": "Custom", "bindings": dict(valid, extra="none")},
        {"scheme": "Custom", "bindings": dict(valid, thumbstick_left="none")},
        {"scheme": "Custom", "bindings": dict(valid, grip="none")},
        {"scheme": "Custom", "bindings": dict(valid, trigger="engage")},
        {"scheme": "Custom", "bindings": _axis_gripper_custom()},
        # Axis engage is never valid (compatibility table), so those maps
        # fall back identically. Duplicate analog holders are LEGAL
        # (arbitrated at runtime), so those maps resolve as valid Custom.
        {
            "scheme": "Custom",
            "bindings": dict(
                valid, grip="none", thumbstick_y="engage",
            ),
        },
        {
            "scheme": "Custom",
            "bindings": dict(
                valid, grip="none", thumbstick_x="engage",
            ),
        },
        {
            "scheme": "Custom",
            "bindings": dict(
                valid, thumbstick_y="wrist_roll_analog",
            ),
        },
        {
            "scheme": "Custom",
            "bindings": dict(
                _trigger_engage(), thumbstick_y="gripper_analog",
                thumbstick_x="gripper_analog",
            ),
        },
        {
            "scheme": "Custom",
            "bindings": dict(
                _axis_gripper_custom(), trigger="gripper_analog",
            ),
        },
        {"scheme": "Custom", "bindings": None},
        {"scheme": "Custom", "bindings": []},
        {"scheme": "Custom", "bindings": {}},
        {"scheme": "Custom", "bindings": "engage"},
        {"scheme": "Bogus", "bindings": _valid_custom()},
        {"scheme": "", "bindings": None},
        {"scheme": None, "bindings": None},
        {"scheme": "standard", "bindings": _valid_custom()},
    ]


class BindingsParityTests(unittest.TestCase):
    def test_python_matches_browser_resolver(self):
        if shutil.which("node") is None:
            self.skipTest("node is not available")
        if not BINDINGS_JS.exists():
            self.skipTest(f"browser bindings module missing: {BINDINGS_JS}")
        matrix = _matrix()
        with tempfile.TemporaryDirectory(prefix="b7-parity-") as tmp:
            tmpdir = Path(tmp)
            matrix_path = tmpdir / "matrix.json"
            out_path = tmpdir / "results.json"
            runner_path = tmpdir / "runner.cjs"
            matrix_path.write_text(json.dumps(matrix), encoding="utf-8")
            runner_path.write_text(RUNNER_CJS, encoding="utf-8")
            completed = subprocess.run(
                ["node", str(runner_path), str(BINDINGS_JS), str(matrix_path), str(out_path)],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                completed.returncode, 0,
                f"node harness failed:\n{completed.stdout}\n{completed.stderr}",
            )
            self.assertIn("B7-PARITY PASS", completed.stdout)
            js_results = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(len(js_results), len(matrix))
        for index, (case, js) in enumerate(zip(matrix, js_results)):
            with self.subTest(index=index, case=case):
                valid, errors = validate_control_bindings(case["bindings"])
                scheme, bindings, fallback, _ = effective_control_config(
                    case["scheme"], case["bindings"]
                )
                self.assertEqual(valid, js["valid"], "validity agrees with JS")
                self.assertEqual(
                    sorted(error["input"] for error in errors),
                    sorted(js["errorInputs"]),
                    "error inputs agree with JS",
                )
                self.assertEqual(scheme, js["scheme"], "scheme agrees with JS")
                self.assertEqual(fallback, js["fallback"], "fallback agrees with JS")
                self.assertEqual(bindings, js["bindings"], "bindings agree with JS")


if __name__ == "__main__":
    unittest.main()

"""B7 visual framing invariants: cheap synthetic negative test (no browser).

Feeds a bad-framing manifest entry (5% occupancy, 0.5 facing dot,
full-viewport fallback, off-center, short rows, corners outside the margin,
clip/output mismatch) through the real suite analysis path
(analyze_visual_framing, the same helper analyze() calls for b7_visual) and
asserts RECAPTURE_REQUIRED fires: visual:recapture-required plus
top-level recaptureRequired persisted to the manifest with per-entry
recapture flags.
"""

import json
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.integration.teleop.browser_suite import (
    analyze_visual_framing,
    propagate_recapture_required,
)

EXPECTED = (
    "controls-standard",
    "mapping-valid",
    "mapping-two-clutch",
    "mapping-duplicate-analog",
    "mapping-mixed-wrist",
    "arc-on-pivot-disabled",
)


def _good_framing():
    return {
        "ok": True,
        "view": "inspection",
        "fallback": None,
        "facingDot": 0.9998,
        "centerOffsetDiag": 0.012,
        "occupancyPct": 52.0,
        "minRowHeightPx": 41.0,
        "cornerMarginPx": 118.0,
        "cornersInside": True,
        "capture": {
            "clip": {"x": 300, "y": 120, "width": 680, "height": 660,
                     "scale": 2},
            "padding": 28,
            "fallback": None,
            "outputWidth": 1360,
            "outputHeight": 1320,
        },
    }


def _bad_framing():
    return {
        "ok": True,
        "view": "inspection",
        "fallback": None,
        "facingDot": 0.5,
        "centerOffsetDiag": 0.3,
        "occupancyPct": 5.0,
        "minRowHeightPx": 10.0,
        "cornerMarginPx": 2.0,
        "cornersInside": False,
        "capture": {
            "clip": {"x": 0, "y": 0, "width": 1280, "height": 900,
                     "scale": 1},
            "padding": 0,
            "fallback": "full-viewport",
            "outputWidth": 1200,
            "outputHeight": 900,
        },
    }


def _entry(name, framing):
    return {"name": name, "screenshot": f"{name}.png", "view": "inspection",
            "framing": framing, "recapture": False}


class VisualFramingTest(unittest.TestCase):
    def test_bad_framing_fires_recapture_required(self):
        visual = {"entries": [_entry("controls-standard", _bad_framing())]}
        failures = []
        required = analyze_visual_framing(
            visual, failures, expected_names=("controls-standard",))
        self.assertTrue(required)
        checks = {f["check"] for f in failures}
        for expected in ("visual:framing-ok", "visual:framing-facing",
                         "visual:framing-centered",
                         "visual:framing-occupancy",
                         "visual:framing-row-height",
                         "visual:framing-corners", "visual:framing-clip",
                         "visual:recapture-required"):
            self.assertIn(expected, checks)
        self.assertTrue(visual["entries"][0]["recapture"])

    def test_good_framing_stays_green(self):
        visual = {"entries": [_entry(n, _good_framing()) for n in EXPECTED]}
        failures = []
        required = analyze_visual_framing(
            visual, failures, expected_names=EXPECTED)
        self.assertFalse(required)
        framing_failures = [f for f in failures
                            if f["check"].startswith("visual:framing")
                            or f["check"] == "visual:recapture-required"]
        self.assertEqual(framing_failures, [])
        self.assertTrue(all(e["recapture"] is False for e in visual["entries"]))

    def test_recapture_persists_to_manifest(self):
        visual = {"entries": [_entry("controls-standard", _bad_framing())]}
        failures = []
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "visual_manifest.json"
            manifest_path.write_text(json.dumps({
                "schema": "telerobot.visual-manifest/v1",
                "scenario": "b7_visual",
                "entries": visual["entries"],
                "screenshots": visual["entries"],
                "recaptureRequired": False,
            }), encoding="utf-8")
            required = analyze_visual_framing(
                visual, failures,
                expected_names=("controls-standard",),
                manifest_path=manifest_path)
            self.assertTrue(required)
            persisted = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertTrue(persisted["recaptureRequired"])
            self.assertTrue(persisted["entries"][0]["recapture"])
            self.assertTrue(persisted["screenshots"][0]["recapture"])
            result = propagate_recapture_required(manifest_path, [], None)
            self.assertTrue(result["persisted"])
            self.assertTrue(result["recaptureRequired"])

    def test_failure_path_uses_inspection_framing(self):
        # Structural guard (no browser): both capture paths must run the
        # ONE shared frame -> settle -> re-frame -> capture helper, and
        # restore may only happen in each caller AFTER the helper returns
        # (in a finally), never before the pixels are taken.
        driver_src = (PROJECT_ROOT / "tests" / "integration" / "teleop"
                      / "browser_driver.mjs").read_text(encoding="utf-8")

        def _body(marker):
            chunk = driver_src.split(marker, 1)[1]
            return chunk.split("\n}\n", 1)[0]

        helper = _body("async function runInspectionCapture")
        # The helper owns the full order: frame, settle, re-frame, fresh
        # clip, pixels, drift -- and must never restore itself.
        self.assertIn("frameVisual", helper)
        self.assertGreaterEqual(helper.count("frameVisual"), 2)
        order = ["frameVisual", "requestAnimationFrame", "visualAudit",
                 "captureScreenshot", "visualCameraPose"]
        positions = [helper.index(token) for token in order]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("restoreVisualLook", helper)

        for marker in ("async function captureVisual",
                       "async function captureFailureVisual"):
            caller = _body(marker)
            # Both paths call the shared helper ...
            self.assertIn("runInspectionCapture", caller)
            # ... and restore only after it (in a finally past the call).
            self.assertIn("restoreVisualLook", caller)
            self.assertLess(caller.index("runInspectionCapture"),
                            caller.index("restoreVisualLook"))
            self.assertIn("finally", caller)
        failure_fn = _body("async function captureFailureVisual")
        self.assertIn("view: 'inspection'", failure_fn)


if __name__ == "__main__":
    raise SystemExit(unittest.main())

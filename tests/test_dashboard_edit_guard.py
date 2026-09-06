"""Node behavioral suite for launcher/web_dashboard/edit_guard.js.

Drives the pure core (plus the thin DOM adapter) with plain fake element
objects under node, covering the four edit-ownership races. Skips when node
is unavailable.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
EDIT_GUARD = PROJECT_ROOT / "launcher" / "web_dashboard" / "edit_guard.js"

HARNESS = r'''
import { guard, createEditGuard, applyServerControl, readControlValue } from "./edit_guard.js";

let failures = 0;
function check(name, condition) {
  if (condition) {
    console.log(`SCENARIO ${name} PASS`);
  } else {
    failures += 1;
    console.log(`SCENARIO ${name} FAIL`);
  }
}
function fakeText(id, value) { return { id, type: "text", value }; }

// 1: a dirty (mid-typing) input retains its local value vs a stale snapshot.
{
  guard.resetAll();
  const el = fakeText("recording-dataset-name", "my-data");
  guard.noteUserEdit(el);
  const decision = guard.renderDecision(el, "old-server-name", 7);
  applyServerControl(el, "old-server-name", 7);
  check("1-dirty-keeps-local", decision.write === false && el.value === "my-data" && guard.phaseOf(el) === "dirty" && guard.editGeneration() >= 1);
}

// 2: a pending submit beats a stale same-revision snapshot.
{
  guard.resetAll();
  const el = { id: "dummy-mode", type: "checkbox", checked: true };
  guard.noteUserEdit(el);
  guard.beginSubmit([el], { "dummy-mode": true }, 10);
  const decision = guard.renderDecision(el, false, 10);
  applyServerControl(el, false, 10);
  check("2-pending-beats-stale", decision.write === false && el.checked === true && guard.phaseOf(el) === "pending");
}

// 3: higher revision + matching values confirms, then later snapshots apply.
{
  guard.resetAll();
  const el = { id: "camera-fps", type: "select-one", value: "30" };
  guard.noteUserEdit(el);
  guard.beginSubmit([el], { "camera-fps": "30" }, 10);
  const confirm = guard.confirmPendingGroup({ "camera-fps": "30" }, 11);
  const decision = guard.renderDecision(el, "30", 11);
  applyServerControl(el, "60", 12);
  check("3-confirm-then-apply", confirm.confirmed === true && guard.phaseOf(el) === "clean" && decision.write === true && el.value === "60");
}

// 4: a rejected submit stays dirty with the user's values; no snapshot write.
{
  guard.resetAll();
  const el = fakeText("recording-hf-owner", "typed-owner");
  guard.noteUserEdit(el);
  guard.beginSubmit([el], { "recording-hf-owner": "typed-owner" }, 10);
  guard.noteSubmitFailed([el]);
  const decision = guard.renderDecision(el, "server-owner", 10);
  applyServerControl(el, "server-owner", 10);
  check("4-failure-retains-edit", guard.phaseOf(el) === "dirty" && decision.write === false && el.value === "typed-owner");
}

// 5: rapid A-then-B while pending is latest-wins across a retriggered submit.
{
  guard.resetAll();
  const el = fakeText("teleop-workspace-scale", "A");
  guard.noteUserEdit(el);
  const group = guard.beginSubmit([el], { "teleop-workspace-scale": "A" }, 10);
  el.value = "B";
  guard.noteUserEdit(el);
  group.retrigger = true;
  const staleConfirm = guard.confirmPendingGroup({ "teleop-workspace-scale": "A" }, 11);
  const resubmitted = { "teleop-workspace-scale": el.value };
  guard.beginSubmit([el], resubmitted, 11);
  const confirm = guard.confirmPendingGroup({ "teleop-workspace-scale": "B" }, 12);
  check("5-latest-wins", staleConfirm.confirmed === false && resubmitted["teleop-workspace-scale"] === "B" && confirm.confirmed === true && guard.phaseOf(el) === "clean");
}

// 6: control types route through the right property.
{
  guard.resetAll();
  const select = { id: "s", type: "select-one", value: "a" };
  const number = { id: "n", type: "number", value: "30" };
  const text = fakeText("t", "hello");
  const checkbox = { id: "c", type: "checkbox", checked: false };
  const range = { id: "r", type: "range", value: "3" };
  const guardedSelect = { id: "g", type: "select-one", value: "a", tagName: "SELECT", options: [{ value: "a" }, { value: "b" }] };
  applyServerControl(select, "b", 1);
  applyServerControl(number, 45, 1);
  applyServerControl(text, "world", 1);
  applyServerControl(checkbox, true, 1);
  applyServerControl(range, "7", 1);
  applyServerControl(guardedSelect, "missing-option", 1);
  const keptMissing = guardedSelect.value === "a";
  applyServerControl(guardedSelect, "b", 1);
  check("6-control-types",
    select.value === "b"
    && number.value === "45"
    && text.value === "world"
    && checkbox.checked === true
    && range.value === "7"
    && readControlValue(checkbox) === true
    && readControlValue(number) === 45
    && readControlValue(text) === "world"
    && keptMissing
    && guardedSelect.value === "b");
}

// 7: clean controls keep applying periodic snapshots.
{
  guard.resetAll();
  const el = fakeText("policy-task-instruction", "one");
  applyServerControl(el, "one", 5);
  applyServerControl(el, "two", 6);
  check("7-clean-applies", el.value === "two" && guard.phaseOf(el) === "clean");
}

// 8: a pending group past its timeout adopts the server value (expired).
{
  let nowMs = 1000;
  const guard = createEditGuard({ pendingTimeoutMs: 1000, now: () => nowMs });
  const el = fakeText("teleop-frequency", "30");
  guard.noteUserEdit(el);
  guard.beginSubmit([el], { "teleop-frequency": 30 }, 10);
  nowMs += 1500;
  const result = guard.confirmPendingGroup({ "teleop-frequency": 30 }, 10);
  const decision = guard.renderDecision(el, 60, 10);
  applyServerControl(el, 60, 10);
  check("8-expiry-adopts-server", result.expired === true && decision.write === true && guard.phaseOf(el) === "clean" && el.value === "60");
}

// 8b: the render-time gate lazily expires a stuck pending group on its own.
{
  let nowMs = 5000;
  const guard = createEditGuard({ pendingTimeoutMs: 1000, now: () => nowMs });
  const el = fakeText("teleop-frequency", "30");
  guard.noteUserEdit(el);
  guard.beginSubmit([el], { "teleop-frequency": 30 }, 10);
  nowMs += 1500;
  const decision = guard.renderDecision(el, 60, 10);
  check("8b-lazy-expiry", decision.expired === true && decision.write === true && guard.phaseOf(el) === "clean");
}

if (failures > 0) {
  console.log(`${failures} scenario(s) FAILED`);
  process.exit(1);
}
console.log("ALL SCENARIOS PASS");
'''

EXPECTED_SCENARIOS = (
    "SCENARIO 1-dirty-keeps-local PASS",
    "SCENARIO 2-pending-beats-stale PASS",
    "SCENARIO 3-confirm-then-apply PASS",
    "SCENARIO 4-failure-retains-edit PASS",
    "SCENARIO 5-latest-wins PASS",
    "SCENARIO 6-control-types PASS",
    "SCENARIO 7-clean-applies PASS",
    "SCENARIO 8-expiry-adopts-server PASS",
    "SCENARIO 8b-lazy-expiry PASS",
    "ALL SCENARIOS PASS",
)


class DashboardEditGuardTests(unittest.TestCase):
    def test_edit_guard_behavioral_contract_under_node(self):
        if shutil.which("node") is None:
            self.skipTest("node is not available")
        with tempfile.TemporaryDirectory(prefix="edit-guard-") as tmp:
            tmpdir = Path(tmp)
            (tmpdir / "edit_guard.js").write_text(
                EDIT_GUARD.read_text(encoding="utf-8"), encoding="utf-8"
            )
            (tmpdir / "harness.mjs").write_text(HARNESS, encoding="utf-8")
            (tmpdir / "package.json").write_text(
                json.dumps({"type": "module"}), encoding="utf-8"
            )
            completed = subprocess.run(
                ["node", "harness.mjs"],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(
            completed.returncode, 0, f"harness failed:\n{completed.stdout}\n{completed.stderr}"
        )
        for line in EXPECTED_SCENARIOS:
            self.assertIn(line, completed.stdout)


if __name__ == "__main__":
    unittest.main()

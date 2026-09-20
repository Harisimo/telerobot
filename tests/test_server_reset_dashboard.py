"""Dashboard Return-to-start-pose honesty (asset/behavior, no browser).

* Every reset failure reason the supervisor/backend can surface maps to a
  friendly dashboard sentence (``server_not_running`` previously fell
  through to the generic message).
* Admission must not masquerade as success: the reset button reports the
  polled ``policy.reset_status`` (preparing/verifying vs verified/failed)
  instead of claiming completion on admission.
"""

import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = PROJECT_ROOT / "launcher" / "web_dashboard"
SCRIPT_FILES = ("dashboard_core.js", "dashboard_view.js", "app.js")

RESET_REASON_CODES = (
    "server_not_running",
    "reset_blocked_while_recording",
    "reset_protocol_disabled",
    "motor_interlock_active",
    "reset_unavailable",
    "reset_not_verified",
)


def _dashboard_script():
    return "\n".join(
        (DASHBOARD / name).read_text(encoding="utf-8") for name in SCRIPT_FILES
    )


class ServerResetDashboardTests(unittest.TestCase):
    def test_reset_reason_codes_have_friendly_messages(self):
        script = _dashboard_script()
        for reason_code in RESET_REASON_CODES:
            with self.subTest(reason_code=reason_code):
                self.assertIn(f'{reason_code}: "', script)
        # Reason codes resolve through the shared table, so the reset codes
        # above (and only known codes) produce operator-facing sentences.
        self.assertIn("FRIENDLY_ERRORS[reason]", script)

    def test_reset_admission_does_not_claim_success(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("Reset accepted", app)
        self.assertIn(
            "Reset started. Waiting for the robot to reach the start pose",
            app,
        )
        self.assertIn("Reset rejected:", app)

    def test_reset_button_reflects_the_polled_reset_outcome(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        # The existing policy.reset_status signal drives label/disabled text;
        # no new event or second reset path is introduced.
        self.assertIn("renderResetAction(server, robot, snapshot.policy || {})", view)
        self.assertIn("policy.reset_status", view)
        self.assertIn('"Returning to Start Pose…"', view)
        self.assertIn('"Reset in progress…"', view)
        self.assertIn(
            '"Reset complete. The robot is at the server-start pose."', view
        )
        self.assertIn('friendlyError("reset_not_verified")', view)
        # Each terminal transition renders once; idle leaves the
        # admission/rejection text owned by app.js untouched.
        core = (DASHBOARD / "dashboard_core.js").read_text(encoding="utf-8")
        self.assertIn('lastResetStatus: "idle"', core)
        self.assertIn("state.lastResetStatus", view)


if __name__ == "__main__":
    unittest.main()

"""B5: absolute invariant — no legacy hard/instant reset-to-Start path.

The ONLY production mechanism allowed to move the robot to Start Pose is
the controlled slow ``soft_reset`` (5 s / interpolated). No production code
path may issue a one-shot ``send_action(initial_obs)`` (or the legacy
``initial_left_obs``/``initial_right_obs`` per-arm variants) as a reset.
When ``soft_reset`` preconditions fail: FAIL CLOSED (no motion).

Static tests below run on stdlib only. Behavioral tests are guarded to skip
without the full runtime modules (mirrors
tests/test_controller_input_safety.py LeRobot-dependent classes); they run
in the full environment.
"""
import re
import sys
import unittest
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

try:
    controller_module = import_module("telerobot.controller.controller")
    SingleController = controller_module.SingleController
    BiController = controller_module.BiController
except Exception:
    controller_module = None
    SingleController = None
    BiController = None

# One-shot Start-Pose sends: hard reset issued the captured initial
# observation dict straight at the motors in a single send_action call.
ONE_SHOT_PATTERNS = [
    re.compile(r"send_action\s*\(\s*self\.initial(_left|_right)?_obs"),
    # Safety net: any send_action call whose argument mentions initial.
    re.compile(r"send_action\([^)]*initial"),
]

FAIL_CLOSED_MESSAGE = (
    "soft reset unavailable; skipping Start-Pose reset (fail closed)."
)

# The B5 stale-action suppression gate must remain byte-identical.
SUPPRESSION_MARKERS = [
    "_stale_action_suppressed",
    "rearm.gate decision=stale_action_suppressed",
    "rearm.gate decision=action_clear observed_action_free_frame=true",
]


def _production_py_files():
    roots = [
        PROJECT_ROOT / "src" / "telerobot",
        PROJECT_ROOT / "launcher",
        PROJECT_ROOT / "scripts",
    ]
    files = []
    for root in roots:
        if not root.is_dir():
            continue
        files.extend(sorted(root.rglob("*.py")))
    return files


class NoHardResetStaticTests(unittest.TestCase):
    def test_no_one_shot_start_pose_sends(self):
        hits = []
        for path in _production_py_files():
            text = path.read_text(encoding="utf-8", errors="replace")
            for pattern in ONE_SHOT_PATTERNS:
                for match in pattern.finditer(text):
                    line_no = text.count("\n", 0, match.start()) + 1
                    hits.append(f"{path.relative_to(PROJECT_ROOT)}:{line_no}: {match.group(0)}")
        self.assertEqual(
            hits,
            [],
            "one-shot Start-Pose send_action(initial...) must not exist in "
            f"production code; hits: {hits}",
        )

    def test_no_controller_reset_fallback_in_cli(self):
        text = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(encoding="utf-8")
        self.assertNotIn(
            "controller.reset()",
            text,
            "cli.py must not call controller.reset(); use soft_reset with fail-closed",
        )

    def test_no_self_reset_fallback_in_controller(self):
        text = (
            PROJECT_ROOT / "src" / "telerobot" / "controller" / "controller.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn(
            "self.reset()",
            text,
            "controller.py must not self-fallback to reset(); "
            "reset() delegating to soft_reset() is allowed",
        )

    def test_reset_delegates_to_soft_reset(self):
        text = (
            PROJECT_ROOT / "src" / "telerobot" / "controller" / "controller.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "self.soft_reset()",
            text,
            "reset() must remain only as a thin delegate to soft_reset()",
        )

    def test_cli_fail_closed_wiring(self):
        text = (PROJECT_ROOT / "src" / "telerobot" / "cli.py").read_text(encoding="utf-8")
        self.assertIn(
            FAIL_CLOSED_MESSAGE,
            text,
            "cli.py must log a fail-closed message when soft_reset is unavailable",
        )
        self.assertIn(
            "_reset_after_recording",
            text,
            "_reset_after_recording auto-return path must still exist",
        )
        # Both intentional-reset closures route through soft_reset.
        self.assertGreaterEqual(
            text.count("controller.soft_reset()"),
            2,
            "expected soft_reset() in _reset_after_recording and the VR-loop reset closure",
        )

    def test_stale_action_suppression_intact(self):
        text = (
            PROJECT_ROOT / "src" / "telerobot" / "server" / "websocket_server.py"
        ).read_text(encoding="utf-8")
        for marker in SUPPRESSION_MARKERS:
            self.assertIn(
                marker,
                text,
                f"B5 suppression gate marker missing: {marker}",
            )


class _RecordingFakeRobot:
    """Minimal robot double that snaps to each commanded action."""

    def __init__(self, start):
        self._obs = dict(start)
        self.sent = []

    def get_observation(self):
        return dict(self._obs)

    def send_action(self, action):
        self.sent.append(dict(action))
        self._obs = dict(action)
        return dict(action)


@unittest.skipUnless(SingleController is not None, "LeRobot controller runtime unavailable")
class SingleResetDelegationTests(unittest.TestCase):
    def test_reset_performs_interpolated_path(self):
        controller = object.__new__(SingleController)
        controller.robot = _RecordingFakeRobot({"joint.pos": 0.0})
        controller.initial_obs = {"joint.pos": 10.0}
        controller._build_processors = Mock()
        controller.has_initial_position = False

        with patch.object(controller_module.time, "sleep"):
            controller.reset()

        # Interpolated slow path: many small sends, never a single one-shot.
        self.assertGreater(
            len(controller.robot.sent),
            1,
            "reset() must route through the interpolated soft_reset path",
        )
        controller._build_processors.assert_called_once_with()
        self.assertTrue(controller.has_initial_position)

    def test_soft_reset_without_initial_obs_sends_nothing(self):
        controller = object.__new__(SingleController)
        controller.robot = _RecordingFakeRobot({"joint.pos": 0.0})
        if hasattr(controller, "initial_obs"):
            del controller.initial_obs
        controller._build_processors = Mock()

        with patch.object(controller_module.time, "sleep"):
            controller.soft_reset()

        self.assertEqual(
            controller.robot.sent,
            [],
            "soft_reset with no initial_obs must FAIL CLOSED (no motion)",
        )
        controller._build_processors.assert_not_called()


@unittest.skipUnless(BiController is not None, "LeRobot controller runtime unavailable")
class BiSoftResetFailClosedTests(unittest.TestCase):
    def test_soft_reset_without_initial_obs_sends_nothing(self):
        controller = object.__new__(BiController)
        controller.robot = _RecordingFakeRobot({"joint.pos": 0.0})
        if hasattr(controller, "initial_obs"):
            del controller.initial_obs
        controller._build_processors = Mock()

        with patch.object(controller_module.time, "sleep"):
            controller.soft_reset()

        self.assertEqual(
            controller.robot.sent,
            [],
            "BiController.soft_reset with no initial_obs must FAIL CLOSED "
            "(was previously a hard one-shot)",
        )
        controller._build_processors.assert_not_called()

    def test_reset_delegates_without_initial_obs_sends_nothing(self):
        controller = object.__new__(BiController)
        controller.robot = _RecordingFakeRobot({"joint.pos": 0.0})
        if hasattr(controller, "initial_obs"):
            del controller.initial_obs
        controller._build_processors = Mock()

        with patch.object(controller_module.time, "sleep"):
            controller.reset()

        self.assertEqual(
            controller.robot.sent,
            [],
            "BiController.reset() with no initial_obs must FAIL CLOSED via soft_reset",
        )


if __name__ == "__main__":
    unittest.main()

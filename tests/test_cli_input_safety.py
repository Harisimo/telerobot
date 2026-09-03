import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

from tests.support import TELEROBOT_RUNTIME_MODULES, module_available, skip_unless_modules


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

if all(module_available(name) for name in TELEROBOT_RUNTIME_MODULES):
    from telerobot.cli import _fetch_controller_input, _run_intentional_reset


@skip_unless_modules(
    *TELEROBOT_RUNTIME_MODULES,
    purpose="CLI controller-input safety regression test",
)
class CliControllerInputSafetyTests(unittest.TestCase):
    def test_intentional_reset_brackets_suppression_lifecycle(self):
        teleop_device = Mock()
        callback = Mock()

        _run_intentional_reset(teleop_device, callback)

        teleop_device.begin_reset_suppression.assert_called_once_with()
        callback.assert_called_once_with()
        teleop_device.end_reset_suppression.assert_called_once_with()

    def test_intentional_reset_ends_suppression_when_reset_fails(self):
        teleop_device = Mock()
        callback = Mock(side_effect=RuntimeError("reset failed"))

        with self.assertRaisesRegex(RuntimeError, "reset failed"):
            _run_intentional_reset(teleop_device, callback)

        teleop_device.end_reset_suppression.assert_called_once_with()

    def test_pending_loss_discards_fetched_frame_and_releases_once(self):
        frame = {"action": "reset"}
        teleop_device = Mock()
        teleop_device.get_fresh_observation.side_effect = [frame, None]
        teleop_device.consume_input_loss_transition.side_effect = [True, False]
        controller = Mock()
        logger = Mock()

        vr_obs, input_active = _fetch_controller_input(
            teleop_device, controller, True, logger
        )
        if vr_obs is not None:
            controller.process_vr_observation(vr_obs)

        self.assertIsNone(vr_obs)
        self.assertFalse(input_active)
        controller.process_vr_observation.assert_not_called()
        controller.release_teleop_input.assert_called_once_with()

        _fetch_controller_input(teleop_device, controller, input_active, logger)
        controller.release_teleop_input.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()

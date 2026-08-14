import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
import sys

sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from restart_handoff import (  # noqa: E402
    HANDOFF_TTL_SECONDS,
    consume_restart_handoff,
    create_restart_handoff,
)


TOKEN = "a" * 43


class RestartHandoffTests(unittest.TestCase):
    def test_handoff_returns_token_once_and_deletes_its_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            handoff_id = create_restart_handoff(root, TOKEN, clock=lambda: 100.0)

            self.assertEqual(
                consume_restart_handoff(root, handoff_id, clock=lambda: 105.0), TOKEN
            )
            self.assertIsNone(
                consume_restart_handoff(root, handoff_id, clock=lambda: 105.0)
            )
            self.assertEqual(list(root.iterdir()), [])

    def test_expired_and_invalid_handoffs_cannot_restore_a_session(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            handoff_id = create_restart_handoff(root, TOKEN, clock=lambda: 100.0)

            self.assertIsNone(
                consume_restart_handoff(
                    root,
                    handoff_id,
                    clock=lambda: 100.0 + HANDOFF_TTL_SECONDS + 0.1,
                )
            )
            self.assertEqual(list(root.iterdir()), [])
            self.assertIsNone(consume_restart_handoff(root, "../not-a-handoff"))

    def test_token_never_appears_in_the_successor_argument(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            handoff_id = create_restart_handoff(root, TOKEN)
            argv = ["python", "headless_windows_main.py", f"--dashboard-handoff={handoff_id}"]

            self.assertNotIn(TOKEN, argv)
            self.assertEqual(consume_restart_handoff(root, handoff_id), TOKEN)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

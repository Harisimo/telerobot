import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telerobot.cli import _load_action_secret


class ActionSecretHandoffTests(unittest.TestCase):
    def _secret_file(self, value):
        handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False)
        with handle:
            handle.write(value)
        return Path(handle.name)

    def test_valid_secret_is_loaded_then_file_and_environment_are_cleared(self):
        path = self._secret_file("s" * 64)
        with patch.dict(
            os.environ, {"TELEROBOT_ACTION_SECRET_FILE": str(path)}, clear=False
        ):
            self.assertEqual(_load_action_secret(), "s" * 64)
            self.assertNotIn("TELEROBOT_ACTION_SECRET_FILE", os.environ)
        self.assertFalse(path.exists())

    def test_invalid_secret_file_is_still_removed(self):
        path = self._secret_file("too-short")
        with patch.dict(
            os.environ, {"TELEROBOT_ACTION_SECRET_FILE": str(path)}, clear=False
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid"):
                _load_action_secret()
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()

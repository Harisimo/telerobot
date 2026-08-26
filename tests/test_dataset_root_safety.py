import tempfile
import unittest
from pathlib import Path

from tests.support import module_available, skip_unless_modules

if module_available("lerobot"):
    from telerobot.dataset.dataset import prepare_dataset_root_for_create


@skip_unless_modules("lerobot", purpose="LeRobot dataset-root safety tests")
class DatasetRootSafetyTests(unittest.TestCase):
    def test_empty_stale_root_is_removed_for_lerobot_create(self):
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "recording"
            root.mkdir()

            prepare_dataset_root_for_create(root)

            self.assertFalse(root.exists())

    def test_nonempty_unknown_root_is_preserved_and_rejected(self):
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "recording"
            root.mkdir()
            marker = root / "important.txt"
            marker.write_text("keep", encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "no LeRobot metadata"):
                prepare_dataset_root_for_create(root)

            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()

import tempfile
import unittest
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from dataset_workspace import DatasetWorkspaceService


class DatasetWorkspaceServiceTests(unittest.TestCase):
    def test_library_is_bounded_and_selection_is_confined(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "datasets"
            service = DatasetWorkspaceService(root, max_entries=2)
            for name in ("b", "a", "c"):
                (root / "recorded" / name).mkdir(parents=True)
            library = service.library()
            self.assertEqual([item["name"] for item in library], ["a", "b"])
            self.assertTrue(service.select(library[0]["path"]).accepted)
            self.assertEqual(service.selected_path, Path(library[0]["path"]))
            self.assertEqual(
                service.select(Path(directory)).reason_code,
                "dataset_not_in_library",
            )

    def test_import_copies_once_and_never_reimports_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "external" / "demo"
            source.mkdir(parents=True)
            (source / "meta.json").write_text("{}", encoding="utf-8")
            service = DatasetWorkspaceService(
                base / "datasets", timestamp=lambda: "STAMP"
            )
            first = service.import_path(source)
            second = service.import_path(source)
            self.assertTrue(first.accepted)
            self.assertEqual(first.path.name, "demo")
            self.assertEqual(second.path.name, "demo_STAMP")
            self.assertEqual(
                service.import_path(first.path).reason_code,
                "dataset_already_imported",
            )

    def test_bad_source_and_copy_failure_are_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            service = DatasetWorkspaceService(base / "datasets")
            self.assertEqual(
                service.import_path(base / "missing").reason_code,
                "dataset_not_found",
            )
            source = base / "source"
            source.mkdir()
            failing = DatasetWorkspaceService(
                base / "other", copytree=lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("fail"))
            )
            self.assertEqual(
                failing.import_path(source).reason_code,
                "dataset_import_failed",
            )


if __name__ == "__main__":
    unittest.main()

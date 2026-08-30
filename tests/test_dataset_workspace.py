import tempfile
import unittest
import sys
import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.dataset_workspace import DatasetWorkspaceService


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

    def test_library_exposes_episode_and_recent_sort_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            dataset = Path(directory) / "datasets" / "recorded" / "demo"
            (dataset / "meta").mkdir(parents=True)
            (dataset / "meta" / "info.json").write_text(
                json.dumps({"total_episodes": 7}), encoding="utf-8"
            )
            item = DatasetWorkspaceService(Path(directory) / "datasets").library()[0]
            self.assertEqual(item["episodes"], 7)
            self.assertGreater(item["modified_at"], 0)


if __name__ == "__main__":
    unittest.main()

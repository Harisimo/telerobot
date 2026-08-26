import json
import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.browser_recording_target import (  # noqa: E402
    BrowserRecordingTargetService,
    RecordingTargetDescription,
)
from launcher.launcher_settings import LauncherSettings  # noqa: E402
from launcher.policy_runtime import normalize_task_instruction  # noqa: E402


class BrowserRecordingTargetServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=PROJECT_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.config_path = Path(self.temporary.name) / "config.yaml"
        self.service = BrowserRecordingTargetService(self.config_path)
        self.settings = LauncherSettings(
            recording_enabled=True,
            repository_id="owner/repo",
            dataset_name="demo",
        )

    def _dataset_root(self, name="demo"):
        return (
            self.config_path.parent
            / "datasets"
            / "recorded"
            / f"owner__{name}"
        )

    def _valid_dataset(self, name="demo", task="Pick up the cube"):
        info = self._dataset_root(name) / "meta" / "info.json"
        info.parent.mkdir(parents=True)
        info.write_text("{}", encoding="utf-8")
        (info.parent / "tasks.jsonl").write_text(
            json.dumps({"task_index": 0, "task": task}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def test_describe_covers_disabled_new_unavailable_and_resume_choices(self):
        disabled = self.service.describe(
            self.settings.updated(recording_enabled=False)
        )
        self.assertEqual(
            disabled.as_dict(), {"enabled": False, "decision": "not_required"}
        )

        new = self.service.describe(self.settings)
        self.assertEqual(
            new.as_dict(),
            {
                "enabled": True,
                "decision": "new",
                "dataset_name": "demo",
                "task_suggestion": "Teleoperated robot demonstration",
            },
        )

        self._dataset_root().mkdir(parents=True)
        unavailable = self.service.describe(self.settings)
        self.assertEqual(unavailable.decision, "unavailable")

        self._valid_dataset()
        resume = self.service.describe(self.settings)
        self.assertEqual(resume.decision, "resume_or_new")
        self.assertEqual(resume.suggested_new_name, "demo_2")
        self.assertEqual(resume.task_instruction, "Pick up the cube")

        fresh = self.service.describe(
            self.settings, profile_requires_new_dataset=True
        )
        self.assertEqual(fresh.decision, "new_required")

    def test_descriptions_and_results_are_immutable(self):
        result = RecordingTargetDescription(True, "new", "demo")
        with self.assertRaises(FrozenInstanceError):
            result.decision = "resume"  # type: ignore[misc]

    def test_validation_preserves_all_browser_reason_codes(self):
        cases = (
            (None, "recording_target_confirmation_required"),
            ({}, "recording_target_confirmation_required"),
            ({"recording_mode": "other"}, "recording_target_confirmation_required"),
            (
                {
                    "recording_mode": "new",
                    "new_dataset_name": "../unsafe",
                    "task_instruction": "pick",
                },
                "invalid_dataset_name",
            ),
            ({"recording_mode": "resume"}, "recording_resume_unavailable"),
        )
        for decision, reason in cases:
            with self.subTest(decision=decision):
                self.assertEqual(
                    self.service.validate(self.settings, decision).reason_code,
                    reason,
                )

        invalid_settings = self.settings.updated(dataset_name="../unsafe")
        self.assertEqual(
            self.service.validate(
                invalid_settings,
                {
                    "recording_mode": "new",
                    "new_dataset_name": "ok",
                    "task_instruction": "pick",
                },
            ).reason_code,
            "invalid_dataset_name",
        )

        self._dataset_root("taken").mkdir(parents=True)
        self.assertEqual(
            self.service.validate(
                self.settings,
                {
                    "recording_mode": "new",
                    "new_dataset_name": "taken",
                    "task_instruction": "pick",
                },
            ).reason_code,
            "dataset_already_exists",
        )

    def test_resume_requires_info_json_and_a_fresh_compatible_profile(self):
        self._valid_dataset()
        decision = {"recording_mode": "resume"}
        validation = self.service.validate(self.settings, decision)
        self.assertTrue(validation.accepted)
        self.assertEqual(validation.task_instruction, "Pick up the cube")
        blocked = self.service.validate(
            self.settings, decision, profile_requires_new_dataset=True
        )
        self.assertFalse(blocked.accepted)
        self.assertEqual(blocked.reason_code, "recording_resume_unavailable")

    def test_prepare_returns_explicit_settings_update_and_exact_log_messages(self):
        original = self.settings
        fresh = self.service.prepare(
            original,
            {
                "recording_mode": "new",
                "new_dataset_name": " fresh ",
                "task_instruction": "Pick: the cube — сьогодні",
            },
            profile_requires_new_dataset=True,
        )
        self.assertTrue(fresh.accepted)
        self.assertIsNot(fresh.settings, original)
        self.assertEqual(original.dataset_name, "demo")
        self.assertEqual(fresh.settings.dataset_name, "fresh")
        self.assertEqual(fresh.settings.task, "Pick: the cube — сьогодні")
        self.assertFalse(fresh.profile_requires_new_dataset)
        self.assertEqual(fresh.log_message, "New dataset selected: fresh\n")

        self._valid_dataset()
        resume = self.service.prepare(original, {"recording_mode": "resume"})
        self.assertTrue(resume.accepted)
        self.assertIsNot(resume.settings, original)
        self.assertEqual(resume.settings.task, "Pick up the cube")
        self.assertEqual(
            resume.log_message, "Dataset recording will resume: demo\n"
        )

    def test_resume_cannot_replace_the_canonical_task(self):
        self._valid_dataset(task="Stored task")
        result = self.service.validate(
            self.settings,
            {"recording_mode": "resume", "task_instruction": "Replacement"},
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason_code, "recording_resume_task_forbidden")

    def test_missing_legacy_task_metadata_is_explicit_and_not_fabricated(self):
        info = self._dataset_root() / "meta" / "info.json"
        info.parent.mkdir(parents=True)
        info.write_text("{}", encoding="utf-8")
        description = self.service.describe(self.settings)
        self.assertEqual(description.decision, "task_missing")
        self.assertIsNone(description.task_instruction)
        self.assertIsNone(self.service.validate(self.settings, {"recording_mode": "resume"}).task_instruction)
        self.assertEqual(
            self.service.validate(self.settings, {"recording_mode": "resume"}).reason_code,
            "recording_task_missing",
        )

    def test_new_dataset_rejects_empty_task_and_accepts_unicode_punctuation(self):
        empty = self.service.validate(
            self.settings,
            {
                "recording_mode": "new",
                "new_dataset_name": "fresh",
                "task_instruction": "   ",
            },
        )
        self.assertFalse(empty.accepted)
        self.assertEqual(empty.reason_code, "invalid_task_instruction")
        text = 'Pick “the cube”: Павло\'s test'
        self.assertEqual(normalize_task_instruction(f"  {text}  "), text)
        accepted = self.service.validate(
            self.settings,
            {
                "recording_mode": "new",
                "new_dataset_name": "fresh",
                "task_instruction": text,
            },
        )
        self.assertTrue(accepted.accepted)
        self.assertEqual(accepted.task_instruction, text)

    def test_forced_new_dataset_requires_a_new_task(self):
        self._valid_dataset(task="Existing task")
        description = self.service.describe(
            self.settings, profile_requires_new_dataset=True
        )
        self.assertEqual(description.decision, "new_required")
        self.assertEqual(description.task_instruction, "Existing task")
        self.assertFalse(
            self.service.validate(
                self.settings,
                {
                    "recording_mode": "new",
                    "new_dataset_name": "fresh",
                    "task_instruction": "",
                },
                profile_requires_new_dataset=True,
            ).accepted
        )

    def test_dataset_roots_remain_below_recorded_repository_root(self):
        result = self.service.validate(
            self.settings.updated(repository_id="../../outside"),
            {
                "recording_mode": "new",
                "new_dataset_name": "safe",
                "task_instruction": "pick",
            },
        )
        self.assertTrue(result.accepted)
        result.dataset_root.relative_to(
            self.config_path.parent / "datasets" / "recorded"
        )

if __name__ == "__main__":
    unittest.main()

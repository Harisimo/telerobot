import sys
import unittest
from pathlib import Path
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.policy_pose_controller import PolicyPoseController, PolicyPoseReadiness


def ready(**changes):
    values = dict(
        backend_session_id="session-1", backend_ready=True, checkpoint_valid=True,
        dataset_valid=True, dataset_path="/datasets/demo", dataset_digest="a" * 64,
        action_authorized=True, compatible=True, operation_busy=False, policy_type="act",
    )
    values.update(changes)
    return PolicyPoseReadiness(**values)


class PolicyPoseControllerTests(unittest.TestCase):
    def setUp(self):
        self.prepare = Mock()
        self.start = Mock()
        self.stop = Mock()
        self.reset = Mock()
        self.cancel = Mock()
        self.controller = PolicyPoseController(
            prepare_dataset_pose=self.prepare, start_policy=self.start,
            stop_policy=self.stop, reset_server_pose=self.reset,
            cancel_dataset_pose=self.cancel,
        )

    def test_policy_requires_all_safety_facts_before_any_callback(self):
        for change, reason in (
            ({"backend_ready": False}, "server_not_running"),
            ({"checkpoint_valid": False}, "checkpoint_not_valid"),
            ({"dataset_valid": False}, "dataset_not_valid"),
            ({"compatible": False}, "policy_incompatible"),
            ({"action_authorized": False}, "action_not_authorized"),
            ({"operation_busy": True}, "robot_operation_active"),
        ):
            result = self.controller.request_policy_start(ready(**change), pose_notice_acknowledged=True)
            self.assertEqual(result.reason_code, reason)
        self.assertEqual(self.prepare.call_count, 0)
        self.assertEqual(self.start.call_count, 0)

    def test_vla_rollout_is_explicitly_gated_until_chunk_timing_is_verified(self):
        for policy_type in ("smolvla", "pi0", "pi05", "molmoact2"):
            with self.subTest(policy_type=policy_type):
                result = self.controller.request_policy_start(
                    ready(rollout_supported=False, policy_type=policy_type, task_instruction="pick"),
                    pose_notice_acknowledged=True,
                )
                self.assertEqual(result.reason_code, "policy_rollout_unavailable")
        self.prepare.assert_not_called()
        self.start.assert_not_called()

    def test_task_interlock_uses_catalog_requirement_not_policy_name(self):
        result = self.controller.request_policy_start(
            ready(policy_type="act", task_instruction=""),
            pose_notice_acknowledged=True,
        )
        self.assertNotEqual(result.reason_code, "vla_task_required")
        self.prepare.assert_called_once()

    def test_catalog_task_requirement_applies_to_pretrained_policy(self):
        for policy_type in ("pi0", "pi05", "molmoact2"):
            with self.subTest(policy_type=policy_type):
                result = self.controller.request_policy_start(
                    ready(policy_type=policy_type, task_instruction=""),
                    pose_notice_acknowledged=True,
                )
                self.assertEqual(result.reason_code, "vla_task_required")
        self.prepare.assert_not_called()

    def test_unknown_policy_fails_closed_before_pose_preparation(self):
        result = self.controller.request_policy_start(
            ready(policy_type="unknown-policy", task_instruction="pick"),
            pose_notice_acknowledged=True,
        )
        self.assertEqual(result.reason_code, "unsupported_policy")
        self.prepare.assert_not_called()
        self.start.assert_not_called()

    def test_unknown_policy_does_not_mask_checkpoint_interlock(self):
        result = self.controller.request_policy_start(
            ready(policy_type="unknown-policy", checkpoint_valid=False),
            pose_notice_acknowledged=True,
        )
        self.assertEqual(result.reason_code, "checkpoint_not_valid")
        self.prepare.assert_not_called()
        self.start.assert_not_called()

    def test_policy_requires_pose_then_exact_current_completion_before_start(self):
        context = ready()
        self.assertTrue(self.controller.request_policy_start(context, pose_notice_acknowledged=True).accepted)
        self.prepare.assert_called_once_with(context, "policy")
        self.assertFalse(self.controller.complete_dataset_pose(
            ready(dataset_digest="b" * 64), verified=True
        ).accepted)
        self.start.assert_not_called()
        self.assertTrue(self.controller.complete_dataset_pose(context, verified=True).accepted)
        self.start.assert_called_once_with(context)
        self.assertEqual(self.controller.snapshot().policy_state, "running")

    def test_verified_pose_is_invalidated_when_dataset_or_backend_changes(self):
        context = ready()
        self.controller.request_dataset_pose(context, pose_notice_acknowledged=True)
        self.controller.complete_dataset_pose(context, verified=True)
        self.controller.reconcile(ready(dataset_path="/datasets/other"))
        self.assertEqual(self.controller.snapshot().pose_state, "not_prepared")
        self.controller.request_policy_start(context, pose_notice_acknowledged=True)
        self.assertEqual(self.prepare.call_count, 2)

    def test_stop_cancels_pending_pose_without_starting_policy(self):
        self.controller.request_policy_start(ready(), pose_notice_acknowledged=True)
        result = self.controller.request_policy_stop()
        self.assertTrue(result.accepted)
        self.cancel.assert_called_once_with()
        self.start.assert_not_called()
        self.assertEqual(self.controller.snapshot().policy_state, "idle")

    def test_reset_requires_explicit_ack_and_exclusive_motion_slot(self):
        context = ready()
        self.assertEqual(
            self.controller.request_server_reset(context, pose_notice_acknowledged=False).reason_code,
            "pose_notice_required",
        )
        self.controller.request_dataset_pose(context, pose_notice_acknowledged=True)
        self.assertEqual(
            self.controller.request_server_reset(context, pose_notice_acknowledged=True).reason_code,
            "robot_operation_active",
        )
        self.controller.request_policy_stop()
        self.assertTrue(self.controller.request_server_reset(context, pose_notice_acknowledged=True).accepted)
        self.reset.assert_called_once_with(context)
        self.assertEqual(
            self.controller.request_policy_start(context, pose_notice_acknowledged=True).reason_code,
            "robot_operation_active",
        )
        self.assertTrue(self.controller.complete_server_reset(context, verified=True).accepted)

    def test_failed_execution_fails_closed_and_does_not_claim_running(self):
        self.prepare.side_effect = RuntimeError("no helper")
        result = self.controller.request_dataset_pose(ready(), pose_notice_acknowledged=True)
        self.assertFalse(result.accepted)
        self.assertEqual(self.controller.snapshot().pose_state, "not_prepared")
        self.assertIn("no helper", self.controller.snapshot().error)

    def test_reset_admits_without_any_dataset_selected(self):
        # Normal teleop with no validated dataset must still reach the
        # server-start pose: the reset slot is bound to the backend session,
        # not to the dataset context.
        context = ready(
            checkpoint_valid=False, dataset_valid=False,
            dataset_path="", dataset_digest="", compatible=False,
        )
        result = self.controller.request_server_reset(context, pose_notice_acknowledged=True)
        self.assertTrue(result.accepted)
        self.reset.assert_called_once_with(context)
        self.assertEqual(self.controller.snapshot().reset_state, "preparing")
        self.assertTrue(self.controller.complete_server_reset(context, verified=True).accepted)
        self.assertEqual(self.controller.snapshot().reset_state, "verified")

    def test_reset_still_requires_notice_session_authorization_and_slot(self):
        context = ready(
            checkpoint_valid=False, dataset_valid=False,
            dataset_path="", dataset_digest="", compatible=False,
        )
        self.assertEqual(
            self.controller.request_server_reset(context, pose_notice_acknowledged=False).reason_code,
            "pose_notice_required",
        )
        self.assertEqual(
            self.controller.request_server_reset(
                ready(dataset_path="", dataset_digest="", backend_ready=False),
                pose_notice_acknowledged=True,
            ).reason_code,
            "server_not_running",
        )
        self.assertEqual(
            self.controller.request_server_reset(
                ready(dataset_path="", dataset_digest="", backend_session_id=None),
                pose_notice_acknowledged=True,
            ).reason_code,
            "server_not_running",
        )
        self.assertEqual(
            self.controller.request_server_reset(
                ready(dataset_path="", dataset_digest="", action_authorized=False),
                pose_notice_acknowledged=True,
            ).reason_code,
            "action_not_authorized",
        )
        self.assertEqual(
            self.controller.request_server_reset(
                ready(dataset_path="", dataset_digest="", operation_busy=True),
                pose_notice_acknowledged=True,
            ).reason_code,
            "robot_operation_active",
        )
        self.assertEqual(self.reset.call_count, 0)
        self.assertEqual(self.controller.snapshot().reset_state, "idle")

    def test_reset_completion_is_bound_to_the_backend_session_not_the_dataset(self):
        admitted = ready(dataset_path="", dataset_digest="")
        self.assertTrue(
            self.controller.request_server_reset(admitted, pose_notice_acknowledged=True).accepted
        )
        # A backend restart invalidates the pending reset.
        self.assertFalse(
            self.controller.complete_server_reset(
                ready(dataset_path="", dataset_digest="", backend_session_id="session-2"),
                verified=True,
            ).accepted
        )
        self.assertEqual(self.controller.snapshot().reset_state, "preparing")
        # Selecting a dataset on the same session afterwards neither
        # completes a foreign reset nor poisons this one: the same-session
        # dataset-bound readiness still completes the pending reset.
        self.assertTrue(
            self.controller.complete_server_reset(ready(), verified=True).accepted
        )
        self.assertEqual(self.controller.snapshot().reset_state, "verified")


if __name__ == "__main__":
    unittest.main()

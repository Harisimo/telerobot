"""Tk-free owner for policy rollout and deliberate robot-pose movements.

This module deliberately does not start processes or talk to a robot.  The
runtime supplies the four small execution callbacks; this controller owns the
safety state and only calls them after the matching, current context passes
all interlocks.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import threading
from typing import Callable

from .training_configuration import get_policy_spec


_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class PolicyPoseReadiness:
    """The current, independently-observed safety facts for one request."""

    backend_session_id: str | None
    backend_ready: bool
    checkpoint_valid: bool
    dataset_valid: bool
    dataset_path: str
    dataset_digest: str
    action_authorized: bool
    compatible: bool
    operation_busy: bool = False
    rollout_supported: bool = True
    policy_type: str = ""
    task_instruction: str = ""
    environment_available: bool = True
    environment_message: str = ""
    action_smoothing: str = "off"

    def context_key(self) -> tuple[str, str, str] | None:
        if (
            not isinstance(self.backend_session_id, str)
            or not self.backend_session_id
            or not isinstance(self.dataset_path, str)
            or not self.dataset_path
            or not isinstance(self.dataset_digest, str)
            or _DIGEST.fullmatch(self.dataset_digest) is None
        ):
            return None
        return (self.backend_session_id, self.dataset_path, self.dataset_digest)

    def reset_context_key(self) -> tuple[str] | None:
        """Session-only binding for the server-start reset slot.

        The reset returns the robot to the connect-time start pose and
        never touches dataset state, so admission must not require a
        validated dataset selection — only the live backend session.
        Policy and pose paths keep using the dataset-bound context_key().
        """
        if (
            not isinstance(self.backend_session_id, str)
            or not self.backend_session_id
        ):
            return None
        return (self.backend_session_id,)


@dataclass(frozen=True)
class PolicyPoseResult:
    accepted: bool
    reason_code: str | None = None
    state: str = "idle"


@dataclass(frozen=True)
class PolicyPoseSnapshot:
    policy_state: str = "idle"
    pose_state: str = "not_prepared"
    reset_state: str = "idle"
    error: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "policy_state": self.policy_state,
            "pose_state": self.pose_state,
            "reset_state": self.reset_state,
            "error": self.error,
        }


class PolicyPoseController:
    """State machine for policy, dataset-pose and server-start reset actions.

    Callback contracts are intentionally small:
    ``prepare_dataset_pose(readiness, purpose)``, ``start_policy(readiness)``,
    ``stop_policy()`` and ``reset_server_pose(readiness)``.  A callback may
    return ``False`` or raise to reject its operation.  Completion must be
    reported through the matching ``complete_*`` method, which prevents a stale
    worker from launching a policy after the selected dataset or backend changed.
    """

    def __init__(
        self,
        *,
        prepare_dataset_pose: Callable[[PolicyPoseReadiness, str], object],
        start_policy: Callable[[PolicyPoseReadiness], object],
        stop_policy: Callable[[], object],
        reset_server_pose: Callable[[PolicyPoseReadiness], object],
        cancel_dataset_pose: Callable[[], object] | None = None,
    ) -> None:
        self._prepare_dataset_pose = prepare_dataset_pose
        self._start_policy = start_policy
        self._stop_policy = stop_policy
        self._reset_server_pose = reset_server_pose
        self._cancel_dataset_pose = cancel_dataset_pose
        self._lock = threading.RLock()
        self._snapshot = PolicyPoseSnapshot()
        self._prepared_context: tuple[str, str, str] | None = None
        self._pending_policy_context: tuple[str, str, str] | None = None
        self._pose_context: tuple[str, str, str] | None = None
        self._reset_context: tuple[str] | None = None

    def snapshot(self) -> PolicyPoseSnapshot:
        with self._lock:
            return self._snapshot

    def shutdown(self) -> None:
        """Cancel any pending or active robot operation during app teardown."""
        with self._lock:
            policy_active = self._snapshot.policy_state in {"running", "stopping"}
            pose_active = self._snapshot.pose_state == "preparing"
            self._pending_policy_context = None
            self._pose_context = None
            self._reset_context = None
            self._prepared_context = None
            self._snapshot = PolicyPoseSnapshot()
        callback = self._stop_policy if policy_active else (
            self._cancel_dataset_pose if pose_active else None
        )
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    def request_policy_start(
        self, readiness: PolicyPoseReadiness, *, pose_notice_acknowledged: bool
    ) -> PolicyPoseResult:
        with self._lock:
            rejected = self._policy_start_interlock(readiness, pose_notice_acknowledged)
            if rejected:
                return rejected
            context = readiness.context_key()
            assert context is not None
            if self._prepared_context == context:
                return self._begin_policy_locked(readiness)
            self._pending_policy_context = context
            return self._begin_pose_locked(readiness, "policy")

    def request_dataset_pose(
        self, readiness: PolicyPoseReadiness, *, pose_notice_acknowledged: bool
    ) -> PolicyPoseResult:
        with self._lock:
            rejected = self._pose_interlock(readiness, pose_notice_acknowledged)
            if rejected:
                return rejected
            return self._begin_pose_locked(readiness, "manual")

    def complete_dataset_pose(
        self, readiness: PolicyPoseReadiness, *, verified: bool, error: str | None = None
    ) -> PolicyPoseResult:
        """Accept only the completion of the currently-prepared exact context."""
        with self._lock:
            context = readiness.context_key()
            if self._snapshot.pose_state != "preparing" or context != self._pose_context:
                return PolicyPoseResult(False, "stale_pose_completion", self._snapshot.policy_state)
            self._pose_context = None
            if not verified:
                self._pending_policy_context = None
                self._snapshot = PolicyPoseSnapshot(
                    policy_state="idle", pose_state="failed", reset_state=self._snapshot.reset_state,
                    error=error or "dataset_pose_not_verified",
                )
                return PolicyPoseResult(False, "dataset_pose_not_verified", "idle")
            self._prepared_context = context
            self._snapshot = PolicyPoseSnapshot(
                policy_state="idle", pose_state="verified", reset_state=self._snapshot.reset_state
            )
            if self._pending_policy_context != context:
                return PolicyPoseResult(True, state="pose_verified")
            self._pending_policy_context = None
            rejected = self._policy_start_interlock(readiness, True)
            if rejected:
                self._snapshot = PolicyPoseSnapshot(
                    policy_state="idle", pose_state="verified", reset_state=self._snapshot.reset_state,
                    error=rejected.reason_code,
                )
                return rejected
            return self._begin_policy_locked(readiness)

    def request_policy_stop(self) -> PolicyPoseResult:
        with self._lock:
            if self._snapshot.pose_state == "preparing":
                self._pending_policy_context = None
                self._pose_context = None
                self._snapshot = PolicyPoseSnapshot(
                    policy_state="idle", pose_state="not_prepared", reset_state=self._snapshot.reset_state
                )
                callback = self._cancel_dataset_pose
                state = "idle"
            elif self._snapshot.policy_state == "running":
                self._snapshot = PolicyPoseSnapshot(
                    policy_state="stopping", pose_state=self._snapshot.pose_state,
                    reset_state=self._snapshot.reset_state,
                )
                callback = self._stop_policy
                state = "stopping"
            else:
                return PolicyPoseResult(False, "policy_not_running", self._snapshot.policy_state)
        return self._invoke(callback, state)

    def complete_policy(self, *, error: str | None = None) -> PolicyPoseResult:
        with self._lock:
            if self._snapshot.policy_state not in {"running", "stopping"}:
                return PolicyPoseResult(False, "stale_policy_completion", self._snapshot.policy_state)
            self._snapshot = PolicyPoseSnapshot(
                policy_state="idle", pose_state=self._snapshot.pose_state,
                reset_state=self._snapshot.reset_state, error=error,
            )
            return PolicyPoseResult(True, state="idle")

    def request_server_reset(
        self, readiness: PolicyPoseReadiness, *, pose_notice_acknowledged: bool
    ) -> PolicyPoseResult:
        with self._lock:
            if not pose_notice_acknowledged:
                return PolicyPoseResult(False, "pose_notice_required", self._snapshot.reset_state)
            if not readiness.backend_ready or readiness.reset_context_key() is None:
                return PolicyPoseResult(False, "server_not_running", self._snapshot.reset_state)
            if not readiness.action_authorized:
                return PolicyPoseResult(False, "action_not_authorized", self._snapshot.reset_state)
            if readiness.operation_busy or self._snapshot.policy_state != "idle" or self._snapshot.pose_state == "preparing" or self._snapshot.reset_state != "idle":
                return PolicyPoseResult(False, "robot_operation_active", self._snapshot.reset_state)
            self._reset_context = readiness.reset_context_key()
            self._snapshot = PolicyPoseSnapshot(
                policy_state="idle", pose_state=self._snapshot.pose_state, reset_state="preparing"
            )
        return self._invoke(self._reset_server_pose, "preparing", readiness)

    def complete_server_reset(
        self, readiness: PolicyPoseReadiness, *, verified: bool, error: str | None = None
    ) -> PolicyPoseResult:
        with self._lock:
            if self._snapshot.reset_state != "preparing" or readiness.reset_context_key() != self._reset_context:
                return PolicyPoseResult(False, "stale_reset_completion", self._snapshot.reset_state)
            self._reset_context = None
            self._snapshot = PolicyPoseSnapshot(
                policy_state=self._snapshot.policy_state, pose_state=self._snapshot.pose_state,
                reset_state="verified" if verified else "failed",
                error=None if verified else (error or "reset_not_verified"),
            )
            return PolicyPoseResult(verified, None if verified else "reset_not_verified", self._snapshot.reset_state)

    def reconcile(self, readiness: PolicyPoseReadiness) -> None:
        """Discard pose authority immediately when its dataset/backend changes."""
        with self._lock:
            if readiness.context_key() != self._prepared_context:
                self._prepared_context = None
                if self._snapshot.pose_state == "verified":
                    self._snapshot = PolicyPoseSnapshot(
                        policy_state=self._snapshot.policy_state, pose_state="not_prepared",
                        reset_state=self._snapshot.reset_state, error=self._snapshot.error,
                    )

    def _policy_start_interlock(self, readiness: PolicyPoseReadiness, notice: bool) -> PolicyPoseResult | None:
        if self._snapshot.policy_state != "idle" or self._snapshot.pose_state == "preparing":
            return PolicyPoseResult(False, "policy_active", self._snapshot.policy_state)
        if not notice:
            return PolicyPoseResult(False, "pose_notice_required", "idle")
        if not readiness.backend_ready or readiness.context_key() is None:
            return PolicyPoseResult(False, "server_not_running", "idle")
        if not readiness.action_authorized:
            return PolicyPoseResult(False, "action_not_authorized", "idle")
        if readiness.operation_busy or self._snapshot.reset_state == "preparing":
            return PolicyPoseResult(False, "robot_operation_active", "idle")
        if not readiness.environment_available:
            return PolicyPoseResult(False, "policy_environment_unavailable", "idle")
        if not readiness.checkpoint_valid:
            return PolicyPoseResult(False, "checkpoint_not_valid", "idle")
        if not readiness.dataset_valid:
            return PolicyPoseResult(False, "dataset_not_valid", "idle")
        try:
            policy_spec = get_policy_spec(readiness.policy_type)
            requires_task = policy_spec.requires_task
        except ValueError:
            return PolicyPoseResult(False, "unsupported_policy", "idle")
        if readiness.action_smoothing not in {"off", "light", "balanced"}:
            return PolicyPoseResult(False, "invalid_policy_config", "idle")
        if (
            readiness.action_smoothing != "off"
            and not policy_spec.inference_smoothing_supported
        ):
            return PolicyPoseResult(False, "unsupported_policy_config", "idle")
        if requires_task and not str(readiness.task_instruction or "").strip():
            return PolicyPoseResult(False, "vla_task_required", "idle")
        # VLA model loading may be recognized by the registry, but chunk timing
        # and buffered action delivery are not yet hardware-validated at 30 Hz.
        if not readiness.rollout_supported:
            return PolicyPoseResult(False, "policy_rollout_unavailable", "idle")
        if not readiness.compatible:
            return PolicyPoseResult(False, "policy_incompatible", "idle")
        return None

    def _pose_interlock(self, readiness: PolicyPoseReadiness, notice: bool) -> PolicyPoseResult | None:
        if not notice:
            return PolicyPoseResult(False, "pose_notice_required", self._snapshot.pose_state)
        if not readiness.backend_ready or readiness.context_key() is None:
            return PolicyPoseResult(False, "server_not_running", self._snapshot.pose_state)
        if not readiness.action_authorized:
            return PolicyPoseResult(False, "action_not_authorized", self._snapshot.pose_state)
        if readiness.operation_busy or self._snapshot.policy_state != "idle" or self._snapshot.pose_state == "preparing" or self._snapshot.reset_state == "preparing":
            return PolicyPoseResult(False, "robot_operation_active", self._snapshot.pose_state)
        if not readiness.dataset_valid:
            return PolicyPoseResult(False, "dataset_not_valid", self._snapshot.pose_state)
        return None

    def _begin_pose_locked(self, readiness: PolicyPoseReadiness, purpose: str) -> PolicyPoseResult:
        self._prepared_context = None
        self._pose_context = readiness.context_key()
        self._snapshot = PolicyPoseSnapshot(
            policy_state="idle", pose_state="preparing", reset_state=self._snapshot.reset_state
        )
        return self._invoke(self._prepare_dataset_pose, "preparing", readiness, purpose)

    def _begin_policy_locked(self, readiness: PolicyPoseReadiness) -> PolicyPoseResult:
        self._snapshot = PolicyPoseSnapshot(
            policy_state="running", pose_state="verified", reset_state=self._snapshot.reset_state
        )
        return self._invoke(self._start_policy, "running", readiness)

    def _invoke(self, callback: Callable | None, state: str, *args: object) -> PolicyPoseResult:
        try:
            if callback is not None and callback(*args) is False:
                raise RuntimeError("execution callback declined")
        except Exception as exc:
            with self._lock:
                self._pending_policy_context = None
                self._pose_context = None
                self._reset_context = None
                self._snapshot = PolicyPoseSnapshot(error=f"{type(exc).__name__}: {exc}")
            return PolicyPoseResult(False, "operation_not_started", "idle")
        return PolicyPoseResult(True, state=state)

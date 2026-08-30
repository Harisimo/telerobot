"""Generic, bounded policy inference and fixed-cadence delivery primitives.

This module deliberately depends only on the public LeRobot policy contract:
``reset()``, ``select_action()``, and ``predict_action_chunk()``.  In particular,
it does not implement RTC, interpolation, or stale-action reuse.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
import math
import threading
import time
from typing import Any, Literal


JOINT_ORDER = (
    "shoulder_pan.pos",
    "shoulder_lift.pos",
    "elbow_flex.pos",
    "wrist_flex.pos",
    "wrist_roll.pos",
    "gripper.pos",
)

ExecutionMode = Literal["single", "chunk"]


class PolicyInferenceError(RuntimeError):
    """A fail-closed inference or action-buffer error."""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


@dataclass(frozen=True)
class QueuedAction:
    """One locally indexed action; the backend sequence is separate."""

    index: int
    values: tuple[float, ...]

    def as_dict(self) -> dict[str, float]:
        return dict(zip(JOINT_ORDER, self.values, strict=True))


@dataclass
class PolicyTelemetry:
    inference_count: int = 0
    inference_seconds: float = 0.0
    last_inference_seconds: float = 0.0
    delivered_count: int = 0
    first_delivered_at: float | None = None
    last_delivered_at: float | None = None
    underrun_count: int = 0

    @property
    def average_inference_seconds(self) -> float:
        if not self.inference_count:
            return 0.0
        return self.inference_seconds / self.inference_count

    @property
    def delivered_hz(self) -> float:
        if self.delivered_count < 2 or self.first_delivered_at is None or self.last_delivered_at is None:
            return 0.0
        elapsed = self.last_delivered_at - self.first_delivered_at
        return (self.delivered_count - 1) / elapsed if elapsed > 0 else 0.0


class MonotonicDeadlineSchedule:
    """A fixed-period schedule that never accumulates inference/sending drift."""

    def __init__(self, period: float):
        if not math.isfinite(period) or period <= 0:
            raise ValueError("period must be finite and positive")
        self.period = float(period)
        self.next_deadline: float | None = None
        self.slot_index = 0

    def start(self, start_at: float) -> None:
        if not math.isfinite(start_at):
            raise ValueError("start time must be finite")
        self.next_deadline = float(start_at)
        self.slot_index = 0

    def sleep_seconds(self, now: float) -> float:
        if self.next_deadline is None:
            raise RuntimeError("schedule has not started")
        return max(0.0, self.next_deadline - now)

    def consume(self, now: float) -> tuple[int, float, int]:
        """Consume one slot and skip missed slots without bursting.

        Returns ``(slot_index, slot_deadline, skipped_slots)``.  The next
        deadline is advanced from its previous deadline, never from ``now``.
        """
        if self.next_deadline is None:
            raise RuntimeError("schedule has not started")
        deadline = self.next_deadline
        index = self.slot_index
        self.next_deadline += self.period
        skipped = 0
        while self.next_deadline <= now:
            self.next_deadline += self.period
            self.slot_index += 1
            skipped += 1
        self.slot_index += 1
        return index, deadline, skipped


class PolicyActionEngine:
    """Run one serialized policy and hold a bounded queue of fresh actions.

    The caller owns timing and backend delivery.  A worker may call
    ``infer_latest()`` while the delivery loop calls ``submit_observation()``
    and ``pop_action()``; the policy itself is never called concurrently.
    """

    def __init__(
        self,
        *,
        policy: Any,
        preprocessor: Callable[[Any], Any],
        postprocessor: Callable[[Any], Any],
        observation_builder: Callable[[Mapping[str, Any]], Any],
        execution_mode: ExecutionMode,
        queue_capacity: int,
        preload_target: int,
        max_observation_age: float,
        action_smoothing: str = "off",
        clock: Callable[[], float] = time.monotonic,
        inference_context: Callable[[], Any] | None = None,
    ) -> None:
        if execution_mode not in {"single", "chunk"}:
            raise ValueError("unsupported policy execution mode")
        if queue_capacity < 1 or preload_target < 1 or preload_target > queue_capacity:
            raise ValueError("invalid policy action queue contract")
        if not math.isfinite(max_observation_age) or max_observation_age <= 0:
            raise ValueError("max observation age must be finite and positive")
        self.policy = policy
        self.preprocessor = preprocessor
        self.postprocessor = postprocessor
        self.observation_builder = observation_builder
        self.execution_mode = execution_mode
        self.queue_capacity = queue_capacity
        self.preload_target = preload_target
        self.max_observation_age = float(max_observation_age)
        smoothing_alpha = {"off": 1.0, "light": 0.75, "balanced": 0.5}.get(
            action_smoothing
        )
        if smoothing_alpha is None:
            raise ValueError("unsupported action smoothing preset")
        self.action_smoothing = action_smoothing
        self._smoothing_alpha = smoothing_alpha
        self._last_smoothed_action: tuple[float, ...] | None = None
        self._clock = clock
        self._inference_context = inference_context or nullcontext
        self._state_lock = threading.RLock()
        self._state_changed = threading.Condition(self._state_lock)
        self._policy_lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._inflight_inferences = 0
        self._generation = 0
        self._actions: deque[QueuedAction] = deque()
        self._latest_observation: tuple[Mapping[str, Any], float] | None = None
        self._next_action_index = 0
        self._active = False
        self._failure: PolicyInferenceError | None = None
        self.telemetry = PolicyTelemetry()

    def start(self) -> None:
        with self._lifecycle_lock:
            with self._state_lock:
                self._active = False
                self._generation += 1
                self._clear_local_state()
                self._state_changed.notify_all()
                self._wait_for_inferences_locked()
            with self._policy_lock:
                self._reset_components()
            with self._state_lock:
                self._active = True
                self._failure = None
                self.telemetry = PolicyTelemetry()
                self._state_changed.notify_all()

    def stop(self) -> None:
        with self._lifecycle_lock:
            with self._state_lock:
                self._active = False
                self._generation += 1
                self._clear_local_state()
                self._state_changed.notify_all()
                self._wait_for_inferences_locked()
            with self._policy_lock:
                self._reset_components()

    @property
    def active(self) -> bool:
        with self._state_lock:
            return self._active

    @property
    def failure(self) -> PolicyInferenceError | None:
        with self._state_lock:
            return self._failure

    @property
    def queue_depth(self) -> int:
        with self._state_lock:
            return len(self._actions)

    @property
    def has_observation(self) -> bool:
        with self._state_lock:
            return self._latest_observation is not None

    def needs_inference(self) -> bool:
        with self._state_lock:
            return self._active and self._latest_observation is not None and len(self._actions) < self.preload_target

    def submit_observation(self, observation: Mapping[str, Any], *, received_at: float | None = None) -> None:
        with self._state_lock:
            if not self._active:
                raise PolicyInferenceError("inactive", "policy action engine is not active")
            if not isinstance(observation, Mapping):
                raise PolicyInferenceError("invalid_observation", "backend returned an invalid observation")
            timestamp = self._clock() if received_at is None else received_at
            if not math.isfinite(timestamp):
                raise PolicyInferenceError("invalid_observation", "observation timestamp is invalid")
            # This is intentionally one slot: a slow policy gets the newest frame,
            # never an unbounded backlog of camera images.
            self._latest_observation = (observation, float(timestamp))
            self._state_changed.notify_all()

    def infer_latest(self) -> bool:
        """Infer from the newest observation, atomically replacing no queue on failure."""
        with self._state_lock:
            if not self._active:
                return False
            if self._latest_observation is None or len(self._actions) >= self.queue_capacity:
                return False
            observation, received_at = self._latest_observation
            self._latest_observation = None
            age = self._clock() - received_at
            generation = self._generation
            self._inflight_inferences += 1

        if age > self.max_observation_age:
            self._fail("stale_observation", f"observation is {age:.3f}s old")
            try:
                raise self.failure
            finally:
                with self._state_lock:
                    self._inflight_inferences -= 1
                    self._state_changed.notify_all()

        started = self._clock()
        try:
            with self._policy_lock:
                with self._state_lock:
                    if not self._active or generation != self._generation:
                        return False
                policy_observation = self.observation_builder(observation)
                with self._inference_context():
                    processed = self.preprocessor(policy_observation)
                    raw = (
                        self.policy.select_action(processed)
                        if self.execution_mode == "single"
                        else self.policy.predict_action_chunk(processed)
                    )
                    raw_values = self._validate_output(raw, stage="preprocessed policy output")
                    postprocessed = self.postprocessor(raw)
                    values = self._validate_output(postprocessed, stage="postprocessed policy output")

                if len(values) != len(raw_values):
                    self._fail("malformed_action", "postprocessor changed action dimensions")
                    raise self.failure
                values = self._smooth_actions(values)
                items = [
                    QueuedAction(self._next_action_index + offset, row)
                    for offset, row in enumerate(values)
                ]
                with self._state_lock:
                    if not self._active or generation != self._generation:
                        return False
                    if len(self._actions) + len(items) > self.queue_capacity:
                        self._fail("action_buffer_full", "policy action queue capacity exceeded")
                        raise self.failure
                    self._actions.extend(items)
                    self._next_action_index += len(items)
                    elapsed = self._clock() - started
                    self.telemetry.inference_count += 1
                    self.telemetry.inference_seconds += max(0.0, elapsed)
                    self.telemetry.last_inference_seconds = max(0.0, elapsed)
                    self._state_changed.notify_all()
                    return True
        except PolicyInferenceError:
            raise
        except Exception as exc:
            self._fail("inference_failed", f"policy inference failed: {type(exc).__name__}: {exc}")
            raise self.failure from exc
        finally:
            with self._state_lock:
                self._inflight_inferences -= 1
                self._state_changed.notify_all()

    def pop_action(self) -> QueuedAction | None:
        with self._state_lock:
            if not self._active or not self._actions:
                return None
            action = self._actions.popleft()
            self._state_changed.notify_all()
            return action

    def record_delivery(self, action: QueuedAction, delivered_at: float | None = None) -> None:
        if not isinstance(action, QueuedAction):
            raise TypeError("delivery must record a queued action")
        with self._state_lock:
            timestamp = self._clock() if delivered_at is None else delivered_at
            if not math.isfinite(timestamp):
                raise ValueError("delivery timestamp is invalid")
            self.telemetry.delivered_count += 1
            if self.telemetry.first_delivered_at is None:
                self.telemetry.first_delivered_at = float(timestamp)
            self.telemetry.last_delivered_at = float(timestamp)

    def record_underrun(self) -> None:
        with self._state_lock:
            self.telemetry.underrun_count += 1

    def fail(self, reason: str, message: str) -> None:
        # _fail acquires the state lock before taking the policy lock.  Do not
        # hold state here: an in-flight policy call may need state to publish
        # its discarded result before it can release the policy lock.
        self._fail(reason, message)

    def wake(self) -> None:
        """Wake a waiting inference worker during shutdown or external stop."""
        with self._state_lock:
            self._state_changed.notify_all()

    def wait_for_work(self) -> None:
        """Wait until observation, queue capacity, failure, or lifecycle changes."""
        with self._state_changed:
            if not self._active or self._failure is not None:
                return
            if self._latest_observation is not None and len(self._actions) < self.preload_target:
                return
            self._state_changed.wait()

    def _validate_output(self, value: Any, *, stage: str) -> list[tuple[float, ...]]:
        shape = self._shape(value)
        if self.execution_mode == "single":
            if shape != (1, len(JOINT_ORDER)):
                self._fail("malformed_action", f"{stage} shape {shape}, expected (1, 6)")
                raise self._failure
        elif len(shape) != 3 or shape[0] != 1 or shape[1] < 1 or shape[2] != len(JOINT_ORDER):
            self._fail("malformed_chunk", f"{stage} shape {shape}, expected (1, time, 6)")
            raise self._failure
        nested = self._tolist(value)
        try:
            rows = [nested[0]] if self.execution_mode == "single" else nested[0]
            normalized = []
            for row in rows:
                if len(row) != len(JOINT_ORDER):
                    raise ValueError("wrong action dimension")
                values = tuple(float(item) for item in row)
                if any(not math.isfinite(item) for item in values):
                    raise ValueError("non-finite action")
                normalized.append(values)
            return normalized
        except (TypeError, ValueError, IndexError, OverflowError) as exc:
            self._fail("malformed_action", f"{stage} contains invalid joint values: {exc}")
            raise self._failure from exc

    @staticmethod
    def _shape(value: Any) -> tuple[int, ...]:
        shape = getattr(value, "shape", None)
        if shape is not None:
            try:
                return tuple(int(item) for item in shape)
            except (TypeError, ValueError):
                pass
        current = value
        result = []
        while isinstance(current, (list, tuple)):
            result.append(len(current))
            current = current[0] if current else []
        return tuple(result)

    @staticmethod
    def _tolist(value: Any) -> Any:
        detached = value.detach() if hasattr(value, "detach") else value
        cpu_value = detached.cpu() if hasattr(detached, "cpu") else detached
        if hasattr(cpu_value, "tolist"):
            return cpu_value.tolist()
        return cpu_value

    def _clear_local_state(self) -> None:
        self._actions.clear()
        self._latest_observation = None
        self._next_action_index = 0
        self._last_smoothed_action = None

    def _smooth_actions(
        self, rows: list[tuple[float, ...]]
    ) -> list[tuple[float, ...]]:
        if self._smoothing_alpha >= 1.0:
            if rows:
                self._last_smoothed_action = rows[-1]
            return rows
        smoothed = []
        previous = self._last_smoothed_action
        alpha = self._smoothing_alpha
        for row in rows:
            current = row if previous is None else tuple(
                alpha * value + (1.0 - alpha) * prior
                for value, prior in zip(row, previous, strict=True)
            )
            smoothed.append(current)
            previous = current
        self._last_smoothed_action = previous
        return smoothed

    def _reset_components(self) -> None:
        for component in (self.policy, self.preprocessor, self.postprocessor):
            reset = getattr(component, "reset", None)
            if callable(reset):
                reset()

    def _fail(self, reason: str, message: str) -> None:
        failure = PolicyInferenceError(reason, message)
        with self._state_lock:
            self._failure = failure
            self._active = False
            self._generation += 1
            self._clear_local_state()
            self._state_changed.notify_all()
        try:
            with self._policy_lock:
                self._reset_components()
        except Exception:
            pass

    def _wait_for_inferences_locked(self) -> None:
        while self._inflight_inferences:
            self._state_changed.wait()

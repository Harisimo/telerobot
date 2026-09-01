import math
import threading
import unittest

from launcher.policy_inference import (
    JOINT_ORDER,
    MonotonicDeadlineSchedule,
    PolicyActionEngine,
    PolicyInferenceError,
)
from launcher.training_configuration import POLICY_REGISTRY


class FakeClock:
    def __init__(self, value=0.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class FakeTensor:
    def __init__(self, values):
        self._values = values
        self.shape = self._shape(values)

    @classmethod
    def _shape(cls, value):
        if not isinstance(value, list):
            return ()
        return (len(value),) + (cls._shape(value[0]) if value else ())

    def detach(self):
        return self

    def cpu(self):
        return self

    def tolist(self):
        return self._values


class FakePolicy:
    def __init__(self, output):
        self.output = output
        self.calls = []
        self.reset_count = 0

    def reset(self):
        self.reset_count += 1

    def select_action(self, observation):
        self.calls.append(("single", observation))
        return self.output

    def predict_action_chunk(self, observation):
        self.calls.append(("chunk", observation))
        return self.output


class BlockingPolicy(FakePolicy):
    def __init__(self, output):
        super().__init__(output)
        self.block_next = False
        self.started = threading.Event()
        self.release = threading.Event()
        self._active_calls = 0
        self.max_active_calls = 0
        self._count_lock = threading.Lock()

    def select_action(self, observation):
        with self._count_lock:
            self._active_calls += 1
            self.max_active_calls = max(self.max_active_calls, self._active_calls)
        try:
            self.calls.append(("single", observation))
            if self.block_next:
                self.block_next = False
                self.started.set()
                self.release.wait()
            return self.output
        finally:
            with self._count_lock:
                self._active_calls -= 1


class FakeProcessor:
    def __init__(self):
        self.reset_count = 0

    def __call__(self, value):
        return value

    def reset(self):
        self.reset_count += 1


def action_rows(count, start=0.0):
    return [
        [
            [start + row + column for column in range(len(JOINT_ORDER))]
            for row in range(count)
        ]
    ]


def make_engine(*, mode="single", output=None, clock=None, capacity=8, preload=1, max_age=0.25, builder=None, smoothing="off"):
    clock = clock or FakeClock()
    if output is None:
        output = FakeTensor(
            [[[float(index) for index in range(6)]]]
            if mode == "chunk" else [[float(index) for index in range(6)]]
        )
    policy = FakePolicy(output)
    preprocessor = FakeProcessor()
    postprocessor = FakeProcessor()
    engine = PolicyActionEngine(
        policy=policy,
        preprocessor=preprocessor,
        postprocessor=postprocessor,
        observation_builder=builder or (lambda observation: observation),
        execution_mode=mode,
        queue_capacity=capacity,
        preload_target=preload,
        max_observation_age=max_age,
        action_smoothing=smoothing,
        clock=clock,
    )
    return engine, policy, preprocessor, postprocessor, clock


class PolicyActionSmoothingTests(unittest.TestCase):
    def test_default_is_unchanged_and_light_smoothing_is_stateful_and_resettable(self):
        engine, policy, *_ = make_engine(
            output=FakeTensor([[10.0] * 6]), smoothing="light"
        )
        engine.start()
        engine.submit_observation({"frame": 1})
        self.assertTrue(engine.infer_latest())
        self.assertEqual(engine.pop_action().values, (10.0,) * 6)
        policy.output = FakeTensor([[0.0] * 6])
        engine.submit_observation({"frame": 2})
        self.assertTrue(engine.infer_latest())
        self.assertEqual(engine.pop_action().values, (2.5,) * 6)
        engine.stop()
        engine.start()
        engine.submit_observation({"frame": 3})
        self.assertTrue(engine.infer_latest())
        self.assertEqual(engine.pop_action().values, (0.0,) * 6)


def make_blocking_engine(*, builder=None):
    output = FakeTensor([[float(index) for index in range(6)]])
    policy = BlockingPolicy(output)
    preprocessor = FakeProcessor()
    postprocessor = FakeProcessor()
    engine = PolicyActionEngine(
        policy=policy,
        preprocessor=preprocessor,
        postprocessor=postprocessor,
        observation_builder=builder or (lambda observation: observation),
        execution_mode="single",
        queue_capacity=4,
        preload_target=1,
        max_observation_age=10.0,
    )
    return engine, policy


class PolicyInferenceTests(unittest.TestCase):
    def test_single_action_path_is_native_and_reset_clears_state(self):
        engine, policy, pre, post, clock = make_engine()
        engine.start()
        engine.submit_observation({"id": 1})
        self.assertTrue(engine.infer_latest())
        action = engine.pop_action()
        self.assertEqual(action.index, 0)
        self.assertEqual(action.as_dict()[JOINT_ORDER[-1]], 5.0)
        self.assertEqual(policy.calls, [("single", {"id": 1})])
        engine.stop()
        self.assertEqual(engine.queue_depth, 0)
        self.assertFalse(engine.has_observation)
        self.assertEqual(policy.reset_count, 2)
        self.assertEqual(pre.reset_count, 2)
        self.assertEqual(post.reset_count, 2)

    def test_catalog_selects_execution_mode_without_public_shape_change(self):
        specs = {spec.type: spec for spec in POLICY_REGISTRY}
        self.assertEqual(specs["act"].execution_mode, "single")
        self.assertEqual(specs["diffusion"].execution_mode, "single")
        self.assertEqual(specs["smolvla"].execution_mode, "chunk")
        self.assertEqual(specs["pi0"].execution_mode, "chunk")
        self.assertEqual(specs["pi05"].execution_mode, "chunk")
        self.assertEqual(specs["molmoact2"].execution_mode, "chunk")
        self.assertFalse(specs["smolvla"].rollout_supported)
        self.assertFalse(specs["pi0"].rollout_supported)
        self.assertFalse(specs["pi05"].rollout_supported)
        self.assertFalse(specs["molmoact2"].rollout_supported)
        self.assertNotIn("execution_mode", specs["act"].as_dict())

    def test_deadline_schedule_has_no_cumulative_drift_or_burst_catchup(self):
        schedule = MonotonicDeadlineSchedule(1 / 30)
        schedule.start(10.0)
        for index in range(10_000):
            now = 10.0 + index / 30
            slot, deadline, skipped = schedule.consume(now)
            self.assertEqual(slot, index)
            self.assertEqual(skipped, 0)
        self.assertAlmostEqual(schedule.next_deadline, 10.0 + 10_000 / 30, places=9)

        schedule.start(0.0)
        slot, _, skipped = schedule.consume(0.199)
        self.assertEqual((slot, skipped), (0, 5))
        next_slot, next_deadline, skipped = schedule.consume(0.199)
        self.assertEqual(next_slot, 6)
        self.assertAlmostEqual(next_deadline, 0.2)
        self.assertEqual(skipped, 0)

    def test_newest_observation_replaces_old_frame_and_queue_is_bounded(self):
        seen = []
        engine, policy, *_ = make_engine(
            mode="chunk", output=FakeTensor(action_rows(2)), capacity=2, preload=1,
            builder=lambda observation: seen.append(observation) or observation,
        )
        engine.start()
        engine.submit_observation({"id": "old"})
        engine.submit_observation({"id": "new"})
        engine.infer_latest()
        self.assertEqual(seen, [{"id": "new"}])
        self.assertEqual(engine.queue_depth, 2)
        self.assertEqual([engine.pop_action().index, engine.pop_action().index], [0, 1])
        self.assertIsNone(engine.pop_action())
        self.assertEqual(policy.calls[0][0], "chunk")

    def test_chunk_actions_are_consumed_once_and_in_order(self):
        engine, *_ = make_engine(mode="chunk", output=FakeTensor(action_rows(3)), capacity=4)
        engine.start()
        engine.submit_observation({})
        engine.infer_latest()
        actions = [engine.pop_action() for _ in range(3)]
        self.assertEqual([item.index for item in actions], [0, 1, 2])
        self.assertIsNone(engine.pop_action())

    def test_malformed_or_nonfinite_output_fails_before_queueing(self):
        for output in (
            FakeTensor([[0.0] * 5]),
            FakeTensor([[[0.0] * 5]]),
            FakeTensor([[[math.inf] + [0.0] * 5]]),
        ):
            engine, *_ = make_engine(output=output)
            engine.start()
            engine.submit_observation({})
            with self.assertRaises(PolicyInferenceError):
                engine.infer_latest()
            self.assertEqual(engine.queue_depth, 0)
            self.assertFalse(engine.active)

    def test_malformed_chunk_invalidates_whole_result(self):
        engine, *_ = make_engine(mode="chunk", output=FakeTensor([[[0.0] * 6, [math.nan] + [0.0] * 5]]))
        engine.start()
        engine.submit_observation({})
        with self.assertRaisesRegex(PolicyInferenceError, "non-finite"):
            engine.infer_latest()
        self.assertEqual(engine.queue_depth, 0)

    def test_stale_observation_fails_closed(self):
        clock = FakeClock()
        engine, *_ = make_engine(clock=clock, max_age=0.1)
        engine.start()
        engine.submit_observation({}, received_at=0.0)
        clock.advance(0.101)
        with self.assertRaisesRegex(PolicyInferenceError, "old"):
            engine.infer_latest()
        self.assertEqual(engine.failure.reason, "stale_observation")

    def test_telemetry_uses_actual_deliveries_and_inference_latency(self):
        clock = FakeClock()
        engine, *_ = make_engine(clock=clock)
        engine.start()
        engine.submit_observation({})
        clock.advance(0.01)
        engine.infer_latest()
        action = engine.pop_action()
        engine.submit_observation({"next": True})
        engine.infer_latest()
        next_action = engine.pop_action()
        engine.record_delivery(action, delivered_at=1.0)
        engine.record_delivery(next_action, delivered_at=1.0 + 1 / 30)
        self.assertAlmostEqual(engine.telemetry.delivered_hz, 30.0)
        self.assertGreaterEqual(engine.telemetry.last_inference_seconds, 0.0)

    def test_underrun_is_explicit_and_never_repeats_prior_action(self):
        engine, *_ = make_engine()
        engine.start()
        engine.submit_observation({})
        engine.infer_latest()
        action = engine.pop_action()
        self.assertIsNotNone(action)
        self.assertIsNone(engine.pop_action())
        engine.record_underrun()
        engine.fail("action_buffer_underrun", "no fresh action")
        self.assertFalse(engine.active)
        self.assertEqual(engine.queue_depth, 0)
        self.assertEqual(engine.telemetry.underrun_count, 1)

    def test_blocked_inference_does_not_block_buffer_pop_or_newest_observation(self):
        seen = []
        engine, policy = make_blocking_engine(
            builder=lambda observation: seen.append(observation) or observation
        )
        engine.start()
        engine.submit_observation({"id": "ready"})
        self.assertTrue(engine.infer_latest())

        policy.block_next = True
        engine.submit_observation({"id": "blocked"})
        worker = threading.Thread(target=engine.infer_latest)
        worker.start()
        self.assertTrue(policy.started.wait(1))
        buffered = engine.pop_action()
        self.assertIsNotNone(buffered)
        self.assertEqual(buffered.index, 0)
        engine.submit_observation({"id": "newest"})
        policy.release.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())

        self.assertTrue(engine.infer_latest())
        self.assertEqual([item["id"] for item in seen], ["ready", "blocked", "newest"])
        self.assertEqual(policy.max_active_calls, 1)

    def test_stop_discards_late_result_and_resets_after_inference_finishes(self):
        engine, policy = make_blocking_engine()
        engine.start()
        policy.block_next = True
        engine.submit_observation({"id": 1})
        inference = threading.Thread(target=engine.infer_latest)
        inference.start()
        self.assertTrue(policy.started.wait(1))

        stopped = threading.Event()

        def stop():
            engine.stop()
            stopped.set()

        stopper = threading.Thread(target=stop)
        stopper.start()
        self.assertFalse(stopped.wait(0.02))
        policy.release.set()
        inference.join(1)
        stopper.join(1)
        self.assertFalse(inference.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertTrue(stopped.is_set())
        self.assertFalse(engine.active)
        self.assertIsNone(engine.pop_action())
        self.assertEqual(policy.reset_count, 2)

    def test_policy_calls_are_serialized_while_observations_arrive(self):
        engine, policy = make_blocking_engine()
        engine.start()
        policy.block_next = True
        engine.submit_observation({"id": 1})
        first = threading.Thread(target=engine.infer_latest)
        first.start()
        self.assertTrue(policy.started.wait(1))
        engine.submit_observation({"id": 2})
        second = threading.Thread(target=engine.infer_latest)
        second.start()
        policy.release.set()
        first.join(1)
        second.join(1)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(policy.max_active_calls, 1)

    def test_external_failure_does_not_deadlock_with_inflight_policy_call(self):
        engine, policy = make_blocking_engine()
        engine.start()
        policy.block_next = True
        engine.submit_observation({"id": 1})
        inference = threading.Thread(target=engine.infer_latest)
        inference.start()
        self.assertTrue(policy.started.wait(1))

        failed = threading.Event()

        def fail():
            engine.fail("observation_failed", "observation socket stopped")
            failed.set()

        failure = threading.Thread(target=fail)
        failure.start()
        policy.release.set()
        inference.join(1)
        failure.join(1)
        self.assertFalse(inference.is_alive())
        self.assertFalse(failure.is_alive())
        self.assertTrue(failed.is_set())
        self.assertEqual(engine.failure.reason, "observation_failed")


if __name__ == "__main__":
    unittest.main()

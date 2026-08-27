import asyncio
import importlib
import sys
from pathlib import Path
import unittest


SCRIPTS = str(Path(__file__).resolve().parents[1] / "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)
rollout = importlib.import_module("run_policy_rollout")


class WarmupEngine:
    def __init__(self, depths):
        self._depths = iter(depths)
        self.failure = None
        self.underruns = 0

    @property
    def queue_depth(self):
        return next(self._depths)

    def record_underrun(self):
        self.underruns += 1

    def fail(self, reason, message):
        from launcher.policy_inference import PolicyInferenceError

        self.failure = PolicyInferenceError(reason, message)


class ObservationEngine:
    def __init__(self):
        self.actions = ["buffered-action"]
        self.observations = []

    def submit_observation(self, observation):
        self.observations.append(observation)

    def pop_action(self):
        return self.actions.pop(0) if self.actions else None

    def fail(self, reason, message):
        raise AssertionError((reason, message))

    def wake(self):
        pass


class BlockingObservationSocket:
    def __init__(self):
        self.requested = asyncio.Event()
        self.release = asyncio.Event()
        self.exited = False
        self.sent = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.exited = True

    async def send(self, _message):
        self.sent += 1

    async def recv(self):
        self.requested.set()
        await self.release.wait()
        return '{"type":"observation","data":{"id":1}}'


class PolicyRolloutTests(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_warmup_timeout_is_separate_from_control_period(self):
        engine = WarmupEngine([0])
        with self.assertRaisesRegex(Exception, "first cadence deadline"):
            await rollout._wait_for_initial_action(engine, 0.0)
        self.assertEqual(engine.underruns, 1)
        self.assertEqual(engine.failure.reason, "action_buffer_underrun")
        self.assertEqual(rollout.POLICY_WARMUP_TIMEOUT_SECONDS, 30.0)

    async def test_warmup_completes_before_schedule_is_started(self):
        engine = WarmupEngine([0, 1])
        await rollout._wait_for_initial_action(engine, 30.0)
        from launcher.policy_inference import MonotonicDeadlineSchedule

        schedule = MonotonicDeadlineSchedule(1 / 30)
        self.assertIsNone(schedule.next_deadline)
        schedule.start(100.0)
        self.assertEqual(schedule.next_deadline, 100.0)

    async def test_observation_socket_cannot_block_buffered_action_delivery(self):
        socket = BlockingObservationSocket()
        engine = ObservationEngine()
        stop_event = asyncio.Event()

        def factory(_uri, **_kwargs):
            return socket

        task = asyncio.create_task(
            rollout._observation_loop(factory, "ws://test", {}, engine, stop_event)
        )
        await asyncio.wait_for(socket.requested.wait(), timeout=1)
        self.assertEqual(engine.pop_action(), "buffered-action")
        self.assertEqual(socket.sent, 1)
        stop_event.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(socket.exited)
        self.assertEqual(engine.observations, [])


if __name__ == "__main__":
    unittest.main()

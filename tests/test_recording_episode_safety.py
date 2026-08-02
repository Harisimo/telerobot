import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from telerobot.cli import (
    LatestUrlCameraReader,
    _NativeMjpegReader,
    _close_episode_before_reset,
    _finalize_request_allowed,
    _move_controller_to_dataset_pose,
    _read_mjpeg_chunk,
    _reset_request_allowed,
    bridge_health_url,
    configure_v4l2_stream,
    format_recording_camera_cadence,
    update_recording_camera_cadence,
)
from telerobot.controller.controller import SingleController
from telerobot.dataset import discard_active_episode
from telerobot.logger import maybe_log_loop_timing


class FakeDataset:
    def __init__(self, events, *, fail_save=False, fail_discard=False):
        self.events = events
        self.fail_save = fail_save
        self.fail_discard = fail_discard
        self.num_episodes = 0
        self.num_frames = 12

    def save_episode(self):
        self.events.append("save")
        if self.fail_save:
            raise RuntimeError("save failed")
        self.num_episodes += 1

    def clear_episode_buffer(self):
        self.events.append("discard")
        if self.fail_discard:
            raise RuntimeError("discard failed")


class LegacyFakeDataset:
    def __init__(self, events):
        self.events = events
        self.num_episodes = 2

    def cancel_episode(self):
        self.events.append("legacy_discard")


class RecordingEpisodeSafetyTests(unittest.TestCase):
    def test_bridge_health_url_preserves_camera_token(self):
        self.assertEqual(
            bridge_health_url("http://127.0.0.1:8766/video.mjpg?token=secret"),
            "http://127.0.0.1:8766/health?token=secret",
        )

    def test_mjpeg_reader_prefers_small_nonblocking_chunks(self):
        response = Mock()
        response.read1.return_value = b"jpeg"

        self.assertEqual(_read_mjpeg_chunk(response), b"jpeg")
        response.read1.assert_called_once_with(8192)
        response.read.assert_not_called()

    @patch("telerobot.cli.subprocess.run")
    def test_wsl_camera_profile_is_selected_before_opencv(self, run):
        run.return_value.returncode = 0

        self.assertTrue(configure_v4l2_stream(2, 640, 480, 30, "MJPG"))

        command = run.call_args.args[0]
        self.assertIn("--device=/dev/video2", command)
        self.assertIn(
            "--set-fmt-video=width=640,height=480,pixelformat=MJPG", command
        )
        self.assertIn("--set-parm=30", command)

    def test_recording_camera_cadence_reports_fresh_and_repeated_samples(self):
        reader = Mock()
        reader.get_frame_id.side_effect = [10, 10, 11, 12]
        reader.get_source_capture_fps.return_value = 24.0
        stats = {}

        for recorded_at in (10.0, 10.0 + 1 / 30, 10.0 + 2 / 30, 10.0 + 3 / 30):
            update_recording_camera_cadence(
                stats, {"right_wrist": reader}, recorded_at=recorded_at
            )

        self.assertEqual(stats["right_wrist"]["fresh"], 3)
        self.assertEqual(stats["right_wrist"]["repeated"], 1)
        self.assertEqual(
            format_recording_camera_cadence(stats, 30),
            "Camera cadence: right_wrist saved 30.0 FPS "
            "(75.0% fresh, 22.5 fresh FPS, 25.0% repeated, source 24.0 FPS)",
        )

    def test_recording_cadence_uses_the_frame_id_actually_sampled(self):
        reader = Mock()
        reader.get_frame_id.return_value = 999
        reader.get_source_capture_fps.return_value = 60.0
        stats = {}

        update_recording_camera_cadence(
            stats,
            {"right_wrist": reader},
            {"right_wrist": 42},
        )

        self.assertEqual(stats["right_wrist"]["last_frame_id"], 42)
        reader.get_frame_id.assert_not_called()

    @patch("telerobot.logger.time.perf_counter", return_value=10.0)
    def test_live_telemetry_labels_saved_and_uncapped_ingress_rates(self, _clock):
        logger = Mock()
        maybe_log_loop_timing(
            logger,
            100,
            9.9,
            None,
            None,
            9.95,
            {"right_wrist": {"reader_fps": 44.5}},
            recording_camera_stats={
                "right_wrist": {
                    "saved_fps": 28.6,
                    "fresh_fps": 25.0,
                    "fresh_pct": 87.4,
                    "source_fps_sum": 29.7,
                    "source_fps_samples": 1,
                }
            },
        )

        message = logger.info.call_args.args[0]
        self.assertIn("saved 28.6fps", message)
        self.assertIn("25.0 fresh fps", message)
        self.assertIn("ingress 44.5fps", message)
        self.assertIn("bridge 29.7fps", message)

    def test_recording_reader_waits_briefly_for_a_fresh_frame(self):
        reader = object.__new__(LatestUrlCameraReader)
        fresh_frame = object()
        reader.read_latest_with_id = Mock(
            side_effect=[(None, 7), (fresh_frame, 8)]
        )

        frame, frame_id = reader.read_fresh_after(7, timeout_s=0.02)

        self.assertIs(frame, fresh_frame)
        self.assertEqual(frame_id, 8)

    def test_native_mjpeg_reader_does_not_copy_a_duplicate_frame(self):
        reader = object.__new__(_NativeMjpegReader)
        reader.lock = threading.Lock()
        reader.latest_frame = np.zeros((2, 2, 3), dtype=np.uint8)
        reader.frame_id = 7

        duplicate, duplicate_id = reader.read_latest_after(7)
        fresh, fresh_id = reader.read_latest_after(6)

        self.assertIsNone(duplicate)
        self.assertEqual(duplicate_id, 7)
        self.assertEqual(fresh_id, 7)
        self.assertIsNot(fresh, reader.latest_frame)
        np.testing.assert_array_equal(fresh, reader.latest_frame)

    def test_url_reader_delegates_fresh_frame_and_rate_to_native_decoder(self):
        reader = object.__new__(LatestUrlCameraReader)
        reader.disabled = False
        reader._reader = Mock()
        reader._reader.read_latest_after.return_value = ("frame", 9)
        reader._reader.get_reader_fps.return_value = 29.7

        self.assertEqual(reader.read_latest_after(8), ("frame", 9))
        self.assertEqual(reader.get_reader_fps(), 29.7)
        reader._reader.read_latest_after.assert_called_once_with(8)

    def test_native_mjpeg_rate_counts_decoded_published_frames(self):
        reader = object.__new__(_NativeMjpegReader)
        reader.lock = threading.Lock()
        reader.latest_frame = None
        reader.frame_id = 0
        reader.reader_fps = 0.0
        reader._fps_window_start = 10.0
        reader._fps_window_count = 0

        reader._publish_decoded_frame("frame", accepted_at=11.0)

        self.assertEqual(reader.frame_id, 1)
        self.assertEqual(reader.get_reader_fps(), 1.0)

    def test_url_reader_does_not_copy_a_duplicate_published_frame(self):
        reader = object.__new__(LatestUrlCameraReader)
        reader.disabled = False
        reader._reader = None
        reader.lock = threading.Lock()
        reader.latest_frame = np.zeros((2, 2, 3), dtype=np.uint8)
        reader.frame_count = 11

        duplicate, duplicate_id = reader.read_latest_after(11)
        fresh, fresh_id = reader.read_latest_after(10)

        self.assertIsNone(duplicate)
        self.assertEqual(duplicate_id, 11)
        self.assertEqual(fresh_id, 11)
        self.assertIsNot(fresh, reader.latest_frame)

    def test_soft_reset_stops_when_one_joint_stalls(self):
        controller = object.__new__(SingleController)
        controller.initial_obs = {"arm.pos": 10.0, "gripper.pos": 0.0}
        controller._build_processors = Mock()
        controller.robot = Mock()
        controller.robot.get_observation.side_effect = [
            {"arm.pos": 0.0, "gripper.pos": 10.0},
            {"arm.pos": 1.0, "gripper.pos": 10.0},
            {"arm.pos": 2.0, "gripper.pos": 10.0},
            {"arm.pos": 3.0, "gripper.pos": 10.0},
        ]

        with patch("telerobot.controller.controller.time.sleep"):
            controller.soft_reset(
                duration_s=0.0,
                steps=10,
                stall_window=3,
            )

        self.assertEqual(controller.robot.send_action.call_count, 3)
        controller._build_processors.assert_called_once_with()

    def test_soft_reset_ignores_sub_degree_joint_deadband(self):
        controller = object.__new__(SingleController)
        controller.initial_obs = {"arm.pos": 10.0, "fine.pos": 0.9}
        controller._build_processors = Mock()
        controller.robot = Mock()
        controller.robot.get_observation.side_effect = [
            {"arm.pos": 0.0, "fine.pos": 0.0},
            *[
                {"arm.pos": float(step), "fine.pos": 0.0}
                for step in range(1, 11)
            ],
        ]

        with patch("telerobot.controller.controller.time.sleep"):
            controller.soft_reset(
                duration_s=0.0,
                steps=10,
                stall_window=3,
            )

        self.assertEqual(controller.robot.send_action.call_count, 10)
        controller._build_processors.assert_called_once_with()

    def test_dataset_pose_move_restores_teleop_reset_target(self):
        class Controller:
            def __init__(self):
                self.initial_obs = {"joint.pos": 1.0}
                self.seen_target = None
                self.soft_reset_kwargs = None
                self.robot = Mock()
                self.robot.get_observation.return_value = {"joint.pos": 1.0}

            def soft_reset(self, **kwargs):
                self.seen_target = dict(self.initial_obs)
                self.soft_reset_kwargs = kwargs

        controller = Controller()
        original = controller.initial_obs

        _move_controller_to_dataset_pose(controller, {"joint.pos": 2.0})

        self.assertEqual(controller.seen_target, {"joint.pos": 2.0})
        self.assertIs(controller.initial_obs, original)
        self.assertEqual(
            controller.soft_reset_kwargs,
            {"duration_s": 5.0, "steps": 2},
        )

    def test_dataset_pose_move_uses_half_degree_steps(self):
        controller = Mock()
        controller.initial_obs = {"joint.pos": 0.0}
        controller.robot.get_observation.return_value = {"joint.pos": 0.0}

        _move_controller_to_dataset_pose(controller, {"joint.pos": 8.615})

        controller.soft_reset.assert_called_once_with(duration_s=5.0, steps=18)

    def test_reset_is_blocked_during_recording(self):
        self.assertFalse(
            _reset_request_allowed(
                recording=True, reset_action_active=False, elapsed_s=100.0
            )
        )
        self.assertTrue(
            _reset_request_allowed(
                recording=False, reset_action_active=False, elapsed_s=100.0
            )
        )

    def test_finalize_is_blocked_during_recording_or_after_finalize(self):
        self.assertFalse(
            _finalize_request_allowed(recording=True, finalized=False)
        )
        self.assertFalse(
            _finalize_request_allowed(recording=False, finalized=True)
        )
        self.assertTrue(
            _finalize_request_allowed(recording=False, finalized=False)
        )

    def test_save_completes_before_reset(self):
        events = []
        dataset = FakeDataset(events)

        _close_episode_before_reset(
            dataset,
            Mock(),
            discard=False,
            reset_callback=lambda: events.append("reset"),
        )

        self.assertEqual(events, ["save", "reset"])
        self.assertEqual(dataset.num_episodes, 1)

    def test_discard_completes_before_reset_without_incrementing_count(self):
        events = []
        dataset = FakeDataset(events)

        _close_episode_before_reset(
            dataset,
            Mock(),
            discard=True,
            reset_callback=lambda: events.append("reset"),
        )

        self.assertEqual(events, ["discard", "reset"])
        self.assertEqual(dataset.num_episodes, 0)

    def test_close_failure_never_starts_reset(self):
        events = []
        dataset = FakeDataset(events, fail_save=True)

        with self.assertRaisesRegex(RuntimeError, "save failed"):
            _close_episode_before_reset(
                dataset,
                Mock(),
                discard=False,
                reset_callback=lambda: events.append("reset"),
            )

        self.assertEqual(events, ["save"])

    def test_reset_failure_does_not_repeat_or_undo_completed_save(self):
        events = []
        dataset = FakeDataset(events)

        def fail_reset():
            events.append("reset")
            raise RuntimeError("reset failed")

        _close_episode_before_reset(
            dataset,
            Mock(),
            discard=False,
            reset_callback=fail_reset,
        )

        self.assertEqual(events, ["save", "reset"])
        self.assertEqual(dataset.num_episodes, 1)

    def test_discard_helper_preserves_saved_episode_count(self):
        events = []
        dataset = FakeDataset(events)
        dataset.num_episodes = 4

        discard_active_episode(dataset, Mock())

        self.assertEqual(events, ["discard"])
        self.assertEqual(dataset.num_episodes, 4)

    def test_discard_helper_supports_legacy_dataset_api(self):
        events = []
        dataset = LegacyFakeDataset(events)

        discard_active_episode(dataset, Mock())

        self.assertEqual(events, ["legacy_discard"])
        self.assertEqual(dataset.num_episodes, 2)


if __name__ == "__main__":
    unittest.main()

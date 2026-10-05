import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from tests.support import TELEROBOT_RUNTIME_MODULES, module_available, skip_unless_modules

if all(module_available(name) for name in TELEROBOT_RUNTIME_MODULES):
    from telerobot.camera_runtime import (
        LatestUrlCameraReader,
        _NativeMjpegReader,
        _initialize_reader_frame_state,
        _read_mjpeg_chunk,
        configure_v4l2_stream,
        format_recording_camera_cadence,
        read_recording_camera_batch,
        update_recording_camera_cadence,
    )
    from telerobot.cli import (
        _close_episode_before_reset,
        _finalize_request_allowed,
        _move_controller_to_dataset_pose,
        _reset_request_allowed,
    )
    from telerobot.controller.controller import SingleController
    from telerobot.dataset import discard_active_episode, end_active_episode
    from telerobot.dataset.dataset import recording_rgb_encoder_config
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


@skip_unless_modules(*TELEROBOT_RUNTIME_MODULES, purpose="TeLeRobot recording safety runtime tests")
class RecordingEpisodeSafetyTests(unittest.TestCase):
    def test_cli_reports_complete_shutdown_only_after_cleanup(self):
        source = (Path(__file__).resolve().parents[1] / "src" / "telerobot" / "cli.py").read_text(encoding="utf-8")
        self.assertIn("TeLeRobot shut down correctly. Recording, cameras, servers, and robot resources are released.", source)
        self.assertIn("if not shutdown_errors:", source)

    def test_saved_episode_display_count_starts_at_one(self):
        events = []
        dataset = FakeDataset(events)
        logger = Mock()

        end_active_episode(dataset, logger)

        self.assertEqual(dataset.num_episodes, 1)
        self.assertIn("Episode 1 saved", logger.info.call_args.args[0])

    def test_recording_uses_portable_software_h264_encoder(self):
        encoder = recording_rgb_encoder_config()

        self.assertEqual(encoder.vcodec, "h264")
        self.assertEqual(encoder.preset, "veryfast")
        self.assertEqual(encoder.extra_options, {"bf": 0})

    def test_mjpeg_reader_prefers_small_nonblocking_chunks(self):
        response = Mock()
        response.read1.return_value = b"jpeg"

        self.assertEqual(_read_mjpeg_chunk(response), b"jpeg")
        response.read1.assert_called_once_with(8192)
        response.read.assert_not_called()

    @patch("telerobot.camera_runtime.subprocess.run")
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
        stats = {}

        for recorded_at in (10.0, 10.0 + 1 / 30, 10.0 + 2 / 30, 10.0 + 3 / 30):
            update_recording_camera_cadence(
                stats, {"right_wrist": reader}, recorded_at=recorded_at
            )

        self.assertEqual(stats["right_wrist"]["fresh"], 3)
        self.assertEqual(stats["right_wrist"]["repeated"], 1)
        self.assertEqual(
            format_recording_camera_cadence(stats),
            "Camera cadence: right_wrist 30.0 FPS sampled, "
            "22.5 FPS visually distinct (content-dependent)",
        )

    def test_recording_cadence_uses_the_frame_id_actually_sampled(self):
        reader = Mock()
        reader.get_frame_id.return_value = 999
        stats = {}

        update_recording_camera_cadence(
            stats,
            {"right_wrist": reader},
            {"right_wrist": 42},
        )

        self.assertEqual(stats["right_wrist"]["last_frame_id"], 42)
        reader.get_frame_id.assert_not_called()

    @patch("telerobot.logger.time.perf_counter", return_value=10.0)
    def test_recording_line_reports_only_distinct_visual_rate(self, _clock):
        logger = Mock()
        maybe_log_loop_timing(
            logger,
            100,
            9.9,
            None,
            None,
            9.95,
            {"right_wrist": {"reader_fps": 44.5}},
            recording=True,
            avg_period_s=1 / 30.0,
        )

        message = logger.info.call_args.args[0]
        # Truthful relabel: the recording visual segment measures
        # pixel-content change, not camera delivery, and is named
        # accordingly.  (The idle ``⏱ Loop`` line that used to carry this
        # segment is gone; the recording line is its durable home.)
        self.assertIn("Cameras: right_wrist 44.5 FPS", message)
        self.assertNotIn("camera source", message)
        self.assertNotIn("camera:", message)
        self.assertNotIn("ingress", message)
        self.assertNotIn("saved", message)
        self.assertNotIn("bridge", message)

    @patch.dict("os.environ", {"TELEROBOT_DEBUG": "1"})
    @patch("telerobot.logger.time.perf_counter", return_value=10.0)
    def test_recording_line_breaks_out_recording_hot_path(self, _clock):
        logger = Mock()
        maybe_log_loop_timing(
            logger,
            100,
            9.9,
            9.92,
            9.93,
            9.98,
            recording=True,
            avg_period_s=1 / 30.0,
            avg_work_s=0.005,
            avg_control_s=0.0012,
            avg_record_s=0.003,
            avg_camera_s=0.0021,
            t_dataset=9.96,
        )

        message = logger.info.call_args.args[0]
        # The recording line keeps the fully attributed hot-path breakout
        # without any debug gating: per-stage segments, not one blended
        # number.  (The legacy idle debug breakdown is gone with the idle
        # ``⏱ Loop`` line.)
        self.assertIn("robot/control 1.2 ms", message)
        self.assertIn("recording 3.0 ms", message)
        self.assertIn("camera/WebXR 2.1 ms", message)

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

    def test_direct_reader_counts_only_distinct_frames_as_alive(self):
        reader = object.__new__(LatestUrlCameraReader)
        _initialize_reader_frame_state(reader)
        reader._last_frame_time = 9.0
        reader._fps_window_start = 10.0
        frame = np.zeros((2, 2, 3), dtype=np.uint8)

        with patch("telerobot.camera_runtime.time.perf_counter", return_value=11.0):
            reader._record_frame(frame)

        self.assertEqual(reader.frame_id, 1)
        self.assertEqual(reader.reader_fps, 1.0)
        self.assertEqual(reader._last_frame_time, 11.0)

        with patch("telerobot.camera_runtime.time.perf_counter", return_value=12.0):
            reader._record_frame(frame.copy())

        self.assertEqual(reader.frame_id, 1)
        self.assertEqual(reader.reader_fps, 1.0)
        self.assertEqual(reader._last_frame_time, 11.0)

    def test_recording_queue_keeps_only_distinct_decoded_images(self):
        reader = object.__new__(_NativeMjpegReader)
        reader.lock = threading.Lock()
        reader.latest_frame = None
        reader.frame_id = 0
        reader.reader_fps = 0.0
        reader._fps_window_start = 10.0
        reader._fps_window_count = 0

        first = np.zeros((2, 2, 3), dtype=np.uint8)
        second = np.ones((2, 2, 3), dtype=np.uint8)
        reader._publish_decoded_frame(first, accepted_at=10.1)
        reader._publish_decoded_frame(first.copy(), accepted_at=10.2)
        reader._publish_decoded_frame(second, accepted_at=10.3)

        frame, frame_id, status = reader.read_recording_frame()
        self.assertEqual(reader.frame_id, 2)
        self.assertEqual(status, "fresh")
        self.assertEqual(frame_id, 1)
        np.testing.assert_array_equal(frame, first)

    def test_recording_queue_keeps_one_frame_of_jitter_and_reports_repeat(self):
        reader = object.__new__(_NativeMjpegReader)
        reader.lock = threading.Lock()
        reader.latest_frame = None
        reader.frame_id = 0
        reader.reader_fps = 0.0
        reader._fps_window_start = 10.0
        reader._fps_window_count = 0

        for value in (1, 2, 3):
            reader._publish_decoded_frame(
                np.full((2, 2, 3), value, dtype=np.uint8),
                accepted_at=10.0 + value / 10,
            )

        frame, frame_id, status = reader.read_recording_frame()
        self.assertEqual((frame_id, status), (2, "fresh"))
        np.testing.assert_array_equal(frame, np.full((2, 2, 3), 2, dtype=np.uint8))
        self.assertEqual(reader.recording_queue_drops, 1)

        next_frame, next_id, next_status = reader.read_recording_frame()
        self.assertEqual((next_id, next_status), (3, "fresh"))
        np.testing.assert_array_equal(
            next_frame, np.full((2, 2, 3), 3, dtype=np.uint8)
        )

        repeated, repeated_id, repeated_status = reader.read_recording_frame()
        self.assertEqual((repeated_id, repeated_status), (3, "repeated"))
        np.testing.assert_array_equal(repeated, next_frame)

        reader.reset_recording_queue()
        seeded, seeded_id, seeded_status = reader.read_recording_frame()
        self.assertEqual((seeded_id, seeded_status), (3, "fresh"))
        np.testing.assert_array_equal(seeded, next_frame)

    def test_recording_batch_preserves_per_camera_source_status(self):
        fresh_reader = Mock()
        fresh_reader.read_recording_frame.return_value = ("frame", 5, "fresh")
        missing_reader = Mock()
        missing_reader.read_recording_frame.return_value = (None, None, "missing")

        frames, frame_ids, statuses = read_recording_camera_batch(
            {"right_wrist": fresh_reader, "overhead": missing_reader}
        )

        self.assertEqual(frames, {"right_wrist": "frame", "overhead": None})
        self.assertEqual(frame_ids, {"right_wrist": 5, "overhead": None})
        self.assertEqual(statuses, {"right_wrist": "fresh", "overhead": "missing"})

    def test_url_reader_does_not_copy_a_duplicate_published_frame(self):
        reader = object.__new__(LatestUrlCameraReader)
        reader.disabled = False
        reader._reader = None
        reader.lock = threading.Lock()
        reader.latest_frame = np.zeros((2, 2, 3), dtype=np.uint8)
        reader.frame_id = 11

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

    def test_thumbstick_stop_uses_save_then_reset_when_enabled(self):
        events = []
        dataset = FakeDataset(events)

        # The thumbstick reset action shares this close-before-reset path.
        _close_episode_before_reset(
            dataset,
            Mock(),
            discard=False,
            reset_callback=lambda: events.append("reset"),
            reset_after_recording=True,
        )

        self.assertEqual(events, ["save", "reset"])

    def test_save_can_skip_automatic_reset_when_disabled(self):
        events = []
        dataset = FakeDataset(events)

        _close_episode_before_reset(
            dataset,
            Mock(),
            discard=False,
            reset_callback=lambda: events.append("reset"),
            reset_after_recording=False,
        )

        self.assertEqual(events, ["save"])

    def test_discard_can_skip_automatic_reset_when_disabled(self):
        events = []
        dataset = FakeDataset(events)

        _close_episode_before_reset(
            dataset,
            Mock(),
            discard=True,
            reset_callback=lambda: events.append("reset"),
            reset_after_recording=False,
        )

        self.assertEqual(events, ["discard"])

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

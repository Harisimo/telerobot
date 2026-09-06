"""SIGINT lifecycle regression tests for ``telerobot.cli.main()``.

Launcher Stop sends SIGINT to the backend process. Historically only the
teleop loop was wrapped in try/except/finally, so a KeyboardInterrupt during
any startup stage (load_robot, server setup, build_controller, robot
connect, ...) escaped main() as a raw traceback and skipped all cleanup.

These tests drive the real ``main()`` with every startup stage mocked: no
hardware, no sockets, no ports. On minimal hosts (e.g. Windows without the
lerobot/aiortc runtime) the CLI's third-party import surface is replaced by
inert stub modules just long enough to import ``telerobot.cli``; the stubs
never carry behavior into the assertions. This mirrors the
``module_available`` gating used by the other CLI suites (which skip there)
but keeps the lifecycle under test runnable everywhere.
"""

import builtins
import importlib
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tests.support import TELEROBOT_RUNTIME_MODULES, module_available

# Exact third-party modules and submodule paths that ``import telerobot.cli``
# evaluates at module level. torch/websockets from TELEROBOT_RUNTIME_MODULES
# are intentionally absent: the import chain does not touch them (websockets
# is a lazy guarded import in websocket_server.py).
_IMPORT_SURFACE = (
    "yaml",
    "cv2",
    "numpy",
    "aiortc",
    "aiohttp",
    "aiohttp_cors",
    "av",
    "lerobot",
    "lerobot.cameras",
    "lerobot.cameras.configs",
    "lerobot.cameras.opencv",
    "lerobot.cameras.opencv.configuration_opencv",
    "lerobot.configs",
    "lerobot.configs.types",
    "lerobot.configs.video",
    "lerobot.constants",
    "lerobot.datasets",
    "lerobot.datasets.image_writer",
    "lerobot.datasets.lerobot_dataset",
    "lerobot.datasets.pipeline_features",
    "lerobot.model",
    "lerobot.model.kinematics",
    "lerobot.processor",
    "lerobot.processor.converters",
    "lerobot.robots",
    "lerobot.robots.bi_so_follower",
    "lerobot.robots.bi_so_follower.bi_so_follower",
    "lerobot.robots.bi_so_follower.config_bi_so_follower",
    "lerobot.robots.robot",
    "lerobot.robots.so_follower",
    "lerobot.robots.so_follower.config_so_follower",
    "lerobot.robots.so_follower.robot_kinematic_processor",
    "lerobot.utils",
    "lerobot.utils.robot_utils",
    "lerobot.utils.rotation",
    "lerobot.utils.visualization_utils",
)

_ROOT_MODULES = tuple(dict.fromkeys(name.split(".")[0] for name in _IMPORT_SURFACE))
assert set(_ROOT_MODULES) <= set(TELEROBOT_RUNTIME_MODULES)

STARTUP_CANCELLED_MESSAGE = (
    "Server startup cancelled. Partially started resources were released."
)

_INSTALLED_STUBS = []
_STUB_CLASS_CACHE = {}
_STUBBED_ROOTS = set()


class _StubAny:
    """Permissive result for arbitrary attribute/call chains on stubs."""

    def __getattr__(self, name):
        return _StubAny()

    def __call__(self, *args, **kwargs):
        return _StubAny()

    def __or__(self, other):
        return self

    def __ror__(self, other):
        return self


class _StubValue:
    """Instance behavior for stub classes: accept any construction/attrs."""

    def __init__(self, *args, **kwargs):
        pass

    def __class_getitem__(cls, item):
        # Support subscripted generics in evaluated annotations, e.g.
        # ``RobotProcessorPipeline[K, V]`` in function signatures.
        return cls

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _StubAny()

    def __call__(self, *args, **kwargs):
        return _StubAny()


class _StubMeta(type):
    """Metaclass: unknown public class attributes become ``_StubAny``.

    Underscore-prefixed lookups raise AttributeError so dataclass/ABC/other
    protocol probes on inherited stub bases behave like a plain class.
    """

    def __getattr__(cls, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return _StubAny()


def _make_stub_class(name):
    return _StubMeta(name, (_StubValue,), {})


class _StubModule(types.ModuleType):
    """Module whose public attributes are freshly minted stub classes."""

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        key = f"{self.__name__}.{name}"
        stub = _STUB_CLASS_CACHE.get(key)
        if stub is None:
            stub = _make_stub_class(name)
            _STUB_CLASS_CACHE[key] = stub
        return stub


def _install_stub(name):
    module = _StubModule(name)
    # Empty __path__ keeps dotted child imports from hitting finders; all
    # needed children are pre-registered explicitly below.
    module.__path__ = []
    sys.modules[name] = module
    _INSTALLED_STUBS.append(name)
    _STUBBED_ROOTS.add(name.split(".")[0])


def _stub_if_missing(name):
    root = name.split(".")[0]
    if root in _STUBBED_ROOTS and name != root:
        # The root package is already stubbed on this host; register the
        # child stub unconditionally (module_available cannot see through
        # a stub root's missing __spec__).
        if name not in sys.modules:
            _install_stub(name)
        return
    if name in sys.modules:
        return
    if not module_available(name):
        _install_stub(name)


class FakeCameraServer:
    """Stand-in for the WebXR server returned by setup_webxr_server."""

    def __init__(self):
        self.inference_only = False
        self.stop_calls = 0

    def stop(self):
        self.stop_calls += 1


class FakeTeleopDevice:
    """Stand-in for the WebSocket teleop device (records lifecycle calls)."""

    def __init__(self, observation=None, get_observation_raises=None):
        self.is_connected = True
        self.last_runtime_settings = None
        self._observation = observation
        self._get_observation_raises = get_observation_raises
        self.get_fresh_observation_calls = 0
        self.disconnect_calls = 0
        self.clear_controller_input_calls = 0
        self.set_dataset_state_calls = 0
        self.configured_reset = False
        self.configured_dataset_pose = False

    def configure_reset(self, reset_callback, initial_pose_getter):
        self.configured_reset = True

    def configure_dataset_pose(self, move_fn):
        self.configured_dataset_pose = True

    def set_dataset_state(self, **kwargs):
        self.set_dataset_state_calls += 1

    def clear_controller_input(self):
        self.clear_controller_input_calls += 1

    def is_policy_active(self):
        return False

    def consume_input_loss_transition(self):
        return False

    def get_fresh_observation(self):
        self.get_fresh_observation_calls += 1
        if self._get_observation_raises is not None:
            raise self._get_observation_raises
        return self._observation

    async def disconnect(self):
        self.disconnect_calls += 1


class FakeRobot:
    """Stand-in for the LeRobot duo robot object."""

    def __init__(self, connect_raises=None, sets_connected=True):
        self.cameras = {}
        self.is_connected = False
        self._connect_raises = connect_raises
        self._sets_connected = sets_connected
        self.connect_calls = 0
        self.disconnect_calls = 0

    def connect(self):
        self.connect_calls += 1
        if self._connect_raises is not None:
            raise self._connect_raises
        if self._sets_connected:
            self.is_connected = True

    def disconnect(self):
        self.disconnect_calls += 1
        self.is_connected = False


class FakeController:
    """Stand-in for the teleop controller built by build_controller."""

    def __init__(self, process_raises=None):
        self.process_raises = process_raises
        self.initial_obs = {}
        self.capture_initial_observations_calls = 0
        self.process_vr_observation_calls = 0
        self.release_teleop_input_calls = 0

    def capture_initial_observations(self):
        self.capture_initial_observations_calls += 1

    def update_runtime_settings(self, **kwargs):
        return False

    def process_vr_observation(self, vr_obs):
        self.process_vr_observation_calls += 1
        if self.process_raises is not None:
            raise self.process_raises
        return None

    def release_teleop_input(self):
        self.release_teleop_input_calls += 1

    def soft_reset(self, **kwargs):
        pass


class FakeStreamingEncoder:
    def __init__(self):
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


# One realistic bridge health snapshot (poller-cached, measurement ready).
_BRIDGE_HEALTH_READY = {
    "capture_measurement_ready": True,
    "delivered_fps": 29.9,
    "width": 640,
    "height": 480,
    "fps_target": 30,
    "actual_width": 640,
    "actual_height": 480,
    "actual_fps": 30.0,
    "actual_fourcc": "MJPG",
    "backend": "MSMF",
    "capture_fps": 29.9,
}
_BRIDGE_HEALTH_GATE_CLOSED = {
    "capture_measurement_ready": False,
    "delivered_fps": 0.0,
    "width": 640,
    "height": 480,
    "fps_target": 30,
}
# Same ready snapshot, but the driver only delivers ~half fresh content.
_BRIDGE_HEALTH_THROTTLED = {
    **_BRIDGE_HEALTH_READY,
    "delivered_fps": 30.1,
    "capture_fps": 16.7,
}
# Fresh rates straddling the absolute 20-FPS warning threshold (negotiated 30).
_BRIDGE_HEALTH_FRESH_19_9 = {
    **_BRIDGE_HEALTH_READY,
    "delivered_fps": 30.0,
    "capture_fps": 19.9,
}
_BRIDGE_HEALTH_FRESH_20_1 = {
    **_BRIDGE_HEALTH_READY,
    "delivered_fps": 30.0,
    "capture_fps": 20.1,
}
# A camera that legitimately negotiates a low rate: 14.9 fresh FPS is under
# the absolute threshold but proportionate to the 15 FPS negotiation, so the
# relative guard must keep the warning silent.
_BRIDGE_HEALTH_LOW_NEGOTIATED = {
    **_BRIDGE_HEALTH_READY,
    "fps_target": 15,
    "actual_fps": 15.0,
    "delivered_fps": 15.0,
    "capture_fps": 14.9,
}
# Absolute fresh-rate collapse with an otherwise-ready gate.
_BRIDGE_HEALTH_FRESH_ZERO = {
    **_BRIDGE_HEALTH_READY,
    "delivered_fps": 30.0,
    "capture_fps": 0.0,
}
# Gate-passing snapshots with unusable fresh-rate telemetry.
_BRIDGE_HEALTH_FRESH_MISSING = {
    key: value
    for key, value in _BRIDGE_HEALTH_READY.items()
    if key != "capture_fps"
}
_BRIDGE_HEALTH_FRESH_NONE = {**_BRIDGE_HEALTH_READY, "capture_fps": None}
_BRIDGE_HEALTH_FRESH_NEGATIVE = {**_BRIDGE_HEALTH_READY, "capture_fps": -1.0}
# Gate-passing snapshot whose delivered rate is a non-numeric string.
_BRIDGE_HEALTH_DELIVERED_NON_NUMERIC = {
    **_BRIDGE_HEALTH_READY,
    "delivered_fps": "oops",
}


class FakeBridgeUrlCameraReader:
    """URL reader whose only telemetry surface is the cached bridge health."""

    def __init__(self, health):
        self.running = True
        self._health = health
        self.release_calls = 0

    def get_bridge_health(self):
        return dict(self._health) if isinstance(self._health, dict) else None

    def read_latest_after(self, previous_frame_id):
        return None, previous_frame_id

    def get_reader_fps(self):
        return 0.0

    def get_frame_id(self):
        return 0

    def reset_recording_queue(self):
        pass

    def release(self):
        self.release_calls += 1


class FakeHealthlessCameraReader:
    """Reader exposing the plain camera API but no bridge telemetry methods."""

    def __init__(self):
        self.running = True
        self.release_calls = 0

    def read_latest_after(self, previous_frame_id):
        return None, previous_frame_id

    def get_reader_fps(self):
        return 0.0

    def get_frame_id(self):
        return 0

    def reset_recording_queue(self):
        pass

    def release(self):
        self.release_calls += 1


class BridgeDiagnosticTeleop(FakeTeleopDevice):
    """Teleop device that exits the loop after a fixed number of frames."""

    def __init__(self, exit_after=3):
        super().__init__(observation={"action": "none"})
        self._exit_after = exit_after

    def get_fresh_observation(self):
        self.get_fresh_observation_calls += 1
        if self.get_fresh_observation_calls > self._exit_after:
            raise KeyboardInterrupt()
        return self._observation


def make_url_camera_robot():
    robot = FakeRobot()
    robot.cameras = {
        "right_wrist": types.SimpleNamespace(
            source="http://127.0.0.1:8766/video.mjpg?token=fake-token"
        )
    }
    return robot


class FakeDataset:
    """Dataset shaped so the real finalize_dataset() path stays inert."""

    def __init__(self):
        self.finalize_calls = 0
        self.num_episodes = 0
        self._streaming_encoder = FakeStreamingEncoder()

    def finalize(self):
        self.finalize_calls += 1


def make_cfg():
    return types.SimpleNamespace(
        fps=30,
        use_rerun=False,
        cameras={},
        teleop=types.SimpleNamespace(
            workspace_scale="1:1 (Normal)",
            gripper_trigger_mode="Press Trigger to Open",
            motion_smoothing="Balanced",
            gripper_speed_mode="Normal",
        ),
        dataset=types.SimpleNamespace(
            repo_id="fake/repo",
            single_task="fake task",
            root=None,
            push_to_hub=False,
            reset_after_recording=False,
        ),
    )


class CliStartupCancellationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for name in _IMPORT_SURFACE:
            _stub_if_missing(name)
        cls.cli = importlib.import_module("telerobot.cli")

    def test_windows_native_gate_rejects_direct_sources_before_reader_creation(self):
        direct = {
            "right_wrist": types.SimpleNamespace(source="/dev/video2"),
            "overhead": types.SimpleNamespace(
                source="http://127.0.0.1:8767/video.mjpg?token=fake"
            ),
        }
        with mock.patch.dict(os.environ, {"TELEROBOT_WINDOWS_NATIVE": "1"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "direct WSL camera sources"):
                self.cli.validate_windows_native_camera_sources(direct)

    def test_active_checkout_provenance_rejects_imported_module_outside_root(self):
        with mock.patch.dict(
            os.environ,
            {"TELEROBOT_ACTIVE_WSL_ROOT": str(PROJECT_ROOT)},
            clear=True,
        ):
            self.cli.verify_active_checkout_provenance(PROJECT_ROOT / "config.yaml")
        with tempfile.TemporaryDirectory() as other:
            with mock.patch.dict(
                os.environ,
                {"TELEROBOT_ACTIVE_WSL_ROOT": other},
                clear=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "outside the active checkout"):
                    self.cli.verify_active_checkout_provenance(PROJECT_ROOT / "config.yaml")

    def test_windows_native_recording_selects_both_bridge_readers(self):
        readers = {"right_wrist": object(), "overhead": object()}
        selected = self.cli.recording_readers_for_cameras(
            readers, {"right_wrist": object(), "overhead": object()}, {}
        )
        self.assertEqual(set(selected), {"right_wrist", "overhead"})
        self.assertIs(selected["right_wrist"], readers["right_wrist"])
        self.assertIs(selected["overhead"], readers["overhead"])

    def test_runtime_settings_baseline_does_not_reapply_existing_file(self):
        path = Path(tempfile.gettempdir()) / "telerobot-cli-runtime-baseline.yaml"
        path.write_text('workspace_scale: "2:1 (Delicate)"\n', encoding="utf-8")
        try:
            self.assertEqual(self.cli.runtime_settings_file_mtime(path), path.stat().st_mtime)
        finally:
            path.unlink(missing_ok=True)

    # -- harness ------------------------------------------------------------

    def _run_main(
        self,
        *,
        argv,
        robot,
        camera,
        teleop,
        build_controller=None,
        dataset=None,
        extra_env=None,
    ):
        """Call the real main() with every startup stage mocked."""
        cli = self.cli
        log = mock.Mock()
        runtime_settings_path = (
            Path(tempfile.gettempdir()) / "telerobot-cli-test-missing.yaml"
        )
        runtime_settings_path.unlink(missing_ok=True)

        if build_controller is None:
            build_controller = mock.Mock(side_effect=RuntimeError("unexpected"))

        patches = {
            "get_logger": mock.Mock(return_value=mock.Mock()),
            "log_message": log,
            "load_robot": mock.Mock(return_value=(robot, make_cfg())),
            "setup_webxr_server": mock.Mock(return_value=camera),
            "setup_websocket_server": mock.Mock(return_value=teleop),
            "build_controller": build_controller,
            "setup_dataset": mock.Mock(return_value=dataset),
            "precise_sleep": mock.Mock(),
            "init_rerun": mock.Mock(),
            "RUNTIME_SETTINGS_PATH": runtime_settings_path,
        }
        original_input = builtins.input
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.dict(os.environ, extra_env or {}, clear=True),
            mock.patch.multiple(cli, **patches),
        ):
            result = cli.main()
        self.assertIs(builtins.input, original_input)
        messages = [call.args[1] for call in log.call_args_list]
        return result, messages

    # -- cases ----------------------------------------------------------------

    def test_keyboard_interrupt_during_build_controller_cancels_startup(self):
        """Case 1: SIGINT while build_controller runs must clean up and exit 0."""
        robot = FakeRobot()
        camera = FakeCameraServer()
        teleop = FakeTeleopDevice()
        build = mock.Mock(side_effect=KeyboardInterrupt())

        result, messages = self._run_main(
            argv=["telerobot", "--dummy"],
            robot=robot,
            camera=camera,
            teleop=teleop,
            build_controller=build,
        )

        # main() returned normally: no traceback, exit code 0 upstream.
        self.assertIsNone(result)
        # Exactly one concise cancellation line, never the loop-stop line.
        self.assertEqual(messages.count(STARTUP_CANCELLED_MESSAGE), 1)
        self.assertNotIn("\nStopping teleop...", messages)
        self.assertTrue(
            any("shut down correctly" in m for m in messages),
            f"expected the clean-shutdown success line, got {messages!r}",
        )
        self.assertFalse(any("Failed to" in m for m in messages))
        # Created resources were released...
        self.assertEqual(camera.stop_calls, 1)
        self.assertEqual(teleop.disconnect_calls, 1)
        self.assertEqual(teleop.clear_controller_input_calls, 1)
        # ...and never-created ones were not touched.
        self.assertEqual(robot.connect_calls, 0)
        self.assertEqual(robot.disconnect_calls, 0)

    def test_keyboard_interrupt_during_robot_connect_keeps_partial_cleanup(self):
        """Case 2: SIGINT inside duo_robot.connect() releases earlier resources.

        Also pins requirement 6: the connect-finally must not replace the
        in-flight KeyboardInterrupt with ``ValueError("Robot or teleop is
        not connected!")``.
        """
        robot = FakeRobot(connect_raises=KeyboardInterrupt())
        camera = FakeCameraServer()
        teleop = FakeTeleopDevice()
        dataset = FakeDataset()
        controller = FakeController()
        build = mock.Mock(return_value=controller)

        result, messages = self._run_main(
            argv=["telerobot"],  # real-arm mode: the connect stage runs
            robot=robot,
            camera=camera,
            teleop=teleop,
            build_controller=build,
            dataset=dataset,
        )

        self.assertIsNone(result)  # no ValueError escaped main()
        self.assertEqual(messages.count(STARTUP_CANCELLED_MESSAGE), 1)
        self.assertNotIn("\nStopping teleop...", messages)
        self.assertFalse(any("Failed to" in m for m in messages))
        self.assertTrue(any("shut down correctly" in m for m in messages))
        # The connect attempt happened but never completed: no disconnect.
        self.assertEqual(robot.connect_calls, 1)
        self.assertEqual(robot.is_connected, False)
        self.assertEqual(robot.disconnect_calls, 0)
        # Earlier stages are released in the normal cleanup order.
        self.assertEqual(teleop.clear_controller_input_calls, 1)
        self.assertEqual(dataset.finalize_calls, 1)
        self.assertEqual(dataset._streaming_encoder.close_calls, 1)
        self.assertEqual(teleop.disconnect_calls, 1)
        self.assertEqual(camera.stop_calls, 1)
        # Controller was built but the teleop loop never started.
        self.assertEqual(controller.release_teleop_input_calls, 0)

    def test_runtime_error_during_startup_propagates_after_cleanup(self):
        """Case 3: genuine startup failures still surface with nonzero exit."""
        robot = FakeRobot()
        camera = FakeCameraServer()
        teleop = FakeTeleopDevice()
        build = mock.Mock(side_effect=RuntimeError("placo exploded"))

        with self.assertRaisesRegex(RuntimeError, "placo exploded"):
            self._run_main(
                argv=["telerobot", "--dummy"],
                robot=robot,
                camera=camera,
                teleop=teleop,
                build_controller=build,
            )

        # Cleanup ran, but this was not a cancellation: no cancel line.
        self.assertEqual(camera.stop_calls, 1)
        self.assertEqual(teleop.disconnect_calls, 1)
        self.assertEqual(teleop.clear_controller_input_calls, 1)
        self.assertEqual(robot.disconnect_calls, 0)

    def test_partial_motor_bus_connection_does_not_attempt_disconnect(self):
        """A failed handshake may leave LeRobot's internal connected flag true."""
        robot = FakeRobot(connect_raises=RuntimeError("motor handshake failed"))
        robot.is_connected = True
        camera = FakeCameraServer()
        teleop = FakeTeleopDevice()

        with self.assertRaisesRegex(RuntimeError, "motor handshake failed"):
            self._run_main(
                argv=["telerobot"],
                robot=robot,
                camera=camera,
                teleop=teleop,
                build_controller=mock.Mock(return_value=FakeController()),
            )

        self.assertEqual(robot.connect_calls, 1)
        self.assertEqual(robot.disconnect_calls, 0)

    def test_cancellation_message_absent_for_runtime_error(self):
        """Case 3 message half: the cancellation line is KeyboardInterrupt-only."""
        robot = FakeRobot()
        camera = FakeCameraServer()
        teleop = FakeTeleopDevice()

        class CaptureLog:
            def __init__(self):
                self.seen = []

            def __call__(self, logger, message):
                self.seen.append(message)

        captured = CaptureLog()
        cli = self.cli
        runtime_settings_path = (
            Path(tempfile.gettempdir()) / "telerobot-cli-test-missing.yaml"
        )
        runtime_settings_path.unlink(missing_ok=True)
        with (
            mock.patch.object(sys, "argv", ["telerobot", "--dummy"]),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.multiple(
                cli,
                get_logger=mock.Mock(return_value=mock.Mock()),
                log_message=captured,
                load_robot=mock.Mock(return_value=(robot, make_cfg())),
                setup_webxr_server=mock.Mock(return_value=camera),
                setup_websocket_server=mock.Mock(return_value=teleop),
                build_controller=mock.Mock(side_effect=RuntimeError("boom")),
                setup_dataset=mock.Mock(),
                precise_sleep=mock.Mock(),
                init_rerun=mock.Mock(),
                RUNTIME_SETTINGS_PATH=runtime_settings_path,
            ),
        ):
            with self.assertRaises(RuntimeError):
                cli.main()

        self.assertNotIn(STARTUP_CANCELLED_MESSAGE, captured.seen)
        self.assertNotIn("\nStopping teleop...", captured.seen)

    def test_startup_then_retry_full_run_in_same_process(self):
        """Case 4: a cancelled startup never blocks a later full run."""
        # Run A: startup cancellation (same as case 1) with its own fakes.
        robot_a = FakeRobot()
        camera_a = FakeCameraServer()
        teleop_a = FakeTeleopDevice()
        result_a, messages_a = self._run_main(
            argv=["telerobot", "--dummy"],
            robot=robot_a,
            camera=camera_a,
            teleop=teleop_a,
            build_controller=mock.Mock(side_effect=KeyboardInterrupt()),
        )
        self.assertIsNone(result_a)
        self.assertEqual(messages_a.count(STARTUP_CANCELLED_MESSAGE), 1)

        # Run B: same process/module, build_controller now succeeds; the loop
        # starts and exits via KeyboardInterrupt on the first teleop frame
        # (process_vr_observation in real-arm mode).
        robot_b = FakeRobot()
        camera_b = FakeCameraServer()
        teleop_b = FakeTeleopDevice(observation={"action": "none"})
        controller_b = FakeController(process_raises=KeyboardInterrupt())
        dataset_b = FakeDataset()
        result_b, messages_b = self._run_main(
            argv=["telerobot"],
            robot=robot_b,
            camera=camera_b,
            teleop=teleop_b,
            build_controller=mock.Mock(return_value=controller_b),
            dataset=dataset_b,
        )

        self.assertIsNone(result_b)
        self.assertNotIn(STARTUP_CANCELLED_MESSAGE, messages_b)
        self.assertIn("\nStopping teleop...", messages_b)
        self.assertTrue(
            any(m.startswith("Starting teleop loop.") for m in messages_b)
        )
        # The running-stop path disconnects the connected robot too.
        self.assertEqual(robot_b.connect_calls, 1)
        self.assertEqual(robot_b.disconnect_calls, 1)
        self.assertEqual(controller_b.process_vr_observation_calls, 1)
        self.assertEqual(controller_b.release_teleop_input_calls, 1)
        self.assertEqual(teleop_b.clear_controller_input_calls, 1)
        self.assertEqual(teleop_b.disconnect_calls, 1)
        self.assertEqual(camera_b.stop_calls, 1)
        self.assertEqual(dataset_b.finalize_calls, 1)
        self.assertFalse(any("Failed to" in m for m in messages_b))
        self.assertTrue(any("shut down correctly" in m for m in messages_b))

        # The cancelled run A's fakes stayed untouched by run B (no shared
        # module state leaked between the two main() invocations).
        self.assertEqual(camera_a.stop_calls, 1)
        self.assertEqual(teleop_a.disconnect_calls, 1)
        self.assertEqual(teleop_a.clear_controller_input_calls, 1)
        self.assertEqual(robot_a.disconnect_calls, 0)

    def test_loop_started_stop_path_keeps_stopping_teleop_message(self):
        """Case 5: KeyboardInterrupt after the loop started uses the old line."""
        robot = FakeRobot()
        camera = FakeCameraServer()
        teleop = FakeTeleopDevice(get_observation_raises=KeyboardInterrupt())
        controller = FakeController()

        result, messages = self._run_main(
            argv=["telerobot", "--dummy"],
            robot=robot,
            camera=camera,
            teleop=teleop,
            build_controller=mock.Mock(return_value=controller),
        )

        self.assertIsNone(result)
        self.assertIn("\nStopping teleop...", messages)
        self.assertNotIn(STARTUP_CANCELLED_MESSAGE, messages)
        self.assertEqual(camera.stop_calls, 1)
        self.assertEqual(teleop.disconnect_calls, 1)
        # Dummy mode never connects the robot, so it must not be disconnected.
        self.assertEqual(robot.disconnect_calls, 0)
        # Input was never activated, so no controller release was attempted.
        self.assertEqual(controller.release_teleop_input_calls, 0)

    def test_not_connected_still_raises_valueerror_without_inflight_exception(self):
        """Guard check: the connect-finally still raises on genuine failures.

        When nothing is propagating, a not-connected robot must still be a
        ValueError (requirement 7: genuine startup errors propagate).
        """
        robot = FakeRobot(sets_connected=False)  # connect "succeeds" but stays disconnected
        camera = FakeCameraServer()
        teleop = FakeTeleopDevice()
        teleop.is_connected = False  # teleop not connected -> genuine failure

        with self.assertRaisesRegex(ValueError, "Robot or teleop is not connected!"):
            self._run_main(
                argv=["telerobot"],
                robot=robot,
                camera=camera,
                teleop=teleop,
                build_controller=mock.Mock(return_value=FakeController()),
            )

        # Cleanup still ran for the genuine ValueError failure path.
        self.assertEqual(camera.stop_calls, 1)
        self.assertEqual(teleop.disconnect_calls, 1)

    # -- one-shot startup camera diagnostic ---------------------------------

    def _run_main_with_url_camera(self, reader, extra_env=None):
        """Drive main() with one URL camera served by the given fake reader."""
        cli = self.cli
        robot = make_url_camera_robot()
        camera = FakeCameraServer()
        teleop = BridgeDiagnosticTeleop(exit_after=2)
        reader_factory = mock.Mock(return_value=reader)
        with mock.patch.object(
            cli, "LatestUrlCameraReader", reader_factory
        ):
            result, messages = self._run_main(
                argv=["telerobot", "--dummy"],
                robot=robot,
                camera=camera,
                teleop=teleop,
                build_controller=mock.Mock(return_value=FakeController()),
                extra_env=extra_env,
            )
        self.assertIsNone(result)
        return messages, reader

    def _run_main_with_two_url_cameras(self, first_reader, second_reader, extra_env=None):
        """Drive main() with two independently measured URL cameras."""
        cli = self.cli
        robot = make_url_camera_robot()
        robot.cameras["overhead"] = types.SimpleNamespace(
            source="http://127.0.0.1:8767/video.mjpg?token=fake-token"
        )
        camera = FakeCameraServer()
        teleop = BridgeDiagnosticTeleop(exit_after=2)
        reader_factory = mock.Mock(side_effect=[first_reader, second_reader])
        with mock.patch.object(cli, "LatestUrlCameraReader", reader_factory):
            result, messages = self._run_main(
                argv=["telerobot", "--dummy"],
                robot=robot,
                camera=camera,
                teleop=teleop,
                build_controller=mock.Mock(return_value=FakeController()),
                extra_env=extra_env,
            )
        self.assertIsNone(result)
        return messages

    def test_ready_bridge_health_logs_one_startup_diagnostic_per_run(self):
        """The 📷 line appears exactly once even though the loop iterates."""
        reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_READY)
        messages, used = self._run_main_with_url_camera(reader)

        # Two completed iterations plus the exit iteration ran the
        # diagnostic check; only the first may log.
        concise = [m for m in messages if m.startswith("📷 Cameras ready: ")]
        self.assertEqual(concise, ["📷 Cameras ready: right_wrist"])
        # Normal mode stays concise: the full per-camera diagnostic is
        # debug-only.
        self.assertFalse(any(m.startswith("📷 Cameras: ") for m in messages))
        # A healthy fresh/negotiated ratio must not raise the throttle warning.
        self.assertFalse(any(m.startswith("⚠️ Low camera FPS:") for m in messages))
        # The loop still reached the normal running-stop path and released
        # the shared reader during cleanup.
        self.assertIn("\nStopping teleop...", messages)
        self.assertEqual(used.release_calls, 1)

    def test_ready_bridge_health_debug_logs_concise_and_verbose(self):
        """Debug mode keeps the concise line and adds the full diagnostic."""
        reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_READY)
        messages, used = self._run_main_with_url_camera(
            reader, extra_env={"TELEROBOT_DEBUG": "1"}
        )

        concise = [m for m in messages if m.startswith("📷 Cameras ready: ")]
        self.assertEqual(concise, ["📷 Cameras ready: right_wrist"])
        diagnostics = [m for m in messages if m.startswith("📷 Cameras: ")]
        self.assertEqual(
            diagnostics,
            [
                "📷 Cameras: right_wrist: requested 640x480@30, "
                "negotiated 640x480@30.0 MJPG (backend MSMF), delivered "
                "29.9 FPS, fresh 29.9 FPS"
            ],
        )
        self.assertFalse(any(m.startswith("⚠️ Low camera FPS:") for m in messages))
        self.assertIn("\nStopping teleop...", messages)
        self.assertEqual(used.release_calls, 1)

    def test_throttled_bridge_health_logs_startup_warning_once(self):
        """Low fresh FPS triggers exactly one concise warning."""
        reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_THROTTLED)
        messages, _used = self._run_main_with_url_camera(reader)

        concise = [m for m in messages if m.startswith("📷 Cameras ready: ")]
        self.assertEqual(concise, ["📷 Cameras ready: right_wrist"])
        self.assertFalse(any(m.startswith("📷 Cameras: ") for m in messages))
        warnings = [m for m in messages if m.startswith("⚠️ Low camera FPS:")]
        self.assertEqual(
            warnings,
            [
                "⚠️ Low camera FPS: right_wrist 16.7/30."
            ],
        )
        self.assertNotIn("Auto-exposure", warnings[0])
        self.assertNotIn("streams with duplicates", warnings[0])
        self.assertNotIn("different USB port", warnings[0])

    def test_throttled_bridge_health_debug_logs_verbose_diagnostic(self):
        """Debug mode adds the full per-camera diagnostic next to the warning."""
        reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_THROTTLED)
        messages, _used = self._run_main_with_url_camera(
            reader, extra_env={"TELEROBOT_DEBUG": "1"}
        )

        concise = [m for m in messages if m.startswith("📷 Cameras ready: ")]
        self.assertEqual(concise, ["📷 Cameras ready: right_wrist"])
        diagnostics = [m for m in messages if m.startswith("📷 Cameras: ")]
        self.assertEqual(
            diagnostics,
            [
                "📷 Cameras: right_wrist: requested 640x480@30, "
                "negotiated 640x480@30.0 MJPG (backend MSMF), delivered "
                "30.1 FPS, fresh 16.7 FPS"
            ],
        )
        warnings = [m for m in messages if m.startswith("⚠️ Low camera FPS:")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("right_wrist 16.7/30", warnings[0])

    def test_two_cameras_share_one_summary_and_one_filtered_warning(self):
        messages = self._run_main_with_two_url_cameras(
            FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_THROTTLED),
            FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_READY),
        )

        concise = [m for m in messages if m.startswith("📷 Cameras ready: ")]
        self.assertEqual(concise, ["📷 Cameras ready: right_wrist, overhead"])
        self.assertFalse(any(m.startswith("📷 Cameras: ") for m in messages))
        warnings = [m for m in messages if m.startswith("⚠️ Low camera FPS:")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("right_wrist 16.7/30", warnings[0])
        self.assertNotIn("overhead", warnings[0])

    def test_fresh_rate_boundary_around_warning_threshold(self):
        """Below 20 fresh FPS warns; at/above the threshold stays silent."""
        reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_FRESH_19_9)
        messages, _used = self._run_main_with_url_camera(reader)
        warnings = [m for m in messages if m.startswith("⚠️ Low camera FPS:")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("right_wrist 19.9/30", warnings[0])

        reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_FRESH_20_1)
        messages, _used = self._run_main_with_url_camera(reader)
        self.assertFalse(any(m.startswith("⚠️ Low camera FPS:") for m in messages))

    def test_low_negotiated_rate_relative_guard_silences_warning(self):
        """14.9 fresh FPS on a 15 FPS negotiation is honest, not throttled."""
        reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_LOW_NEGOTIATED)
        messages, _used = self._run_main_with_url_camera(reader)
        concise = [m for m in messages if m.startswith("📷 Cameras ready: ")]
        self.assertEqual(concise, ["📷 Cameras ready: right_wrist"])
        self.assertFalse(any(m.startswith("📷 Cameras: ") for m in messages))
        self.assertFalse(any(m.startswith("⚠️ Low camera FPS:") for m in messages))

    def test_zero_fresh_rate_with_ready_gate_warns(self):
        """fresh 0.0 is a valid measurement and fires the warning."""
        reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_FRESH_ZERO)
        messages, _used = self._run_main_with_url_camera(reader)
        warnings = [m for m in messages if m.startswith("⚠️ Low camera FPS:")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("right_wrist 0.0/30", warnings[0])
        self.assertNotIn("Auto-exposure", warnings[0])

    def test_healthy_bridge_health_logs_no_startup_warning(self):
        reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_READY)
        messages, _used = self._run_main_with_url_camera(reader)
        concise = [m for m in messages if m.startswith("📷 Cameras ready: ")]
        self.assertEqual(concise, ["📷 Cameras ready: right_wrist"])
        self.assertFalse(any(m.startswith("📷 Cameras: ") for m in messages))
        self.assertFalse(any(m.startswith("⚠️ Low camera FPS:") for m in messages))

    def test_malformed_fresh_telemetry_logs_diagnostic_without_warning_or_crash(self):
        """Missing/None/negative capture_fps never warns and never raises."""
        for health in (
            _BRIDGE_HEALTH_FRESH_MISSING,
            _BRIDGE_HEALTH_FRESH_NONE,
            _BRIDGE_HEALTH_FRESH_NEGATIVE,
        ):
            with self.subTest(health=health.get("capture_fps", "missing")):
                reader = FakeBridgeUrlCameraReader(health)
                messages, _used = self._run_main_with_url_camera(reader)
                concise = [
                    m for m in messages if m.startswith("📷 Cameras ready: ")
                ]
                self.assertEqual(concise, ["📷 Cameras ready: right_wrist"])
                self.assertFalse(
                    any(m.startswith("📷 Cameras: ") for m in messages)
                )
                self.assertFalse(
                    any(m.startswith("⚠️ Low camera FPS:") for m in messages)
                )
                self.assertIn("\nStopping teleop...", messages)

        with self.subTest(health="non-numeric delivered_fps"):
            reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_DELIVERED_NON_NUMERIC)
            messages, _used = self._run_main_with_url_camera(reader)
            concise = [
                m for m in messages if m.startswith("📷 Cameras ready: ")
            ]
            self.assertEqual(concise, ["📷 Cameras ready: right_wrist"])
            self.assertFalse(
                any(m.startswith("📷 Cameras: ") for m in messages)
            )
            self.assertFalse(
                    any(m.startswith("⚠️ Low camera FPS:") for m in messages)
            )
            self.assertIn("\nStopping teleop...", messages)

        with self.subTest(health="non-numeric delivered_fps debug"):
            reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_DELIVERED_NON_NUMERIC)
            messages, _used = self._run_main_with_url_camera(
                reader, extra_env={"TELEROBOT_DEBUG": "1"}
            )
            concise = [
                m for m in messages if m.startswith("📷 Cameras ready: ")
            ]
            self.assertEqual(concise, ["📷 Cameras ready: right_wrist"])
            diagnostics = [
                m for m in messages if m.startswith("📷 Cameras: ")
            ]
            self.assertEqual(
                diagnostics,
                [
                    "📷 Cameras: right_wrist: requested 640x480@30, "
                    "negotiated 640x480@30.0 MJPG (backend MSMF), delivered "
                    "unknown FPS, fresh 29.9 FPS"
                ],
            )

    def test_measurement_gate_closed_suppresses_startup_diagnostic(self):
        reader = FakeBridgeUrlCameraReader(_BRIDGE_HEALTH_GATE_CLOSED)
        messages, _used = self._run_main_with_url_camera(reader)
        self.assertFalse(any(m.startswith("📷 Cameras ready: ") for m in messages))
        self.assertFalse(any(m.startswith("📷 Cameras: ") for m in messages))

    def test_reader_without_bridge_health_logs_no_diagnostic_and_no_crash(self):
        reader = FakeHealthlessCameraReader()
        messages, used = self._run_main_with_url_camera(reader)
        self.assertFalse(any(m.startswith("📷 Cameras ready: ") for m in messages))
        self.assertFalse(any(m.startswith("📷 Cameras: ") for m in messages))
        self.assertIn("\nStopping teleop...", messages)
        self.assertEqual(used.release_calls, 1)


def tearDownModule():
    """Remove the import-time stubs and stub-backed telerobot modules."""
    for name in list(_INSTALLED_STUBS):
        sys.modules.pop(name, None)
    _INSTALLED_STUBS.clear()
    _STUB_CLASS_CACHE.clear()
    _STUBBED_ROOTS.clear()
    for name in [
        key for key in list(sys.modules) if key == "telerobot" or key.startswith("telerobot.")
    ]:
        sys.modules.pop(name, None)


if __name__ == "__main__":
    unittest.main()

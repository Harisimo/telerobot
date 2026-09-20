"""Dashboard Return-to-start-pose with no dataset selected (hardwareless).

Proven failure: ``PolicyPoseController.request_server_reset`` admitted only
the dataset-bound ``context_key()``, so normal teleop with no validated
dataset rejected the reset with ``server_not_running`` and the arm never
moved. The reset slot is now bound to the backend session only.

* Success runs the ACTUAL supervisor path: ``server.reset_pose``
  dispatch on a real ``HeadlessBrowserSupervisor`` (no dataset workspace,
  no validated dataset) -> ``request_server_reset`` -> the real
  ``PolicyPoseTransport._run_reset``. Only the helper subprocess factory
  is stubbed: preview reports the live fake-arm state and the execute
  phase runs the REAL ``controller.soft_reset`` on the fake arm, then
  returns its after-state. The signed ``execute_reset`` envelope is
  verified, and the fake arm must converge to ``controller.initial_obs``
  within the existing 2.0 backend tolerance with zero WebXR frames pumped.
* Unavailable-backend variants fail closed with a clear reason and move
  nothing. Recording-open refusal surfaces ``reset_blocked_while_recording``
  with no motion. Only the existing soft_reset chain moves the robot.
"""

import hashlib
import hmac
import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tests.support import skip_unless_modules  # noqa: E402

needs_backend = skip_unless_modules(
    "lerobot", "numpy", "torch", "placo", "yaml",
    purpose="server reset-pose hardwareless backend",
)

from launcher.policy_pose_controller import (  # noqa: E402
    PolicyPoseController,
    PolicyPoseReadiness,
)
from launcher.policy_pose_transport import PolicyPoseTransport  # noqa: E402

SECRET = "s" * 32
SESSION = "session-1"
RESET_TOLERANCE = 2.0


class _Lifecycle:
    def __init__(self, status="running", ready=True, session_id=SESSION):
        self._snapshot = {
            "status": status, "ready": ready, "session_id": session_id,
        }

    def snapshot(self):
        return dict(self._snapshot)


class _BackendProcess:
    """Mirrors the supervisor's backend_process surface used by transport."""

    def __init__(self, secret=SECRET, status="running", ready=True, session_id=SESSION):
        self.action_secret = secret
        self.lifecycle = _Lifecycle(status, ready, session_id)


class _HelperProcess:
    def __init__(self, output=""):
        self._output = output
        self.returncode = 0
        self.stdin = self
        self.writes = []
        self.seen_payload = None

    def write(self, text):
        self.writes.append(text)

    def close(self):
        pass

    def communicate(self, payload=None, timeout=None):
        self.seen_payload = payload
        return self._output, ""

    def poll(self):
        return self.returncode

    def terminate(self):
        pass

    def kill(self):
        pass


class _ExecuteProcess(_HelperProcess):
    """Execute phase: run the REAL soft_reset, then report its after-state."""

    def __init__(self, stack, joint_keys, seen):
        super().__init__()
        self._stack = stack
        self._joint_keys = list(joint_keys)
        self._seen = seen

    def communicate(self, payload=None, timeout=None):
        request = json.loads(payload)
        self._seen["execute_request"] = request
        self._stack.controller.soft_reset(duration_s=0.06, steps=3)
        after = [float(self._stack.robot.get_observation()[key]) for key in self._joint_keys]
        target = [float(value) for value in request["target_state"]]
        error = max(abs(a - b) for a, b in zip(after, target))
        report = {
            "passed": True,
            "after_state": after,
            "target_state": target,
            "max_target_error": error,
            "motor_commands_sent": "bounded_soft_reset_sequence",
        }
        return (
            "__RESET_JSON_START__" + json.dumps(report) + "__RESET_JSON_END__",
            "",
        )


class _InlineThread:
    """Synchronous worker: the reset completes inside the owner cycle."""

    def __init__(self, *, target, args, daemon):
        self._target, self._args = target, args

    def start(self):
        self._target(*self._args)


def _vector(observation, joint_keys):
    return [float(observation[key]) for key in joint_keys]


@needs_backend
class ServerResetPoseTests(unittest.TestCase):
    def _rig(self, *, secret=SECRET, ready=True, session_id=SESSION,
             authorized=True, preview_error=None):
        from tests.integration.teleop import backend_stack
        from tests.integration.teleop.backend_stack import guarded_stack
        from tests.integration.teleop.fake_robot import JOINT_KEYS

        if (backend_stack.WebSocketServer is None
                or backend_stack.SingleController is None):
            self.skipTest("teleop backend deps unavailable at run time")
        stack_context = guarded_stack()
        stack = stack_context.__enter__()
        self.addCleanup(stack_context.__exit__, None, None, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor

        supervisor = HeadlessBrowserSupervisor(
            config_path=Path(tmp.name) / "config.yaml",
            launch_server=lambda *_args: True,
            stop_server=lambda *_args: None,
        )
        backend = _BackendProcess(
            secret=secret, ready=ready,
            session_id=session_id,
        )
        seen = {}
        joint_keys = list(JOINT_KEYS)

        def process_factory(argv, **kwargs):
            if "--preview" in argv:
                if preview_error is not None:
                    report = {
                        "passed": False, "error": preview_error,
                        "motor_commands_sent": 0,
                    }
                else:
                    report = {
                        "passed": True,
                        "preview": {
                            "current_state": _vector(
                                stack.robot.get_observation(), joint_keys),
                            "target_state": _vector(
                                stack.controller.initial_obs, joint_keys),
                        },
                        "motor_commands_sent": 0,
                    }
                output = ("__RESET_JSON_START__" + json.dumps(report)
                          + "__RESET_JSON_END__")
                return _HelperProcess(output)
            return _ExecuteProcess(stack, joint_keys, seen)

        transport = PolicyPoseTransport(
            project_root=PROJECT_ROOT, wsl_venv_path="/venv",
            backend_process=backend, event_sink=supervisor.queue_event,
            checkpoint_path=lambda: "",
            dataset_pose_target=lambda: [0.0] * 6,
            policy_camera_map=lambda: {},
            process_factory=process_factory, thread_factory=_InlineThread,
            clock=lambda: 4.0, request_id_factory=lambda: "reset-request-1",
        )
        controller = PolicyPoseController(
            prepare_dataset_pose=transport.prepare_dataset_pose,
            start_policy=transport.start_policy,
            stop_policy=transport.stop_policy,
            reset_server_pose=transport.reset_server_pose,
            cancel_dataset_pose=transport.cancel_dataset_pose,
        )

        def readiness():
            action_ready = (
                authorized and isinstance(secret, str) and len(secret) >= 32
            )
            return PolicyPoseReadiness(
                backend_session_id=session_id,
                backend_ready=ready,
                checkpoint_valid=False, dataset_valid=False,
                dataset_path="", dataset_digest="",
                action_authorized=action_ready,
                compatible=False,
                operation_busy=transport.active,
            )

        supervisor.configure_policy_pose(controller, readiness)
        return {
            "stack": stack, "supervisor": supervisor,
            "controller": controller, "transport": transport,
            "seen": seen, "joint_keys": joint_keys,
        }

    def _dispatch_reset(self, supervisor, command_id="reset-1"):
        response = supervisor.dispatch_command(
            "server.reset_pose",
            {"command_id": command_id,
             "payload": {"pose_notice_acknowledged": True}},
        )
        self.assertEqual(response["status"], "accepted")
        for _ in range(10):
            supervisor.run_once()
        # Replaying the identical command must hit the exact-once record and
        # return the stored execution result (dispatch_command drops it, but
        # the host submit path returns the full already_applied envelope).
        repeat = supervisor.host.submit_command({
            "command_id": command_id,
            "type": "server.reset_pose",
            "supervisor_instance_id": supervisor.host.state_store.instance_id,
            "payload": {"pose_notice_acknowledged": True},
        })
        self.assertEqual(repeat["status"], "already_applied")
        return repeat["result"]

    def _move_away_from_start(self, stack, joint_keys):
        start = dict(stack.robot.get_observation())
        away = dict(start)
        for key in joint_keys:
            if key == "gripper.pos":
                away[key] = 80.0
            else:
                away[key] = float(start[key]) + 8.0
        stack.robot.send_action(away)
        return start

    def _max_error(self, stack, joint_keys):
        current = stack.robot.get_observation()
        target = stack.controller.initial_obs
        return max(abs(float(current[key]) - float(target[key])) for key in joint_keys)

    def test_reset_without_dataset_moves_arm_to_start_pose(self):
        rig = self._rig()
        stack, joint_keys = rig["stack"], rig["joint_keys"]
        self._move_away_from_start(stack, joint_keys)
        self.assertGreater(self._max_error(stack, joint_keys), RESET_TOLERANCE)
        log_before = len(stack.robot.log)

        result = self._dispatch_reset(rig["supervisor"])

        self.assertEqual(result["status"], "succeeded")
        # The canonical signed execute_reset reached the transport boundary.
        request = rig["seen"].get("execute_request")
        self.assertIsNotNone(request, "signed execute_reset must be issued")
        self.assertEqual(request["type"], "execute_reset")
        unsigned = {k: v for k, v in request.items() if k not in {"type", "signature"}}
        canonical = json.dumps(
            unsigned, allow_nan=False, separators=(",", ":"), sort_keys=True,
        ).encode()
        self.assertEqual(
            request["signature"],
            hmac.new(SECRET.encode(), canonical, hashlib.sha256).hexdigest(),
        )
        self.assertEqual(request["request_id"], "reset-request-1")
        # The fake arm actually moved and converged to the start pose.
        self.assertGreater(len(stack.robot.log), log_before)
        self.assertLessEqual(self._max_error(stack, joint_keys), RESET_TOLERANCE)
        self.assertEqual(rig["controller"].snapshot().reset_state, "verified")

    def test_reset_path_pumps_zero_webxr_controller_frames(self):
        rig = self._rig()
        stack, joint_keys = rig["stack"], rig["joint_keys"]
        self._move_away_from_start(stack, joint_keys)

        result = self._dispatch_reset(rig["supervisor"], command_id="reset-frames")

        self.assertEqual(result["status"], "succeeded")
        # No WebXR client in the loop: the teleop frame pump never ran.
        self.assertEqual(stack.logical_frames, 0)
        self.assertEqual(stack.pump_log, [])
        self.assertEqual(stack.reset_observed, [])
        self.assertEqual(stack.release_count, 0)
        for record in stack.robot.records:
            self.assertNotEqual(record.get("source"), "teleop_loop")

    def test_unavailable_backend_fails_closed_without_motion(self):
        cases = (
            ("no secret", {"secret": "", "authorized": False},
             "action_not_authorized"),
            ("no session", {"ready": False, "session_id": None},
             "server_not_running"),
            ("robot unavailable", {"preview_error": "reset_unavailable"},
             "terminal-failed"),
        )
        for name, kwargs, expected in cases:
            with self.subTest(name=name):
                rig = self._rig(**kwargs)
                stack, joint_keys = rig["stack"], rig["joint_keys"]
                self._move_away_from_start(stack, joint_keys)
                log_before = len(stack.robot.log)
                result = self._dispatch_reset(
                    rig["supervisor"], command_id=f"reset-{name}".replace(" ", "-"))
                if expected == "terminal-failed":
                    # Admission cannot know the helper is gone; the terminal
                    # state must report the failure clearly instead.
                    self.assertEqual(result["status"], "succeeded")
                    snapshot = rig["controller"].snapshot()
                    self.assertEqual(snapshot.reset_state, "failed")
                    self.assertIn("reset_unavailable", snapshot.error or "")
                else:
                    self.assertEqual(result["status"], "rejected")
                    self.assertEqual(result.get("reason_code"), expected)
                    self.assertEqual(
                        rig["controller"].snapshot().reset_state, "idle")
                self.assertNotEqual(
                    rig["controller"].snapshot().reset_state, "verified",
                    "an unavailable backend must never report success",
                )
                self.assertEqual(len(stack.robot.log), log_before)
                self.assertNotIn("execute_request", rig["seen"])

    def test_recording_open_refuses_reset_without_motion(self):
        rig = self._rig(preview_error="reset_blocked_while_recording")
        stack, joint_keys = rig["stack"], rig["joint_keys"]
        self._move_away_from_start(stack, joint_keys)
        log_before = len(stack.robot.log)

        result = self._dispatch_reset(rig["supervisor"], command_id="reset-rec")

        # Admission is not the verdict; the backend recording refusal must
        # surface as a terminal failure with the exact reason preserved.
        self.assertEqual(result["status"], "succeeded")
        snapshot = rig["controller"].snapshot()
        self.assertEqual(snapshot.reset_state, "failed")
        self.assertIn("reset_blocked_while_recording", snapshot.error or "")
        self.assertEqual(len(stack.robot.log), log_before)
        self.assertNotIn("execute_request", rig["seen"])


if __name__ == "__main__":
    unittest.main()

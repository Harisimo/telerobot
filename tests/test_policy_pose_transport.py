import hashlib
import hmac
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from policy_pose_controller import PolicyPoseReadiness  # noqa: E402
from policy_pose_transport import (  # noqa: E402
    PolicyPoseTransport,
    dataset_pose_digest,
    signed_action_request,
)


SECRET = "s" * 32
TARGET = [0, 1, 2, 3, 4, 5]


class _Lifecycle:
    def snapshot(self):
        return {"status": "running", "ready": True, "session_id": "session"}


class _Backend:
    action_secret = SECRET
    lifecycle = _Lifecycle()


class _Stream:
    def __init__(self, lines=()): self.lines = list(lines)
    def readline(self): return self.lines.pop(0) if self.lines else ""


class _Process:
    def __init__(self, output="", lines=(), returncode=0):
        self.output, self.returncode = output, returncode
        self.stdout, self.stdin = _Stream(lines), self
        self.pid, self.terminated, self.killed, self.writes = 22, False, False, []
    def write(self, text): self.writes.append(text)
    def close(self): pass
    def communicate(self, payload=None, timeout=None): self.writes.append(payload); return self.output, ""
    def wait(self, timeout=None): return self.returncode
    def poll(self): return None if not self.terminated and not self.killed else self.returncode
    def terminate(self): self.terminated = True
    def kill(self): self.killed = True


class _InlineThread:
    def __init__(self, *, target, args, daemon): self.target, self.args = target, args
    def start(self): self.target(*self.args)


def readiness():
    return PolicyPoseReadiness(
        backend_session_id="session", backend_ready=True, checkpoint_valid=True,
        dataset_valid=True, dataset_path="C:/datasets/demo",
        dataset_digest=dataset_pose_digest("C:/datasets/demo", TARGET),
        action_authorized=True, compatible=True,
    )


class PolicyPoseTransportTests(unittest.TestCase):
    def test_signed_action_uses_canonical_hmac_and_binds_digest(self):
        request = signed_action_request(
            SECRET, "execute_dataset_pose", prepared_state=TARGET,
            target_state=TARGET, dataset_digest_value="a" * 64,
            request_id="request", issued_at=2.5,
        )
        unsigned = {key: value for key, value in request.items() if key not in {"type", "signature"}}
        canonical = json.dumps(unsigned, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()
        self.assertEqual(request["signature"], hmac.new(SECRET.encode(), canonical, hashlib.sha256).hexdigest())
        self.assertEqual(request["type"], "execute_dataset_pose")

    def test_dataset_pose_runs_preview_then_signed_execution_and_reports_verified(self):
        preview = {"passed": True, "preview": {"current_state": TARGET, "target_state": TARGET, "dataset_digest": readiness().dataset_digest}}
        execution = {"passed": True, "after_state": TARGET, "target_state": TARGET}
        outputs = [
            "__DATASET_POSE_JSON_START__" + json.dumps(preview) + "__DATASET_POSE_JSON_END__",
            "__DATASET_POSE_JSON_START__" + json.dumps(execution) + "__DATASET_POSE_JSON_END__",
        ]
        processes = []
        events, commands = [], []
        transport = PolicyPoseTransport(
            project_root=PROJECT_ROOT, wsl_venv_path="/venv", backend_process=_Backend(),
            event_sink=events.append, checkpoint_path=lambda: "C:/checkpoints/1",
            dataset_pose_target=lambda: TARGET, policy_camera_map=lambda: {},
            process_factory=lambda *args, **kwargs: processes.append(_Process(outputs.pop(0))) or processes[-1],
            thread_factory=_InlineThread, command_runner=lambda argv, timeout: commands.append(argv),
            clock=lambda: 4.0, request_id_factory=lambda: "r",
        )
        self.assertTrue(transport.prepare_dataset_pose(readiness(), "manual"))
        self.assertEqual(events[-1]["operation"], "dataset_pose")
        self.assertTrue(events[-1]["verified"])
        signed = json.loads(processes[1].writes[-1])
        self.assertEqual(signed["type"], "execute_dataset_pose")
        self.assertEqual(signed["dataset_digest"], readiness().dataset_digest)
        self.assertFalse(transport.active)

    def test_failed_preview_is_fail_closed_and_never_executes_motion(self):
        report = {"passed": False, "error": "unavailable"}
        calls, events = [], []
        transport = PolicyPoseTransport(
            project_root=PROJECT_ROOT, wsl_venv_path="/venv", backend_process=_Backend(),
            event_sink=events.append, checkpoint_path=lambda: "C:/checkpoints/1",
            dataset_pose_target=lambda: TARGET, policy_camera_map=lambda: {},
            process_factory=lambda *args, **kwargs: calls.append(_Process("__DATASET_POSE_JSON_START__" + json.dumps(report) + "__DATASET_POSE_JSON_END__")) or calls[-1],
            thread_factory=_InlineThread,
        )
        transport.prepare_dataset_pose(readiness(), "manual")
        self.assertEqual(len(calls), 1)
        self.assertFalse(events[-1]["verified"])

    def test_stop_terminates_windows_and_linux_policy_helpers(self):
        process = _Process()
        commands, events = [], []
        transport = PolicyPoseTransport(
            project_root=PROJECT_ROOT, wsl_venv_path="/venv", backend_process=_Backend(),
            event_sink=events.append, checkpoint_path=lambda: "C:/checkpoints/1",
            dataset_pose_target=lambda: TARGET, policy_camera_map=lambda: {},
            process_factory=lambda *args, **kwargs: process,
            thread_factory=lambda **kwargs: SimpleNamespace(start=lambda: None),
            command_runner=lambda argv, timeout: commands.append(argv),
        )
        generation = transport._begin("policy", readiness())
        transport._attach(generation, "policy", process)
        self.assertTrue(transport.stop_policy())
        self.assertTrue(process.terminated)
        self.assertTrue(any(command[0] == "taskkill" for command in commands))
        self.assertTrue(any(command[0] == "wsl.exe" for command in commands))
        self.assertEqual(events[-1]["operation"], "policy")
        self.assertTrue(events[-1]["stopped"])

    def test_policy_sends_only_the_current_backend_secret_to_helper_stdin(self):
        process, events = _Process(), []
        transport = PolicyPoseTransport(
            project_root=PROJECT_ROOT, wsl_venv_path="/venv", backend_process=_Backend(),
            event_sink=events.append, checkpoint_path=lambda: "C:/checkpoints/1",
            dataset_pose_target=lambda: TARGET, policy_camera_map=lambda: {"right_wrist": "wrist"},
            process_factory=lambda *args, **kwargs: process, thread_factory=_InlineThread,
        )
        self.assertTrue(transport.start_policy(readiness()))
        self.assertEqual(json.loads(process.writes[0]), {"action_secret": SECRET})
        self.assertEqual(events[-1]["operation"], "policy")
        self.assertTrue(events[-1]["verified"])

    def test_authorization_is_rechecked_against_backend_session(self):
        stale = PolicyPoseReadiness(**{**readiness().__dict__, "backend_session_id": "old"})
        transport = PolicyPoseTransport(
            project_root=PROJECT_ROOT, wsl_venv_path="/venv", backend_process=_Backend(),
            event_sink=lambda _event: None, checkpoint_path=lambda: "C:/checkpoints/1",
            dataset_pose_target=lambda: TARGET, policy_camera_map=lambda: {},
        )
        with self.assertRaisesRegex(RuntimeError, "authorization"):
            transport._require_authorization(stale)


if __name__ == "__main__":
    unittest.main()

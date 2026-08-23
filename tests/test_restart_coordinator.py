import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.restart_coordinator import RestartCoordinator  # noqa: E402


class RestartCoordinatorTests(unittest.TestCase):
    def _build(self, *, status="running", recording=False, interlock=None, shutdown=True):
        state = {"status": status}
        profile = ["640x480", 30]
        calls = {"shutdown": 0, "persist": [], "restore": [], "release": 0, "spawn": []}

        def request_shutdown():
            calls["shutdown"] += 1
            return shutdown

        coordinator = RestartCoordinator(
            lifecycle_snapshot=lambda: dict(state),
            request_shutdown=request_shutdown,
            profile_supported=lambda resolution, fps: (resolution, fps) in {
                ("640x480", 30), ("960x720", 30),
            },
            current_profile=lambda: tuple(profile),
            persist_profile=lambda resolution, fps: (calls["persist"].append((resolution, fps)), profile.__setitem__(slice(None), [resolution, fps])),
            restore_profile=lambda resolution, fps: (calls["restore"].append((resolution, fps)), profile.__setitem__(slice(None), [resolution, fps])),
            recording_active=lambda: recording,
            interlock_reason=lambda: interlock,
            command_token=lambda: "a" * 43,
            create_handoff=lambda token: "b" * 32,
            discard_handoff=lambda handoff_id: calls.setdefault("discard", []).append(handoff_id),
            successor_argv=lambda handoff_id: (
                "python",
                "-m",
                "launcher.headless_windows_main",
                f"--dashboard-handoff={handoff_id}",
            ),
            release_instance_guard=lambda: calls.__setitem__("release", calls["release"] + 1),
            spawn_process=lambda argv: calls["spawn"].append(tuple(argv)),
        )
        return coordinator, state, profile, calls

    def test_camera_restart_fails_closed_while_recording(self):
        coordinator, _state, _profile, calls = self._build(recording=True)

        result = coordinator.request_camera_profile_restart("960x720", 30, confirmed=True)

        self.assertEqual(result.reason_code, "recording_active")
        self.assertEqual(calls["shutdown"], 0)
        self.assertEqual(calls["persist"], [])

    def test_camera_restart_rolls_back_profile_when_stop_is_rejected(self):
        coordinator, _state, profile, calls = self._build(shutdown=False)

        result = coordinator.request_camera_profile_restart("960x720", 30, confirmed=True)

        self.assertEqual(result.reason_code, "server_stop_rejected")
        self.assertEqual(profile, ["640x480", 30])
        self.assertEqual(calls["persist"], [("960x720", 30)])
        self.assertEqual(calls["restore"], [("640x480", 30)])
        self.assertFalse(coordinator.snapshot().transition_active)

    def test_camera_restart_relaunch_is_gated_by_clean_shutdown_and_exactly_once(self):
        coordinator, _state, _profile, calls = self._build()

        self.assertEqual(
            coordinator.request_camera_profile_restart("960x720", 30, confirmed=True).status,
            "succeeded",
        )
        self.assertEqual(calls["shutdown"], 1)
        self.assertEqual(coordinator.finish_backend_shutdown().status, "succeeded")
        requested = coordinator.claim_camera_relaunch()
        self.assertEqual((requested.resolution, requested.fps), ("960x720", 30))
        self.assertIsNone(coordinator.claim_camera_relaunch())
        self.assertEqual(
            coordinator.request_launcher_restart().reason_code,
            "restart_transition_active",
        )
        self.assertEqual(coordinator.finish_camera_relaunch(True).status, "succeeded")
        self.assertIsNone(coordinator.claim_camera_relaunch())

    def test_shutdown_error_never_allows_camera_relaunch(self):
        coordinator, _state, _profile, _calls = self._build()
        coordinator.request_camera_profile_restart("960x720", 30, confirmed=True)

        result = coordinator.finish_backend_shutdown(["camera stop failed"])

        self.assertEqual(result.reason_code, "shutdown_incomplete")
        self.assertIsNone(coordinator.claim_camera_relaunch())

    def test_application_restart_waits_for_shutdown_then_handoffs_without_token_in_argv(self):
        coordinator, _state, _profile, calls = self._build()

        self.assertEqual(coordinator.request_launcher_restart().status, "succeeded")
        self.assertFalse(coordinator.snapshot().application_restart_ready)
        coordinator.finish_backend_shutdown()
        self.assertTrue(coordinator.snapshot().application_restart_ready)
        successor = coordinator.prepare_successor()
        self.assertEqual(successor.handoff_id, "b" * 32)
        self.assertNotIn("a" * 43, successor.argv)
        self.assertEqual(coordinator.spawn_successor().status, "succeeded")
        self.assertEqual(calls["release"], 1)
        self.assertEqual(calls["spawn"], [successor.argv])
        self.assertEqual(coordinator.spawn_successor().reason_code, "launcher_restart_not_ready")

    def test_application_restart_from_idle_does_not_request_backend_stop(self):
        coordinator, _state, _profile, calls = self._build(status="idle")

        result = coordinator.request_launcher_restart()

        self.assertEqual(result.status, "succeeded")
        self.assertTrue(coordinator.snapshot().application_restart_ready)
        self.assertEqual(calls["shutdown"], 0)

    def test_successor_failure_discards_handoff_and_does_not_retry(self):
        coordinator, _state, _profile, calls = self._build(status="idle")
        coordinator.request_launcher_restart()
        coordinator.prepare_successor()
        coordinator._spawn_process = lambda _argv: (_ for _ in ()).throw(OSError("nope"))

        result = coordinator.spawn_successor()

        self.assertEqual(result.reason_code, "launcher_successor_failed")
        self.assertEqual(calls["discard"], ["b" * 32])
        self.assertEqual(coordinator.spawn_successor().reason_code, "launcher_restart_not_ready")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

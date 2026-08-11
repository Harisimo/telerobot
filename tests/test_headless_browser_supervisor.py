import importlib
import importlib.abc
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from headless_browser_supervisor import HeadlessBrowserSupervisor  # noqa: E402


class _BlockTk(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"tkinter", "customtkinter"}:
            raise ImportError("Tk intentionally blocked")
        return None


class _Camera:
    def __init__(self):
        self.start_callback = None
        self.state = type(
            "State",
            (),
            {"pending_start": None, "scan_status": "idle", "candidates": []},
        )()
        self.queued = []

    def queue_start(self, payload):
        self.queued.append(dict(payload))
        self.state.pending_start = {"launch_id": "launch-1"}
        return True

    def cancel(self, launch_id=None, *, stop_scan=False):
        if self.state.pending_start is None:
            return False
        self.state.pending_start = None
        return True

    def start_scan(self):
        return True


class HeadlessBrowserSupervisorTests(unittest.TestCase):
    def _supervisor(self, directory, *, no_cameras=True, camera=None):
        launches = []
        supervisor = HeadlessBrowserSupervisor(
            config_path=Path(directory) / "config.yaml",
            launch_server=lambda settings, event, payload, assignments: (
                launches.append((settings, event, dict(payload), list(assignments))) or True
            ),
            stop_server=lambda _request: None,
            camera_coordinator=camera,
        )
        supervisor.update_settings(
            no_cameras_mode=no_cameras,
            recording_enabled=False,
        )
        return supervisor, launches

    @staticmethod
    def _command(action, command_id):
        return {"command_id": command_id, "payload": {}}

    @staticmethod
    def _apply(supervisor, command_type, payload, command_id):
        submitted = supervisor.host.submit_command(
            {
                "command_id": command_id,
                "type": command_type,
                "supervisor_instance_id": supervisor.host.state_store.instance_id,
                "payload": payload,
            }
        )
        assert submitted["status"] == "accepted"
        supervisor.run_once()
        return supervisor.host.submit_command(
            {
                "command_id": command_id,
                "type": command_type,
                "supervisor_instance_id": supervisor.host.state_store.instance_id,
                "payload": payload,
            }
        )["result"]

    def test_imports_when_tk_modules_are_blocked(self):
        script = textwrap.dedent(
            """
            import importlib.abc, sys
            class Block(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path=None, target=None):
                    if name in {'tkinter', 'customtkinter'}:
                        raise ImportError('blocked')
            sys.meta_path.insert(0, Block())
            sys.path.insert(0, r'%s')
            import headless_browser_supervisor
            """ % (PROJECT_ROOT / "launcher")
        )
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_direct_camera_free_start_uses_host_backend_and_immutable_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, launches = self._supervisor(directory)
            response = supervisor.dispatch_command("start", self._command("start", "start-1"))
            self.assertEqual(response["status"], "accepted")
            supervisor.run_once()
            self.assertEqual(launches[0][0], supervisor.settings)
            self.assertEqual(launches[0][3], [])
            self.assertEqual(supervisor.backend.lifecycle.snapshot()["status"], "starting")

    def test_camera_start_is_paused_for_existing_coordinator_not_reimplemented(self):
        with tempfile.TemporaryDirectory() as directory:
            camera = _Camera()
            supervisor, launches = self._supervisor(directory, no_cameras=False, camera=camera)
            response = supervisor.dispatch_command("start", self._command("start", "start-1"))
            self.assertEqual(response["status"], "accepted")
            supervisor.run_once()
            self.assertEqual(camera.queued, [{}])
            self.assertEqual(launches, [])
            self.assertEqual(supervisor.backend.lifecycle.snapshot()["status"], "starting")
            self.assertIs(camera.start_callback.__self__, supervisor)
            self.assertIs(camera.event_sink.__self__, supervisor)

    def test_unsupported_commands_are_explicitly_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            result = supervisor.host.submit_command(
                {
                    "command_id": "policy-1",
                    "type": "policy.start",
                    "supervisor_instance_id": supervisor.host.state_store.instance_id,
                    "payload": {},
                }
            )
            self.assertEqual(result["status"], "accepted")
            supervisor.run_once()
            replay = supervisor.host.submit_command(
                {
                    "command_id": "policy-1",
                    "type": "policy.start",
                    "supervisor_instance_id": supervisor.host.state_store.instance_id,
                    "payload": {},
                }
            )
            self.assertEqual(replay["result"]["reason_code"], "unsupported_headless_command")

    def test_dashboard_settings_commands_persist_immutable_values(self):
        with tempfile.TemporaryDirectory() as directory:
            supervisor, _launches = self._supervisor(directory)
            toggles = self._apply(
                supervisor,
                "launcher.toggles",
                {"dummy_mode": True, "no_cameras_mode": True, "debug_logs": True},
                "toggles-1",
            )
            teleop = self._apply(
                supervisor,
                "teleop.settings",
                {
                    "workspace_scale": "2:1 (Delicate)",
                    "gripper_trigger_mode": "Press Trigger to Close",
                    "motion_smoothing": "Smooth",
                    "gripper_speed_mode": "Slow",
                },
                "teleop-1",
            )
            profile = self._apply(
                supervisor,
                "camera.profile",
                {"resolution": "960x720", "fps": 30},
                "profile-1",
            )
            recording = self._apply(
                supervisor,
                "recording.config",
                {
                    "enabled": False,
                    "dataset_name": "pick_plush_v1",
                    "repository_id": "my_org/pick_plush_v1",
                    "push_to_hub": False,
                },
                "recording-1",
            )
            self.assertEqual(
                [toggles["status"], teleop["status"], profile["status"], recording["status"]],
                ["succeeded"] * 4,
            )
            self.assertTrue(supervisor.settings.dummy_mode)
            self.assertEqual(supervisor.settings.camera_resolution, "960x720")
            self.assertEqual(supervisor.settings.camera_fps, "30")
            self.assertEqual(supervisor.settings.dataset_name, "pick_plush_v1")

    def test_settings_validation_and_idle_interlock_use_dashboard_reason_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            camera = _Camera()
            supervisor, _launches = self._supervisor(directory, camera=camera)
            self.assertEqual(
                self._apply(
                    supervisor,
                    "camera.profile",
                    {"resolution": "320x200", "fps": 30},
                    "bad-profile",
                )["reason_code"],
                "unsupported_camera_profile",
            )
            self.assertEqual(
                self._apply(
                    supervisor,
                    "teleop.settings",
                    {"workspace_scale": "unsafe"},
                    "bad-teleop",
                )["reason_code"],
                "unsupported_teleop_setting",
            )
            self.assertEqual(
                self._apply(
                    supervisor,
                    "recording.config",
                    {
                        "enabled": False,
                        "dataset_name": "../bad",
                        "repository_id": "my_org/bad",
                        "push_to_hub": False,
                    },
                    "bad-recording",
                )["reason_code"],
                "invalid_dataset_name",
            )
            camera.state.pending_start = {"launch_id": "launch-1"}
            self.assertEqual(
                self._apply(
                    supervisor,
                    "launcher.toggles",
                    {"dummy_mode": False, "no_cameras_mode": False, "debug_logs": False},
                    "blocked-toggles",
                )["reason_code"],
                "camera_assignment_active",
            )

    def test_source_does_not_import_launcher_or_tk(self):
        source = (PROJECT_ROOT / "launcher" / "headless_browser_supervisor.py").read_text(encoding="utf-8")
        self.assertNotIn("from launcher import", source)
        self.assertNotIn("import launcher", source)
        self.assertNotIn("tkinter", source)
        self.assertNotIn("customtkinter", source)


if __name__ == "__main__":
    unittest.main()

import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import module_available, skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if module_available("yaml"):
    from launcher.launcher_options import CAMERA_ROLE_PRESETS  # noqa: E402
    from launcher.linux_camera_coordinator import LinuxCameraCoordinator  # noqa: E402
    from launcher.linux_device_roles import (  # noqa: E402
        LinuxDeviceRoleSelection,
        LinuxDeviceRoleStore,
    )
from launcher.linux_devices import (  # noqa: E402
    build_camera_candidates,
    build_serial_candidates,
)
from launcher.linux_host_probe import LinuxDeviceInventory  # noqa: E402


def inventory(*, stable=True, serial_count=0):
    links = (
        {"/dev/v4l/by-id/usb-wrist-video-index0": "../../video2"}
        if stable
        else {}
    )
    return LinuxDeviceInventory(
        serial=build_serial_candidates(
            {
                f"/dev/serial/by-id/usb-arm-{index}": f"../../ttyACM{index}"
                for index in range(serial_count)
            },
            [f"/dev/ttyACM{index}" for index in range(serial_count)],
        ),
        cameras=build_camera_candidates(links, {}, ["/dev/video2"]),
    )


@skip_unless_modules("yaml", purpose="native Linux camera-role YAML tests")
class LinuxCameraCoordinatorTests(unittest.TestCase):
    def _coordinator(self, directory, current, starts=None, logs=None, clock=None):
        starts = starts if starts is not None else []
        logs = logs if logs is not None else []
        coordinator = LinuxCameraCoordinator(
            inventory_provider=lambda: current,
            role_store=LinuxDeviceRoleStore(Path(directory) / "roles.yaml"),
            role_presets=CAMERA_ROLE_PRESETS,
            start_callback=lambda decision, assignments: starts.append(
                (dict(decision), [dict(item) for item in assignments])
            ) or True,
            log=logs.append,
            launch_id_factory=lambda: "launch-1",
            clock=clock or (lambda: 10.0),
        )
        return coordinator, starts, logs

    def test_read_only_scan_projects_stable_candidate_without_preview(self):
        current = inventory()
        with tempfile.TemporaryDirectory() as directory:
            coordinator, _starts, _logs = self._coordinator(directory, current)
            self.assertTrue(coordinator.start_scan())

        candidate = coordinator.state.candidates[0]
        self.assertEqual(candidate["key"], current.cameras[0].key)
        self.assertEqual(candidate["preview_status"], "unavailable")
        self.assertTrue(candidate["persistent"])

    def test_new_roles_pause_then_persist_and_resume_exactly_once(self):
        current = inventory()
        with tempfile.TemporaryDirectory() as directory:
            coordinator, starts, _logs = self._coordinator(directory, current)
            self.assertTrue(coordinator.queue_start({"recording_mode": "new"}))
            self.assertEqual(coordinator.state.workflow, "awaiting_roles")
            result = coordinator.apply_roles(
                "launch-1",
                [{"key": current.cameras[0].key, "role": "right_wrist"}],
            )

            self.assertEqual(result, {"status": "succeeded"})
            self.assertEqual(len(starts), 1)
            self.assertEqual(starts[0][1][0]["role"], "right_wrist")
            self.assertEqual(
                coordinator.role_store.load().camera_roles,
                (("right_wrist", current.cameras[0].key),),
            )

    def test_saved_stable_role_skips_confirmation_and_resumes(self):
        current = inventory()
        selection = LinuxDeviceRoleSelection(
            None, (("right_wrist", current.cameras[0].key),)
        )
        with tempfile.TemporaryDirectory() as directory:
            coordinator, starts, logs = self._coordinator(directory, current)
            coordinator.role_store.save(selection, current)

            self.assertTrue(coordinator.queue_start({}))

        self.assertEqual(len(starts), 1)
        self.assertEqual(coordinator.state.workflow, "idle")
        self.assertIn("match", logs[-1])

    def test_stale_launch_and_expired_scan_are_rejected(self):
        now = [10.0]
        current = inventory()
        with tempfile.TemporaryDirectory() as directory:
            coordinator, starts, _logs = self._coordinator(
                directory, current, clock=lambda: now[0]
            )
            coordinator.assignment_ttl = 2.0
            coordinator.queue_start({})
            assignments = [
                {"key": current.cameras[0].key, "role": "right_wrist"}
            ]
            self.assertEqual(
                coordinator.apply_roles("wrong", assignments)["reason_code"],
                "stale_camera_assignment",
            )
            now[0] = 13.0
            self.assertEqual(
                coordinator.apply_roles("launch-1", assignments)["reason_code"],
                "camera_scan_expired",
            )
            self.assertEqual(starts, [])

    def test_transient_camera_can_run_once_but_is_not_persisted(self):
        current = inventory(stable=False)
        with tempfile.TemporaryDirectory() as directory:
            coordinator, starts, logs = self._coordinator(directory, current)
            coordinator.queue_start({})
            result = coordinator.apply_roles(
                "launch-1",
                [{"key": current.cameras[0].key, "role": "right_wrist"}],
            )

            self.assertEqual(result, {"status": "succeeded"})
            self.assertEqual(len(starts), 1)
            self.assertIsNone(coordinator.role_store.load())
            self.assertIn("cannot be remembered", logs[-2])

    def test_empty_inventory_fails_without_starting(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator, starts, _logs = self._coordinator(
                directory, LinuxDeviceInventory(serial=(), cameras=())
            )
            self.assertFalse(coordinator.queue_start({}))
            self.assertEqual(coordinator.state.scan_status, "failed")
            self.assertEqual(starts, [])

    def test_failed_inventory_scan_releases_pending_start_so_the_user_can_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            def fail_inventory():
                raise OSError("inventory unavailable")

            coordinator, starts, _logs = self._coordinator(
                directory, LinuxDeviceInventory(serial=(), cameras=())
            )
            coordinator.inventory_provider = fail_inventory

            self.assertFalse(coordinator.queue_start({}))
            self.assertIsNone(coordinator.state.pending_start)
            self.assertIsNone(coordinator.state.launch_id)
            self.assertEqual(starts, [])

    def test_multiple_serial_devices_require_and_persist_an_explicit_choice(self):
        current = inventory(serial_count=2)
        with tempfile.TemporaryDirectory() as directory:
            coordinator, starts, _logs = self._coordinator(directory, current)
            coordinator.queue_start({})
            self.assertEqual(coordinator.state.workflow, "awaiting_roles")
            self.assertIsNone(coordinator.state.serial_key)
            selected = current.serial[1].key
            self.assertEqual(
                coordinator.set_serial_key(selected), {"status": "succeeded"}
            )
            result = coordinator.apply_roles(
                "launch-1",
                [{"key": current.cameras[0].key, "role": "right_wrist"}],
            )

            self.assertEqual(result, {"status": "succeeded"})
            self.assertEqual(coordinator.role_store.load().serial_key, selected)
            self.assertEqual(len(starts), 1)


if __name__ == "__main__":
    unittest.main()

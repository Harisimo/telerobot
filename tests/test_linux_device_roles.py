import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import module_available, skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if module_available("yaml"):
    from launcher.linux_device_roles import (  # noqa: E402
        LinuxDeviceRoleSelection,
        LinuxDeviceRoleStore,
        build_linux_role_selection,
        resolve_linux_role_selection,
    )
    from launcher.linux_devices import (  # noqa: E402
        MissingLinuxDeviceError,
        build_camera_candidates,
        build_serial_candidates,
    )
    from launcher.linux_host_probe import LinuxDeviceInventory  # noqa: E402


def stable_inventory(serial_node="/dev/ttyACM0", camera_node="/dev/video2"):
    return LinuxDeviceInventory(
        serial=build_serial_candidates(
            {"/dev/serial/by-id/usb-arm": f"../../{Path(serial_node).name}"},
            [serial_node],
        ),
        cameras=build_camera_candidates(
            {
                "/dev/v4l/by-id/usb-wrist-video-index0":
                    f"../../{Path(camera_node).name}"
            },
            {},
            [camera_node],
        ),
    )


@skip_unless_modules("yaml", purpose="native Linux camera-role YAML tests")
class LinuxDeviceRoleTests(unittest.TestCase):
    def test_exact_assignment_ignores_disabled_and_sorts_enabled_roles(self):
        inventory = stable_inventory()
        selection = build_linux_role_selection(
            serial_key=inventory.serial[0].key,
            assignments=[
                {"key": inventory.cameras[0].key, "role": "right_wrist"},
            ],
            available_cameras=inventory.cameras,
        )

        self.assertEqual(selection.camera_roles, (
            ("right_wrist", inventory.cameras[0].key),
        ))

    def test_assignment_rejects_stale_keys_duplicate_roles_and_partial_inventory(self):
        cameras = build_camera_candidates(
            {}, {}, ["/dev/video0", "/dev/video1"]
        )
        with self.assertRaisesRegex(ValueError, "current inventory"):
            build_linux_role_selection(
                serial_key=None,
                assignments=[{"key": cameras[0].key, "role": "right_wrist"}],
                available_cameras=cameras,
            )
        with self.assertRaisesRegex(ValueError, "unique"):
            build_linux_role_selection(
                serial_key=None,
                assignments=[
                    {"key": cameras[0].key, "role": "right_wrist"},
                    {"key": cameras[1].key, "role": "right_wrist"},
                ],
                available_cameras=cameras,
            )
        with self.assertRaisesRegex(ValueError, "at least one"):
            build_linux_role_selection(
                serial_key=None,
                assignments=[
                    {"key": camera.key, "role": "disabled"} for camera in cameras
                ],
                available_cameras=cameras,
            )

    def test_stable_selection_survives_transient_device_number_changes(self):
        before = stable_inventory("/dev/ttyACM0", "/dev/video2")
        after = stable_inventory("/dev/ttyACM4", "/dev/video7")
        selection = LinuxDeviceRoleSelection(
            before.serial[0].key,
            (("right_wrist", before.cameras[0].key),),
        )

        resolved = resolve_linux_role_selection(
            selection,
            after,
            require_serial=True,
            require_cameras=True,
            width=1280,
            height=720,
            fps=60,
        )

        self.assertEqual(resolved.serial.resolved_path, "/dev/ttyACM4")
        self.assertEqual(resolved.cameras[0].path, after.cameras[0].path)
        self.assertEqual(resolved.cameras[0].fps, 60)

    def test_stale_saved_identity_fails_instead_of_selecting_another_device(self):
        before = stable_inventory()
        selection = LinuxDeviceRoleSelection(
            before.serial[0].key,
            (("right_wrist", before.cameras[0].key),),
        )
        after = LinuxDeviceInventory(
            serial=build_serial_candidates({}, ["/dev/ttyACM1"]),
            cameras=build_camera_candidates({}, {}, ["/dev/video0"]),
        )

        with self.assertRaises(MissingLinuxDeviceError):
            resolve_linux_role_selection(
                selection, after, require_serial=True, require_cameras=True
            )

    def test_store_round_trip_is_atomic_and_rejects_transient_paths(self):
        stable = stable_inventory()
        selection = LinuxDeviceRoleSelection(
            stable.serial[0].key,
            (("right_wrist", stable.cameras[0].key),),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = LinuxDeviceRoleStore(Path(directory) / "roles.yaml")
            store.save(selection, stable)
            self.assertEqual(store.load(), selection)

            transient = LinuxDeviceInventory(
                serial=build_serial_candidates({}, ["/dev/ttyACM0"]),
                cameras=build_camera_candidates({}, {}, ["/dev/video0"]),
            )
            unsafe = LinuxDeviceRoleSelection(
                transient.serial[0].key,
                (("right_wrist", transient.cameras[0].key),),
            )
            with self.assertRaisesRegex(ValueError, "transient"):
                store.save(unsafe, transient)

    def test_invalid_role_document_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "roles.yaml"
            path.write_text(
                "version: 1\nserial_key: 3\ncamera_roles:\n  disabled: /dev/video0\n",
                encoding="utf-8",
            )
            self.assertIsNone(LinuxDeviceRoleStore(path).load())


if __name__ == "__main__":
    unittest.main()

import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.instance_guard import (  # noqa: E402
    ERROR_ALREADY_EXISTS,
    MUTEX_NAME,
    acquire_launcher_instance,
    project_mutex_name,
)


class FakeKernel32:
    def __init__(self, handle=123):
        self.handle = handle
        self.created = []
        self.closed = []

    def CreateMutexW(self, security_attributes, initial_owner, name):
        self.created.append((security_attributes, initial_owner, name))
        return self.handle

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


class LauncherInstanceGuardTests(unittest.TestCase):
    def test_project_mutex_name_is_stable_and_checkout_specific(self):
        root = PROJECT_ROOT / "checkout-a"
        self.assertEqual(project_mutex_name(root), project_mutex_name(root))
        self.assertNotEqual(
            project_mutex_name(root), project_mutex_name(PROJECT_ROOT / "checkout-b")
        )
        self.assertTrue(project_mutex_name(root).startswith(r"Local\TeLeRobotLauncher-"))

    def test_non_windows_returns_a_usable_noop_guard(self):
        guard = acquire_launcher_instance(platform="linux")
        self.assertTrue(guard.acquired)
        guard.close()

    def test_windows_acquires_and_releases_named_mutex_once(self):
        kernel32 = FakeKernel32()
        guard = acquire_launcher_instance(
            platform="win32", kernel32=kernel32, get_last_error=lambda: 0
        )

        self.assertTrue(guard.acquired)
        self.assertEqual(kernel32.created, [(None, False, MUTEX_NAME)])
        guard.close()
        guard.close()
        self.assertEqual(kernel32.closed, [123])

    def test_windows_rejects_existing_launcher_and_closes_probe_handle(self):
        kernel32 = FakeKernel32(handle=456)
        guard = acquire_launcher_instance(
            platform="win32",
            kernel32=kernel32,
            get_last_error=lambda: ERROR_ALREADY_EXISTS,
        )

        self.assertIsNone(guard)
        self.assertEqual(kernel32.closed, [456])

    def test_windows_create_mutex_failure_is_reported(self):
        kernel32 = FakeKernel32(handle=0)
        with self.assertRaises(OSError) as caught:
            acquire_launcher_instance(
                platform="win32", kernel32=kernel32, get_last_error=lambda: 5
            )
        self.assertEqual(caught.exception.errno, 5)


if __name__ == "__main__":
    unittest.main()

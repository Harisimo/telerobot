import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from linux_preflight import (  # noqa: E402
    LINUX_REQUIRED_COMMANDS,
    LINUX_REQUIRED_MODULES,
    LINUX_REQUIRED_PORTS,
    LinuxPreflightFacts,
    LinuxPreflightRequirements,
    evaluate_linux_preflight,
)


def ready_facts(**changes):
    values = {
        "system": "Linux",
        "distribution_id": "ubuntu",
        "distribution_version": "24.04.2",
        "python_version": (3, 12, 9),
        "commands": {name: True for name in (*LINUX_REQUIRED_COMMANDS, "v4l2-ctl")},
        "modules": {name: True for name in LINUX_REQUIRED_MODULES},
        "ports_available": {port: True for port in LINUX_REQUIRED_PORTS},
        "certificates_valid": True,
        "serial_candidates": ("arm",),
        "selected_serial_key": "arm",
        "serial_access": True,
        "camera_candidates": ("workspace", "right_wrist"),
        "camera_access": True,
    }
    values.update(changes)
    return LinuxPreflightFacts(**values)


class LinuxPreflightTests(unittest.TestCase):
    def test_supported_real_hardware_profile_is_ready(self):
        report = evaluate_linux_preflight(ready_facts())

        self.assertTrue(report.ready)
        self.assertEqual(report.issues, ())
        self.assertEqual(report.checked_ports, LINUX_REQUIRED_PORTS)

    def test_dummy_no_camera_mode_skips_device_and_v4l2_requirements(self):
        facts = ready_facts(
            commands={name: True for name in LINUX_REQUIRED_COMMANDS},
            serial_candidates=(),
            selected_serial_key=None,
            serial_access=False,
            camera_candidates=(),
            camera_access=False,
        )
        report = evaluate_linux_preflight(
            facts, LinuxPreflightRequirements(dummy_mode=True, no_cameras_mode=True)
        )

        self.assertTrue(report.ready)
        self.assertNotIn("v4l2-ctl", report.checked_commands)

    def test_non_linux_and_wrong_python_fail_explicitly(self):
        report = evaluate_linux_preflight(
            ready_facts(system="Windows", python_version=(3, 13, 1))
        )

        self.assertFalse(report.ready)
        self.assertEqual(
            {issue.code for issue in report.errors},
            {"unsupported_platform", "unsupported_python"},
        )

    def test_untested_distribution_is_warning_not_false_failure(self):
        report = evaluate_linux_preflight(
            ready_facts(distribution_id="debian", distribution_version="13")
        )

        self.assertTrue(report.ready)
        self.assertEqual([issue.code for issue in report.warnings], ["untested_distribution"])

    def test_missing_commands_and_modules_are_all_reported(self):
        report = evaluate_linux_preflight(
            ready_facts(commands={}, modules={})
        )
        codes = {issue.code for issue in report.errors}

        self.assertIn("missing_command_ffmpeg", codes)
        self.assertIn("missing_command_openssl", codes)
        self.assertIn("missing_command_v4l2_ctl", codes)
        self.assertEqual(
            len([code for code in codes if code.startswith("missing_module_")]),
            len(LINUX_REQUIRED_MODULES),
        )

    def test_every_conflicting_port_is_actionable(self):
        report = evaluate_linux_preflight(
            ready_facts(ports_available={port: False for port in LINUX_REQUIRED_PORTS})
        )

        self.assertEqual(
            {issue.code for issue in report.errors},
            {f"port_{port}_unavailable" for port in LINUX_REQUIRED_PORTS},
        )

    def test_running_dashboard_excludes_only_its_own_port(self):
        facts = ready_facts(
            ports_available={8765: False, 8770: False, 8080: True}
        )
        report = evaluate_linux_preflight(
            facts,
            LinuxPreflightRequirements(
                dummy_mode=True,
                no_cameras_mode=True,
                dashboard_running=True,
            ),
        )

        self.assertEqual(report.checked_ports, (8765, 8080))
        self.assertEqual(
            [issue.code for issue in report.errors], ["port_8765_unavailable"]
        )

    def test_invalid_certificate_pair_blocks_startup(self):
        report = evaluate_linux_preflight(ready_facts(certificates_valid=False))

        self.assertEqual([issue.code for issue in report.errors], ["invalid_certificates"])

    def test_real_robot_requires_present_selected_accessible_serial(self):
        missing = evaluate_linux_preflight(
            ready_facts(serial_candidates=(), selected_serial_key=None, serial_access=False)
        )
        ambiguous = evaluate_linux_preflight(
            ready_facts(serial_candidates=("one", "two"), selected_serial_key=None)
        )

        self.assertEqual(
            {issue.code for issue in missing.errors},
            {"serial_device_missing", "serial_permission_denied"},
        )
        self.assertIn("serial_device_ambiguous", {issue.code for issue in ambiguous.errors})

    def test_camera_presence_and_permission_are_separate_failures(self):
        report = evaluate_linux_preflight(
            ready_facts(camera_candidates=(), camera_access=False)
        )

        self.assertEqual(
            {issue.code for issue in report.errors},
            {"camera_device_missing", "camera_permission_denied"},
        )

    def test_invalid_fact_mappings_fail_before_partial_evaluation(self):
        with self.assertRaisesRegex(TypeError, "commands"):
            evaluate_linux_preflight(ready_facts(commands=[]))
        with self.assertRaisesRegex(TypeError, "facts"):
            evaluate_linux_preflight({})


if __name__ == "__main__":
    unittest.main()

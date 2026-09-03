import unittest
from pathlib import Path
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.windows_camera_identities import (  # noqa: E402
    build_camera_identity_query_command,
    camera_identities_changed,
    parse_camera_identity_listing,
    query_windows_camera_identities,
)


class CommandBuilderTests(unittest.TestCase):
    def test_command_is_single_line_non_interactive_powershell(self):
        command = build_camera_identity_query_command()
        self.assertEqual(command[:4], ["powershell", "-NoProfile", "-NonInteractive", "-Command"])
        self.assertEqual(len(command), 5)
        script = command[4]
        self.assertNotIn("\n", script)
        self.assertIn("Get-PnpDevice -PresentOnly", script)
        self.assertIn("'Camera','Image'", script)
        self.assertIn("$_.InstanceId", script)


class ParserTests(unittest.TestCase):
    def test_parses_sorted_unique_instance_ids_split_on_first_pipe(self):
        text = (
            "USB\\VID_0C45&PID_64AB\\6&376DF463&0&2|Integrated Camera\n"
            "USB\\VID_1BCF&PID_2C99\\5&1A2B3C4D&0&3|Webcam|Extra Field\n"
            "USB\\VID_0C45&PID_64AB\\6&376DF463&0&2|Duplicate\n"
        )
        self.assertEqual(
            parse_camera_identity_listing(text),
            [
                "USB\\VID_0C45&PID_64AB\\6&376DF463&0&2",
                "USB\\VID_1BCF&PID_2C99\\5&1A2B3C4D&0&3",
            ],
        )

    def test_skips_blank_and_malformed_lines(self):
        text = (
            "\n"
            "   \n"
            "no separator line\n"
            "|friendly only, empty id\n"
            "USB\\VID_0C45&PID_64AB\\6&376DF463&0&2|Good\n"
        )
        self.assertEqual(
            parse_camera_identity_listing(text),
            ["USB\\VID_0C45&PID_64AB\\6&376DF463&0&2"],
        )

    def test_empty_or_none_text_returns_empty_list(self):
        self.assertEqual(parse_camera_identity_listing(""), [])
        self.assertEqual(parse_camera_identity_listing(None), [])


class QueryTests(unittest.TestCase):
    def test_success_uses_injected_runner_and_parses_output(self):
        calls = []

        def runner(command, timeout):
            calls.append((command, timeout))
            return Mock(
                returncode=0,
                stdout="USB\\VID_0C45&PID_64AB\\6&376DF463&0&2|Camera A\n",
            )

        result = query_windows_camera_identities(
            command_runner=runner, timeout=4.0
        )
        self.assertEqual(result, ["USB\\VID_0C45&PID_64AB\\6&376DF463&0&2"])
        self.assertEqual(calls[0][1], 4.0)
        self.assertEqual(calls[0][0], build_camera_identity_query_command())

    def test_nonzero_exit_returns_empty(self):
        result = query_windows_camera_identities(
            command_runner=lambda _command, _timeout: Mock(returncode=1, stdout="x")
        )
        self.assertEqual(result, [])

    def test_raising_runner_returns_empty(self):
        def boom(_command, _timeout):
            raise OSError("powershell missing")

        self.assertEqual(query_windows_camera_identities(command_runner=boom), [])

    def test_empty_stdout_returns_empty(self):
        result = query_windows_camera_identities(
            command_runner=lambda _command, _timeout: Mock(returncode=0, stdout="")
        )
        self.assertEqual(result, [])


class ChangedDetectionTests(unittest.TestCase):
    def test_removal_is_reported(self):
        changed, removed, added = camera_identities_changed(
            ["A", "B"], ["B"]
        )
        self.assertTrue(changed)
        self.assertEqual(removed, ["A"])
        self.assertEqual(added, [])

    def test_addition_is_reported(self):
        changed, removed, added = camera_identities_changed(
            ["A"], ["A", "B"]
        )
        self.assertTrue(changed)
        self.assertEqual(removed, [])
        self.assertEqual(added, ["B"])

    def test_reorder_only_is_unchanged(self):
        self.assertEqual(
            camera_identities_changed(["A", "B"], ["B", "A"]),
            (False, [], []),
        )

    def test_empty_saved_or_present_is_never_changed(self):
        self.assertEqual(camera_identities_changed([], ["A"]), (False, [], []))
        self.assertEqual(camera_identities_changed(["A"], []), (False, [], []))
        self.assertEqual(camera_identities_changed([], []), (False, [], []))


if __name__ == "__main__":
    unittest.main()

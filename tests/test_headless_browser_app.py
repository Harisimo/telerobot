import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from tests.support import module_available, skip_unless_modules

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if module_available("yaml"):
    from launcher.headless_browser_app import HeadlessBrowserApplication  # noqa: E402
    from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor  # noqa: E402


class FakeAPI:
    def __init__(self, state_store, **kwargs):
        self.state_store = state_store
        self.kwargs = kwargs
        self.address = ("127.0.0.1", 43210)
        self.starts = 0
        self.stops = 0
        self.fail_start = False

    def start(self):
        self.starts += 1
        if self.fail_start:
            raise OSError("bind failed")
        return self.address

    def stop(self):
        self.stops += 1


@skip_unless_modules("yaml", purpose="headless browser application settings tests")
class HeadlessBrowserApplicationTests(unittest.TestCase):
    def _app(self, directory, *, api_factory=FakeAPI, **options):
        supervisor = HeadlessBrowserSupervisor(
            config_path=Path(directory) / "config.yaml",
            launch_server=lambda *_args: True,
            stop_server=lambda _request: None,
        )
        return HeadlessBrowserApplication(
            supervisor,
            api_factory=api_factory,
            command_token="token",
            ssl_context=object(),
            public_base_url=options.pop(
                "public_base_url", "https://robot.test:8770"
            ),
            **options,
        )

    def test_capabilities_reflect_only_configured_links_and_preview_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self._app(directory)
            reads = app.supervisor.supported_reads
            self.assertIn("remote-link", reads)
            self.assertIn("webxr-link", reads)
            self.assertNotIn("camera-previews", reads)
            self.assertNotIn("calibration-export", reads)

            preview_app = self._app(
                directory,
                public_base_url=None,
                camera_preview_provider=lambda _preview_id: None,
            )
            reads = preview_app.supervisor.supported_reads
            self.assertIn("camera-previews", reads)
            self.assertNotIn("remote-link", reads)
            self.assertNotIn("webxr-link", reads)

            export_app = self._app(
                directory, calibration_export_provider=lambda: None
            )
            self.assertIn("calibration-export", export_app.supervisor.supported_reads)

    def test_startup_status_provider_is_passed_to_the_api(self):
        with tempfile.TemporaryDirectory() as directory:
            provider = lambda: {"status": "starting"}
            app = self._app(directory, startup_status_provider=provider)
            self.assertIs(app.api.kwargs["startup_status_provider"], provider)

    def test_malformed_public_url_does_not_advertise_links(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self._app(directory, public_base_url="robot.test:8770")
            reads = app.supervisor.supported_reads
            self.assertNotIn("remote-link", reads)
            self.assertNotIn("webxr-link", reads)

    def test_imports_with_tk_blocked(self):
        script = textwrap.dedent(
            """
            import importlib.abc, sys
            class Block(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path=None, target=None):
                    if name in {'tkinter', 'customtkinter'}:
                        raise ImportError('blocked')
            sys.meta_path.insert(0, Block())
            from launcher import headless_browser_app
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_start_and_stop_are_exactly_once_and_share_api_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self._app(directory)
            self.assertEqual(app.start(), ("127.0.0.1", 43210))
            self.assertEqual(app.start(), ("127.0.0.1", 43210))
            self.assertIs(app.api.state_store, app.supervisor.host.state_store)
            self.assertIs(
                app.api.kwargs["log_buffer"], app.supervisor.host.log_buffer
            )
            self.assertIs(
                app.api.kwargs["command_dispatch"].__self__, app.supervisor
            )
            self.assertEqual(app.api.starts, 1)
            self.assertTrue(app.stop())
            self.assertFalse(app.stop())
            self.assertEqual(app.api.stops, 1)

    def test_api_start_failure_rolls_back_owner(self):
        created = []

        def factory(*args, **kwargs):
            api = FakeAPI(*args, **kwargs)
            api.fail_start = True
            created.append(api)
            return api

        with tempfile.TemporaryDirectory() as directory:
            app = self._app(directory, api_factory=factory)
            with self.assertRaisesRegex(OSError, "bind failed"):
                app.start()
            self.assertFalse(app.started)
            self.assertTrue(app.supervisor.join(1))
            self.assertEqual(created[0].starts, 1)
            self.assertEqual(created[0].stops, 1)

    def test_stop_rejects_non_idle_backend_without_tearing_down_management(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self._app(directory)
            app.start()
            app.supervisor.backend.lifecycle.begin()

            with self.assertRaisesRegex(RuntimeError, "backend is active"):
                app.stop()

            self.assertTrue(app.started)
            self.assertEqual(app.api.stops, 0)
            self.assertTrue(app.supervisor.host.is_running)

            self.assertTrue(app.supervisor.backend.lifecycle.abort())
            self.assertTrue(app.stop())

    def test_shutdown_cancels_processless_start_before_closing_management(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self._app(directory)
            app.start()
            app.supervisor.backend.lifecycle.begin()

            self.assertTrue(app.shutdown(timeout=1))

            self.assertFalse(app.started)
            self.assertEqual(app.api.stops, 1)
            self.assertEqual(
                app.supervisor.backend.lifecycle.snapshot()["status"], "idle"
            )

    def test_shutdown_waits_for_owner_to_consume_processless_start_cancellation(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self._app(directory)
            app.start()
            app.supervisor.backend.lifecycle.begin()

            self.assertTrue(app.shutdown(timeout=1))
            self.assertFalse(app.started)
            self.assertEqual(
                app.supervisor.backend.lifecycle.snapshot()["last_error_code"],
                "start_cancelled",
            )

    def test_snapshot_logs_and_commands_use_shared_supervisor(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self._app(directory)
            app.supervisor.host.log_buffer.append("ready")
            self.assertEqual(app.logs()["entries"][0]["line"], "ready")
            self.assertEqual(app.snapshot(), app.supervisor.host.snapshot())
            response = app.dispatch_command(
                "start", {"command_id": "start-1", "payload": {}}
            )
            self.assertEqual(response["status"], "accepted")


if __name__ == "__main__":
    unittest.main()

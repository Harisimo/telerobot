import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.windows_preflight import check_windows_runtime  # noqa: E402
from launcher.dashboard_assets import (  # noqa: E402
    dashboard_asset_relative_paths,
    validate_dashboard_asset_manifest,
)


class WindowsPreflightTests(unittest.TestCase):
    @staticmethod
    def _program_tree(root: Path) -> None:
        for relative in ("launcher/headless_windows_main.py", *dashboard_asset_relative_paths()):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("placeholder", encoding="utf-8")
        cert = root / "ssl_cert"
        cert.mkdir()
        (cert / "server.crt").write_text("certificate", encoding="utf-8")
        (cert / "server.key").write_text("key", encoding="utf-8")

    def test_ready_installation_checks_only_dashboard_start_requirements(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._program_tree(root)
            with patch("launcher.windows_preflight.ssl.SSLContext.load_cert_chain"):
                result = check_windows_runtime(root, module_available=lambda _name: True)
        self.assertTrue(result.ready)

    def test_missing_module_files_and_certificate_are_actionable(self):
        with tempfile.TemporaryDirectory() as directory:
            result = check_windows_runtime(
                directory, module_available=lambda _name: False
            )
        self.assertFalse(result.ready)
        message = "\n".join(result.failures)
        self.assertIn("PyYAML", message)
        self.assertIn("headless_windows_main.py", message)
        self.assertIn("HTTPS certificates", message)

    def test_mismatched_certificate_pair_is_rejected_before_pythonw_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._program_tree(root)
            with patch(
                "launcher.windows_preflight.ssl.SSLContext.load_cert_chain",
                side_effect=ssl_error(),
            ):
                result = check_windows_runtime(root, module_available=lambda _name: True)
        self.assertIn(
            "Local HTTPS certificate and private key do not match", result.failures
        )

    def test_missing_transitive_dashboard_module_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._program_tree(root)
            (root / "launcher/web_dashboard/app.js").write_text(
                'import "./missing.js";\n', encoding="utf-8"
            )
            with patch("launcher.windows_preflight.ssl.SSLContext.load_cert_chain"):
                result = check_windows_runtime(root, module_available=lambda _name: True)
        self.assertFalse(result.ready)
        self.assertIn("not in the asset manifest", "\n".join(result.failures))

    def test_manifest_follows_side_effect_imports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._program_tree(root)
            (root / "launcher/web_dashboard/app.js").write_text(
                'import "./dashboard_view.js";\n', encoding="utf-8"
            )
            (root / "launcher/web_dashboard/dashboard_view.js").write_text(
                'import "./missing.js";\n', encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "not in the asset manifest"):
                validate_dashboard_asset_manifest(root)


def ssl_error():
    import ssl

    return ssl.SSLError("mismatch")


if __name__ == "__main__":
    unittest.main()

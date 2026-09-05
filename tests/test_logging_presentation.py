"""Presentation-only logging verbosity for ``telerobot.cli``.

``configure_logging_verbosity`` must keep normal mode quiet (root WARNING
plus ERROR suppression for noisy third-party loggers) while leaving debug
mode fully verbose. These tests pin that contract without touching any
motion, capture, or controller behavior.
"""

import logging
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tests.test_cli_startup_cancellation import (  # noqa: E402
    _INSTALLED_STUBS,
    _STUBBED_ROOTS,
    _STUB_CLASS_CACHE,
    _IMPORT_SURFACE,
    _stub_if_missing,
)

# Loggers the suite pins to ERROR in normal mode (subset of the full
# suppression list inside ``configure_logging_verbosity``).
_QUIET_LOGGERS = (
    "aioice",
    "aioice.ice",
    "aiortc",
    "websockets",
    "websockets.server",
    "aiohttp",
    "av",
)


class ConfigureLoggingVerbosityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for name in _IMPORT_SURFACE:
            _stub_if_missing(name)
        from telerobot.cli import configure_logging_verbosity

        cls.configure_logging_verbosity = staticmethod(configure_logging_verbosity)

    @classmethod
    def tearDownClass(cls):
        for name in list(_INSTALLED_STUBS):
            sys.modules.pop(name, None)
        _INSTALLED_STUBS.clear()
        _STUB_CLASS_CACHE.clear()
        _STUBBED_ROOTS.clear()
        for name in [
            key
            for key in list(sys.modules)
            if key == "telerobot" or key.startswith("telerobot.")
        ]:
            sys.modules.pop(name, None)

    def _guard_logging_state(self):
        """Snapshot root handlers/level plus every known logger level."""
        for name in _QUIET_LOGGERS:
            logging.getLogger(name)
        root = logging.getLogger()
        saved_root_level = root.level
        saved_handlers = list(root.handlers)
        saved_levels = {
            name: logger.level
            for name, logger in logging.Logger.manager.loggerDict.items()
            if isinstance(logger, logging.Logger)
        }

        def restore():
            root.setLevel(saved_root_level)
            root.handlers = list(saved_handlers)
            for name, level in saved_levels.items():
                logging.getLogger(name).setLevel(level)

        self.addCleanup(restore)

    def test_normal_mode_warns_and_quiets_noisy_libraries(self):
        self._guard_logging_state()
        self.configure_logging_verbosity(False)

        self.assertEqual(logging.getLogger().level, logging.WARNING)
        for name in _QUIET_LOGGERS:
            with self.subTest(logger=name):
                self.assertEqual(
                    logging.getLogger(name).getEffectiveLevel(), logging.ERROR
                )

    def test_debug_mode_stays_verbose_without_suppression(self):
        self._guard_logging_state()
        # Earlier suites in the same process may have run main() in normal
        # mode (ERROR suppression). Reset the probe to fresh-process state
        # first so this test pins what configure_logging_verbosity(True)
        # itself does: it must not force the logger to ERROR.
        logging.getLogger("aioice").setLevel(logging.NOTSET)
        self.configure_logging_verbosity(True)

        self.assertEqual(logging.getLogger().level, logging.INFO)
        probe = logging.getLogger("aioice")
        self.assertEqual(probe.level, logging.NOTSET)
        self.assertEqual(probe.getEffectiveLevel(), logging.INFO)


if __name__ == "__main__":
    unittest.main()

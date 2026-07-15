import sys
import types
import unittest
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

fake_ctk = types.ModuleType("customtkinter")
fake_ctk.CTk = object
fake_ctk.set_appearance_mode = lambda *_args: None
fake_ctk.set_default_color_theme = lambda *_args: None
sys.modules.setdefault("customtkinter", fake_ctk)
fake_tkinter = types.ModuleType("tkinter")
fake_tkinter.filedialog = types.SimpleNamespace()
sys.modules.setdefault("tkinter", fake_tkinter)

launcher_module = import_module("launcher")
log_filters = import_module("log_filters")


class LauncherUsabilityTests(unittest.TestCase):
    def test_bridge_defaults_to_telerobot_480p_resolution(self):
        app = object.__new__(launcher_module.TelerobotLauncher)

        width, height, fps, quality, overlay = app.get_bridge_ui_settings()

        self.assertEqual((width, height), (640, 480))
        self.assertEqual((fps, quality, overlay), (30, 50, False))
        self.assertEqual(launcher_module.DEFAULT_BRIDGE_RESOLUTION, "640x480")
        self.assertIn("640x480", launcher_module.BRIDGE_RESOLUTIONS)
        self.assertNotIn("1920x1440", launcher_module.BRIDGE_RESOLUTIONS)

    def test_every_bridge_resolution_uses_four_by_three_ratio(self):
        for resolution in launcher_module.BRIDGE_RESOLUTIONS:
            with self.subTest(resolution=resolution):
                width, height = (int(value) for value in resolution.split("x"))
                self.assertEqual(width * 3, height * 4)

    def test_choose_dataset_starts_quick_validation_automatically(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app.datasets_root = PROJECT_ROOT / "datasets"
        app.dataset_path_var = Mock()
        app.ds_status_label = Mock()
        app.update_ai_button_states = Mock()
        app.validate_selected_dataset = Mock()
        app._validate_thread = None

        with patch.object(
            launcher_module.filedialog,
            "askdirectory",
            return_value=str(PROJECT_ROOT / "datasets" / "imported"),
            create=True,
        ):
            app.choose_dataset()

        app.validate_selected_dataset.assert_called_once_with()
        self.assertEqual(app._dataset_validation_state, "not_validated")
        self.assertIn(
            "validating",
            app.ds_status_label.configure.call_args.kwargs["text"].lower(),
        )

    def test_dataset_cannot_change_while_validation_is_running(self):
        app = object.__new__(launcher_module.TelerobotLauncher)
        app._validate_thread = Mock()
        app._validate_thread.is_alive.return_value = True
        app.ds_status_label = Mock()

        with patch.object(
            launcher_module.filedialog, "askdirectory", create=True
        ) as picker:
            app.choose_dataset()

        picker.assert_not_called()
        self.assertIn(
            "already running",
            app.ds_status_label.configure.call_args.kwargs["text"].lower(),
        )

    def test_bus_handoff_and_codec_details_are_debug_only(self):
        details = (
            "Released Camera BUSID 6-1 from WSL for Windows use.",
            "Releasing selected cameras from WSL for Windows Camera Bridge...",
            "Streaming video encoding active (vcodec=auto)",
        )

        for line in details:
            with self.subTest(line=line):
                self.assertTrue(
                    log_filters.should_hide_log_line(line, debug_enabled=False)
                )
                self.assertFalse(
                    log_filters.should_hide_log_line(line, debug_enabled=True)
                )


if __name__ == "__main__":
    unittest.main()

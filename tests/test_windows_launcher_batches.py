import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class WindowsLauncherBatchTests(unittest.TestCase):
    def test_launchers_verify_a_real_python_runtime(self):
        text = (ROOT / "Run_UI.bat").read_text(encoding="utf-8")
        self.assertIn('set "TELEROBOT_PROJECT_ROOT=%~dp0"', text)
        self.assertIn('set "PYTHONPATH=%~dp0"', text)
        self.assertIn('_runtime\\windows-venv\\Scripts\\python.exe', text)
        self.assertIn(
            '"%TELEROBOT_WIN_PY%" -c "import sys; raise SystemExit', text
        )
        self.assertIn(
            'py -3.12 -c "import sys; raise SystemExit', text
        )
        self.assertIn(
            'python -c "import sys; raise SystemExit', text
        )
        self.assertIn("The existing _runtime\\windows-venv is unusable", text)
        self.assertIn("goto :run_py_launcher", text)
        self.assertIn("goto :run_python_launcher", text)
        self.assertEqual(
            text.count('"%TELEROBOT_WIN_PY%" -c "import sys; raise SystemExit'),
            1,
        )
        self.assertEqual(
            text.count('py -3.12 -c "import sys; raise SystemExit'), 1
        )
        self.assertEqual(
            text.count('python -c "import sys; raise SystemExit'), 1
        )
        self.assertIn('if not errorlevel 1 if exist "%TELEROBOT_WIN_PYW%" goto :run_project_venv', text)
        self.assertIn("where pyw.exe", text)
        self.assertIn("where pythonw.exe", text)
        self.assertNotIn('"%TELEROBOT_WIN_PYW%" -c', text)
        self.assertNotIn('pyw -3.12 -c', text)
        self.assertNotIn('pythonw -c', text)
        self.assertIn("Setup_TeLeRobot.bat", text)
        self.assertEqual(
            text.count("-m launcher.windows_preflight"),
            3,
            "Run_UI must invoke preflight as a package module so relative imports work",
        )
        self.assertNotIn("launcher\\windows_preflight.py", text)
        self.assertIn("if errorlevel 1", text)
        self.assertIn(
            "-m launcher.headless_windows_main",
            (ROOT / "Run_UI.bat").read_text(encoding="utf-8"),
        )
        self.assertNotIn(
            "--browser-only", (ROOT / "Run_UI.bat").read_text(encoding="utf-8")
        )
        self.assertIn("if defined TELEROBOT_UI_HIDDEN exit /b 1", text)

    def test_broken_existing_venv_falls_through_before_preflight(self):
        text = (ROOT / "Run_UI.bat").read_text(encoding="utf-8")
        self.assertLess(
            text.index("The existing _runtime\\windows-venv is unusable"),
            text.index("py -3.12 -c"),
        )
        self.assertLess(text.index("goto :run_py_launcher"), text.index("\n:run_project_venv"))
        self.assertIn(
            'if not errorlevel 1 if exist "%TELEROBOT_WIN_PYW%" goto :run_project_venv',
            text,
        )
        self.assertNotIn('"%TELEROBOT_WIN_PYW%" -c', text)
        self.assertLess(
            text.index('"%TELEROBOT_WIN_PY%" -c'),
            text.index('if not errorlevel 1 if exist "%TELEROBOT_WIN_PYW%"'),
        )
        self.assertNotIn(
            'if exist "%TELEROBOT_WIN_PY%" (\n    "%TELEROBOT_WIN_PY%" "%~dp0launcher',
            text,
        )

    def test_setup_preserves_runtime_verifying_templates(self):
        setup = (ROOT / "install" / "setup_windows.ps1").read_text(
            encoding="utf-8-sig"
        )
        self.assertIn("launcher_templates\\Run_UI.bat", setup)
        self.assertNotIn("launcher_templates\\Run_Desktop_UI.bat", setup)
        template = ROOT / "install" / "launcher_templates" / "Run_UI.bat"
        self.assertEqual(
            (ROOT / "Run_UI.bat").read_text(encoding="utf-8"),
            template.read_text(encoding="utf-8"),
        )
        self.assertIn('py -3.12 -c "import sys; raise SystemExit', template.read_text(encoding="utf-8"))
        self.assertIn(
            "-m launcher.headless_windows_main",
            (ROOT / "install" / "launcher_templates" / "Run_UI.bat").read_text(
                encoding="utf-8"
            ),
        )
        self.assertNotIn("@echo off", setup)
        self.assertIn("setup_last_error.log", setup)
        self.assertIn("setup is safe to rerun", setup)
        self.assertIn("Test-WindowsVenvUsable", setup)
        self.assertIn("Remove-StaleWindowsVenv", setup)
        self.assertIn("Resolve-Path -LiteralPath $VenvPath", setup)
        self.assertIn('Join-Path $resolvedRuntime "windows-venv"', setup)
        self.assertIn("Remove-Item -LiteralPath $actualVenv -Recurse -Force", setup)
        self.assertLess(
            setup.index("Remove-StaleWindowsVenv -VenvPath $WinVenv"),
            setup.index('cmd /c "$PythonCmd -m venv'),
        )
        self.assertLess(
            setup.index("\nEnsure-WindowsPython\n"),
            setup.index("\nWrite-Step \"Creating the dedicated Windows launcher environment\""),
        )
        self.assertIn("Updated Run_UI.vbs no-console launcher", setup)
        self.assertFalse((ROOT / "Run_Desktop_UI.bat").exists())
        self.assertFalse((ROOT / "Run_Headless_UI_Experimental.bat").exists())

    def test_no_console_launcher_is_template_driven_and_error_preserving(self):
        root_vbs = (ROOT / "Run_UI.vbs").read_text(encoding="utf-8")
        template_vbs = (ROOT / "install" / "launcher_templates" / "Run_UI.vbs").read_text(
            encoding="utf-8"
        )
        self.assertEqual(root_vbs, template_vbs)
        self.assertIn('"cmd.exe /d /c call "', root_vbs)
        self.assertIn("QuoteCommandArgument(batchPath)", root_vbs)
        self.assertIn('shell.Run(command, 0, True)', root_vbs)
        self.assertIn('shell.Environment("Process")("TELEROBOT_UI_HIDDEN")', root_vbs)
        self.assertIn("Run Run_UI.bat directly to see the full diagnostic", root_vbs)
        self.assertNotIn("run_ui_last_error.log", root_vbs)
        self.assertNotIn("ReadDiagnostic", root_vbs)

    def test_background_python_does_not_inherit_wrapper_diagnostic_log(self):
        text = (ROOT / "Run_UI.bat").read_text(encoding="utf-8")
        launch_lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip().lower().startswith("start \"\"")
        ]
        self.assertEqual(len(launch_lines), 3)
        self.assertTrue(all(line.endswith(">nul 2>nul") for line in launch_lines))

    def test_setup_and_uninstall_are_ownership_symmetric(self):
        setup = (ROOT / "install" / "setup_windows.ps1").read_text(
            encoding="utf-8-sig"
        )
        uninstall = (ROOT / "install" / "uninstall_windows.ps1").read_text(
            encoding="utf-8-sig"
        )
        self.assertIn("install_state.json", setup)
        self.assertIn('platform = "windows_wsl"', setup)
        self.assertIn('state.platform -ne "windows_wsl"', uninstall)
        self.assertIn("windows-venv", setup)
        for field in (
            "windows_python_installed",
            "usbipd_installed",
            "ubuntu_installed",
            "selected_wsl_distro",
            "previous_default_wsl_distro",
            "default_wsl_changed",
            "wslconfig_content_base64",
            "wslconfig_changed",
            "firewall_rules_created",
            "wsl_packages_installed",
            "certificate_trust_created",
            "trusted_certificate_thumbprint",
        ):
            self.assertIn(field, setup)
            self.assertIn(field, uninstall)
        self.assertNotIn('$PythonCmd -m pip install', setup)

        self.assertIn("Stop-TeLeRobotProcesses", uninstall)
        self.assertIn("launcher\\.headless_windows_main", uninstall)
        self.assertIn("pkill -f '[t]elerobot\\.cli'", uninstall)
        self.assertIn('foreach ($name in @("config.yaml", "runtime_settings.yaml"))', uninstall)
        self.assertIn("usbipd unbind --busid", uninstall)
        self.assertIn("Restored the original .wslconfig exactly", uninstall)
        self.assertIn("previous_default_wsl_distro", uninstall)
        self.assertIn("firewall_rules_created", uninstall)
        self.assertIn("wsl_packages_installed", uninstall)
        self.assertNotIn("pip uninstall", uninstall)
        self.assertIn("Optional TeLeRobot user-data removal", uninstall)
        self.assertIn("Install-TrustedCertificate", setup)
        self.assertIn('"Root"', setup)
        self.assertIn("StoreLocation]::CurrentUser", setup)
        self.assertIn("Remove-OwnedTrustedCertificate $state", uninstall)
        self.assertIn("certificate_trust_created", uninstall)
        self.assertIn("trusted_certificate_thumbprint", uninstall)
        self.assertIn('rm -rf -- "$HOME/telerobot_outputs"', uninstall)
        self.assertIn(
            'rm -rf -- "$HOME/.cache/huggingface/lerobot/calibration/robots/so_follower"',
            uninstall,
        )
        self.assertIn("Refusing to remove an unexpected datasets path", uninstall)
        self.assertIn("Type the distro name exactly to confirm", uninstall)
        self.assertIn("Preserving $distro because WSL training outputs or calibration were kept", uninstall)
        self.assertLess(
            uninstall.index("winget uninstall -e --id Python.Python.3.12"),
            uninstall.index("Remove-GeneratedProjectState", uninstall.index("Write-Host \"TeLeRobot uninstall\"")),
        )
        self.assertIn("The source code is always preserved", uninstall)
        self.assertIn("the source code was preserved", uninstall)

    def test_setup_installs_only_missing_wsl_system_packages(self):
        setup = (ROOT / "install" / "setup_windows.ps1").read_text(
            encoding="utf-8-sig"
        )

        self.assertIn("dpkg-query -s $package", setup)
        self.assertIn('Status: install ok installed', setup)
        self.assertIn("$missingWslPackages.Count -gt 0", setup)
        self.assertIn("sudo apt-get install -y $missingPackageList", setup)
        self.assertIn("All declared WSL system packages are already installed", setup)

    def test_platform_entrypoints_preserve_failures_and_name_their_scope(self):
        setup_wrapper = (ROOT / "Setup_TeLeRobot.bat").read_text(encoding="utf-8")
        uninstall_wrapper = (ROOT / "Uninstall_TeLeRobot.bat").read_text(encoding="utf-8")

        self.assertIn('not "%OS%"=="Windows_NT"', setup_wrapper)
        self.assertIn("Windows + WSL edition only", setup_wrapper)
        self.assertIn("exit /b %SETUP_EXIT%", setup_wrapper)
        self.assertIn('not "%OS%"=="Windows_NT"', uninstall_wrapper)
        self.assertIn("Windows + WSL edition only", uninstall_wrapper)
        self.assertIn("exit /b %UNINSTALL_EXIT%", uninstall_wrapper)


if __name__ == "__main__":
    unittest.main()

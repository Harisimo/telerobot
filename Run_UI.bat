@echo off
cd /d "%~dp0"

rem Make the active checkout explicit.  This prevents a stale PYTHONPATH or
rem package installed from a neighboring telerobot-fork from winning module
rem resolution when this launcher is opened from another shortcut.
set "TELEROBOT_PROJECT_ROOT=%~dp0"
set "PYTHONPATH=%~dp0"

set "TELEROBOT_WIN_PY=%~dp0_runtime\windows-venv\Scripts\python.exe"
set "TELEROBOT_WIN_PYW=%~dp0_runtime\windows-venv\Scripts\pythonw.exe"

rem A venv executable can remain on disk after its base Python is removed.
rem Validate one real interpreter, then require the matching windowless launcher
rem file before trusting the project environment.  pythonw shares the venv's
rem interpreter installation; preflight and start still provide failure diagnostics.
if exist "%TELEROBOT_WIN_PY%" (
    "%TELEROBOT_WIN_PY%" -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3,12) else 1)" >nul 2>nul
    if not errorlevel 1 if exist "%TELEROBOT_WIN_PYW%" goto :run_project_venv
    echo [WARN] The existing _runtime\windows-venv is unusable; trying system Python 3.12.
)

py -3.12 -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3,12) else 1)" >nul 2>nul
if not errorlevel 1 (
    where pyw.exe >nul 2>nul
    if not errorlevel 1 goto :run_py_launcher
    echo [WARN] py.exe found Python 3.12, but pyw.exe is unavailable; trying python.exe.
)

python -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3,12) else 1)" >nul 2>nul
if not errorlevel 1 (
    where pythonw.exe >nul 2>nul
    if not errorlevel 1 goto :run_python_launcher
    echo [WARN] python.exe found Python 3.12, but pythonw.exe is unavailable.
)

echo [ERROR] No working Windows Python 3.12 runtime was found.
echo Repair the installation by running Setup_TeLeRobot.bat, then retry.
goto :launch_failed

:run_project_venv
"%TELEROBOT_WIN_PY%" "%~dp0launcher\windows_preflight.py"
if errorlevel 1 (
    echo [ERROR] TeLeRobot Windows preflight failed in the project environment.
    goto :launch_failed
)
start "" "%TELEROBOT_WIN_PYW%" -m launcher.headless_windows_main >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Could not start the TeLeRobot Windows supervisor.
    goto :launch_failed
)
exit /b 0

:run_py_launcher
py -3.12 "%~dp0launcher\windows_preflight.py"
if errorlevel 1 (
    echo [ERROR] TeLeRobot Windows preflight failed with system Python 3.12.
    goto :launch_failed
)
start "" pyw -3.12 -m launcher.headless_windows_main >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Could not start the TeLeRobot Windows supervisor.
    goto :launch_failed
)
exit /b 0

:run_python_launcher
python "%~dp0launcher\windows_preflight.py"
if errorlevel 1 (
    echo [ERROR] TeLeRobot Windows preflight failed with python.exe.
    goto :launch_failed
)
start "" pythonw -m launcher.headless_windows_main >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Could not start the TeLeRobot Windows supervisor.
    goto :launch_failed
)
exit /b 0

:launch_failed
if defined TELEROBOT_UI_HIDDEN exit /b 1
pause
exit /b 1

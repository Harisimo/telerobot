@echo off
cd /d "%~dp0"

set "TELEROBOT_WIN_PY=%~dp0_runtime\windows-venv\Scripts\python.exe"
set "TELEROBOT_WIN_PYW=%~dp0_runtime\windows-venv\Scripts\pythonw.exe"

if exist "%TELEROBOT_WIN_PY%" (
    "%TELEROBOT_WIN_PY%" "%~dp0launcher\windows_preflight.py"
    if errorlevel 1 (
        pause
        exit /b 1
    )
    start "" "%TELEROBOT_WIN_PYW%" -m launcher.headless_windows_main
    exit /b
)

py -3.12 -c "import sys" >nul 2>nul
if %errorlevel%==0 (
    py -3.12 "%~dp0launcher\windows_preflight.py"
    if errorlevel 1 (
        pause
        exit /b 1
    )
    start "" pyw -3.12 -m launcher.headless_windows_main
    exit /b
)

python -c "import sys" >nul 2>nul
if %errorlevel%==0 (
    python "%~dp0launcher\windows_preflight.py"
    if errorlevel 1 (
        pause
        exit /b 1
    )
    start "" pythonw -m launcher.headless_windows_main
    exit /b
)

echo The dedicated TeLeRobot Windows environment was not found.
echo Run Setup_TeLeRobot.bat to repair the Windows launcher runtime.
pause
exit /b 1

@echo off
setlocal
cd /d "%~dp0"

if /I not "%OS%"=="Windows_NT" (
    echo ERROR: Setup_TeLeRobot.bat installs the Windows + WSL edition only.
    echo On native Linux, run ./Setup_TeLeRobot_Linux.sh instead.
    pause
    exit /b 1
)

powershell -ExecutionPolicy Bypass -File "%~dp0install\setup_windows.ps1"
set "SETUP_EXIT=%ERRORLEVEL%"
pause
exit /b %SETUP_EXIT%

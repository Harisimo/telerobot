@echo off
setlocal
cd /d "%~dp0"

if /I not "%OS%"=="Windows_NT" (
    echo ERROR: Uninstall_TeLeRobot.bat removes the Windows + WSL edition only.
    echo On native Linux, run ./Uninstall_TeLeRobot_Linux.sh instead.
    pause
    exit /b 1
)

powershell -ExecutionPolicy Bypass -File "%~dp0install\uninstall_windows.ps1"
set "UNINSTALL_EXIT=%ERRORLEVEL%"
pause
exit /b %UNINSTALL_EXIT%

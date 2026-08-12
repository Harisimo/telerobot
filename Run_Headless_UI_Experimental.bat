@echo off
cd /d "%~dp0"

echo TeLeRobot experimental Tk-free dashboard
echo Current scope: experimental browser supervisor and Windows camera roles.
echo Use Run_UI.bat if this experimental path has any issue.
echo.

py -3 -c "import sys" >nul 2>nul
if %errorlevel%==0 (
    start "" pyw -3 "%~dp0launcher\headless_windows_main.py"
    exit /b
)

python -c "import sys" >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0launcher\headless_windows_main.py"
    exit /b
)

echo A working Windows Python 3 runtime was not found.
echo Run Setup_TeLeRobot.bat to repair the Windows launcher runtime.
pause
exit /b 1

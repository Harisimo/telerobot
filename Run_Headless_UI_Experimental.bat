@echo off
cd /d "%~dp0"

echo TeLeRobot Tk-free dashboard compatibility launcher
echo Run_UI.bat now uses the same entrypoint.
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

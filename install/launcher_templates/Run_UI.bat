@echo off
cd /d "%~dp0"

py -3 -c "import sys" >nul 2>nul
if %errorlevel%==0 (
    start "" pyw -3 "%~dp0launcher\launcher.py" --browser-only
    exit /b
)

python -c "import sys" >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0launcher\launcher.py" --browser-only
    exit /b
)

echo A working Windows Python 3 runtime was not found.
echo Run Setup_TeLeRobot.bat to repair the Windows launcher runtime.
pause
exit /b 1

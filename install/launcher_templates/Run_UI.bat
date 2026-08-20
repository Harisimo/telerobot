@echo off
cd /d "%~dp0"

py -3 -c "import sys" >nul 2>nul
if %errorlevel%==0 (
    py -3 "%~dp0launcher\windows_preflight.py"
    if errorlevel 1 (
        pause
        exit /b 1
    )
    start "" pyw -3 "%~dp0launcher\headless_windows_main.py"
    exit /b
)

python -c "import sys" >nul 2>nul
if %errorlevel%==0 (
    python "%~dp0launcher\windows_preflight.py"
    if errorlevel 1 (
        pause
        exit /b 1
    )
    start "" pythonw "%~dp0launcher\headless_windows_main.py"
    exit /b
)

echo A working Windows Python 3 runtime was not found.
echo Run Setup_TeLeRobot.bat to repair the Windows launcher runtime.
pause
exit /b 1

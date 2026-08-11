@echo off
cd /d "%~dp0"

echo TeLeRobot experimental Tk-free dashboard
echo Current scope: experimental browser supervisor and Windows camera roles.
echo Use Run_UI.bat if this experimental path has any issue.
echo.

where pyw >nul 2>nul
if %errorlevel%==0 (
    start "" pyw -3 "%~dp0launcher\headless_windows_main.py"
    exit /b
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0launcher\headless_windows_main.py"
    exit /b
)

where py >nul 2>nul
if %errorlevel%==0 (
    start "" py -3 "%~dp0launcher\headless_windows_main.py"
    exit /b
)

where python >nul 2>nul
if %errorlevel%==0 (
    start "" python "%~dp0launcher\headless_windows_main.py"
    exit /b
)

echo Python launcher not found.
pause
exit /b 1

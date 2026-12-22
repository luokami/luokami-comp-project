@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Missing local .venv. Install requirements.txt first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 check_device.py --online
set "RESULT=%ERRORLEVEL%"
pause
exit /b %RESULT%

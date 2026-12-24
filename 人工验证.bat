@echo off
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" -B -X utf8 scripts\manual_verify.py
if errorlevel 1 pause

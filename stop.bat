@echo off
setlocal
set "OPTIONS="
if /i "%~1"=="-DryRun" set "OPTIONS=-DryRun"
if /i "%~1"=="/dryrun" set "OPTIONS=-DryRun"
if /i "%~1"=="--dry-run" set "OPTIONS=-DryRun"
if not "%~1"=="" if not defined OPTIONS exit /b 2
if not "%~2"=="" exit /b 2
powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0scripts\stop-project.ps1" %OPTIONS%
exit /b %ERRORLEVEL%

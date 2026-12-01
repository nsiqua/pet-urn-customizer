@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\bootstrap_and_run.ps1"
if errorlevel 1 (
    echo.
    echo Pet Urn Customizer exited with an error. Press any key to close...
    pause >nul
)

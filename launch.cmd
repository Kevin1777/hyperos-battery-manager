@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" battery_manager.py --gui
) else (
    python battery_manager.py --gui
)
if errorlevel 1 pause

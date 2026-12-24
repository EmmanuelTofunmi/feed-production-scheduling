@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo The virtual environment is missing. Follow the setup instructions in README.md.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" feed_scheduling_dashboard.py
if errorlevel 1 pause

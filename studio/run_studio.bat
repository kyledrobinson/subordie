@echo off
REM SuborDie Studio - runs beside the live app (which stays on 5555).
cd /d "%~dp0"
echo Starting SuborDie Studio on http://127.0.0.1:5556 ...
python studio.py
pause

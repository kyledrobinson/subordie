@echo off
REM ============================================================
REM SubOrDie server launcher - safe to run repeatedly.
REM Skips startup if something is already listening on :5555.
REM Register with Task Scheduler (daily 9:50 AM) or shell:startup.
REM
REM CHANGE LOG:
REM   - Now logs everything (stdout + stderr + tracebacks) to
REM     config\server_log.txt so a silent failure is no longer silent.
REM   - Waits for PostgreSQL (port 5432) to accept connections before
REM     launching serve.py, up to 60s, so an early Task Scheduler fire
REM     doesn't race Postgres's own startup.
REM   - Uses "%~dp0" throughout so it works regardless of working dir.
REM ============================================================
cd /d "%~dp0"

set LOGDIR=%~dp0config
set LOGFILE=%LOGDIR%\server_log.txt
if not exist "%LOGDIR%" mkdir "%LOGDIR%"

echo. >> "%LOGFILE%"
echo ============================================================ >> "%LOGFILE%"
echo [%date% %time%] start_subordie.bat invoked >> "%LOGFILE%"

netstat -ano | findstr "LISTENING" | findstr ":5555" >nul
if %errorlevel%==0 (
    echo [%date% %time%] Already running on port 5555 - nothing to do. >> "%LOGFILE%"
    echo SubOrDie already running on port 5555.
    exit /b 0
)

echo [%date% %time%] Waiting for PostgreSQL on 5432... >> "%LOGFILE%"
set /a WAITED=0
:waitpg
netstat -ano | findstr "LISTENING" | findstr ":5432" >nul
if %errorlevel%==0 goto pgready
if %WAITED% geq 60 (
    echo [%date% %time%] WARNING: Postgres still not listening after 60s - launching anyway. >> "%LOGFILE%"
    goto pgready
)
timeout /t 2 /nobreak >nul
set /a WAITED+=2
goto waitpg
:pgready
echo [%date% %time%] Postgres check done after %WAITED%s wait. Launching serve.py... >> "%LOGFILE%"

where python >> "%LOGFILE%" 2>&1
python --version >> "%LOGFILE%" 2>&1

REM Launch minimized but pipe all output (including tracebacks) into the log,
REM so a crash on import or bootstrap() is no longer invisible.
start "SubOrDie" /min cmd /c "python serve.py >> "%LOGFILE%" 2>&1"

echo [%date% %time%] Launch command issued. Check %LOGFILE% for server output. >> "%LOGFILE%"

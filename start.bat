@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

REM Keep this .bat file pure ASCII so cmd.exe never misparses Chinese in ANSI/GBK mode.
REM Friendly Chinese messages are printed by bootstrap.py / app.py.

set "RUNNER="
if exist "%~dp0.venv\Scripts\python.exe" set "RUNNER=%~dp0.venv\Scripts\python.exe"
if not defined RUNNER ( where python >nul 2>nul && set "RUNNER=python" )
if not defined RUNNER ( where py >nul 2>nul && set "RUNNER=py" )

if not defined RUNNER (
    echo [ERROR] No Python found on this PC. Please install 64-bit Python 3.12 first:
    echo         https://www.python.org/downloads/release/python-31210/
    echo         Remember to check "Add python.exe to PATH" during installation.
    pause
    exit /b 1
)

set "PYW="
for /f "delims=" %%P in ('"%RUNNER%" bootstrap.py') do set "PYW=%%P"
if errorlevel 1 (
    pause
    exit /b 1
)
if not defined PYW (
    echo [ERROR] Failed to locate a suitable Python interpreter.
    pause
    exit /b 1
)

start "" "%PYW%" app.py %*
exit /b 0

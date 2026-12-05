@echo off
REM ============================================================
REM  FastDownloader - Speed benchmark (no GUI)
REM  Usage: speedtest.bat [seconds] [connections] [URL]
REM  Example: speedtest.bat 30 64
REM  Keep this file ASCII-only (cmd.exe parses .bat in OEM codepage).
REM ============================================================
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] python not found.
    pause
    exit /b 1
)

python -c "import requests" >nul 2>nul
if errorlevel 1 (
    echo [INFO] Installing dependency ...
    python -m pip install -r requirements.txt
)

python -u speedtest.py %1 %2 %3
echo.
pause
endlocal

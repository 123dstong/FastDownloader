@echo off
REM ============================================================
REM  FastDownloader - Run tests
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

echo [TEST] Running all unit + integration tests ...
echo.
python -m unittest discover -s tests -v
set CODE=%errorlevel%
echo.
if "%CODE%"=="0" (
    echo [RESULT] ALL TESTS PASSED
) else (
    echo [RESULT] Some tests FAILED - see output above
)
pause
exit /b %CODE%

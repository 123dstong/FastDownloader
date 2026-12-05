@echo off
REM ============================================================
REM  FastDownloader - Launcher (Windows)
REM  Double-click this file to run the GUI.
REM
REM  NOTE: keep this file ASCII-only. cmd.exe parses .bat in the
REM        OEM codepage; UTF-8 Chinese comments break parsing.
REM ============================================================
setlocal enabledelayedexpansion
cd /d "%~dp0"
title FastDownloader

REM ---- 1. locate a real Python (skip the Microsoft Store stub) ----
set "PYEXE="
for %%C in (python.exe python3.exe) do (
    for /f "delims=" %%P in ('where %%C 2^>nul') do (
        if not defined PYEXE (
            echo !%%P! | find /i "WindowsApps" | find /i "python.exe" >nul
            if errorlevel 1 (
                "%%P" -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
                if not errorlevel 1 set "PYEXE=%%P"
            )
        )
    )
)
if not defined PYEXE (
    for %%C in (py.exe) do (
        for /f "delims=" %%P in ('where %%C 2^>nul') do (
            if not defined PYEXE (
                "%%P" -3 -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
                if not errorlevel 1 set "PYEXE=%%P"
                set "PYEXE=%%P"
                set "PYFLAG=-3"
            )
        )
    )
)
if not defined PYEXE (
    echo.
    echo [ERROR] No usable Python 3.10+ found.
    echo         - Install from https://www.python.org/downloads/
    echo         - Tick "Add python.exe to PATH" during setup
    echo         - Close the Microsoft Store alias if it keeps stealing the command
    echo.
    pause
    exit /b 1
)
echo [INFO] Using: %PYEXE% %PYFLAG%

REM ---- 2. dependencies ----
"%PYEXE%" %PYFLAG% -c "import requests" >nul 2>nul
if errorlevel 1 (
    echo [INFO] Installing requests ...
    "%PYEXE%" %PYFLAG% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] pip install failed. Run manually:
        echo         %PYEXE% %PYFLAG% -m pip install -r requirements.txt
        pause
        exit /b 1
    )
)

REM ---- 2b. optional: cryptography (browser cookie auto-read) ----
"%PYEXE%" %PYFLAG% -c "import cryptography" >nul 2>nul
if errorlevel 1 (
    echo [INFO] Installing cryptography (for browser cookie auto-read) ...
    "%PYEXE%" %PYFLAG% -m pip install cryptography >nul 2>nul
    if errorlevel 1 (
        echo [WARN] cryptography install failed - browser cookie auto-read disabled.
    )
)

REM ---- 3. sanity check: can we import the app? ----
"%PYEXE%" %PYFLAG% -c "import tkinter, requests, gui, downloader, models" >nul 2>nul
if errorlevel 1 (
    echo.
    echo [ERROR] Startup check failed. Details:
    "%PYEXE%" %PYFLAG% -c "import tkinter, requests, gui, downloader, models"
    echo.
    echo Common fixes:
    echo   - tkinter missing: re-install Python and tick "tcl/tk and IDLE"
    echo   - requests missing: %PYEXE% %PYFLAG% -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

REM ---- 4. run ----
echo [START] FastDownloader ...
"%PYEXE%" %PYFLAG% main.py
set "CODE=%errorlevel%"
if not "%CODE%"=="0" (
    echo.
    echo [ERROR] Program exited with code %CODE%.
    pause
)
endlocal

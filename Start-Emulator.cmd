@echo off
setlocal
title Ninebot 4.3-inch TFT Universal QEMU Emulator
cd /d "%~dp0"

set "PY_EXE="
if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" (
    set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
) else (
    where python.exe >nul 2>&1
    if not errorlevel 1 (
        set "PY_EXE=python.exe"
    )
)

if "%PY_EXE%"=="" (
    echo [ERROR] Python 3.10+ not found in PATH. Please install Python 3 and run:
    echo   pip install -r requirements.txt
    pause
    exit /b 1
)

set "PYTHONUTF8=0"
if "%~1"=="" (
    "%PY_EXE%" -m emulator.cli --gui
) else (
    "%PY_EXE%" -m emulator.cli --gui "%~1" %2 %3 %4 %5 %6 %7 %8 %9
)
set "RC=%errorlevel%"
if not "%RC%"=="0" (
    echo.
    echo [ERROR] Emulator exited with code %RC%.
    pause
)
exit /b %RC%

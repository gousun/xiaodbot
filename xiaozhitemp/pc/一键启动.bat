@echo off
setlocal
cd /d "%~dp0"

:: Port already in use -> a UI instance is already running; do not start a second one.
netstat -ano | findstr /C:":8765" | findstr /C:"LISTENING" >nul
if not errorlevel 1 (
    echo [INFO] Port 8765 is already in use. A UI window is running - use that one.
    pause
    exit /b 0
)

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH. Install Python 3.10+ first.
    pause
    exit /b 1
)

python -c "import websockets" >nul 2>nul
if errorlevel 1 (
    echo [INFO] Installing dependencies...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] pip install failed.
        pause
        exit /b 1
    )
)

python ui.py %*
set ERR=%ERRORLEVEL%
if not "%ERR%"=="0" pause
exit /b %ERR%

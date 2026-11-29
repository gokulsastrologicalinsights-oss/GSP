@echo off
setlocal
title Gokul Social Publisher (GSP) - Development
cd /d "%~dp0"

set "GSP_DB_PATH=%~dp0gsp.db"

echo ============================================
echo   Gokul Social Publisher (GSP) - Development
echo ============================================
echo.

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [ERROR] Python is not installed or not in PATH.
    pause
    exit /b 1
)

echo Checking dependencies...
python -c "import fastapi, uvicorn" >nul 2>nul
if %errorlevel% neq 0 (
    echo Installing required Python packages...
    python -m pip install -r requirements.txt
    if %errorlevel% neq 0 (
        echo [ERROR] Failed to install requirements.
        pause
        exit /b 1
    )
)

echo.
python gsp_launcher.py --app-port 8088 --media-port 8091

pause

@echo off
setlocal EnableExtensions
chcp 65001 >nul

set "PROJECT_DIR=%~dp0"
if "%PROJECT_DIR:~-1%"=="\" set "PROJECT_DIR=%PROJECT_DIR:~0,-1%"
cd /d "%PROJECT_DIR%"

echo ======================================================================
echo   Futures Data Downloader ^& SMC/ORB Backtest Pro Launcher
echo ======================================================================
echo.

set "PY_CMD="

if exist "%PROJECT_DIR%\.venv\Scripts\python.exe" (
    set "PY_CMD=%PROJECT_DIR%\.venv\Scripts\python.exe"
    echo [INFO] Detected virtual environment: .venv
    goto :FOUND_PY
)

if exist "%PROJECT_DIR%\venv\Scripts\python.exe" (
    set "PY_CMD=%PROJECT_DIR%\venv\Scripts\python.exe"
    echo [INFO] Detected virtual environment: venv
    goto :FOUND_PY
)

where python >nul 2>&1
if %errorlevel% equ 0 (
    python -c "import fastapi, uvicorn, shioaji" >nul 2>&1
    if not errorlevel 1 (
        set "PY_CMD=python"
        echo [INFO] Using system Python with required packages installed.
        goto :FOUND_PY
    )
)

echo [INFO] Environment not set up yet. Starting one-click installer...
echo.
call "%PROJECT_DIR%\install.bat" --no-launch
if errorlevel 1 (
    echo.
    echo [ERROR] Auto-installation failed. Please run install.bat manually.
    echo.
    pause
    exit /b 1
)

if exist "%PROJECT_DIR%\.venv\Scripts\python.exe" (
    set "PY_CMD=%PROJECT_DIR%\.venv\Scripts\python.exe"
    echo [INFO] Using newly installed virtual environment: .venv
    goto :FOUND_PY
)

echo [ERROR] Python environment is still unavailable after installation.
echo.
pause
exit /b 1

:FOUND_PY
echo [INFO] Python interpreter: "%PY_CMD%"
"%PY_CMD%" --version
echo.

:: Check .env configuration file
if not exist "%PROJECT_DIR%\.env" (
    if exist "%PROJECT_DIR%\.env.example" (
        echo [WARN] .env not found. Copying from .env.example...
        copy /Y "%PROJECT_DIR%\.env.example" "%PROJECT_DIR%\.env" >nul
        echo [WARN] Created .env file. Please configure your Shioaji API keys in the web dashboard.
    )
)

:: Check and cleanup Port 8000 if occupied by a previous process
for /f "tokens=5" %%a in ('netstat -aon ^| findstr ":8000" ^| findstr "LISTENING"') do (
    echo [WARN] Port 8000 occupied by PID %%a, terminating lingering process...
    taskkill /F /PID %%a >nul 2>&1
)

echo.
echo ======================================================================
echo   Server URL  : http://127.0.0.1:8000/
echo   SMC Terminal: http://127.0.0.1:8000/live
echo   ORB Terminal: http://127.0.0.1:8000/orb_terminal
echo ======================================================================
echo.

:: Open default browser after 2 seconds in background
start "" cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8000/"

:: Launch FastAPI / Uvicorn server
"%PY_CMD%" app/main.py

if %errorlevel% neq 0 (
    echo.
    echo ======================================================================
    echo   [ERROR] Server exited with error code %errorlevel%
    echo ======================================================================
) else (
    echo.
    echo [INFO] Server stopped normally.
)

echo.
pause

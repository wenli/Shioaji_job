@echo off
setlocal EnableExtensions
chcp 65001 >nul

set "PROJECT_DIR=%~dp0"
if "%PROJECT_DIR:~-1%"=="\" set "PROJECT_DIR=%PROJECT_DIR:~0,-1%"
cd /d "%PROJECT_DIR%"

set "NO_LAUNCH=0"
set "NO_SHORTCUT=0"
:PARSE_ARGS
if "%~1"=="" goto :ARGS_DONE
if /I "%~1"=="--no-launch" set "NO_LAUNCH=1"
if /I "%~1"=="--no-shortcut" set "NO_SHORTCUT=1"
shift
goto :PARSE_ARGS
:ARGS_DONE

echo ======================================================================
echo   Futures SMC Pro - One-Click Installer / Repair Tool
echo ======================================================================
echo [INFO] Project Directory: "%PROJECT_DIR%"
echo.

set "TOOLS_DIR=%PROJECT_DIR%\.tools"
set "LOCAL_UV_DIR=%TOOLS_DIR%\uv"
set "LOCAL_UV=%LOCAL_UV_DIR%\uv.exe"
set "UV_PYTHON_INSTALL_DIR=%TOOLS_DIR%\python"
set "VENV_DIR=%PROJECT_DIR%\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "UV_CMD="

:: Step 1: Locate or download uv
echo [Step 1/6] Checking uv package manager...
if exist "%LOCAL_UV%" (
    set "UV_CMD=%LOCAL_UV%"
    echo [OK] Found project-local uv: "%LOCAL_UV%"
    goto :UV_READY
)

for /f "delims=" %%I in ('where uv 2^>nul') do (
    if not defined UV_CMD set "UV_CMD=%%I"
)
if defined UV_CMD (
    echo [OK] Found system uv: "%UV_CMD%"
    goto :UV_READY
)

echo [INFO] uv not found. Downloading standalone uv into .tools\uv ...
if not exist "%LOCAL_UV_DIR%" mkdir "%LOCAL_UV_DIR%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $zip=Join-Path $env:TEMP 'uv_installer.zip'; $ext=Join-Path $env:TEMP 'uv_extract'; if (Test-Path $ext) { Remove-Item $ext -Recurse -Force }; Invoke-WebRequest -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile $zip -UseBasicParsing; Expand-Archive -Path $zip -DestinationPath $ext -Force; $found=Get-ChildItem -Path $ext -Filter 'uv.exe' -Recurse | Select-Object -First 1; if (-not $found) { throw 'uv.exe not found inside archive' }; Copy-Item $found.FullName -Destination $env:LOCAL_UV -Force; Remove-Item $zip -Force -ErrorAction SilentlyContinue; Remove-Item $ext -Recurse -Force -ErrorAction SilentlyContinue"
if errorlevel 1 (
    echo [ERROR] Failed to download uv. Please check your internet connection or firewall.
    goto :FAIL
)
if not exist "%LOCAL_UV%" (
    echo [ERROR] uv.exe is still missing after download.
    goto :FAIL
)
set "UV_CMD=%LOCAL_UV%"
echo [OK] Downloaded standalone uv successfully.

:UV_READY
echo.

:: Step 2: Create isolated Python 3.12 virtual environment
echo [Step 2/6] Setting up isolated Python 3.12 environment in .venv ...
if not exist "%UV_PYTHON_INSTALL_DIR%" mkdir "%UV_PYTHON_INSTALL_DIR%"
"%UV_CMD%" venv --python 3.12 --allow-existing "%VENV_DIR%"
if errorlevel 1 (
    echo [ERROR] Failed to create Python 3.12 virtual environment.
    goto :FAIL
)
if not exist "%VENV_PY%" (
    echo [ERROR] Virtual environment Python not found at "%VENV_PY%".
    goto :FAIL
)
echo [OK] Virtual environment ready.
echo.

:: Step 3: Install / sync packages
echo [Step 3/6] Installing required packages from requirements.txt ...
"%UV_CMD%" pip install --python "%VENV_PY%" -r "%PROJECT_DIR%\requirements.txt"
if errorlevel 1 (
    echo [ERROR] Package installation failed. Please check network access and retry install.bat.
    goto :FAIL
)
echo [OK] Packages installed successfully.
echo.

:: Step 4: Verify core imports
echo [Step 4/6] Verifying core Python modules...
"%VENV_PY%" -c "import fastapi, uvicorn, pandas, numpy, apscheduler, dotenv, shioaji; print('[OK] Core dependencies verified.')"
if errorlevel 1 (
    echo [ERROR] Core dependency verification failed.
    goto :FAIL
)
echo.

:: Step 5: Safely prepare .env (never overwrite existing .env or DB)
echo [Step 5/6] Checking configuration file .env ...
if exist "%PROJECT_DIR%\.env" (
    echo [OK] Existing .env preserved. Existing database files are untouched.
) else (
    if exist "%PROJECT_DIR%\.env.example" (
        copy /Y "%PROJECT_DIR%\.env.example" "%PROJECT_DIR%\.env" >nul
        echo [OK] Created .env from .env.example. You can configure API keys in the web dashboard.
    ) else (
        echo [WARN] .env.example not found. Skipping .env creation.
    )
)
echo.

:: Step 6: Create desktop shortcut
if "%NO_SHORTCUT%"=="1" (
    echo [Step 6/6] Skipping desktop shortcut creation due to --no-shortcut.
) else (
    echo [Step 6/6] Creating desktop shortcut...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $desktop=[Environment]::GetFolderPath('Desktop'); $lnkPath=Join-Path $desktop 'Futures SMC Pro.lnk'; $ws=New-Object -ComObject WScript.Shell; $s=$ws.CreateShortcut($lnkPath); $s.TargetPath=(Join-Path $env:PROJECT_DIR 'start.bat'); $s.WorkingDirectory=$env:PROJECT_DIR; $s.Description='Futures SMC Pro Trading & Backtest Dashboard'; $s.Save(); Write-Host ('[OK] Shortcut created: ' + $lnkPath)"
    if errorlevel 1 (
        echo [WARN] Could not create desktop shortcut. You can still run start.bat directly.
    )
)
echo.

echo ======================================================================
echo   Installation Complete!
echo   - Launch anytime via Desktop shortcut or start.bat
echo   - Re-run install.bat anytime to repair/update packages safely
echo   - Configure Shioaji API keys in Web UI: Settings Wizard
echo ======================================================================
echo.

if "%NO_LAUNCH%"=="1" (
    exit /b 0
)

echo [INFO] Launching Futures SMC Pro...
call "%PROJECT_DIR%\start.bat"
exit /b %errorlevel%

:FAIL
echo.
echo ======================================================================
echo   [ERROR] Installation did not complete. Please review the log above.
echo ======================================================================
echo.
if "%NO_LAUNCH%"=="0" pause
exit /b 1

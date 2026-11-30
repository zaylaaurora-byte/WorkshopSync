@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

echo ============================================================
echo   WorkshopSync — Auto-Prerequisite Setup
echo   Owned by Off-Script Studios
echo ============================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo Python 3 was not detected. Installing Python 3.12 via winget...
    where winget >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] winget is unavailable. Please install Python 3.10+ from https://www.python.org/downloads/
        pause
        exit /b 1
    )
    winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
    if errorlevel 1 (
        echo [ERROR] Automatic Python installation failed. Please install Python 3.10+ manually.
        pause
        exit /b 1
    )
    echo Refreshing PATH for this session...
    set "PATH=%LOCALAPPDATA%\Programs\Python\Python312;%LOCALAPPDATA%\Programs\Python\Python312\Scripts;%PATH%"
)

echo Checking Python version...
python --version
if errorlevel 1 (
    echo [ERROR] Python is installed but not yet in PATH. Please reopen this script in a new terminal.
    pause
    exit /b 1
)

echo.
echo Installing required packages (PySide6)...
python -m pip install --upgrade pip >nul 2>&1
python -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies from requirements.txt.
    pause
    exit /b 1
)

echo.
echo Creating Desktop shortcut...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$Wsh = New-Object -ComObject WScript.Shell; " ^
    "$Desktop = [Environment]::GetFolderPath('Desktop'); " ^
    "$Sc = $Wsh.CreateShortcut((Join-Path $Desktop 'WorkshopSync.lnk')); " ^
    "$Sc.TargetPath = '%~dp0Launch Workshop Downloader.bat'; " ^
    "$Sc.WorkingDirectory = '%~dp0'; " ^
    "$Icon = '%~dp0assets\icon.ico'; " ^
    "if (Test-Path $Icon) { $Sc.IconLocation = \"$Icon,0\" }; " ^
    "$Sc.Description = 'WorkshopSync — Steam Workshop Collection Downloader & Mod Sync by Off-Script Studios'; " ^
    "$Sc.Save()"

echo.
echo [OK] All prerequisites installed! SteamCMD will auto-download on your first mod download.
echo Launching WorkshopSync...
start "" "%~dp0Launch Workshop Downloader.bat"
endlocal

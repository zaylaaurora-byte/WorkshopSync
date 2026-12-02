@echo off
setlocal
cd /d "%~dp0"

set "EXE_SRC="
if exist "%~dp0WorkshopSync.exe" (
    set "EXE_SRC=%~dp0WorkshopSync.exe"
) else if exist "%~dp0dist\WorkshopSync.exe" (
    set "EXE_SRC=%~dp0dist\WorkshopSync.exe"
)

if "%EXE_SRC%"=="" (
    echo [ERROR] WorkshopSync.exe was not found next to Install-App.bat or in dist\.
    echo If installing from source code, run Setup-From-Source.bat instead.
    pause
    exit /b 1
)

set "INSTALL_DIR=%LOCALAPPDATA%\WorkshopSync"
if not exist "%INSTALL_DIR%" mkdir "%INSTALL_DIR%"

echo Installing WorkshopSync by Off-Script Studios to:
echo   %INSTALL_DIR%
copy /y "%EXE_SRC%" "%INSTALL_DIR%\WorkshopSync.exe" >nul
if errorlevel 1 (
    echo [ERROR] Could not copy executable. Make sure WorkshopSync is closed and try again.
    pause
    exit /b 1
)

echo Creating Desktop and Start Menu shortcuts...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$Wsh = New-Object -ComObject WScript.Shell; " ^
    "$Target = Join-Path $env:LOCALAPPDATA 'WorkshopSync\WorkshopSync.exe'; " ^
    "$WorkDir = Join-Path $env:LOCALAPPDATA 'WorkshopSync'; " ^
    "$Desktop = [Environment]::GetFolderPath('Desktop'); " ^
    "$StartMenu = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'; " ^
    "foreach ($dir in @($Desktop, $StartMenu)) { " ^
    "  $sc = $Wsh.CreateShortcut((Join-Path $dir 'WorkshopSync.lnk')); " ^
    "  $sc.TargetPath = $Target; " ^
    "  $sc.WorkingDirectory = $WorkDir; " ^
    "  $sc.IconLocation = \"$Target,0\"; " ^
    "  $sc.Description = 'WorkshopSync — Steam Workshop Collection Downloader & Mod Sync by Off-Script Studios'; " ^
    "  $sc.Save(); " ^
    "} " ^
    "New-Item -Path 'HKCU:\Software\Classes\.syncpack' -Force | Out-Null; " ^
    "Set-ItemProperty -Path 'HKCU:\Software\Classes\.syncpack' -Name '(default)' -Value 'WorkshopSync.SyncPack'; " ^
    "New-Item -Path 'HKCU:\Software\Classes\WorkshopSync.SyncPack\DefaultIcon' -Force | Out-Null; " ^
    "Set-ItemProperty -Path 'HKCU:\Software\Classes\WorkshopSync.SyncPack\DefaultIcon' -Name '(default)' -Value \"$Target,0\"; " ^
    "New-Item -Path 'HKCU:\Software\Classes\WorkshopSync.SyncPack\shell\open\command' -Force | Out-Null; " ^
    "Set-ItemProperty -Path 'HKCU:\Software\Classes\WorkshopSync.SyncPack\shell\open\command' -Name '(default)' -Value \"`\"$Target`\" `\"%1`\"\""

echo.
echo [OK] Installed! Launching WorkshopSync...
start "" "%INSTALL_DIR%\WorkshopSync.exe"
endlocal

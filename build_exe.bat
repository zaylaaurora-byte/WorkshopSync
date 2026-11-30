@echo off
setlocal
cd /d "%~dp0"

echo ============================================================
echo   Building WorkshopSync.exe (PyInstaller)
echo ============================================================

if not exist "assets\icon.ico" (
    python "assets\generate_icon.py"
)

python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name "WorkshopSync" ^
    --icon "assets\icon.ico" ^
    --add-data "assets\icon.ico;assets" ^
    app.py

if errorlevel 1 (
    echo [ERROR] PyInstaller build failed.
    exit /b 1
)

set "BUNDLE_DIR=dist\WorkshopSync-Windows"
if exist "%BUNDLE_DIR%" rmdir /s /q "%BUNDLE_DIR%"
mkdir "%BUNDLE_DIR%"

copy /y "dist\WorkshopSync.exe" "%BUNDLE_DIR%\" >nul
copy /y "Install-App.bat" "%BUNDLE_DIR%\" >nul
copy /y "README.md" "%BUNDLE_DIR%\" >nul
copy /y "LICENSE" "%BUNDLE_DIR%\" >nul

echo.
echo [OK] Standalone EXE: dist\WorkshopSync.exe
echo [OK] Release Bundle: %BUNDLE_DIR%
endlocal

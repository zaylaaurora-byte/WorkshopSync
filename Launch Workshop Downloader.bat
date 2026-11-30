@echo off
setlocal
cd /d "%~dp0"

where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw "%~dp0app.py"
    exit /b 0
)

where pyw >nul 2>&1
if %errorlevel%==0 (
    start "" pyw "%~dp0app.py"
    exit /b 0
)

where python >nul 2>&1
if %errorlevel%==0 (
    python "%~dp0app.py"
    exit /b %errorlevel%
)

echo Python 3 was not found in PATH. Please install Python 3 from https://www.python.org/
pause
exit /b 1

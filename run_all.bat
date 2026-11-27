@echo off
cd /d "%~dp0"

call "%~dp0setup.bat" --quiet
if errorlevel 1 (
    pause
    exit /b 1
)

echo Starting backend and frontend in separate windows...
start "Productivity Agent Backend" /D "%~dp0" "%ComSpec%" /k call "%~dp0start_backend.bat" --skip-setup
timeout /t 2 /nobreak >nul
start "Productivity Agent Frontend" /D "%~dp0" "%ComSpec%" /k call "%~dp0start_frontend.bat" --skip-setup

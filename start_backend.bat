@echo off
cd /d "%~dp0"
if /i not "%~1"=="--skip-setup" (
    call "%~dp0setup.bat" --quiet
    if errorlevel 1 (
        pause
        exit /b 1
    )
)
echo Starting backend on http://127.0.0.1:8000 ...
"%UV_EXE%" run python run_backend.py
pause

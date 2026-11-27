@echo off
cd /d "%~dp0"
call "%~dp0setup.bat" --quiet
if errorlevel 1 (
    pause
    exit /b 1
)
"%UV_EXE%" run python scripts/check_setup.py
pause

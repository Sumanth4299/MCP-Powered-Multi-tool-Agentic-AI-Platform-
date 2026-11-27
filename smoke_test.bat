@echo off
cd /d "%~dp0"
call "%~dp0setup.bat" --quiet
if errorlevel 1 (
    pause
    exit /b 1
)
echo Make sure start_backend.bat is running first.
"%UV_EXE%" run python scripts/smoke_test.py
pause

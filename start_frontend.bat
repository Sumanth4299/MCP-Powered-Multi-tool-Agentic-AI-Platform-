@echo off
cd /d "%~dp0"
if /i not "%~1"=="--skip-setup" (
    call "%~dp0setup.bat" --quiet
    if errorlevel 1 (
        pause
        exit /b 1
    )
)
echo Starting app on http://localhost:8501 ...
"%UV_EXE%" run streamlit run frontend/app.py --server.port 8501
pause

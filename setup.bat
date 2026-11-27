@echo off
cd /d "%~dp0"

set "UV_EXE="
where uv >nul 2>nul
if not errorlevel 1 set "UV_EXE=uv"

if not defined UV_EXE (
    for /d %%D in ("%LOCALAPPDATA%\Microsoft\WinGet\Packages\astral-sh.uv_*") do (
        if exist "%%~fD\uv.exe" set "UV_EXE=%%~fD\uv.exe"
    )
)

if not defined UV_EXE if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"

if not defined UV_EXE (
    echo ERROR: uv could not be found on PATH or in its standard Windows install locations.
    echo Install it with: winget install --id=astral-sh.uv --exact
    if /i not "%~1"=="--quiet" pause
    exit /b 1
)

echo Syncing all project dependencies from pyproject.toml and uv.lock...
"%UV_EXE%" sync --all-extras
if errorlevel 1 (
    echo ERROR: Dependency setup failed. Check the uv output above.
    if /i not "%~1"=="--quiet" pause
    exit /b 1
)

echo Dependency setup complete.
if /i not "%~1"=="--quiet" pause
exit /b 0

@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONUNBUFFERED=1"
cd /d "%~dp0"

if not exist "music_module.py" (
    echo ERROR: music_module.py was not found next to run.bat.
    pause
    exit /b 1
)
if not exist "monster_siren_client.py" (
    echo ERROR: monster_siren_client.py was not found next to run.bat.
    pause
    exit /b 1
)

rem Use the same interpreter for dependency installation and game startup.
if exist "%~dp0.venv\Scripts\python.exe" (
    set "VELIA_PYTHON=%~dp0.venv\Scripts\python.exe"
) else (
    py -3 --version >nul 2>&1
    if not errorlevel 1 (
        for /f "delims=" %%P in ('py -3 -c "import sys;print(sys.executable)"') do set "VELIA_PYTHON=%%P"
    ) else (
        for /f "delims=" %%P in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "VELIA_PYTHON=%%P"
    )
)
if not defined VELIA_PYTHON (
    echo ERROR: Python 3 is required. Install Python 3 and run this file again.
    pause
    exit /b 1
)

echo Using Python: "%VELIA_PYTHON%"
if not exist "velia_bootstrap.py" (
    echo ERROR: velia_bootstrap.py is missing. Reinstall the V53 incremental update.
    pause
    exit /b 1
)
if /i "%~1"=="repair" (
    "%VELIA_PYTHON%" "%~dp0velia_bootstrap.py" --repair
) else (
    "%VELIA_PYTHON%" "%~dp0velia_bootstrap.py"
)
if errorlevel 1 (
    echo ERROR: Velia could not install its required Python packages.
    echo See logs\velia_dependencies.log for details.
    pause
    exit /b 1
)

"%VELIA_PYTHON%" "%~dp0music_module.py"
if errorlevel 1 (
    echo The music player exited with an error.
    pause
    exit /b 1
)
endlocal

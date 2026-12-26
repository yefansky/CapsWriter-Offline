@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "VENV=.venv"
set "PYTHON=%VENV%\Scripts\python.exe"
set "PYTHONW=%VENV%\Scripts\pythonw.exe"

echo.
echo === CapsWriter-Offline source runner ===

if exist "start_manager.exe" (
    echo Starting the portable CapsWriter manager...
    start "" /b "%~dp0start_manager.exe" --restart
    echo Started. Missing models will download and verify automatically on first use.
    exit /b 0
)

if not exist "%PYTHON%" (
    echo Creating Python 3.11 virtual environment...
    py -3.11 -m venv "%VENV%"
    if errorlevel 1 (
        echo.
        echo ERROR: Python 3.11 was not found. Install Python 3.11 x64, then retry.
        pause
        exit /b 1
    )

)

call "%~dp0setup_llama_runtime.bat"
if errorlevel 1 goto :failed

set "DEPS_STAMP=%VENV%\.capswriter-deps.signature"
set "DEPS_NEXT=%DEPS_STAMP%.next"

call :write_dependency_signature "%DEPS_NEXT%"
if errorlevel 1 goto :failed
if not exist "%DEPS_STAMP%" goto :install_dependencies
fc /b "%DEPS_STAMP%" "%DEPS_NEXT%" >nul 2>nul
if not errorlevel 1 (
    del /q "%DEPS_NEXT%" >nul 2>nul
    echo Dependencies are up to date.
    goto :dependencies_ready
)

:install_dependencies
echo Installing dependencies for first run or changed requirements...
"%PYTHON%" -m pip install -r requirements-server.txt -r requirements-client.txt
if errorlevel 1 (
    del /q "%DEPS_NEXT%" >nul 2>nul
    goto :failed
)
move /y "%DEPS_NEXT%" "%DEPS_STAMP%" >nul

:dependencies_ready

echo Starting the unified local input manager...
start "" /b "%PYTHONW%" start_manager.py --restart

echo.
echo Started. The manager is the only taskbar entry and owns the local engine.
echo If the selected model is missing, first startup downloads and verifies it automatically.
exit /b 0

:write_dependency_signature
copy /b requirements-server.txt+requirements-client.txt "%~1" >nul
exit /b %errorlevel%

:failed
echo.
echo Setup failed. See the error above.
pause
exit /b 1

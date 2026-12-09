@echo off
rem STOCKSENSE launcher for Windows: creates a virtualenv, installs requirements, starts the API on port 8000.
rem
rem   run.bat              start the server
rem   run.bat --reload     start with auto-reload (development)
rem   set PORT=9000 ^& run.bat   use another port
rem
rem On first start the database (stocksense.db) is created and seeded with sample products and warehouses.
rem Delete stocksense.db* (or run: python -m app.seed --reset) to start from a fresh seed.
setlocal
cd /d "%~dp0"

if "%PORT%"=="" set PORT=8000

rem --- find Python (3.11+): prefer the py launcher, fall back to python
set "PY="
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY=py -3"
)
if not defined PY (
    where python >nul 2>nul
    if %errorlevel%==0 (
        python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
        if not errorlevel 1 set "PY=python"
    )
)
if not defined PY (
    echo ERROR: Python 3.11 or newer is required but was not found.
    echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
    exit /b 1
)

rem --- virtualenv
if not exist ".venv\Scripts\python.exe" (
    echo ^>^> Creating virtual environment in .venv
    %PY% -m venv .venv
    if errorlevel 1 goto :fail
)

rem --- dependencies (set SKIP_INSTALL=1 to skip, e.g. when offline and already installed)
if not "%SKIP_INSTALL%"=="1" (
    echo ^>^> Installing requirements
    ".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt
    if errorlevel 1 goto :fail
)

echo ^>^> Starting STOCKSENSE on http://localhost:%PORT%
echo ^>^> Swagger UI:  http://localhost:%PORT%/docs
echo ^>^> Press Ctrl+C to stop
".venv\Scripts\python.exe" -m uvicorn main:app --host 0.0.0.0 --port %PORT% %*
goto :eof

:fail
echo.
echo ERROR: setup failed. Check your internet connection and that Python 3.11+ is installed.
exit /b 1

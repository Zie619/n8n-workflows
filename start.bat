@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo ==================================================
echo   n8n-workflows - Offline AI Search ^& Launcher
echo ==================================================
echo.

set "VENV_PY=.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [1/4] Creating Python virtual environment...
    where uv >nul 2>nul
    if %errorlevel%==0 (
        uv venv .venv --python 3.12
        if errorlevel 1 uv venv .venv
    ) else (
        set "BASE_PY="
        if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "BASE_PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
        if not defined BASE_PY if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "BASE_PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
        if not defined BASE_PY (
            py -3.12 -c "import sys" >nul 2>nul && set "BASE_PY=py -3.12"
        )
        if not defined BASE_PY (
            py -3.11 -c "import sys" >nul 2>nul && set "BASE_PY=py -3.11"
        )
        if not defined BASE_PY (
            python -m pip --version >nul 2>nul && set "BASE_PY=python"
        )
        if not defined BASE_PY (
            echo ERROR: Python 3.10-3.12 with pip/venv was not found.
            echo Please install Python 3.12 from https://www.python.org/downloads/
            pause
            exit /b 1
        )
        !BASE_PY! -m venv .venv
    )
    if not exist "%VENV_PY%" (
        echo ERROR: Failed to create .venv
        pause
        exit /b 1
    )
) else (
    echo [1/4] Virtual environment found.
)

echo [2/4] Checking Python dependencies...
"%VENV_PY%" -c "import fastapi, uvicorn, fastembed, numpy" >nul 2>nul
if errorlevel 1 (
    echo Installing required packages ^(first run may take a minute^)...
    where uv >nul 2>nul
    if %errorlevel%==0 (
        uv pip install --python "%VENV_PY%" -r requirements.txt -r requirements-ai.txt
    ) else (
        "%VENV_PY%" -m pip install --upgrade pip
        "%VENV_PY%" -m pip install -r requirements.txt -r requirements-ai.txt
    )
    if errorlevel 1 (
        echo ERROR: Failed to install dependencies.
        pause
        exit /b 1
    )
) else (
    echo Dependencies already installed.
)

if not exist "database" mkdir database

echo [3/4] Checking workflow database ^& offline AI index...
if not exist "database\workflows.db" (
    echo Indexing workflows into SQLite...
    "%VENV_PY%" workflow_db.py --index --force
    if exist "workflows.db" if not exist "database\workflows.db" move /y "workflows.db" "database\workflows.db" >nul
)

"%VENV_PY%" semantic_search.py
if errorlevel 1 (
    echo WARNING: Offline AI index build failed; continuing in keyword search mode.
)

echo [4/4] Starting web interface at http://127.0.0.1:8000 ...
start "" cmd /c "timeout /t 3 /nobreak >nul & start http://127.0.0.1:8000"
"%VENV_PY%" api_server.py --host 127.0.0.1 --port 8000

endlocal

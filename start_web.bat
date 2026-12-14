@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Multi-Module Console - http://127.0.0.1:8766

rem ================================================================
rem  A-Share Multi-Module T+0 Assistant - interactive launcher
rem  - First run auto-creates .venv and installs requirements
rem  - Pure ASCII + CRLF on purpose (avoids cmd.exe UTF-8 parse bugs)
rem ================================================================

set "PY_EXE="
set "PIP_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple"

rem ---- 1) Prefer local .venv (self-heal if broken after migration) ----
if not exist ".venv\Scripts\python.exe" goto try_sibling
".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
if errorlevel 1 goto broken_venv
set "PY_EXE=.venv\Scripts\python.exe"
goto check_deps

:broken_venv
echo [setup] Existing .venv is broken (probably copied from another PC). Rebuilding...
rmdir /s /q ".venv"
goto create_venv

:try_sibling
rem ---- 2) Reuse sibling market-radar venv if it already has deps ----
if not exist "..\market-radar\market-radar\.venv\Scripts\python.exe" goto create_venv
"..\market-radar\market-radar\.venv\Scripts\python.exe" -c "import fastapi, uvicorn, requests, pydantic" >nul 2>&1
if errorlevel 1 goto create_venv
set "PY_EXE=..\market-radar\market-radar\.venv\Scripts\python.exe"
goto run_app

:create_venv
rem ---- 3) Locate a system Python 3.10+ and create .venv ----
set "SYS_PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not errorlevel 1 set "SYS_PY=py -3"
if defined SYS_PY goto do_venv
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not errorlevel 1 set "SYS_PY=python"
if not defined SYS_PY goto no_python

:do_venv
echo [setup] Creating local virtual environment .venv with: %SYS_PY%
%SYS_PY% -m venv .venv
if errorlevel 1 goto venv_fail
set "PY_EXE=.venv\Scripts\python.exe"

:check_deps
"%PY_EXE%" -c "import fastapi, uvicorn, requests, pydantic" >nul 2>&1
if not errorlevel 1 goto run_app
echo [setup] Installing dependencies - first run only, please wait...
"%PY_EXE%" -m pip install -r requirements.txt -i %PIP_MIRROR%
if errorlevel 1 "%PY_EXE%" -m pip install -r requirements.txt
"%PY_EXE%" -c "import fastapi, uvicorn, requests, pydantic" >nul 2>&1
if errorlevel 1 goto pip_fail

:run_app
echo [start] Python : %PY_EXE%
echo [start] Web UI : http://127.0.0.1:8766
echo [start] Close this window or press Ctrl+C to stop.
echo.
"%PY_EXE%" run.py %*
echo.
echo [exit] Program stopped.
pause
exit /b 0

:no_python
echo.
echo [error] Python 3.10+ not found.
echo         Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH",
echo         then double-click start_web.bat again.
pause
exit /b 1

:venv_fail
echo [error] Failed to create .venv. Check Python installation or folder write permission.
pause
exit /b 1

:pip_fail
echo [error] Dependency installation failed. Check network, then run start_web.bat again.
pause
exit /b 1

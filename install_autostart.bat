@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "TASK_NAME=AShareTAssistantDaemon"
set "VBS_PATH=%~dp0start_daemon.vbs"

echo [install] Registering weekday 09:15 silent auto-start task: %TASK_NAME%
schtasks /Create /F /TN "%TASK_NAME%" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 09:15 /TR "wscript.exe \"%VBS_PATH%\""
if errorlevel 1 goto fail
echo [ok] Done. Every trading day at 09:15 the monitor + WeChat push starts silently.
echo      Web UI is always at http://127.0.0.1:8766
pause
exit /b 0

:fail
echo [error] Task registration failed. Try right-click - Run as administrator.
pause
exit /b 1

@echo off
setlocal EnableExtensions
set "TASK_NAME=AShareTAssistantDaemon"
schtasks /Delete /F /TN "%TASK_NAME%"
if errorlevel 1 goto fail
echo [ok] Removed scheduled task %TASK_NAME%
pause
exit /b 0

:fail
echo [warn] Task %TASK_NAME% not found or could not be removed.
pause
exit /b 1

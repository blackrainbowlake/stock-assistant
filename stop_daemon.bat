@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "TARGET_RUN=%~dp0run.py"
echo [stop] Stopping background A-Share T Assistant processes started from this folder...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$t = $env:TARGET_RUN; $p = Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -and $_.CommandLine.IndexOf($t, [StringComparison]::OrdinalIgnoreCase) -ge 0 }; if (-not $p) { Write-Host '[stop] No running instance found.' } else { $p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host ('[stop] Killed PID ' + $_.ProcessId) } }"
pause
exit /b 0

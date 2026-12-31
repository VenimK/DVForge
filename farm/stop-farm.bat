@echo off
REM DVForge farm — stop the local worker, DVForge (:8765), and the queue (:8766).
REM
REM --with-app / --with-queue leave app.py and queue.py running on purpose after
REM Ctrl+C. worker.py has no port, so the default stop kills it too.
REM A port-only stop (stop-farm.bat 8766) leaves the worker claiming.
REM
REM Usage:
REM   stop-farm.bat              stop worker.py, :8765 and :8766
REM   stop-farm.bat 8766         stop only the queue
REM   stop-farm.bat --workers    stop only worker.py
REM   stop-farm.bat --force      accepted; the kill below is already immediate
setlocal enabledelayedexpansion
cd /d "%~dp0"

set STOP_WORKERS=0
set EXPLICIT=0
set PORTS=
for %%A in (%*) do (
  if /I "%%A"=="--workers" (
    set STOP_WORKERS=1
    set EXPLICIT=1
  ) else if /I "%%A"=="--force" (
    REM Stop-Process -Force below is already immediate
  ) else (
    set PORTS=!PORTS! %%A
    set EXPLICIT=1
  )
)
if "%EXPLICIT%"=="0" (
  set PORTS=8765 8766
  set STOP_WORKERS=1
)

if "%STOP_WORKERS%"=="1" call :stop_workers

for %%P in (%PORTS%) do call :stop_port %%P

call :clean_locks
echo Done.
goto :eof

:stop_workers
REM Relative "worker.py" is resolved from this folder and from its parent, so
REM both "py -3 worker.py" (cwd=farm) and "py -3 farm\worker.py" (cwd=repo) match.
powershell -NoProfile -ExecutionPolicy Bypass -Command "$here=$env:CD; $target=[IO.Path]::GetFullPath((Join-Path $here 'worker.py')); $root=[IO.Path]::GetDirectoryName($here); $n=0; Get-CimInstance Win32_Process | ? { $_.Name -match 'python' -and $_.CommandLine -match 'worker\.py' } | %% { $hit=$false; foreach($w in ($_.CommandLine -split '\s+')) { if($w -notmatch 'worker\.py$'){continue}; $list=@(); if($w -match '^[A-Za-z]:\\|^\\\\'){ $list+=$w } else { $list+=Join-Path $here ($w -replace '/','\'); $list+=Join-Path $root ($w -replace '/','\') }; foreach($c in $list){ try { if([IO.Path]::GetFullPath($c) -eq $target){$hit=$true} } catch{} } }; if($hit){ Stop-Process -Id $_.ProcessId -Force; $n++; Write-Output ('  stopped worker pid '+$_.ProcessId) } }; if($n -eq 0){ Write-Output '  worker.py - nothing running' }"
goto :eof

:stop_port
set PORT=%1
set FOUND=0
for /f "tokens=5" %%A in ('netstat -ano ^| findstr ":%PORT% " ^| findstr "LISTENING"') do (
  set FOUND=1
  echo   stopping pid %%A on :%PORT%
  taskkill /PID %%A /F >nul 2>&1
)
if "%FOUND%"=="0" echo   :%PORT% — nothing listening
goto :eof

:clean_locks
if not exist ".worker-*.lock" goto :eof
for %%F in (.worker-*.lock) do (
  set "WPID="
  set /p WPID=<%%F
  tasklist /FI "PID eq !WPID!" 2>nul | find "!WPID!" >nul
  if errorlevel 1 (
    del /q "%%F" >nul 2>&1
    echo   removed lock %%F
  )
)
goto :eof

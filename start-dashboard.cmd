@echo off
cd /d "%~dp0"
set "runtime=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if exist "%runtime%" (
  "%runtime%" -m nexus_lab.dashboard
) else (
  python -m nexus_lab.dashboard
)
if errorlevel 1 pause

@echo off
setlocal
cd /d "%~dp0"
rem Process-scoped execution policy only; no system policy is changed.
powershell.exe -NoLogo -NoProfile -STA -ExecutionPolicy Bypass -File "%~dp0Recorder.ps1"
if errorlevel 1 (
  echo Recorder could not start. See README.md or contact support.
  pause
)

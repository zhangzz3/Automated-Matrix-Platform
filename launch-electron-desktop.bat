@echo off
setlocal EnableExtensions
cd /d "%~dp0"

call "%~dp0start-desktop.bat"
exit /b %ERRORLEVEL%

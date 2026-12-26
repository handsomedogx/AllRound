@echo off
setlocal
cd /d "%~dp0"
call start.bat --configure
exit /b %errorlevel%

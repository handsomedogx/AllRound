@echo off
setlocal
cd /d "%~dp0"
call start.bat %*
exit /b %errorlevel%

@echo off
setlocal
cd /d "%~dp0"
call start.bat --settings
exit /b %errorlevel%

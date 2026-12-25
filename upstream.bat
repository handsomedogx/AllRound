@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
".venv\Scripts\python.exe" -B -X utf8 upstream.py %*
set "result=%errorlevel%"
if "%~1"=="" pause
exit /b %result%

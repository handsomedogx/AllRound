@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
".venv\Scripts\python.exe" -B -X utf8 run.py stop
if errorlevel 1 pause

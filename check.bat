@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\.allround-ready" (
  call setup.bat
  if errorlevel 1 exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 -m pytest -q
exit /b %errorlevel%

@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -B -X utf8 src\allround\scrcpy_install.py
) else (
  python -B -X utf8 src\allround\scrcpy_install.py
)
if errorlevel 1 (
  pause
  exit /b 1
)
echo scrcpy is ready.

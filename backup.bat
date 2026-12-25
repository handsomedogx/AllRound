@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 请先运行 setup.bat 创建本地 Python 环境。
  exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 backup.py
exit /b %errorlevel%

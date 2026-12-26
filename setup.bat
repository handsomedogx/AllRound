@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
where.exe uv >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Install uv, then run setup.bat again.
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  uv venv --python 3.12 .venv
  if errorlevel 1 exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 restore.py
if errorlevel 1 exit /b 1
uv pip install --python ".venv\Scripts\python.exe" -r requirements.lock
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" -B -c "import run, allround.api, allround.companion, uvicorn; print('AllRound is ready.')"
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" -B -X utf8 src\allround\scrcpy_install.py
echo ready> ".venv\.allround-ready"
exit /b 0

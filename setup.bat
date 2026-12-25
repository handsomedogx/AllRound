@echo off
setlocal
cd /d "%~dp0"
if not exist "..\MiniSkydive\src\skydive_agent\agent\runtime.py" (
  echo [ERROR] Please place the MiniSkydive checkout beside the AllRound directory.
  exit /b 1
)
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
uv pip install --python ".venv\Scripts\python.exe" -r requirements.lock
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" -B -c "import sys;sys.path[:0]=['src','../MiniSkydive/src'];import allround.api,uvicorn; print('AllRound is ready.')"
if errorlevel 1 exit /b 1
echo ready> ".venv\.allround-ready"
exit /b 0

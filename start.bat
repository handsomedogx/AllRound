@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\.allround-ready" (
  call setup.bat
  if errorlevel 1 goto failed
) else (
  ".venv\Scripts\python.exe" -B -X utf8 src\allround\scrcpy_install.py
)
".venv\Scripts\python.exe" -B -X utf8 run.py start %*
if not errorlevel 1 exit /b 0
:failed
echo Check the error above. To repair dependencies, run setup.bat.
pause
exit /b 1

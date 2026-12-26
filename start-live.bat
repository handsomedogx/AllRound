@echo off
setlocal
cd /d "%~dp0"
echo [AllRound LIVE] The model can see and control the selected device, or both Windows and Android in cooperative mode.
call start.bat --live
exit /b %errorlevel%

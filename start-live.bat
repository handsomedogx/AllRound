@echo off
setlocal
cd /d "%~dp0"
echo [AllRound LIVE] This mode sends screenshots to the configured model and can control your Windows desktop.
call start.bat --live
exit /b %errorlevel%

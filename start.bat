@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\launch.ps1" %*
set "parley_exit=%errorlevel%"
if not "%parley_exit%"=="0" if not "%parley_exit%"=="130" pause
exit /b %parley_exit%

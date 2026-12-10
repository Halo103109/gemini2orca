@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_mirror.ps1" %*
exit /b %ERRORLEVEL%

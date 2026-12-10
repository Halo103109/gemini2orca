@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0orca_handoff.ps1" %*
exit /b %ERRORLEVEL%

@echo off
setlocal
cd /d "%~dp0"
powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -File "%~dp0Install-AI-Dubber-Free.ps1"
if errorlevel 1 (
  echo.
  echo Installation did not complete. Read the error dialog and try again.
  pause
)

@echo off
cd /d "%~dp0"
echo Stopping old SRT Voice Studio server processes...
echo AI Dubber Free App folder: %CD%
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /C:"127.0.0.1:8765" ^| findstr /C:"LISTENING"') do taskkill /F /PID %%P >nul 2>&1
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /C:"127.0.0.1:8766" ^| findstr /C:"LISTENING"') do taskkill /F /PID %%P >nul 2>&1
if not exist ".venv\Scripts\python.exe" (
  echo Creating the local Python environment...
  py -m venv .venv
  if errorlevel 1 (
    echo.
    echo Could not create a local Python environment. Install Python 3.9+ first.
    pause
    exit /b 1
  )
)
findstr /R /V /C:"^[ ]*#" /C:"^[ ]*$" requirements.txt >nul
if errorlevel 1 (
  echo No additional Python packages are required.
) else (
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (
    echo.
    echo Install failed. Check your internet connection and Python installation.
    pause
    exit /b 1
  )
)
"%~dp0.venv\Scripts\python.exe" "%~dp0server.py"
pause

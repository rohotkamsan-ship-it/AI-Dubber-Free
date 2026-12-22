@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Please run run.bat once first so the local Python environment is created.
  pause
  exit /b 1
)
echo Installing NumPy and the free AI vocal separation package. This needs internet and free disk space.
".venv\Scripts\python.exe" -m pip install "numpy<2" demucs
if errorlevel 1 (
  echo.
  echo Installation failed. Check your internet connection and available disk space.
  pause
  exit /b 1
)
where nvidia-smi >nul 2>&1
if errorlevel 1 (
  echo NVIDIA GPU not detected. Remove Vocal will use the CPU.
) else (
  echo NVIDIA GPU detected. Installing CUDA-enabled PyTorch for faster AI separation...
  ".venv\Scripts\python.exe" -m pip install --upgrade "torch==2.14.1" --index-url https://download.pytorch.org/whl/cu130
  if errorlevel 1 (
    echo.
    echo CUDA PyTorch installation failed. Remove Vocal can still run on the CPU.
    echo Check your internet connection and NVIDIA driver, then run this file again to retry GPU setup.
  )
)
echo.
echo AI Remove Vocal is installed. The model will download the first time you use the feature.
pause

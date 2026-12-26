@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHONPATH="
set "PYTHONHOME="
set "PYTHONNOUSERSITE=1"
"D:\SmartArchive_V3_DEV\.venv\Scripts\python.exe" -B local.py setup
set "rc=%errorlevel%"
pause
exit /b %rc%

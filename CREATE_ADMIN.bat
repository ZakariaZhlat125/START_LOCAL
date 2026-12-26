@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHONPATH="
set "PYTHONHOME="
set "PYTHONNOUSERSITE=1"
"D:\SmartArchive_Local\.venv\Scripts\python.exe" -B local.py admin
set "rc=%errorlevel%"
pause
exit /b %rc%

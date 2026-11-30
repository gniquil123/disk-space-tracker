@echo off
cd /d "%~dp0"
if exist "dist\DiskDelta.exe" (
    start "" "dist\DiskDelta.exe"
    exit /b 0
)
python app.py
if errorlevel 1 pause

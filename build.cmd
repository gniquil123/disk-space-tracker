@echo off
cd /d "%~dp0"
python -m unittest discover -s tests -v
if errorlevel 1 exit /b 1
python -m PyInstaller --noconfirm --clean --onefile --windowed --name DiskDelta --add-data "web;web" --manifest app.manifest app.py
if errorlevel 1 exit /b 1
echo Build complete: dist\DiskDelta.exe

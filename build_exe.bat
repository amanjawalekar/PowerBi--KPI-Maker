@echo off
cd /d "%~dp0"
echo Building PowerBI KPI Maker standalone Windows GUI...
python -m PyInstaller build_exe.spec --noconfirm --clean
echo.
echo Done! Launch: "%~dp0dist\PowerBI KPI Maker\PowerBI KPI Maker.exe"
pause

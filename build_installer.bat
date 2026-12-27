@echo off
cd /d "%~dp0"
echo [1/2] Building PowerBI KPI Maker standalone EXE...
python -m PyInstaller build_exe.spec --noconfirm --clean
if errorlevel 1 exit /b 1

echo [2/2] Compiling Inno Setup commercial installer...
set "ISCC=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" (
    echo ERROR: Inno Setup 6 not found. Install it with:
    echo   winget install JRSoftware.InnoSetup
    exit /b 1
)
"%ISCC%" installer\PowerBI_KPI_Maker.iss
echo.
echo Installer ready in: "%~dp0dist_installer\"
pause

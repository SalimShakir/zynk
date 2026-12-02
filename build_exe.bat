@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Zynk - Build Installer + Portable EXE

REM Builds in a temp folder (OneDrive can lock files inside the project),
REM then copies the final artifacts into dist\:
REM   dist\Zynk-Setup.exe    installer (driver + firewall + shortcuts)
REM   dist\Zynk.exe          portable single-file GUI exe
REM   dist\Zynk-Portable.zip portable shareable archive
REM
REM Signing is automatic if a certificate is configured, either with
REM choose_signing.bat or with the ZYNK_SIGN_* environment variables.
REM See sign_build.ps1 for details.

echo Checking Python...
python --version >nul 2>&1
if errorlevel 1 (
    echo Python 3 was not found. Install it from https://www.python.org/downloads/
    pause
    exit /b 1
)

echo Installing dependencies...
python -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo Dependency install failed.
    pause
    exit /b 1
)

python -m pip install --disable-pip-version-check pyinstaller
if errorlevel 1 (
    echo Could not install PyInstaller.
    pause
    exit /b 1
)

echo Generating exe icon...
python make_exe_icon.py
if errorlevel 1 (
    echo Could not generate zynk.ico.
    pause
    exit /b 1
)

echo Reading app version from version.py...
set "APPVER="
for /f "delims=" %%v in ('python -c "import version; print(version.__version__)"') do set "APPVER=%%v"
if not defined APPVER (
    echo Could not read the version from version.py.
    pause
    exit /b 1
)
echo   Version %APPVER%

python make_version_info.py
if errorlevel 1 (
    echo Could not generate version_info.txt.
    pause
    exit /b 1
)

REM Work outside the OneDrive folder to avoid cloud-sync file locks.
set "BUILD_ROOT=%LOCALAPPDATA%\ZynkBuild"
if exist "%BUILD_ROOT%" rd /s /q "%BUILD_ROOT%" >nul 2>&1
set "DIST=%BUILD_ROOT%\dist"
mkdir "%DIST%" >nul 2>&1

echo.
echo Building desktop app folder ^(installer payload^)...
python -m PyInstaller --noconfirm --distpath "%DIST%" --workpath "%BUILD_ROOT%\build" zynk.spec
if errorlevel 1 (
    echo.
    echo Build failed. See the messages above.
    pause
    exit /b 1
)

echo.
echo Building portable single-file exe...
python -m PyInstaller --noconfirm --distpath "%DIST%" --workpath "%BUILD_ROOT%\build" zynk_portable.spec
if errorlevel 1 (
    echo.
    echo Portable build failed.
    pause
    exit /b 1
)

REM Sign the app exes BEFORE they are packed into the installer.
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sign_build.ps1" -DistPath "%DIST%"
if errorlevel 1 (
    echo.
    echo Signing failed. Stopping so an unsigned build is not published.
    pause
    exit /b 1
)

REM ---- Inno Setup: find the compiler ----
set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"

if not exist "%ISCC%" (
    echo.
    echo Inno Setup 6 was not found.
    echo Install it with:  winget install JRSoftware.InnoSetup
    echo then run this script again.
    pause
    exit /b 1
)

echo.
echo Building installer...
"%ISCC%" /D"BuildDir=%DIST%" /D"AppVersion=%APPVER%" installer.iss
if errorlevel 1 (
    echo.
    echo Installer build failed.
    pause
    exit /b 1
)

REM Sign the finished installer too.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sign_build.ps1" -DistPath "%DIST%"
if errorlevel 1 (
    echo.
    echo Installer signing failed. Stopping before copying unsigned files.
    pause
    exit /b 1
)

REM ---- Copy finished artifacts into the project dist folder ----
echo.
echo Copying finished files into dist...
if not exist "dist" mkdir "dist"
powershell -NoProfile -Command ^
  "Copy-Item -LiteralPath '%DIST%\Zynk.exe' -Destination 'dist\Zynk.exe' -Force; Copy-Item -LiteralPath '%DIST%\Zynk-Setup.exe' -Destination 'dist\Zynk-Setup.exe' -Force"
if errorlevel 1 (
    echo.
    echo Could not copy the finished files into dist\.
    echo They are available at: %DIST%
    pause
    exit /b 1
)

echo Creating portable ZIP...
if exist "%BUILD_ROOT%\portable" rd /s /q "%BUILD_ROOT%\portable"
mkdir "%BUILD_ROOT%\portable" >nul 2>&1
copy /y "dist\Zynk.exe" "%BUILD_ROOT%\portable\Zynk.exe" >nul
copy /y "README-EXE.txt" "%BUILD_ROOT%\portable\README.txt" >nul
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "Compress-Archive -Path '%BUILD_ROOT%\portable\*' -DestinationPath 'dist\Zynk-Portable.zip' -Force" >nul 2>&1

echo.
echo ============================================================
echo  Done:
echo    Installer : dist\Zynk-Setup.exe
echo    Portable  : dist\Zynk.exe  (and dist\Zynk-Portable.zip)
echo ============================================================
echo.
pause

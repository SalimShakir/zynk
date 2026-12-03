@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Zynk Receiver - Setup

REM ============================================================
REM  Zynk Receiver - one-time setup
REM  - installs Python 3 if missing
REM  - installs Python dependencies
REM  - installs the ViGEmBus controller driver if missing
REM  - adds a Windows Firewall rule for port 8000
REM  - starts the server
REM  Needs admin for the driver; it will ask (UAC).
REM ============================================================

REM ---- Elevate if not administrator (driver needs admin) ----
if /i "%~1"=="elevated" goto :elevated
fltmc >nul 2>&1
if errorlevel 1 (
    echo Requesting administrator rights to install the controller driver...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList 'elevated' -WorkingDirectory '%~dp0' -Verb RunAs"
    exit /b
)
:elevated

REM ---- Python check / automatic install ----
set "PYOK="
python -c "import sys" >nul 2>&1
if not errorlevel 1 set "PYOK=1"
if defined PYOK goto :py_ready

REM A Python install may exist but not be on this session's PATH.
set "PYDIR="
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~D\python.exe" set "PYDIR=%%~D"
if not defined PYDIR for /d %%D in ("%ProgramFiles%\Python3*") do if exist "%%~D\python.exe" set "PYDIR=%%~D"
if not defined PYDIR for /d %%D in ("%LOCALAPPDATA%\Python\pythoncore-*") do if exist "%%~D\python.exe" set "PYDIR=%%~D"
if defined PYDIR set "PATH=%PYDIR%;%PYDIR%\Scripts;%PATH%"
if defined PYDIR (
    python -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PYOK=1"
)
if defined PYOK goto :py_ready

echo.
echo Python 3 was not found. Downloading and installing it automatically...
set "PYARCH=amd64"
if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "PYARCH=arm64"
set "PYFILE=python-3.13.17-%PYARCH%.exe"
if /i "%PROCESSOR_ARCHITECTURE%"=="x86" set "PYFILE=python-3.13.17.exe"
set "PYURL=https://www.python.org/ftp/python/3.13.17/%PYFILE%"

powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Invoke-WebRequest -UseBasicParsing '%PYURL%' -OutFile '%TEMP%\%PYFILE%' -TimeoutSec 300; exit 0 } catch { exit 1 }"
if not exist "%TEMP%\%PYFILE%" goto :py_manual

echo Installing Python silently ^(this takes a minute^)...
start /wait "" "%TEMP%\%PYFILE%" /quiet InstallAllUsers=1 PrependPath=1 Include_test=0 Include_launcher=1 InstallLauncherAllUsers=1
del "%TEMP%\%PYFILE%" >nul 2>&1

REM Wait for the install to land, then locate it.
set /a PYTRIES=0
:wait_python
set "PYDIR="
if exist "%ProgramFiles%\Python313\python.exe" set "PYDIR=%ProgramFiles%\Python313"
if not defined PYDIR for /d %%D in ("%ProgramFiles%\Python3*") do if exist "%%~D\python.exe" set "PYDIR=%%~D"
if not defined PYDIR for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~D\python.exe" set "PYDIR=%%~D"
if not defined PYDIR for /d %%D in ("%LOCALAPPDATA%\Python\pythoncore-*") do if exist "%%~D\python.exe" set "PYDIR=%%~D"
if defined PYDIR goto :have_pydir
set /a PYTRIES+=1
if %PYTRIES% GEQ 15 goto :py_manual
timeout /t 2 /nobreak >nul
goto :wait_python

:have_pydir
set "PATH=%PYDIR%;%PYDIR%\Scripts;%PATH%"
python -c "import sys" >nul 2>&1
if not errorlevel 1 set "PYOK=1"
if defined PYOK goto :py_ready
goto :py_manual

:py_manual
echo.
echo Python 3 could not be installed automatically.
echo Please install it from the page that will open.
echo IMPORTANT: tick "Add python.exe to PATH" during setup,
echo then run install.bat again.
echo.
start "" "https://www.python.org/downloads/"
pause
exit /b 1

:py_ready
REM ---- Python dependencies ----
echo Installing Python dependencies...
python -m pip install --upgrade pip >nul 2>&1
python -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo.
    echo Dependency install failed. Check your internet connection and try again.
    pause
    exit /b 1
)

REM ---- ViGEmBus virtual controller driver ----
if exist "%SystemRoot%\System32\drivers\ViGEmBus.sys" (
    echo ViGEmBus driver already installed.
) else (
    echo Installing the virtual controller driver ^(ViGEmBus^)...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $r = Invoke-RestMethod 'https://api.github.com/repos/nefarius/ViGEmBus/releases/latest'; $a = $r.assets | Where-Object { $_.name -like '*.exe' } | Select-Object -First 1; if (-not $a) { exit 2 }; Invoke-WebRequest -UseBasicParsing $a.browser_download_url -OutFile '%TEMP%\ViGEmBus_setup.exe' -TimeoutSec 180 } catch { exit 1 }"
    if exist "%TEMP%\ViGEmBus_setup.exe" (
        echo Running the driver installer silently...
        start /wait "" "%TEMP%\ViGEmBus_setup.exe" /exenoui /qn /norestart
    ) else (
        echo Could not download ViGEmBus automatically.
    )
    if not exist "%SystemRoot%\System32\drivers\ViGEmBus.sys" (
        if exist "%TEMP%\ViGEmBus_setup.exe" (
            echo Silent install did not finish. Opening the installer window...
            echo Please click through the installer, then return here.
            start /wait "" "%TEMP%\ViGEmBus_setup.exe"
        )
    )
    if not exist "%SystemRoot%\System32\drivers\ViGEmBus.sys" (
        echo.
        echo ViGEmBus is still not installed.
        echo Install it manually from:
        echo     https://github.com/nefarius/ViGEmBus/releases
        echo then run start.bat.
        pause
        exit /b 1
    )
    echo ViGEmBus installed.
)

REM ---- Windows Firewall (so the phone can reach port 8000) ----
netsh advfirewall firewall show rule name="Zynk Receiver" >nul 2>&1
if errorlevel 1 (
    echo Adding Windows Firewall rule for port 8000...
    netsh advfirewall firewall add rule name="Zynk Receiver" dir=in action=allow protocol=TCP localport=8000 profile=private >nul
)

echo.
echo Setup complete. Starting Zynk...
echo (First install? If the controller is not detected, reboot once and run start.bat.)
echo.
python zynk_server.py
pause

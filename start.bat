@echo off
setlocal EnableExtensions
cd /d "%~dp0"

REM Use python from PATH if it works; otherwise look where install.bat put it.
python -c "import sys" >nul 2>&1
if not errorlevel 1 goto :run

set "PYDIR="
for /d %%D in ("%ProgramFiles%\Python3*") do if exist "%%~D\python.exe" set "PYDIR=%%~D"
if not defined PYDIR for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~D\python.exe" set "PYDIR=%%~D"
if not defined PYDIR for /d %%D in ("%LOCALAPPDATA%\Python\pythoncore-*") do if exist "%%~D\python.exe" set "PYDIR=%%~D"
if defined PYDIR set "PATH=%PYDIR%;%PYDIR%\Scripts;%PATH%"

python -c "import sys" >nul 2>&1
if errorlevel 1 (
    echo Python was not found. Please run install.bat first.
    pause
    exit /b 1
)

:run
python zynk_server.py
pause

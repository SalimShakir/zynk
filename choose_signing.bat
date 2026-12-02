@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Zynk - Choose signing certificate

echo Choose the code-signing certificate Zynk should use for its builds.
echo The choice is remembered for this Windows user.
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sign_build.ps1" -Choose
if errorlevel 1 (
    echo.
    echo Signing failed. Check the message above.
)

echo.
pause

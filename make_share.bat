@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Zynk - Build Share ZIP

REM Builds dist\Zynk-Receiver.zip with only the files a friend needs.
REM Secrets and generated files (cert.pem, key.pem, qr.png, qr_remote.png,
REM __pycache__) are deliberately NOT included.

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$root='%~dp0'; $out=Join-Path $root 'dist\Zynk-Receiver.zip';" ^
  "Remove-Item $out -ErrorAction SilentlyContinue;" ^
  "New-Item -ItemType Directory -Force (Split-Path $out) | Out-Null;" ^
  "$files=@('zynk_server.py','index.html','manifest.json','jsqr.min.js','requirements.txt','install.bat','start.bat','README.txt');" ^
  "$items=@(); foreach ($f in $files) { $p=Join-Path $root $f; if (Test-Path $p) { $items += $p } };" ^
  "$icons=Join-Path $root 'icons'; if (Test-Path $icons) { $items += $icons };" ^
  "Compress-Archive -Path $items -DestinationPath $out -Force;" ^
  "Write-Host ('Created ' + $out)"

if errorlevel 1 (
    echo.
    echo Could not build the ZIP.
    pause
    exit /b 1
)

echo.
echo Done: dist\Zynk-Receiver.zip
echo Send that ZIP to your friend.
pause

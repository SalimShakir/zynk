$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $env:LOCALAPPDATA 'ZynkBuild\webrtc-venv'
$python = Join-Path $venv 'Scripts\python.exe'
$requirements = Join-Path $root 'spike\requirements-spike.txt'

if (-not (Test-Path $python)) {
    python -m venv $venv
}

& $python -c "import aiortc, aiohttp, qrcode" 2>$null
if ($LASTEXITCODE -ne 0) {
    & $python -m pip install -r $requirements
}

& $python -u (Join-Path $root 'spike\phone_test_server.py') @args

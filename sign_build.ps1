# Signs Zynk.exe, Zynk-Console.exe and Zynk-Setup.exe with Authenticode.
#
# You need a code-signing certificate. Without one, signing is skipped and
# Windows SmartScreen will show "Unknown publisher".
#
# Supported inputs (environment variables or parameters):
#   ZYNK_SIGN_PFX         path to a .pfx file
#   ZYNK_SIGN_PASSWORD    password for the .pfx
#   ZYNK_SIGN_THUMBPRINT  SHA-1 thumbprint of a cert in the Windows store
#   ZYNK_SIGN_SUBJECT     subject name of a cert in the Windows store
#   ZYNK_SIGNTOOL         full path to signtool.exe (optional)
#
# Example:
#   $env:ZYNK_SIGN_PFX = "C:\keys\zynk.pfx"
#   $env:ZYNK_SIGN_PASSWORD = "secret"
#   .\sign_build.ps1

param(
    [string]$Pfx = $env:ZYNK_SIGN_PFX,
    [string]$Password = $env:ZYNK_SIGN_PASSWORD,
    [string]$Thumbprint = $env:ZYNK_SIGN_THUMBPRINT,
    [string]$Subject = $env:ZYNK_SIGN_SUBJECT,
    [string]$SignTool = $env:ZYNK_SIGNTOOL,
    [string]$DistPath = ""
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $DistPath) { $DistPath = Join-Path $Root "dist" }
$Timestamp = "http://timestamp.digicert.com"

function Find-SignTool {
    if ($SignTool -and (Test-Path $SignTool)) { return $SignTool }

    $cmd = Get-Command signtool.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }

    $kitsRoot = Join-Path ${env:ProgramFiles(x86)} "Windows Kits\10\bin"
    if (Test-Path $kitsRoot) {
        $dirs = Get-ChildItem $kitsRoot -Directory -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending
        foreach ($d in $dirs) {
            $candidate = Join-Path $d.FullName "x64\signtool.exe"
            if (Test-Path $candidate) { return $candidate }
        }
    }
    return $null
}

if (-not $Pfx -and -not $Thumbprint -and -not $Subject) {
    Write-Host ""
    Write-Host "Signing skipped: no certificate configured."
    Write-Host "SmartScreen will show 'Unknown publisher' / 'Windows protected your PC'."
    Write-Host ""
    Write-Host "To sign, buy an OV/EV code-signing certificate (or use Azure Trusted Signing),"
    Write-Host "then set ZYNK_SIGN_PFX + ZYNK_SIGN_PASSWORD (or ZYNK_SIGN_THUMBPRINT)."
    exit 0
}

$tool = Find-SignTool
if (-not $tool) {
    Write-Host "signtool.exe was not found."
    Write-Host "Install 'Windows SDK Signing Tools' or set ZYNK_SIGNTOOL to signtool.exe."
    exit 1
}

$files = @(
    (Join-Path $DistPath "Zynk.exe"),
    (Join-Path $DistPath "Zynk\Zynk.exe"),
    (Join-Path $DistPath "Zynk\Zynk-Console.exe"),
    (Join-Path $DistPath "Zynk-Setup.exe")
) | Where-Object { Test-Path $_ }

if (-not $files) {
    Write-Host "Nothing to sign. Build first."
    exit 1
}

foreach ($file in $files) {
    Write-Host "Signing $file"
    $signArgs = @("sign", "/fd", "SHA256", "/td", "SHA256", "/tr", $Timestamp, "/v")
    if ($Pfx) {
        $signArgs += @("/f", $Pfx)
        if ($Password) { $signArgs += @("/p", $Password) }
    } elseif ($Thumbprint) {
        $signArgs += @("/sha1", $Thumbprint)
    } else {
        $signArgs += @("/n", $Subject)
    }
    $signArgs += $file

    & $tool @signArgs
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Signing failed for $file"
        exit $LASTEXITCODE
    }

    & $tool verify /pa /v $file | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Signature verification failed for $file"
        exit $LASTEXITCODE
    }
}

Write-Host ""
Write-Host "All files signed and verified."

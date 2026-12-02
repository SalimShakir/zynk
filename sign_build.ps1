# Signs Zynk.exe, Zynk-Console.exe and Zynk-Setup.exe with Authenticode.
#
# Quick start:
#   .\sign_build.ps1 -Choose        pick a .pfx once; later builds reuse it
#   .\choose_signing.bat            same thing, double-clickable
#   .\sign_build.ps1 -Clear         forget the saved certificate
#
# The chosen certificate path is saved to:
#   %LOCALAPPDATA%\Zynk\signing_pfx.txt
# If you enter a .pfx password, it is stored encrypted for your Windows user
# with DPAPI at:
#   %LOCALAPPDATA%\Zynk\signing_password.bin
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
    [string]$DistPath = "",
    [switch]$Choose,
    [switch]$Clear
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $DistPath) { $DistPath = Join-Path $Root "dist" }
$Timestamp = "http://timestamp.digicert.com"

$ConfigRoot = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { $env:USERPROFILE }
$ConfigDir = Join-Path $ConfigRoot "Zynk"
$PfxConfig = Join-Path $ConfigDir "signing_pfx.txt"
$ThumbprintConfig = Join-Path $ConfigDir "signing_thumbprint.txt"
$PasswordConfig = Join-Path $ConfigDir "signing_password.bin"

function Save-TextFile {
    param([string]$Path, [string]$Value)
    if (-not (Test-Path $ConfigDir)) {
        New-Item -ItemType Directory -Path $ConfigDir -Force | Out-Null
    }
    Set-Content -LiteralPath $Path -Value $Value -Encoding ASCII
}

function Read-TextFile {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return $null }
    $value = (Get-Content -LiteralPath $Path -Raw).Trim().Trim('"')
    if ($value) { return $value }
    return $null
}

function Save-ProtectedPassword {
    param([string]$Value)
    if (-not $Value) {
        if (Test-Path $PasswordConfig) { Remove-Item -LiteralPath $PasswordConfig -Force }
        return
    }
    try {
        Add-Type -AssemblyName System.Security | Out-Null
        $bytes = [Text.Encoding]::UTF8.GetBytes($Value)
        $blob = [Security.Cryptography.ProtectedData]::Protect(
            $bytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        [IO.File]::WriteAllBytes($PasswordConfig, $blob)
    } catch {
        Write-Host "Could not remember the password. Set ZYNK_SIGN_PASSWORD for future builds."
    }
}

function Read-ProtectedPassword {
    if (-not (Test-Path $PasswordConfig)) { return $null }
    try {
        Add-Type -AssemblyName System.Security | Out-Null
        $blob = [IO.File]::ReadAllBytes($PasswordConfig)
        $bytes = [Security.Cryptography.ProtectedData]::Unprotect(
            $blob, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        return [Text.Encoding]::UTF8.GetString($bytes)
    } catch {
        Write-Host "Saved signing password could not be read. Run sign_build.ps1 -Choose again."
        return $null
    }
}

function Read-PlainPassword {
    param([string]$Path)
    $secure = Read-Host "Password for $(Split-Path -Leaf $Path) (press Enter if none)" -AsSecureString
    if ($secure.Length -eq 0) { return "" }
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
}

function Select-PfxFile {
    Add-Type -AssemblyName System.Windows.Forms | Out-Null
    $dialog = New-Object System.Windows.Forms.OpenFileDialog
    $dialog.Title = "Choose your code-signing certificate"
    $dialog.Filter = "Code-signing certificate (*.pfx;*.p12)|*.pfx;*.p12|All files (*.*)|*.*"
    $dialog.CheckFileExists = $true
    $dialog.Multiselect = $false
    if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
        return $dialog.FileName
    }
    return $null
}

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

if ($Clear) {
    foreach ($file in @($PfxConfig, $ThumbprintConfig, $PasswordConfig)) {
        if (Test-Path $file) { Remove-Item -LiteralPath $file -Force }
    }
    Write-Host "Cleared the saved signing certificate and password."
    exit 0
}

if ($Choose) {
    $picked = Select-PfxFile
    if ($picked) {
        $Pfx = $picked
        $Thumbprint = ""
        $Subject = ""
        Save-TextFile -Path $PfxConfig -Value $picked
        if (Test-Path $ThumbprintConfig) { Remove-Item -LiteralPath $ThumbprintConfig -Force }
        Write-Host "Saved certificate: $picked"
        if (-not $Password) {
            $Password = Read-PlainPassword $picked
            Save-ProtectedPassword $Password
        }
    } else {
        # The user cancelled the file picker. Offer an installed certificate.
        $storeCerts = @(Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert -ErrorAction SilentlyContinue)
        if ($storeCerts.Count -eq 1) {
            $Thumbprint = $storeCerts[0].Thumbprint
            Save-TextFile -Path $ThumbprintConfig -Value $Thumbprint
            if (Test-Path $PfxConfig) { Remove-Item -LiteralPath $PfxConfig -Force }
            Remove-Item -LiteralPath $PasswordConfig -Force -ErrorAction SilentlyContinue
            Write-Host "Using installed certificate: $($storeCerts[0].Subject)"
        } elseif ($storeCerts.Count -gt 1) {
            Write-Host "Choose a certificate from the Windows store with -Thumbprint:"
            foreach ($cert in $storeCerts) {
                Write-Host ("  {0}  {1}" -f $cert.Thumbprint, $cert.Subject)
            }
            exit 0
        } else {
            Write-Host "No certificate selected. Nothing changed."
            exit 0
        }
    }
} elseif (-not $Pfx -and -not $Thumbprint -and -not $Subject) {
    $Pfx = Read-TextFile $PfxConfig
    if (-not $Pfx) { $Thumbprint = Read-TextFile $ThumbprintConfig }
    if ($Pfx) { Write-Host "Using saved certificate: $Pfx" }
    if ($Thumbprint) { Write-Host "Using saved certificate thumbprint: $Thumbprint" }
}

if ($Pfx -and -not $Password) {
    $Password = Read-ProtectedPassword
}

if (-not $Pfx -and -not $Thumbprint -and -not $Subject) {
    Write-Host ""
    Write-Host "Signing skipped: no certificate configured."
    Write-Host "SmartScreen will show 'Unknown publisher' / 'Windows protected your PC'."
    Write-Host ""
    Write-Host "To choose a certificate once (remembered for future builds):"
    Write-Host "  .\sign_build.ps1 -Choose"
    Write-Host "  or double-click choose_signing.bat"
    Write-Host ""
    Write-Host "A self-signed certificate does not remove the SmartScreen warning."
    Write-Host "Use an OV/EV code-signing certificate or Azure Trusted Signing."
    exit 0
}

if ($Pfx -and -not (Test-Path $Pfx)) {
    Write-Host "Certificate file not found: $Pfx"
    Write-Host "Run .\sign_build.ps1 -Choose to pick another one."
    exit 1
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
    Write-Host "Nothing to sign yet. Build the app, then run this script again."
    exit 0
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
        if ($Pfx) {
            Write-Host "If the .pfx has a password, run .\sign_build.ps1 -Choose again"
            Write-Host "or set ZYNK_SIGN_PASSWORD before building."
        }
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

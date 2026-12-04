<#
.SYNOPSIS
Builds Zynk and publishes a GitHub release, including update.json.

.EXAMPLE
.\release.ps1 -Version 1.1.0 -Notes "Added X and fixed Y"

.EXAMPLE
.\release.ps1 -Version 1.0.1 -SkipBuild
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$Version,

    [string]$Notes = "",

    [switch]$SkipBuild,

    [switch]$NoPush
)

$ErrorActionPreference = "Stop"
$Repo = "SalimShakir/zynk"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

function Find-Gh {
    $cmd = Get-Command gh -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidate = Join-Path $env:ProgramFiles "GitHub CLI\gh.exe"
    if (Test-Path $candidate) { return $candidate }
    throw "GitHub CLI (gh) not found. Install it with: winget install GitHub.cli"
}

$gh = Find-Gh
& $gh auth status *> $null
if ($LASTEXITCODE -ne 0) {
    throw "Not logged in to GitHub. Run: gh auth login"
}

$Version = $Version.Trim()
if ($Version.StartsWith("v") -or $Version.StartsWith("V")) {
    $Version = $Version.Substring(1)
}
if ($Version -notmatch '^\d+\.\d+\.\d+([-.][0-9A-Za-z.-]+)?$') {
    throw "Version must look like 1.2.3 (got '$Version')."
}

$branch = (git rev-parse --abbrev-ref HEAD).Trim()
if ($branch -ne "main") {
    throw "Releases must be made from the 'main' branch (currently '$branch')."
}

Write-Host "Zynk $Version" -ForegroundColor Cyan

# Keep the single version source in sync before building.
$versionFile = Join-Path $Root "version.py"
Set-Content -Path $versionFile -Value "__version__ = `"$Version`"" -Encoding ASCII

if (-not $SkipBuild) {
    Write-Host "Building..."
    cmd /c "echo. | build_exe.bat"
    if ($LASTEXITCODE -ne 0) {
        throw "Build failed. Nothing was published."
    }
}

# Helper: compute SHA-256 of a file if it exists
function Compute-Sha256 {
    param([string]$Path)
    if (Test-Path $Path) {
        $hash = (Get-FileHash -Path $Path -Algorithm SHA256).Hash.ToLower()
        return $hash
    }
    return ""
}

# Helper: construct download URL for a platform asset
function Get-AssetUrl {
    param([string]$Version, [string]$AssetName, [string]$PlatformTag)
    # Naming convention based on build.yml matrix targets:
    # windows-x64: Zynk-Setup.exe
    # windows-arm64: Zynk-{Version}-windows-arm64-portable.zip
    # linux-x64: Zynk-{Version}-linux-x64.deb
    # linux-arm64: Zynk-{Version}-linux-arm64.deb
    switch -regex ($PlatformTag) {
        "windows-x64" { "https://github.com/$Repo/releases/download/v$Version/Zynk-Setup.exe" }
        "windows-arm64" { "https://github.com/$Repo/releases/download/v$Version/Zynk-${Version}-windows-arm64-portable.zip" }
        "linux-x64" { "https://github.com/$Repo/releases/download/v$Version/Zynk-${Version}-linux-x64.deb" }
        "linux-arm64" { "https://github.com/$Repo/releases/download/v$Version/Zynk-${Version}-linux-arm64.deb" }
        default { "https://github.com/$Repo/releases/download/v$Version/$AssetName" }
    }
}

# --- Gather SHA-256 hashes for all platform assets ---
# Top-level backward-compatible fields (always point to Windows x64 Setup.exe)
$setupPath = Join-Path $Root "dist\Zynk-Setup.exe"
$setupSha256 = Compute-Sha256 -Path $setupPath

# Platform-specific assets (URLs constructed; SHA-256 computed where files exist in dist)
$assets = @{}

# Windows x64 - always include at top level
if ($setupPath -and (Test-Path $setupPath)) {
    $assets["windows-x64"] = @{
        url = "https://github.com/$Repo/releases/download/v$Version/Zynk-Setup.exe"
        sha256 = $setupSha256
    }
}

# Windows ARM64 portable ZIP
$arm64ZipPattern = Join-Path $Root "dist\Zynk-*${Version}-windows-arm64*portable*zip"
$arm64Zip = Get-ChildItem -Path $Root\dist -Filter "Zynk-*${Version}-windows-arm64*portable*zip" -ErrorAction SilentlyContinue
if ($arm64Zip) {
    $arm64Sha256 = Compute-Sha256 -Path $arm64Zip.FullName
    $assets["windows-arm64"] = @{
        url = Get-AssetUrl -Version $Version -AssetName "Zynk-${Version}-windows-arm64-portable.zip" -PlatformTag "windows-arm64"
        sha256 = $arm64Sha256
    }
} else {
    # Construct URL even if file not yet built; updater will handle gracefully
    $assets["windows-arm64"] = @{
        url = Get-AssetUrl -Version $Version -AssetName "Zynk-${Version}-windows-arm64-portable.zip" -PlatformTag "windows-arm64"
        sha256 = ""
    }
}

# Linux x64 .deb
$linuxX64DebPattern = Join-Path $Root "dist\Zynk-*${Version}-linux-x64*.deb"
$linuxX64Deb = Get-ChildItem -Path $Root\dist -Filter "Zynk-*${Version}-linux-x64*.deb" -ErrorAction SilentlyContinue
if ($linuxX64Deb) {
    $linuxX64Sha256 = Compute-Sha256 -Path $linuxX64Deb.FullName
    $assets["linux-x64"] = @{
        url = Get-AssetUrl -Version $Version -AssetName "Zynk-${Version}-linux-x64.deb" -PlatformTag "linux-x64"
        sha256 = $linuxX64Sha256
    }
} else {
    $assets["linux-x64"] = @{
        url = Get-AssetUrl -Version $Version -AssetName "Zynk-${Version}-linux-x64.deb" -PlatformTag "linux-x64"
        sha256 = ""
    }
}

# Linux ARM64 .deb
$linuxArm64DebPattern = Join-Path $Root "dist\Zynk-*${Version}-linux-arm64*.deb"
$linuxArm64Deb = Get-ChildItem -Path $Root\dist -Filter "Zynk-*${Version}-linux-arm64*.deb" -ErrorAction SilentlyContinue
if ($linuxArm64Deb) {
    $linuxArm64Sha256 = Compute-Sha256 -Path $linuxArm64Deb.FullName
    $assets["linux-arm64"] = @{
        url = Get-AssetUrl -Version $Version -AssetName "Zynk-${Version}-linux-arm64.deb" -PlatformTag "linux-arm64"
        sha256 = $linuxArm64Sha256
    }
} else {
    $assets["linux-arm64"] = @{
        url = Get-AssetUrl -Version $Version -AssetName "Zynk-${Version}-linux-arm64.deb" -PlatformTag "linux-arm64"
        sha256 = ""
    }
}

# --- Build the update.json manifest ---
$assetJson = $assets | ConvertTo-Json -Depth 4 -Compress
$manifest = [ordered]@{
    version   = $Version
    url       = "https://github.com/$Repo/releases/download/v$Version/Zynk-Setup.exe"
    sha256    = $setupSha256
    notes     = $Notes
    assets    = $assets
}
$manifestPath = Join-Path $Root "update.json"
$json = $manifest | ConvertTo-Json -Depth 5 -Compress
$utf8 = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText($manifestPath, $json, $utf8)

Write-Host "Update manifest written to $manifestPath"

# Print asset summary
Write-Host "Assets included:" -ForegroundColor Cyan
foreach ($key in $assets.Keys) {
    $asset = $assets[$key]
    $sha = if ($asset.sha256) { $asset.sha256 } else { "(not computed yet)" }
    Write-Host "  $key: $($asset.url) [SHA-256: $sha]"
}

Write-Host "Installer SHA-256: $setupSha256"

if ($NoPush) {
    Write-Host "NoPush set: skipping commit, push, and release creation."
    Write-Host "Manifest: $manifestPath"
    exit 0
}

git add version.py version_info.txt zynk.ico 2>$null
$pending = git status --porcelain
if ($pending) {
    git commit -m "Release v$Version" | Out-Null
}
git push origin main
if ($LASTEXITCODE -ne 0) {
    throw "git push failed. Nothing was published."
}

$tag = "v$Version"
Write-Host "Creating GitHub release $tag..."

if ($Notes) {
    & $gh release create $tag $setupPath $portable $portableZip $manifestPath `
        --repo $Repo `
        --title "Zynk $Version" `
        --notes $Notes `
        --latest
} else {
    & $gh release create $tag $setupPath $portable $portableZip $manifestPath `
        --repo $Repo `
        --title "Zynk $Version" `
        --generate-notes `
        --latest
}
if ($LASTEXITCODE -ne 0) {
    throw "gh release create failed. The git commit was pushed, but the release was not created."
}

Write-Host ""
Write-Host "Released Zynk $Version" -ForegroundColor Green
Write-Host "Download: https://github.com/$Repo/releases/latest"
Write-Host "Manifest: https://github.com/$Repo/releases/latest/download/update.json"
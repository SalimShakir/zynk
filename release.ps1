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

$setup = Join-Path $Root "dist\Zynk-Setup.exe"
$portable = Join-Path $Root "dist\Zynk.exe"
$portableZip = Join-Path $Root "dist\Zynk-Portable.zip"
foreach ($file in @($setup, $portable, $portableZip)) {
    if (-not (Test-Path $file)) {
        throw "Missing build output: $file"
    }
}

$sha = (Get-FileHash -Path $setup -Algorithm SHA256).Hash.ToLower()
$assetUrl = "https://github.com/$Repo/releases/download/v$Version/Zynk-Setup.exe"
$manifest = [ordered]@{
    version   = $Version
    url       = $assetUrl
    sha256    = $sha
    notes     = $Notes
}
$manifestPath = Join-Path $Root "update.json"
$json = $manifest | ConvertTo-Json
$utf8 = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText($manifestPath, $json, $utf8)

Write-Host "Installer SHA-256: $sha"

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
    & $gh release create $tag $setup $portable $portableZip $manifestPath `
        --repo $Repo `
        --title "Zynk $Version" `
        --notes $Notes `
        --latest
} else {
    & $gh release create $tag $setup $portable $portableZip $manifestPath `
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

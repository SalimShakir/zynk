@echo off
setlocal EnableExtensions
REM The script lives in msix\ but everything it touches is relative to the
REM repository root (requirements.txt, zynk.spec, make_* scripts,
REM msix\generate_assets.py, ...), so always switch there first - no
REM matter where it was launched from (double-click, "Run as
REM administrator" which starts in System32, or any other folder).
cd /d "%~dp0.."
title Zynk - Build Microsoft Store (MSIX) package

REM Builds the Microsoft Store package without touching the regular
REM build_exe.bat / installer.iss / release.ps1 workflows:
REM   dist\Zynk-Store.msix    unsigned package (sign with your Store cert)
REM
REM Optional argument:
REM   build_msix.bat --sign-test
REM     creates (or reuses) a local self-signed certificate whose subject
REM     matches the manifest Publisher, signs the package with signtool,
REM     and trusts the certificate in the machine's TrustedPeople store
REM     (one admin UAC prompt) so the package installs with
REM     Add-AppxPackage for local testing.
REM
REM The package never carries the ViGEmBus driver installer:
REM ZYNK_MSIX_BUILD=1 makes zynk.spec bundle only the ViGEm client DLL,
REM and the empty msix_mode marker file dropped next to Zynk.exe switches
REM the app into Store mode (no bundled driver installer, no UAC, no
REM in-app updater; the GUI links to the ViGEmBus releases page instead).

set "SIGN_TEST="
if /i "%~1"=="--sign-test" set "SIGN_TEST=1"

REM The :find_sdk_tool subroutine writes each tool's path into the variable
REM named by its second argument. The assignment must happen inside the
REM subroutine: a "set VAR=%RESULT%" inside a parenthesized if-block would
REM expand the variable when the block is parsed - before the call has run
REM - which is how signtool once ended up pointing at makeappx.exe.
echo Locating Windows SDK tools...
call :find_sdk_tool makeappx.exe MAKEAPPX
if not defined MAKEAPPX (
    echo makeappx.exe was not found in PATH or the Windows SDK.
    echo Install the Windows SDK:  winget install Microsoft.WindowsSDK.10.0.26100
    pause
    exit /b 1
)
if defined SIGN_TEST (
    call :find_sdk_tool signtool.exe SIGNTOOL
    if not defined SIGNTOOL (
        echo signtool.exe was not found in PATH or the Windows SDK.
        pause
        exit /b 1
    )
)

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

REM Store icon assets. generate_assets.py skips regeneration when all four
REM PNGs already exist in msix\assets, so this only generates them when
REM they are missing (fresh clone, or after a checkout without assets).
echo Checking Microsoft Store icon assets...
python msix\generate_assets.py
if errorlevel 1 (
    echo Could not generate the Store icon assets.
    pause
    exit /b 1
)

REM Work outside the OneDrive folder to avoid cloud-sync file locks.
set "BUILD_ROOT=%LOCALAPPDATA%\ZynkBuildMSIX"
if exist "%BUILD_ROOT%" rd /s /q "%BUILD_ROOT%" >nul 2>&1
set "DIST=%BUILD_ROOT%\dist"
set "STAGE=%BUILD_ROOT%\stage"
mkdir "%DIST%" >nul 2>&1

echo.
echo Building the app folder ^(PyInstaller onedir, no ViGEmBus installer^)...
set "ZYNK_MSIX_BUILD=1"
python -m PyInstaller --noconfirm --distpath "%DIST%" --workpath "%BUILD_ROOT%\build" zynk.spec
set "ZYNK_MSIX_BUILD="
if errorlevel 1 (
    echo.
    echo Build failed. See the messages above.
    pause
    exit /b 1
)
if not exist "%DIST%\Zynk\Zynk.exe" (
    echo PyInstaller did not produce %DIST%\Zynk\Zynk.exe.
    pause
    exit /b 1
)

REM Empty marker next to Zynk.exe: switches zynk.py / zynk_gui.py /
REM updater.py into Microsoft Store mode at runtime.
type nul > "%DIST%\Zynk\msix_mode"

echo.
echo Staging the MSIX package...
xcopy /e /i /y /q "%DIST%\Zynk" "%STAGE%\Zynk" >nul
if errorlevel 1 (
    echo Could not stage the app folder.
    pause
    exit /b 1
)
xcopy /e /i /y /q "msix\assets" "%STAGE%\assets" >nul
if errorlevel 1 (
    echo Could not stage msix\assets.
    pause
    exit /b 1
)
copy /y "msix\AppxManifest.xml" "%STAGE%\AppxManifest.xml" >nul
if errorlevel 1 (
    echo Could not stage msix\AppxManifest.xml.
    pause
    exit /b 1
)

REM Inject the version read from version.py (MSIX needs a 4-part version).
powershell -NoProfile -Command ^
  "$ErrorActionPreference='Stop'; $m=[xml](Get-Content -Raw '%STAGE%\AppxManifest.xml'); $m.Package.Identity.Version='%APPVER%.0'; $m.Save('%STAGE%\AppxManifest.xml')"
if errorlevel 1 (
    echo Could not write the package version into the staged manifest.
    pause
    exit /b 1
)

if not exist "dist" mkdir "dist"

echo.
echo Packing unsigned package...
"%MAKEAPPX%" pack /o /d "%STAGE%" /p "%BUILD_ROOT%\Zynk-Store.msix"
if errorlevel 1 (
    echo makeappx failed to pack the package.
    pause
    exit /b 1
)
set "MSIX=%BUILD_ROOT%\Zynk-Store.msix"

if defined SIGN_TEST goto :sign_test

copy /y "%MSIX%" "dist\Zynk-Store.msix" >nul
if errorlevel 1 (
    echo Could not copy the package into dist\.
    echo It is available at: %MSIX%
    pause
    exit /b 1
)

echo.
echo ============================================================
echo  Done:
echo    Package : dist\Zynk-Store.msix  (unsigned)
echo.
echo  Sign it with your Microsoft Store certificate before
echo  submitting it to Partner Center. For local install testing,
echo  run:  msix\build_msix.bat --sign-test
echo ============================================================
echo.
pause
exit /b 0

:sign_test
echo.
echo Signing for local testing (--sign-test)...
REM The certificate subject must match the manifest Publisher: signtool
REM refuses to sign (SignerSign 0x8007000b) and Add-AppxPackage refuses
REM to install when the signer's subject differs from the Publisher.
set "MSIX_PUBLISHER="
for /f "usebackq delims=" %%p in (`powershell -NoProfile -Command "$ErrorActionPreference='Stop'; $m=[xml](Get-Content -Raw 'msix\AppxManifest.xml'); Write-Output $m.Package.Identity.Publisher"`) do set "MSIX_PUBLISHER=%%p"
if not defined MSIX_PUBLISHER (
    echo Could not read the Publisher from msix\AppxManifest.xml.
    pause
    exit /b 1
)
echo   Publisher: %MSIX_PUBLISHER%

set "CERT_PFX=%BUILD_ROOT%\Zynk-TestSigning.pfx"
set "CERT_CER=%BUILD_ROOT%\Zynk-TestSigning.cer"

REM Reuse an existing test certificate from the user's store, else create
REM one. The TextExtension values are the code-signing EKU and the critical
REM basic-constraints entry that MSIX signing requires. A certificate is
REM reused only when BOTH its friendly name AND its subject match the
REM manifest Publisher: signtool refuses to sign a package whose Publisher
REM differs from the signer's subject (SignerSign error 0x8007000b), so a
REM cert created for an older manifest must not be reused.
powershell -NoProfile -Command ^
  "$ErrorActionPreference='Stop';" ^
  "$c = Get-ChildItem 'Cert:\CurrentUser\My' | Where-Object { $_.FriendlyName -eq 'Zynk MSIX test signing' -and $_.Subject -eq '%MSIX_PUBLISHER%' } | Sort-Object NotAfter -Descending | Select-Object -First 1;" ^
  "if (-not $c) { $c = New-SelfSignedCertificate -Type Custom -Subject '%MSIX_PUBLISHER%' -KeyUsage DigitalSignature -FriendlyName 'Zynk MSIX test signing' -CertStoreLocation 'Cert:\CurrentUser\My' -TextExtension @('2.5.29.37={text}1.3.6.1.5.5.7.3.3','2.5.29.19={text}') };" ^
  "$p = ConvertTo-SecureString 'ZynkTestOnly' -AsPlainText -Force;" ^
  "Export-PfxCertificate -Cert $c -FilePath '%CERT_PFX%' -Password $p | Out-Null;" ^
  "Export-Certificate -Cert $c -FilePath '%CERT_CER%' | Out-Null"
if errorlevel 1 (
    echo Could not create the test signing certificate.
    pause
    exit /b 1
)

echo Signing the package...
"%SIGNTOOL%" sign /fd SHA256 /f "%CERT_PFX%" /p ZynkTestOnly "%MSIX%"
if errorlevel 1 (
    echo signtool failed to sign the package.
    pause
    exit /b 1
)

REM Trust the test certificate so Add-AppxPackage accepts the package.
REM The deployment stack validates the signature's root chain, so the
REM self-signed cert must be in the LOCAL MACHINE TrustedPeople store
REM (the documented MSIX test-signing recipe). A per-user import is NOT
REM enough: Add-AppxPackage fails with 0x800B0109 "root certificate must
REM be trusted". The import needs an administrator - try it directly,
REM then via a single UAC prompt, and print the manual command if both
REM fail.
powershell -NoProfile -Command ^
  "$ErrorActionPreference='Stop';" ^
  "if (-not (Get-ChildItem 'Cert:\LocalMachine\TrustedPeople' | Where-Object { $_.Subject -eq '%MSIX_PUBLISHER%' })) {" ^
  "  try { Import-Certificate -FilePath '%CERT_CER%' -CertStoreLocation 'Cert:\LocalMachine\TrustedPeople' | Out-Null }" ^
  "  catch { Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-Command','Import-Certificate -FilePath ''%CERT_CER%'' -CertStoreLocation ''Cert:\LocalMachine\TrustedPeople'' | Out-Null' }" ^
  "}" ^
  "if (-not (Get-ChildItem 'Cert:\LocalMachine\TrustedPeople' | Where-Object { $_.Subject -eq '%MSIX_PUBLISHER%' })) { exit 1 }"
if errorlevel 1 (
    echo Could not trust the test certificate: LocalMachine\TrustedPeople needs an administrator.
    echo Run this once from an elevated PowerShell, then install:
    echo    Import-Certificate -FilePath "%CERT_CER%" -CertStoreLocation Cert:\LocalMachine\TrustedPeople
)

copy /y "%MSIX%" "dist\Zynk-Store.msix" >nul
copy /y "%CERT_CER%" "dist\Zynk-Store-TestSigning.cer" >nul

echo.
echo ============================================================
echo  Done:
echo    Package  : dist\Zynk-Store.msix  (test-signed)
echo    Test cert: dist\Zynk-Store-TestSigning.cer
echo.
echo  Install locally:
echo    powershell Add-AppxPackage -Path "dist\Zynk-Store.msix"
echo.
echo  The certificate is self-signed for local testing only -
echo  remove it with Certmgr.msc when finished testing.
echo ============================================================
echo.
pause
exit /b 0

REM ---- find_sdk_tool: PATH first, then the newest Windows SDK ----------
REM Usage: call :find_sdk_tool <tool.exe> <OUTPUT_VAR>
REM Assigns <OUTPUT_VAR> itself (never do "set VAR=%RESULT%" inside a
REM parenthesized block: the expansion happens when the block is parsed,
REM before the call runs, which silently resolved signtool to
REM makeappx.exe in earlier revisions).
:find_sdk_tool
set "%~2="
for /f "delims=" %%p in ('where %~1 2^>nul') do (
    if not defined %~2 set "%~2=%%p"
)
if defined %~2 goto :eof
set "KIT=%ProgramFiles(x86)%\Windows Kits\10\bin"
set "KITVER="
for /f "delims=" %%d in ('dir /b /a:d "%KIT%\10.*" 2^>nul') do set "KITVER=%%d"
if not defined KITVER goto :eof
if exist "%KIT%\%KITVER%\x64\%~1" (
    set "%~2=%KIT%\%KITVER%\x64\%~1"
    goto :eof
)
if exist "%KIT%\%KITVER%\%~1" set "%~2=%KIT%\%KITVER%\%~1"
goto :eof

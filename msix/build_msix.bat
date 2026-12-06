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
REM     and trusts the certificate for the current user so the package
REM     can be installed with Add-AppxPackage for local testing.
REM
REM The package never carries the ViGEmBus driver installer:
REM ZYNK_MSIX_BUILD=1 makes zynk.spec bundle only the ViGEm client DLL,
REM and the empty msix_mode marker file dropped next to Zynk.exe switches
REM the app into Store mode (no bundled driver installer, no UAC, no
REM in-app updater; the GUI links to the ViGEmBus releases page instead).

set "SIGN_TEST="
if /i "%~1"=="--sign-test" set "SIGN_TEST=1"

echo Locating Windows SDK tools...
call :find_sdk_tool makeappx.exe
if not defined SDK_TOOL (
    echo makeappx.exe was not found in PATH or the Windows SDK.
    echo Install the Windows SDK:  winget install Microsoft.WindowsSDK.10.0.26100
    pause
    exit /b 1
)
set "MAKEAPPX=%SDK_TOOL%"
set "SIGNTOOL="
if defined SIGN_TEST (
    call :find_sdk_tool signtool.exe
    if not defined SDK_TOOL (
        echo signtool.exe was not found in PATH or the Windows SDK.
        pause
        exit /b 1
    )
    set "SIGNTOOL=%SDK_TOOL%"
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
REM The certificate subject must match the manifest Publisher, otherwise
REM Add-AppxPackage refuses the package.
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
REM basic-constraints entry that MSIX signing requires.
powershell -NoProfile -Command ^
  "$ErrorActionPreference='Stop';" ^
  "$c = Get-ChildItem 'Cert:\CurrentUser\My' | Where-Object { $_.FriendlyName -eq 'Zynk MSIX test signing' } | Sort-Object NotAfter -Descending | Select-Object -First 1;" ^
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

REM Trust the test certificate for the current user (no admin needed) so
REM Add-AppxPackage accepts the locally signed package.
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; Import-Certificate -FilePath '%CERT_CER%' -CertStoreLocation 'Cert:\CurrentUser\TrustedPeople' | Out-Null"
if errorlevel 1 (
    echo Could not trust the test certificate automatically.
    echo Import %CERT_CER% into CurrentUser\TrustedPeople manually.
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
:find_sdk_tool
set "SDK_TOOL="
for /f "delims=" %%p in ('where %~1 2^>nul') do (
    if not defined SDK_TOOL set "SDK_TOOL=%%p"
)
if defined SDK_TOOL goto :eof
set "KIT=%ProgramFiles(x86)%\Windows Kits\10\bin"
set "KITVER="
for /f "delims=" %%d in ('dir /b /a:d "%KIT%\10.*" 2^>nul') do set "KITVER=%%d"
if not defined KITVER goto :eof
if exist "%KIT%\%KITVER%\x64\%~1" (
    set "SDK_TOOL=%KIT%\%KITVER%\x64\%~1"
    goto :eof
)
if exist "%KIT%\%KITVER%\%~1" set "SDK_TOOL=%KIT%\%KITVER%\%~1"
goto :eof

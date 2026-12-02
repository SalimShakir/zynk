# Code signing Zynk

The build is already wired for Authenticode signing. It signs:

1. `dist\Zynk.exe` (portable)
2. `dist\Zynk\Zynk.exe` and `Zynk-Console.exe` (installer payload)
3. `dist\Zynk-Setup.exe` (the installer)

If no certificate is configured, the build still succeeds and produces
unsigned files. Windows SmartScreen will then show **"Unknown publisher"**
/ "Windows protected your PC".

If a certificate *is* configured but signing fails, the build stops instead of
publishing unsigned files.

## Choose a certificate once (recommended)

1. Double-click `choose_signing.bat` (or run `.\sign_build.ps1 -Choose`).
2. Pick your `.pfx` or `.p12` file.
3. Enter its password when asked.

The choice is saved for your Windows user:

- `%LOCALAPPDATA%\Zynk\signing_pfx.txt` — certificate path
- `%LOCALAPPDATA%\Zynk\signing_password.bin` — password, encrypted with
  Windows DPAPI (only your user account can decrypt it)

After that, `build_exe.bat` and `release.ps1` sign automatically. To forget the
saved certificate and password:

```powershell
.\sign_build.ps1 -Clear
```

If the certificate is already installed in the Windows certificate store,
cancel the file picker. When exactly one code-signing certificate is installed,
it is used and remembered. To choose one of several, pass its thumbprint:

```powershell
.\sign_build.ps1 -Thumbprint AB12CD34...
```

## Why you cannot just "turn signing on"

Signing proves *who built the file*. That requires a private key issued to
a verified identity. There is no free way to get SmartScreen trust for an
arbitrary app:

- A **self-signed certificate** can sign the exe, but Windows does not
  trust it, so SmartScreen still warns. It only helps internal testing.
- A **standard OV code-signing certificate** works, but SmartScreen
  reputation builds up over time/downloads.
- An **EV certificate** or **Azure Trusted Signing** is trusted
  immediately by SmartScreen.

## What to buy

- OV/EV code-signing certificate from DigiCert, Sectigo, SSL.com, etc.
  (identity verification required; EV usually ships on a hardware token).
- Or Microsoft **Azure Trusted Signing** (subscription + identity
  validation; no USB token, signs in CI).

## Manual options

### Option A: PFX file

```bat
set ZYNK_SIGN_PFX=C:\keys\zynk.pfx
set ZYNK_SIGN_PASSWORD=your-password
build_exe.bat
```

### Option B: Certificate installed in the Windows store

```bat
set ZYNK_SIGN_THUMBPRINT=AB12CD34...
build_exe.bat
```

or

```bat
set ZYNK_SIGN_SUBJECT=Your Company Name
build_exe.bat
```

### Option C: Sign an existing build

```bat
powershell -ExecutionPolicy Bypass -File sign_build.ps1
```

`signtool.exe` is required. It comes with the Windows SDK ("Signing
Tools"). If it is not on PATH, set:

```bat
set ZYNK_SIGNTOOL=C:\Program Files (x86)\Windows Kits\10\bin\10.0.xxxxx.0\x64\signtool.exe
```

The script timestamps with DigiCert and verifies every signature.

## Azure Trusted Signing

`signtool` supports Trusted Signing through its dlib. Configure it with
Microsoft's `Azure.CodeSigning.Dlib.dll` and a metadata JSON, then point
`ZYNK_SIGNTOOL` at the matching `signtool`, or sign in your CI pipeline
after `build_exe.bat` (the unsigned artifacts are all in `dist\`).

## Checking a signature

```bat
signtool verify /pa /v dist\Zynk-Setup.exe
```

Windows Explorer -> file Properties -> Digital Signatures should also
show the certificate.

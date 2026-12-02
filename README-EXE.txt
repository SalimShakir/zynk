Zynk Receiver - Windows App
===========================

WHAT THIS IS
  Zynk turns your PC into a receiver so your phone can act as a gamepad,
  gyro controller, mouse, pen tablet or keyboard over Wi-Fi.

DOWNLOAD / INSTALL
  1. Run Zynk-Setup.exe.
  2. Windows may show "Windows protected your PC" if the build is not
     code-signed. Click "More info" -> "Run anyway".
  3. Click "Yes" on the UAC prompt. Setup installs the app, the bundled
     ViGEmBus virtual-controller driver (only if missing), and a firewall
     rule so your phone can connect.
  4. If Windows asks to restart after the driver install, restart and
     open Zynk again.
  5. Launch Zynk from the Start Menu or the desktop shortcut.

WHAT YOU SEE
  Zynk opens as a normal desktop window (no CMD window). It shows:
    - a QR code to scan with your phone
    - the 6-digit pairing PIN
    - the address (https://192.168.x.x:8000)
    - live status: "Waiting for phone" / "Phone connected"
    - buttons: Copy link, Copy PIN, New PIN, Quit

CONNECT YOUR PHONE
  1. Connect the phone to the same Wi-Fi as the PC.
  2. Scan the QR code, or open the address shown in the window.
  3. The certificate warning is normal (self-signed).
     Tap "Advanced" -> "Proceed".
  4. Enter the 6-digit PIN and tap Start.

DAILY USE
  - Open Zynk from the Start Menu. The driver is already installed, so
    there is no UAC prompt and the window opens directly.
  - The PIN changes every launch; use the current one.
  - Click the address bar to copy the pairing link, or use "Copy link".
    "Copy PIN" copies just the 6-digit code.

UPDATES
  - The version is shown in the bottom-left corner of the window.
  - Click "Check for updates" to look for a newer release.
  - If one is available, the link becomes "Update to vX.Y.Z". Click it,
    confirm, and Zynk downloads, verifies, and installs the update.
  - Updates are optional; nothing is installed without confirmation.
  - Update checking is configured by the person who built Zynk. If this
    build says it is not set up, there is no update server configured.

PORTABLE VERSION (NO INSTALL)
  Zynk.exe is a single-file portable build with the same window.
  - First run asks for UAC once to install the driver.
  - Nothing is installed; settings/cert live in %LOCALAPPDATA%\Zynk.
  - Useful from a USB stick, but the installed version starts faster.

TROUBLESHOOTING / CONSOLE MODE
  The installer also adds "Zynk (Console / troubleshooting)" to the
  Start Menu. It shows the URL, PIN and an ASCII QR code in a console,
  which is handy if the window cannot open or you want to see logs.
  Portable exe: run "Zynk.exe --console".

WHERE FILES ARE STORED
  - App (installed):  C:\Program Files\Zynk
  - Generated TLS certificate and QR images:
        %LOCALAPPDATA%\Zynk
  Uninstall from Windows Settings -> Apps, or the Start Menu shortcut.
  The ViGEmBus driver is left installed, because other apps may use it.

TROUBLESHOOTING
  - Phone cannot connect:
      * Both devices must be on the same Wi-Fi. Guest networks with
        "AP isolation" block this.
      * Allow Zynk on Private networks if Windows Firewall asks.
  - Controller not detected:
      * Restart Windows after the first driver install, then open Zynk.
      * Reinstall ViGEmBus from https://github.com/nefarius/ViGEmBus/releases
  - Port 8000 already in use:
      * Close the other Zynk/Python server and open Zynk again.
  - Antivirus flag:
      * Single-file PyInstaller exes sometimes trigger false positives.
        Use the installed version instead, or add an exclusion.

CODE SIGNING
  The build script signs Zynk.exe, Zynk-Console.exe, the portable exe and
  the installer automatically when a code-signing certificate is provided
  through ZYNK_SIGN_PFX + ZYNK_SIGN_PASSWORD (or ZYNK_SIGN_THUMBPRINT).
  Without a certificate, Windows shows an "Unknown publisher" warning.
  A standard OV certificate builds SmartScreen reputation over time; an
  EV certificate or Azure Trusted Signing is trusted immediately.

NOTES
  - Windows 10/11, 64-bit.
  - Only one phone should control the PC at a time.
  - Layouts and settings are saved per phone. Use Settings -> System ->
    Export / Import to move them between phones.

BUILDING IT YOURSELF
  Run build_exe.bat on Windows with Python 3. It produces the installer,
  portable exe, and app folder in dist\.

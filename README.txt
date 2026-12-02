Zynk Receiver - Quick Setup (Windows PC)
========================================

WHAT THIS IS
  Turns your PC into a receiver so your phone can act as a gamepad /
  gyro controller over your local Wi-Fi.

ONE-TIME SETUP
  1. Unzip this folder anywhere.
  2. Double-click  install.bat
       - Click "Yes" on the Windows admin prompt.
         (Needed to install the virtual controller driver.)
       - It installs Python (if missing), the controller driver, and a
         firewall rule automatically.
  3. Wait for the console to show:
       - a URL like  https://192.168.1.50:8000
       - a 6-digit PIN

CONNECT YOUR PHONE
  1. Connect the phone to the SAME Wi-Fi as the PC.
  2. Open the URL shown in the console.
  3. The certificate warning is normal (self-signed).
     Tap "Advanced" -> "Proceed".
  4. Enter the 6-digit PIN.
  5. Tap Start.

DAILY USE
  - Double-click  start.bat  to run the receiver again.
  - The PIN changes every time the server starts; use the current one.

TROUBLESHOOTING
  - Phone cannot connect:
      * Make sure both devices are on the same Wi-Fi.
        Guest networks with "AP isolation" block this.
      * Allow Python on Private networks if Windows asks.
  - Controller not detected:
      * Reboot once after setup, then run start.bat.
  - Port already in use:
      * Close the other receiver window and try again.

NOTES
  - Only one phone should control the PC at a time.
  - Layouts and settings are saved per phone. Use
    Settings -> System -> Export / Import to move them between phones.

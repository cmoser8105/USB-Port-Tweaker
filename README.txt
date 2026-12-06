USB PORT TWEAKER - get the Windows .exe (no Python needed on your PC)
=====================================================================

GitHub builds the .exe for you on a Windows machine, for free.

1. Sign in at https://github.com (free account is fine).
2. Click "+" (top right) > "New repository". Name it USB-Port-Tweaker,
   leave everything else as-is, click "Create repository".
3. On the new page click "uploading an existing file".
4. Drag EVERYTHING from this folder into the browser, including the
   ".github" folder (it may be hidden - in File Explorer turn on
   View > Show > Hidden items). Click "Commit changes".
5. Open the "Actions" tab. The "Build Windows app" job starts by itself
   and takes about 2 minutes. When it shows a green tick, click it.
6. Under "Artifacts" at the bottom, click "USB-Port-Tweaker-Windows".
   Unzip it - inside is USB-Port-Tweaker.exe. Done!

RUNNING IT
- Double-click USB-Port-Tweaker.exe. Windows asks for administrator
  permission (needed to change USB settings) - click Yes.
- The first time, SmartScreen may say "Windows protected your PC"
  because the app isn't code-signed. Click "More info" > "Run anyway".
- Some antivirus tools flag PyInstaller apps by mistake. The full
  source (usb_port_tweaker.py) is included so you can check it.

ALREADY HAVE PYTHON?  Just double-click build_exe.bat instead.

TIP: Before big changes, use the "Disable + re-enable" style actions on
non-essential devices first. The app warns you before touching a port
with your keyboard/mouse on it.

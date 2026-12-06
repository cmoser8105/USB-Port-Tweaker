@echo off
REM Only needed if you have Python installed and want to build locally.
python -m pip install pyinstaller || goto :fail
python -m PyInstaller --onefile --windowed --uac-admin --name USB-Port-Tweaker usb_port_tweaker.py || goto :fail
echo.
echo Done! Your app is in the "dist" folder: dist\USB-Port-Tweaker.exe
pause
exit /b 0
:fail
echo Build failed. Make sure Python 3.8+ is installed and on PATH.
pause
exit /b 1

@echo off
REM Builds a single LANShare.exe (run on Windows, in this folder)
pip install -r requirements.txt
pyinstaller --onefile --windowed --name LANShare app.py
echo.
echo Done: dist\LANShare.exe  (copy this one file to both PCs - no Python needed there)
pause

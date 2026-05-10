@echo off
setlocal
cd /d "%~dp0"

taskkill /IM DevControlCenter.exe /F >nul 2>nul
python -m pip install -r requirements.txt
pyinstaller --noconfirm --clean --onefile --windowed --uac-admin --name DevControlCenter main.py
endlocal

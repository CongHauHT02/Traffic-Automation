@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ==========================================
echo   AUTO SHORTS - TRAFFIC AUTOMATION (0 VND)
echo ==========================================

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [LOI] Chua cai Python. Tai tai: https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist ".venv" (
    echo [*] Dang tao moi truong ao .venv...
    python -m venv .venv
)

call .venv\Scripts\activate.bat
echo [*] Dang kiem tra thu vien...
pip install -q -r requirements.txt

echo [*] Dang chay tool tao video...
python auto_shorts.py

echo.
pause

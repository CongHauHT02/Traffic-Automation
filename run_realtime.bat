@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

echo ==========================================
echo   AUTO SHORTS VN - REALTIME LIVE DASHBOARD
echo ==========================================

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [LOI] Chua cai Python. Tai tai: https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [*] Dang tao moi truong ao .venv...
    python -m venv .venv
)

call .venv\Scripts\activate.bat
".venv\Scripts\python.exe" -c "import fastapi, uvicorn, playwright" >nul 2>nul
if %errorlevel% neq 0 (
    echo [*] Dang cai dat thu vien va Chromium Playwright...
    ".venv\Scripts\pip.exe" install -r requirements.txt
    ".venv\Scripts\playwright.exe" install chromium
)

echo [*] Dang mo giao dien Realtime tai http://127.0.0.1:8765 ...
start "" cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8765"
".venv\Scripts\python.exe" realtime_app.py
if %errorlevel% neq 0 (
    echo [LOI] Khong khoi chay duoc Realtime Dashboard. Kiem tra logs\run.log.
    pause
    exit /b 1
)
endlocal

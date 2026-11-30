#!/bin/bash
set -e
cd "$(dirname "$0")"

echo "=========================================="
echo "  AUTO SHORTS - TRAFFIC AUTOMATION (0 VND)"
echo "=========================================="

if ! command -v python3 >/dev/null 2>&1; then
    echo "[LOI] Chua cai python3. Cai qua Homebrew: brew install python"
    exit 1
fi

if [ ! -d ".venv" ]; then
    echo "[*] Dang tao moi truong ao .venv..."
    python3 -m venv .venv
fi

source .venv/bin/activate
echo "[*] Dang kiem tra thu vien..."
pip install -q -r requirements.txt

echo "[*] Dang chay tool tao video..."
python3 auto_shorts.py

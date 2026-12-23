"""One-time Windows helper to log into TikTok Creative Center and export slim gzipped Base64 storage_state for GitHub Actions."""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
TIKTOK_CC_URL = (
    "https://ads.tiktok.com/creative/creativeCenter/trends/hashtag"
    "?locale=vi&deviceType=pc&region=VN&period=7"
)
STATE_PATH = BASE_DIR / "config" / "tiktok_state.json"
B64_PATH = BASE_DIR / "temp" / "tiktok_state_b64.txt"

ALLOWED_COOKIE_DOMAINS = ("tiktok.com", "byteoversea.com", "tiktokv.com")
MAX_LOCALSTORAGE_VALUE_LEN = 4096
WARN_SECRET_KB = 45.0


def slim_storage_state(state: dict[str, Any]) -> dict[str, Any]:
    """Keep only TikTok cookies and TikTok origin localStorage entries <= 4096 chars."""
    raw_cookies = state.get("cookies") if isinstance(state, dict) else []
    kept_cookies = [
        c
        for c in (raw_cookies or [])
        if isinstance(c, dict)
        and any(dom in str(c.get("domain") or "").lower() for dom in ALLOWED_COOKIE_DOMAINS)
    ]

    raw_origins = state.get("origins") if isinstance(state, dict) else []
    kept_origins: list[dict[str, Any]] = []
    for orig in raw_origins or []:
        if not isinstance(orig, dict):
            continue
        origin_url = str(orig.get("origin") or "")
        if "tiktok.com" not in origin_url.lower():
            continue
        ls_items = [
            kv
            for kv in (orig.get("localStorage") or [])
            if isinstance(kv, dict) and len(str(kv.get("value") or "")) <= MAX_LOCALSTORAGE_VALUE_LEN
        ]
        kept_origins.append({"origin": origin_url, "localStorage": ls_items})

    return {"cookies": kept_cookies, "origins": kept_origins}


def encode_state_to_b64(state_path: Path = STATE_PATH, b64_path: Path = B64_PATH) -> str:
    """Prune, gzip-compress (level 9), and Base64-encode storage_state JSON into a single-line ASCII file."""
    state = json.loads(state_path.read_text(encoding="utf-8"))
    slim = slim_storage_state(state)
    compact_bytes = json.dumps(slim, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(compact_bytes, compresslevel=9)
    b64 = base64.b64encode(compressed).decode("ascii").replace("\n", "").replace("\r", "")
    b64_path.parent.mkdir(parents=True, exist_ok=True)
    b64_path.write_text(b64, encoding="ascii")
    return b64


def _print_result(b64_str: str) -> None:
    size_kb = len(b64_str) / 1024.0
    print("\n[+] Đã nén & lưu phiên đăng nhập thành công!")
    print(f"    - Local state: {STATE_PATH}")
    print(f"    - Base64 file: {B64_PATH} ({len(b64_str)} ký tự | {size_kb:.2f} KB, 1 dòng gzip+base64)")
    if size_kb > WARN_SECRET_KB:
        print(
            f"[!] CẢNH BÁO: Dung lượng ({size_kb:.2f} KB) > {WARN_SECRET_KB:.0f} KB — "
            "có nguy cơ vượt giới hạn 48 KB của GitHub Actions Secrets!"
        )
    print("\n[HƯỚNG DẪN ĐƯA LÊN GITHUB ACTIONS]")
    print("1. Mở file temp/tiktok_state_b64.txt và copy TOÀN BỘ chuỗi 1 dòng.")
    print("2. Vào GitHub repo -> Settings -> Secrets and variables -> Actions -> New/Update secret.")
    print("3. Name:  TIKTOK_STORAGE_STATE_B64")
    print("4. Value: (dán chuỗi Base64 vừa copy) -> Save.")
    print("5. KHÔNG commit file config/tiktok_state.json hoặc temp/tiktok_state_b64.txt lên Git.\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Save & gzip-pack TikTok Creative Center Playwright session.")
    parser.add_argument(
        "--repack",
        action="store_true",
        help="Chỉ rút gọn & nén lại config/tiktok_state.json hiện có (không mở trình duyệt đăng nhập lại).",
    )
    args = parser.parse_args()

    if args.repack:
        if not STATE_PATH.exists():
            print(f"[!] Không tìm thấy {STATE_PATH}. Hãy chạy không có cờ --repack để đăng nhập trước.")
            sys.exit(1)
        b64_str = encode_state_to_b64(STATE_PATH, B64_PATH)
        _print_result(b64_str)
        return

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[!] Chưa cài Playwright. Hãy chạy: pip install playwright && playwright install chromium")
        sys.exit(1)

    print("==================================================================")
    print("  LƯU PHIÊN ĐĂNG NHẬP TIKTOK CREATIVE CENTER (CHẠY 1 LẦN)")
    print("==================================================================")
    print(f"[*] Sẽ mở trình duyệt tới:\n    {TIKTOK_CC_URL}")
    print("[*] Hãy đăng nhập TikTok for Business, vượt captcha (nếu có),")
    print("    đợi bảng hashtag xu hướng hiện đầy đủ rồi quay lại đây bấm Enter.\n")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        try:
            ctx = browser.new_context(
                locale="vi-VN",
                timezone_id="Asia/Ho_Chi_Minh",
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                ),
            )
            page = ctx.new_page()
            page.goto(TIKTOK_CC_URL, wait_until="domcontentloaded", timeout=45_000)

            input(">>> Sau khi đã đăng nhập xong và thấy bảng hashtag, bấm [ENTER] để lưu phiên... ")

            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            ctx.storage_state(path=str(STATE_PATH))
        finally:
            browser.close()

    b64_str = encode_state_to_b64(STATE_PATH, B64_PATH)
    _print_result(b64_str)


if __name__ == "__main__":
    main()

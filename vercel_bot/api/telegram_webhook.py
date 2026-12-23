"""Vercel Serverless Webhook: Receive Telegram clicks, instant pagination via GitHub Contents API, /tim search & URL builds."""

from __future__ import annotations

import base64
import html
import json
import math
import os
import re
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from typing import Any

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
GITHUB_PAT = os.environ.get("GITHUB_PAT", "").strip()
GITHUB_REPO = os.environ.get("GITHUB_REPO", "").strip()  # VD: CongHauHT02/Traffic-Automation
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main").strip() or "main"
WORKFLOW_FILE = os.environ.get("GITHUB_WORKFLOW_FILE", "auto_shorts_cloud.yml").strip() or "auto_shorts_cloud.yml"

DEFAULT_QUERY_LABEL = "🔥 TOP TIN HOT HÔM NAY"
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json", "User-Agent": "AutoShortsVercelBot/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.getcode(), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return 500, str(exc)


def _http_get_json(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req_headers = {"User-Agent": "AutoShortsVercelBot/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.getcode(), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return 500, str(exc)


def _tg_call(method: str, payload: dict[str, Any]) -> tuple[int, str]:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    return _http_post_json(url, payload)


def _send_msg(chat_id: str, text: str) -> None:
    _tg_call("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True})


def _github_headers() -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_PAT}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _fetch_pool_from_github() -> tuple[dict[str, Any] | None, str]:
    """Fetch data/latest_top5.json from GitHub Contents API for instant <1s Telegram pagination."""
    if not GITHUB_PAT or not GITHUB_REPO:
        return None, "Thiếu GITHUB_PAT hoặc GITHUB_REPO trên Vercel."

    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/data/latest_top5.json?ref={GITHUB_BRANCH}"
    status, body = _http_get_json(api_url, headers=_github_headers())
    if status in (401, 403):
        return (
            None,
            "GITHUB_PAT chưa có quyền đọc Contents! Vào GitHub Settings -> Fine-grained tokens "
            "-> bật quyền 'Contents: Read-only' cho repo này.",
        )
    if status == 404:
        return None, "Chưa có kho tin data/latest_top5.json trên GitHub. Hãy gửi /top để quét lần đầu."
    if status != 200:
        return None, f"Không đọc được kho tin từ GitHub (HTTP {status})."

    try:
        envelope = json.loads(body)
        b64_content = str(envelope.get("content") or "").replace("\n", "").replace("\r", "")
        raw_text = base64.b64decode(b64_content).decode("utf-8")
        loaded = json.loads(raw_text)
    except Exception as exc:
        return None, f"Lỗi giải mã data/latest_top5.json: {exc}"

    if isinstance(loaded, list):
        items = [x for x in loaded if isinstance(x, dict)]
        return {
            "query_label": DEFAULT_QUERY_LABEL,
            "built_rank": None,
            "total": len(items),
            "items": items,
        }, ""
    if isinstance(loaded, dict):
        items = [x for x in (loaded.get("items") or []) if isinstance(x, dict)]
        return {
            **loaded,
            "query_label": str(loaded.get("query_label") or DEFAULT_QUERY_LABEL),
            "built_rank": loaded.get("built_rank"),
            "total": len(items),
            "items": items,
        }, ""
    return None, "Định dạng data/latest_top5.json không hợp lệ."


def _format_page_message(pool: dict[str, Any], page: int = 1, page_size: int = 5) -> tuple[str, dict[str, Any]]:
    """Build exact same HTML text + 3-row mobile-friendly inline_keyboard as modules/telegram_notifier.py."""
    items = list(pool.get("items") or [])
    built_rank = pool.get("built_rank")
    query_label = str(pool.get("query_label") or DEFAULT_QUERY_LABEL).strip() or DEFAULT_QUERY_LABEL

    total = len(items)
    size = max(1, int(page_size))
    total_pages = max(1, math.ceil(total / size)) if total else 1
    cur_page = max(1, min(int(page), total_pages))
    start = (cur_page - 1) * size
    slice_items = items[start : start + size]

    lines = [f"<b>{html.escape(query_label)}</b> (Trang {cur_page}/{total_pages} • {total} bài)"]
    pick_row: list[dict[str, str]] = []
    for offset, it in enumerate(slice_items, start=1):
        rank = int(it.get("rank") or (start + offset))
        title = html.escape(str(it.get("title") or "")[:120])
        source = html.escape(str(it.get("source") or ""))
        score = it.get("viral_score")
        score_txt = f"{score:.1f}" if isinstance(score, (int, float)) else "-"
        age = html.escape(str(it.get("age_label") or ""))
        img_cnt = int(it.get("valid_image_count") or len(it.get("images") or []))
        tt_tag = str(it.get("matched_tiktok_hashtag") or "").strip()
        is_built = built_rank is not None and rank == int(built_rank)
        badge = "✅ " if is_built else ""
        extra_tag = f" | {html.escape(tt_tag)}" if tt_tag else ""
        meta_parts = [f"{score_txt}đ"]
        if age:
            meta_parts.append(age)
        meta_parts.append(f"{img_cnt} ảnh")
        lines.append(
            f"\n{badge}<b>#{rank}</b> [{' | '.join(meta_parts)}] {title}\n"
            f"   <i>{source}{extra_tag}</i>"
        )
        pick_row.append(
            {
                "text": f"✅ #{rank}" if is_built else f"⚡ #{rank}",
                "callback_data": f"build_rank:{rank}",
            }
        )

    if not slice_items:
        lines.append("\n(Hiện chưa có bài mới đạt chuẩn.)")

    rows: list[list[dict[str, str]]] = []
    if pick_row:
        rows.append(pick_row[:5])
    if total_pages > 1:
        prev_btn = (
            {"text": "⬅️ Trước", "callback_data": f"page:{cur_page - 1}"}
            if cur_page > 1
            else {"text": "·", "callback_data": "noop"}
        )
        mid_btn = {"text": f"📄 {cur_page}/{total_pages}", "callback_data": "noop"}
        next_btn = (
            {"text": "Tiếp ➡️", "callback_data": f"page:{cur_page + 1}"}
            if cur_page < total_pages
            else {"text": "·", "callback_data": "noop"}
        )
        rows.append([prev_btn, mid_btn, next_btn])
    rows.append([{"text": "🔄 Quét mẻ mới", "callback_data": "rescan:fresh"}])

    return "\n".join(lines), {"inline_keyboard": rows}


def _trigger_github_workflow(
    mode: str,
    rank_index: str = "",
    target_url: str = "",
    keyword: str = "",
) -> tuple[bool, str]:
    if not GITHUB_PAT or not GITHUB_REPO:
        return False, "Thiếu biến môi trường GITHUB_PAT hoặc GITHUB_REPO trên Vercel."

    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/{WORKFLOW_FILE}/dispatches"
    status, body = _http_post_json(
        api_url,
        payload={
            "ref": GITHUB_BRANCH,
            "inputs": {
                "mode": mode,
                "rank_index": str(rank_index),
                "target_url": str(target_url),
                "keyword": str(keyword),
            },
        },
        headers=_github_headers(),
    )
    if status == 204:
        return True, "OK"
    return False, f"GitHub API lỗi HTTP {status}: {body[:200]}"


def handle_telegram_update(update: dict[str, Any]) -> None:
    """Process one Telegram webhook update (callback_query or text command)."""
    cb = update.get("callback_query")
    if cb:
        cb_id = str(cb.get("id") or "")
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        message_id = msg.get("message_id")
        data = str(cb.get("data") or "")

        if ALLOWED_CHAT_ID and chat_id != ALLOWED_CHAT_ID:
            _tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Không có quyền truy cập."})
            return

        if data == "noop":
            _tg_call("answerCallbackQuery", {"callback_query_id": cb_id})
            return

        if data.startswith("page:"):
            raw_page = data.split(":", 1)[1].strip()
            try:
                target_page = max(1, int(raw_page))
            except ValueError:
                _tg_call("answerCallbackQuery", {"callback_query_id": cb_id})
                return

            pool, err = _fetch_pool_from_github()
            if pool is None:
                _tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": err[:190], "show_alert": True})
                return

            text_html, reply_markup = _format_page_message(pool, page=target_page, page_size=5)
            status, body = _tg_call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": text_html,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                    "reply_markup": reply_markup,
                },
            )
            if status != 200 and "message is not modified" not in body.lower():
                _tg_call(
                    "answerCallbackQuery",
                    {"callback_query_id": cb_id, "text": f"Lỗi đổi trang: HTTP {status}", "show_alert": False},
                )
            else:
                _tg_call("answerCallbackQuery", {"callback_query_id": cb_id})
            return

        if data == "rescan:fresh":
            _tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Đang quét mẻ tin mới..."})
            ok, err = _trigger_github_workflow(mode="rescan")
            if ok:
                _send_msg(chat_id, "🔄 Đang quét mẻ tin mới (bỏ qua các bài đã lướt, ~1–2 phút)...")
            else:
                _send_msg(chat_id, f"❌ Không kích hoạt được GitHub Actions: {err}")
            return

        if data.startswith("build_rank:"):
            rank_str = data.split(":", 1)[1].strip()
            _tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": f"Đang kích hoạt dựng bài #{rank_str}..."})
            ok, err = _trigger_github_workflow(mode="rank", rank_index=rank_str)
            if ok:
                _send_msg(
                    chat_id,
                    f"⏳ Đã gửi lệnh dựng bài #{rank_str} lên Cloud.\nVideo TikTok + Facebook Reels sẽ trả về đây sau khoảng 3–4 phút.",
                )
            else:
                _send_msg(chat_id, f"❌ Không kích hoạt được GitHub Actions: {err}")
            return

        _tg_call("answerCallbackQuery", {"callback_query_id": cb_id})
        return

    message = update.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id", ""))
    text = str(message.get("text") or "").strip()

    if not chat_id or not text:
        return

    if ALLOWED_CHAT_ID and chat_id != ALLOWED_CHAT_ID:
        return

    parts = text.split(maxsplit=1)
    cmd = parts[0].split("@", 1)[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        _send_msg(
            chat_id,
            "🤖 Auto Shorts Cloud Bot sẵn sàng:\n"
            "• /top — Quét kho 25 tin hot nhất (lật trang tức thì 5 bài/trang)\n"
            "• /tim <từ khóa> — Săn bài theo chủ đề bất kỳ (VD: /tim giá vàng)\n"
            "• /auto — Chạy ngay 1 lượt tự dựng Top 1 + gửi menu chọn bài\n"
            "• Dán bất kỳ link bài báo (http/https) — Dựng ngay 2 video TikTok & FB Reels",
        )
    elif cmd in ("/tim", "/search"):
        if not arg:
            _send_msg(chat_id, "Ví dụ: /tim giá vàng hoặc /tim showbiz")
            return
        ok, err = _trigger_github_workflow(mode="search", keyword=arg)
        _send_msg(
            chat_id,
            f'🔍 Đang săn bài theo từ khóa "{arg}" (~1–2 phút)...' if ok else f"❌ Lỗi: {err}",
        )
    elif cmd == "/top":
        ok, err = _trigger_github_workflow(mode="top")
        _send_msg(
            chat_id,
            "🔍 Đang quét kho 25 tin hot nhất lúc này (~1–2 phút)..." if ok else f"❌ Lỗi: {err}",
        )
    elif cmd == "/auto":
        ok, err = _trigger_github_workflow(mode="auto")
        _send_msg(
            chat_id,
            "⚡ Đang chạy tự động săn & dựng bài Top 1 (~3–4 phút)..." if ok else f"❌ Lỗi: {err}",
        )
    else:
        m_url = _URL_RE.search(text)
        if m_url:
            target_url = m_url.group(0).rstrip(".,);]")
            ok, err = _trigger_github_workflow(mode="url", target_url=target_url)
            _send_msg(
                chat_id,
                f"🎬 Đã nhận link bài báo!\nĐang dựng 2 bản TikTok & FB Reels (~3–4 phút)...\n{target_url}"
                if ok
                else f"❌ Không kích hoạt được workflow: {err}",
            )


class handler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._send_json(200, {"ok": True, "service": "auto_shorts_telegram_webhook"})

    def do_POST(self) -> None:
        if WEBHOOK_SECRET:
            req_secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if req_secret != WEBHOOK_SECRET:
                self._send_json(403, {"ok": False, "error": "Invalid secret token"})
                return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            update = json.loads(raw_body.decode("utf-8"))
        except Exception:
            self._send_json(400, {"ok": False, "error": "Invalid JSON"})
            return

        handle_telegram_update(update)
        self._send_json(200, {"ok": True})

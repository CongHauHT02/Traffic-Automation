"""Telegram Bot notifier: <48MB auto-compress, dual-video delivery with 1-tap <pre> captions, and Top 5 menu."""

from __future__ import annotations

import html
import json
import math
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import requests

from modules import BASE_DIR, PLATFORM_OUTPUT_FILES, get_logger
from modules.video_builder import SECRETS_PATH, TEMP_DIR, get_media_duration

MAX_TELEGRAM_BYTES = 48 * 1024 * 1024
logger = get_logger("telegram_notifier")


def _resolve_telegram_credentials(cfg: dict | None = None) -> tuple[str, str]:
    """Resolve TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from env vars or config/tts_secrets.json."""
    secrets: dict[str, Any] = {}
    if SECRETS_PATH.exists():
        try:
            loaded = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                secrets = loaded
        except Exception as exc:
            logger.warning(f"[!] Không đọc được {SECRETS_PATH.name}: {exc}")

    token = (
        os.environ.get("TELEGRAM_BOT_TOKEN")
        or str(secrets.get("telegram_bot_token") or secrets.get("TELEGRAM_BOT_TOKEN") or "")
    ).strip()
    chat_id = (
        os.environ.get("TELEGRAM_CHAT_ID")
        or str(secrets.get("telegram_chat_id") or secrets.get("TELEGRAM_CHAT_ID") or "")
    ).strip()
    return token, chat_id


def _ensure_under_48mb(video_path: Path) -> tuple[Path, bool]:
    """Compress video quickly via FFmpeg (-crf 27 -preset veryfast -c:a copy) if larger than 48 MB."""
    if not video_path.exists():
        raise FileNotFoundError(f"Không tìm thấy file video: {video_path}")
    if video_path.stat().st_size <= MAX_TELEGRAM_BYTES:
        return video_path, False

    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    tmp_out = TEMP_DIR / f"tg_{video_path.stem}_{int(time.time())}.mp4"
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-c:v",
        "libx264",
        "-crf",
        "27",
        "-preset",
        "veryfast",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        str(tmp_out),
    ]
    proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size < 10_000:
        tmp_out.unlink(missing_ok=True)
        raise RuntimeError(f"Nén video Telegram thất bại (code={proc.returncode}): {(proc.stderr or '')[-500:]}")
    logger.info(
        f"  [TG] Đã nén {video_path.name}: {video_path.stat().st_size / (1024 * 1024):.1f}MB "
        f"-> {tmp_out.stat().st_size / (1024 * 1024):.1f}MB"
    )
    return tmp_out, True


def _tg_post(
    method: str,
    token: str,
    data: dict[str, Any],
    files: dict[str, Any] | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    resp = requests.post(url, data=data, files=files, timeout=timeout)
    resp.raise_for_status()
    return resp.json() if resp.content else {"ok": True}


def send_alert(text: str, cfg: dict | None = None) -> bool:
    """Send a short alert notification to Telegram."""
    token, chat_id = _resolve_telegram_credentials(cfg)
    if not token or not chat_id:
        logger.warning("[!] Chưa cấu hình TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID -> bỏ qua gửi cảnh báo.")
        return False
    _tg_post(
        "sendMessage",
        token,
        data={
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": "true",
        },
        timeout=30,
    )
    return True


def _build_platform_copy_block(plat: str, item: dict, script_pkg: dict) -> tuple[str, str]:
    p_data = ((script_pkg.get("platforms") or {}).get(plat) or {}) if isinstance(script_pkg.get("platforms"), dict) else {}
    title = str(script_pkg.get("title") or item.get("title") or "").strip()
    desc = str(script_pkg.get("description") or item.get("summary") or "").strip()
    tags = p_data.get("hashtags") or script_pkg.get("hashtags") or []
    tags_str = " ".join(str(t).strip() for t in tags if str(t).strip())
    copy_parts = [p for p in (title, desc, tags_str) if p]
    copy_block = "\n\n".join(copy_parts)

    cta_line = str(p_data.get("cta") or script_pkg.get("cta") or "").strip()
    matched = script_pkg.get("matched_product")
    if isinstance(matched, dict) and matched.get("name"):
        cta_line = f"{cta_line}\nGợi ý sản phẩm: {matched['name']}".strip()
    return copy_block, cta_line


def _format_duration(video_path: Path) -> str:
    try:
        return f"{get_media_duration(video_path):.0f}s"
    except Exception:
        return "N/A"


def send_dual_video_package(
    out_dir: Path,
    item: dict,
    script_pkg: dict,
    cfg: dict | None = None,
) -> dict[str, bool]:
    """Send TikTok + Facebook Reels videos and separate 1-tap HTML <pre> copy messages to Telegram."""
    token, chat_id = _resolve_telegram_credentials(cfg)
    if not token or not chat_id:
        logger.warning("[!] Chưa cấu hình TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID -> bỏ qua gửi gói video.")
        return {"tiktok_video": False, "tiktok_caption": False, "fb_video": False, "fb_caption": False}

    results = {"tiktok_video": False, "tiktok_caption": False, "fb_video": False, "fb_caption": False}
    title = str(script_pkg.get("title") or item.get("title") or "").strip()
    source = str(item.get("source") or "").strip() or "RSS"
    score = item.get("viral_score")
    score_txt = f"{score:.1f}" if isinstance(score, (int, float)) else "-"

    specs = (
        (
            "tiktok",
            PLATFORM_OUTPUT_FILES["tiktok"][0],
            "🎵 [TIKTOK - KHÔNG NHẠC NỀN]",
            "💬 Bình luận ghim (CTA):",
        ),
        (
            "facebook",
            PLATFORM_OUTPUT_FILES["facebook"][0],
            "📘 [FACEBOOK REELS]",
            "💬 Câu hỏi thảo luận (CTA):",
        ),
    )

    for plat, mp4_name, header_label, cta_label in specs:
        mp4_path = out_dir / mp4_name
        short_key = "tiktok" if plat == "tiktok" else "fb"
        if mp4_path.exists():
            send_path, is_temp = _ensure_under_48mb(mp4_path)
            try:
                dur_txt = _format_duration(mp4_path)
                vid_caption = (
                    f"{header_label}\n"
                    f"📌 {title[:200]}\n"
                    f"🌐 Nguồn: {source} | 🔥 Điểm hot: {score_txt} | ⏱ {dur_txt}"
                )
                with open(send_path, "rb") as fh:
                    _tg_post(
                        "sendVideo",
                        token,
                        data={
                            "chat_id": chat_id,
                            "caption": vid_caption[:1020],
                            "supports_streaming": "true",
                        },
                        files={"video": (mp4_name, fh, "video/mp4")},
                        timeout=180,
                    )
                results[f"{short_key}_video"] = True
            finally:
                if is_temp:
                    send_path.unlink(missing_ok=True)

        copy_block, cta_line = _build_platform_copy_block(plat, item, script_pkg)
        msg_html = (
            f"<b>{html.escape(header_label)}</b>\n"
            f"<pre>{html.escape(copy_block)}</pre>\n\n"
            f"<b>{html.escape(cta_label)}</b>\n"
            f"{html.escape(cta_line)}"
        )
        _tg_post(
            "sendMessage",
            token,
            data={
                "chat_id": chat_id,
                "text": msg_html,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            },
            timeout=30,
        )
        results[f"{short_key}_caption"] = True

    return results


def format_pool_page(
    items: list[dict[str, Any]],
    page: int = 1,
    page_size: int = 5,
    built_rank: int | None = None,
    query_label: str = "🔥 TOP TIN HOT HÔM NAY",
) -> tuple[str, dict[str, Any]]:
    """Format one mobile-friendly paginated view (5 items/page) with 3-row inline_keyboard."""
    total = len(items)
    size = max(1, int(page_size))
    total_pages = max(1, math.ceil(total / size)) if total else 1
    cur_page = max(1, min(int(page), total_pages))
    start = (cur_page - 1) * size
    slice_items = items[start : start + size]

    header_label = html.escape((query_label or "🔥 TOP TIN HOT HÔM NAY").strip())
    lines = [f"<b>{header_label}</b> (Trang {cur_page}/{total_pages} • {total} bài)"]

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


def send_top5_menu(
    top_items: list[dict[str, Any]],
    built_rank: int | None = None,
    cfg: dict | None = None,
    page: int = 1,
    query_label: str = "🔥 TOP TIN HOT HÔM NAY",
) -> bool:
    """Send paginated article pool menu (5 items/page) with mobile-friendly 3-row inline_keyboard."""
    token, chat_id = _resolve_telegram_credentials(cfg)
    if not token or not chat_id:
        logger.warning("[!] Chưa cấu hình TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID -> bỏ qua gửi menu Top 5.")
        return False

    text_html, reply_markup = format_pool_page(
        top_items,
        page=page,
        page_size=5,
        built_rank=built_rank,
        query_label=query_label,
    )
    _tg_post(
        "sendMessage",
        token,
        data={
            "chat_id": chat_id,
            "text": text_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
            "reply_markup": json.dumps(reply_markup, ensure_ascii=False),
        },
        timeout=30,
    )
    return True

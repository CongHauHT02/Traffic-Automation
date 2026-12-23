"""Module 1B (Realtime Radar): Live Google Trends VN (minutes freshness & traffic/hour scoring) + TikTok Creative Center."""

from __future__ import annotations

import base64
import gzip
import json
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests

from modules import BASE_DIR, get_logger, load_config
from modules.collector import (
    DEFAULT_BLACKLIST_PATH,
    HEADERS,
    VN_TZ,
    _utc_now,
    clean_html,
    find_blacklist_match,
    has_vietnamese_text,
    load_blacklist,
    parse_pub_date,
)

REALTIME_STATE_PATH = BASE_DIR / "data" / "realtime_state.json"
CACHE_TTL_SECONDS = 180  # 3-minute light cache unless force=True

GOOGLE_TRENDS_VN_RSS = "https://trends.google.com/trending/rss?geo=VN"
TIKTOK_CC_HASHTAG_URL = (
    "https://ads.tiktok.com/creative/creativeCenter/trends/hashtag"
    "?locale=vi&deviceType=pc&region=VN&period=7"
)
TIKTOK_STATE_PATH = BASE_DIR / "config" / "tiktok_state.json"

_AFFILIATE_TOPIC_RULES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "bui_min_khong_khi",
        ("bụi mịn", "ô nhiễm", "không khí", "aqi", "pm2.5", "khói bụi", "hô hấp", "khẩu trang"),
        "Máy lọc không khí mini / Khẩu trang lọc bụi mịn PM2.5 / Máy đo chất lượng không khí",
    ),
    (
        "giam_can_suc_khoe",
        ("giảm cân", "mỡ máu", "tiểu đường", "béo phì", "đường huyết", "detox", "ăn kiêng", "sức khỏe", "tăng cân"),
        "Cân sức khỏe điện tử / Bình nước thể thao / Trà thảo mộc hỗ trợ sức khỏe",
    ),
    (
        "giac_ngu_van_phong",
        ("ngủ", "mất ngủ", "cổ vai gáy", "đau lưng", "cột sống", "mỏi mắt", "văn phòng", "ngồi lâu"),
        "Gối công thái học / Máy massage cổ vai gáy / Đèn chống cận bảo vệ mắt",
    ),
    (
        "cong_nghe_ai",
        (
            "điện thoại",
            "iphone",
            "samsung",
            "xiaomi",
            "laptop",
            "máy tính",
            "chatgpt",
            "openai",
            "trí tuệ nhân tạo",
            "công nghệ",
            "sạc dự phòng",
            "chai pin",
            "cáp sạc",
            "tai nghe",
        ),
        "Cáp sạc nhanh / Sạc dự phòng / Giá đỡ điện thoại & phụ kiện công nghệ",
    ),
    (
        "thoi_tiet_bao_ve",
        ("rét", "lạnh", "không khí lạnh", "mưa", "bão", "nồm", "ẩm ướt", "nắng nóng", "chống nắng", "tia uv", "thời tiết"),
        "Áo khoác giữ nhiệt / Ô dù gấp gọn / Kem chống nắng & máy hút ẩm mini",
    ),
    (
        "skincare_lam_dep",
        ("skincare", "làm đẹp", "dưỡng da", "mỹ phẩm", "trị mụn", "kem dưỡng", "son", "chăm sóc da", "rụng tóc"),
        "Sữa rửa mặt dịu nhẹ / Serum dưỡng ẩm / Bộ chăm sóc da cơ bản",
    ),
    (
        "gia_dung_le_tet",
        ("gia dụng", "dọn nhà", "vệ sinh nhà", "nhà bếp", "nấu ăn", "nồi chiên", "tết", "noel", "giáng sinh", "trang trí"),
        "Đồ gia dụng thông minh / Dụng cụ dọn nhà & bếp / Phụ kiện trang trí lễ Tết",
    ),
)

_GOAL_AFFILIATE = "Gắn link Affiliate"
_GOAL_VIEW = "Kéo view / Follow"
_DEFAULT_VIEW_HINT = "Không ép gắn link sản phẩm (khai thác góc nhìn tranh luận & tương tác)"

logger = get_logger("realtime_radar")


def parse_approx_traffic(raw_value: str) -> int:
    """Convert Google Trends <ht:approx_traffic> strings like '2K+', '20,000+', '1.5M+' to integer counts."""
    cleaned = re.sub(r"\s+", "", (raw_value or "")).upper().rstrip("+")
    if not cleaned:
        return 0
    mult = 1
    if cleaned.endswith("K"):
        mult = 1_000
        cleaned = cleaned[:-1]
    elif cleaned.endswith("M"):
        mult = 1_000_000
        cleaned = cleaned[:-1]

    if mult > 1:
        num_str = cleaned.replace(",", ".")
        if num_str.count(".") > 1:
            num_str = num_str.replace(".", "")
        try:
            return int(round(float(num_str) * mult))
        except ValueError:
            return 0
    digits = re.sub(r"[^\d]", "", cleaned)
    return int(digits) if digits else 0


def format_hot_count(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}K" if count < 10_000 else f"{count // 1_000}K"
    return str(count)


def format_age_vi(age_minutes: float) -> str:
    """Format elapsed age cleanly in Vietnamese ('18 phút trước', '2 giờ 15 phút trước')."""
    mins = max(0, int(round(age_minutes)))
    if mins < 1:
        return "vừa xong"
    if mins < 60:
        return f"{mins} phút trước"
    hours, rem_m = divmod(mins, 60)
    if rem_m >= 5 and hours < 6:
        return f"{hours} giờ {rem_m} phút trước"
    return f"{hours} giờ trước"


def classify_monetization(trend_keyword: str, title: str = "", snippet: str = "") -> tuple[str, str]:
    haystack = " ".join(p for p in (trend_keyword, title, snippet) if p).lower()
    for _rule_id, keywords, hint in _AFFILIATE_TOPIC_RULES:
        if any(re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", haystack) for kw in keywords):
            return _GOAL_AFFILIATE, hint
    return _GOAL_VIEW, _DEFAULT_VIEW_HINT


def fetch_google_trends_realtime(
    min_traffic: int = 2000,
    max_age_hours: float = 12.0,
    timeout: int = 15,
    blacklist_patterns: list[tuple[str, re.Pattern]] | None = None,
) -> list[dict[str, Any]]:
    """Fetch Google Trends VN RSS, score by traffic / freshness-hours (1-6h boost), filter <= max_age_hours & blacklist."""
    resp = requests.get(GOOGLE_TRENDS_VN_RSS, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)

    now_utc = _utc_now()
    bl_patterns = blacklist_patterns if blacklist_patterns is not None else load_blacklist()
    items: list[dict[str, Any]] = []

    for el in root.findall(".//item"):
        trend_keyword = clean_html(el.findtext("title") or "")
        if not trend_keyword:
            continue

        traffic_raw = ""
        item_pic = ""
        news_items: list[ET.Element] = []
        for child in el:
            tag_short = child.tag.split("}")[-1]
            if tag_short == "approx_traffic" and child.text:
                traffic_raw = child.text.strip()
            elif tag_short == "picture" and child.text and not item_pic:
                item_pic = child.text.strip()
            elif tag_short == "news_item":
                news_items.append(child)

        traffic_num = parse_approx_traffic(traffic_raw)
        if traffic_num < min_traffic:
            continue

        pub_dt = parse_pub_date(el.findtext("pubDate") or "")
        if pub_dt is None:
            continue

        age_minutes = (now_utc - pub_dt).total_seconds() / 60.0
        age_hours = age_minutes / 60.0
        if age_hours > max_age_hours or age_hours < -2.0:
            continue
        age_minutes = max(0.0, age_minutes)
        pub_vn = pub_dt.astimezone(VN_TZ)

        news_title = ""
        news_snippet = ""
        news_url = ""
        news_source = ""
        news_pic = ""
        if news_items:
            for sub in news_items[0]:
                t_name = sub.tag.split("}")[-1]
                t_val = (sub.text or "").strip()
                if t_name == "news_item_title" and t_val and not news_title:
                    news_title = clean_html(t_val)
                elif t_name == "news_item_snippet" and t_val and not news_snippet:
                    news_snippet = clean_html(t_val)
                elif t_name == "news_item_url" and t_val and not news_url:
                    news_url = t_val
                elif t_name == "news_item_source" and t_val and not news_source:
                    news_source = clean_html(t_val)
                elif t_name == "news_item_picture" and t_val and not news_pic:
                    news_pic = t_val

        combined_txt = f"{trend_keyword} {news_title} {news_snippet}"
        if not has_vietnamese_text(combined_txt, min_markers=2):
            continue
        if find_blacklist_match(combined_txt, bl_patterns):
            continue

        freshness_hours = max(0.35, age_minutes / 60.0)
        recency_boost = 2.0 if age_minutes <= 360.0 else 1.0  # Strong priority for 1-6h breaking spikes
        hot_score = round((traffic_num / freshness_hours) * recency_boost, 1)

        goal, product_hint = classify_monetization(trend_keyword, news_title, news_snippet)
        items.append(
            {
                "source": "google_trends_vn",
                "trend_keyword": trend_keyword,
                "title": news_title or trend_keyword,
                "snippet": news_snippet,
                "news_source": news_source or "Google Trends VN",
                "url": news_url,
                "image_url": news_pic or item_pic,
                "traffic": traffic_num,
                "traffic_label": f"{traffic_raw or format_hot_count(traffic_num)} tìm kiếm",
                "age_minutes": round(age_minutes, 1),
                "age_label": format_age_vi(age_minutes),
                "published_vn": pub_vn.strftime("%H:%M %d/%m"),
                "published_ts": pub_dt.timestamp(),
                "hot_score": hot_score,
                "monetization_goal": goal,
                "product_hint": product_hint,
            }
        )

    items.sort(key=lambda x: (x["hot_score"], x["traffic"], -x["age_minutes"]), reverse=True)
    return items


def parse_tiktok_hashtag_list(
    payload: dict[str, Any],
    top_n: int = 15,
    blacklist_patterns: list[tuple[str, re.Pattern]] | None = None,
) -> list[dict[str, Any]]:
    """Extract non-promoted TikTok Creative Center hashtags prioritizing rising momentum."""
    bl_patterns = blacklist_patterns if blacklist_patterns is not None else []
    data_block = payload.get("data") if isinstance(payload, dict) else None
    raw_list = (data_block.get("list") if isinstance(data_block, dict) else None) or payload.get("list") or []
    parsed: list[dict[str, Any]] = []
    for entry in raw_list:
        if not isinstance(entry, dict) or bool(entry.get("is_promoted")):
            continue
        tag = str(entry.get("hashtag_name") or "").strip().lstrip("#")
        if not tag or find_blacklist_match(tag, bl_patterns):
            continue
        views = int(entry.get("video_views") or 0)
        pub_cnt = int(entry.get("publish_cnt") or 0)
        rank_diff = int(entry.get("rank_diff") or 0)
        goal, hint = classify_monetization(tag)
        tag_slug = re.sub(r"\s+", "", tag)
        parsed.append(
            {
                "hashtag": f"#{tag}",
                "video_views": views,
                "views_label": format_hot_count(views),
                "publish_cnt": pub_cnt,
                "rank_diff": rank_diff,
                "is_rising": rank_diff > 0 or int(entry.get("rank_diff_type") or 0) == 1,
                "url": f"https://www.tiktok.com/tag/{tag_slug}",
                "monetization_goal": goal,
                "product_hint": hint,
            }
        )
    parsed.sort(key=lambda x: (1 if x["is_rising"] else 0, x["video_views"]), reverse=True)
    return parsed[:top_n]


def _parse_tiktok_sound_list(payload: dict[str, Any], top_n: int = 8) -> list[dict[str, Any]]:
    data_block = payload.get("data") if isinstance(payload, dict) else None
    raw_list = (data_block.get("sound_list") if isinstance(data_block, dict) else None) or (
        data_block.get("list") if isinstance(data_block, dict) else None
    ) or []
    sounds: list[dict[str, Any]] = []
    for entry in raw_list:
        if not isinstance(entry, dict) or bool(entry.get("is_promoted")):
            continue
        title = str(entry.get("title") or "").strip()
        if not title:
            continue
        sounds.append(
            {
                "title": title,
                "author": str(entry.get("author") or "").strip(),
                "clip_id": str(entry.get("clip_id") or entry.get("song_id") or ""),
                "link": str(entry.get("link") or ""),
            }
        )
        if len(sounds) >= top_n:
            break
    return sounds


def _resolve_tiktok_storage_state(state_path: Path = TIKTOK_STATE_PATH) -> tuple[Path | None, Path | None]:
    """Resolve TikTok storage_state from env TIKTOK_STORAGE_STATE_B64 -> local config/tiktok_state.json -> None."""
    b64_val = (os.environ.get("TIKTOK_STORAGE_STATE_B64") or "").strip()
    if b64_val:
        try:
            decoded = base64.b64decode("".join(b64_val.split()))
            if decoded.startswith(b"\x1f\x8b"):
                decoded = gzip.decompress(decoded)
            json.loads(decoded.decode("utf-8"))
            tmp = tempfile.NamedTemporaryFile(mode="wb", suffix="_tiktok_state.json", delete=False)
            try:
                tmp.write(decoded)
            finally:
                tmp.close()
            tmp_path = Path(tmp.name)
            return tmp_path, tmp_path
        except Exception as exc:
            logger.warning(f"[!] TIKTOK_STORAGE_STATE_B64 không hợp lệ ({exc}) -> thử file cục bộ.")

    if state_path.exists() and state_path.stat().st_size > 20:
        try:
            json.loads(state_path.read_text(encoding="utf-8"))
            return state_path, None
        except Exception as exc:
            logger.warning(f"[!] File {state_path.name} không hợp lệ ({exc}) -> chạy ẩn danh.")

    return None, None


def fetch_tiktok_realtime(
    top_n: int = 15,
    timeout_ms: int = 45_000,
    blacklist_patterns: list[tuple[str, re.Pattern]] | None = None,
    state_path: Path = TIKTOK_STATE_PATH,
) -> dict[str, Any]:
    """Fetch TikTok Creative Center VN rising hashtags (+ optional trending sounds) via Playwright headless."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.info("[*] Máy chưa cài Playwright -> bỏ qua nguồn TikTok Creative Center.")
        return {"hashtags": [], "sounds": [], "status": "playwright_missing", "session_expired": False}

    bl_patterns = blacklist_patterns if blacklist_patterns is not None else load_blacklist()
    hashtags: list[dict[str, Any]] = []
    sounds: list[dict[str, Any]] = []
    dom_has_login_prompt = False

    storage_state_path, temp_state_path = _resolve_tiktok_storage_state(state_path)
    used_auth = storage_state_path is not None

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                ctx_kwargs: dict[str, Any] = {
                    "locale": "vi-VN",
                    "timezone_id": "Asia/Ho_Chi_Minh",
                    "user_agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                    ),
                }
                if used_auth and storage_state_path is not None:
                    ctx_kwargs["storage_state"] = str(storage_state_path)
                ctx = browser.new_context(**ctx_kwargs)
                page = ctx.new_page()

                def _on_response(resp) -> None:
                    u = resp.url
                    try:
                        if "popular_trend/hashtag/list" in u and not hashtags:
                            data = resp.json()
                            hashtags.extend(parse_tiktok_hashtag_list(data, top_n=top_n, blacklist_patterns=bl_patterns))
                        elif "popular_trend/sound" in u and not sounds:
                            data = resp.json()
                            sounds.extend(_parse_tiktok_sound_list(data, top_n=8))
                    except Exception:
                        pass

                page.on("response", _on_response)
                page.goto(TIKTOK_CC_HASHTAG_URL, wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 10_000))
                except Exception:
                    page.wait_for_timeout(2_500)

                if not hashtags:
                    dom_tags = page.evaluate(
                        """() => {
                            const out = [];
                            const seen = new Set();
                            for (const el of document.querySelectorAll('a, span, div')) {
                                if (el.children.length > 0) continue;
                                const txt = (el.textContent || '').trim();
                                if (!txt.startsWith('#') || txt.length < 3 || txt.length > 48 || txt.includes(' ')) continue;
                                const card = (el.closest('[class*="card"], [class*="Item"], tr')?.textContent || '').toLowerCase();
                                if (card.includes('promoted')) continue;
                                if (!seen.has(txt)) { seen.add(txt); out.push(txt); }
                                if (out.length >= 20) break;
                            }
                            return out;
                        }"""
                    )
                    for raw_t in dom_tags or []:
                        tag = str(raw_t).strip().lstrip("#")
                        if not tag or find_blacklist_match(tag, bl_patterns):
                            continue
                        goal, hint = classify_monetization(tag)
                        hashtags.append(
                            {
                                "hashtag": f"#{tag}",
                                "video_views": 0,
                                "views_label": "Hot CC",
                                "publish_cnt": 0,
                                "rank_diff": 1,
                                "is_rising": True,
                                "url": f"https://www.tiktok.com/tag/{tag}",
                                "monetization_goal": goal,
                                "product_hint": hint,
                            }
                        )
                        if len(hashtags) >= top_n:
                            break

                try:
                    dom_has_login_prompt = bool(
                        page.evaluate(
                            """() => {
                                const loginRe = /^(đăng nhập|log\\s*in|sign\\s*in)$/i;
                                const bannerRe = /(đăng nhập để xem thêm|log\\s*in to view more|sign\\s*in to see more)/i;
                                const els = document.querySelectorAll('button, a, [role="button"]');
                                for (const el of els) {
                                    const rect = el.getBoundingClientRect();
                                    if (!rect || rect.width <= 0 || rect.height <= 0) continue;
                                    const txt = (el.textContent || '').trim().replace(/\\s+/g, ' ');
                                    if (loginRe.test(txt)) return true;
                                }
                                const bodyTxt = (document.body?.innerText || '').slice(0, 8000);
                                return bannerRe.test(bodyTxt);
                            }"""
                        )
                    )
                except Exception:
                    dom_has_login_prompt = False
            finally:
                browser.close()
    except Exception as exc:
        logger.warning(f"[!] TikTok Creative Center Playwright lỗi ({exc}) -> tiếp tục giữ dữ liệu Google Trends.")
        return {"hashtags": [], "sounds": [], "status": f"error: {exc}", "session_expired": False}
    finally:
        if temp_state_path is not None:
            temp_state_path.unlink(missing_ok=True)

    session_expired = bool(used_auth and (dom_has_login_prompt or len(hashtags) <= 3))
    if session_expired:
        logger.warning(
            "[!] Phiên đăng nhập TikTok Creative Center có vẻ đã hết hạn (hiện nút Đăng nhập hoặc <= 3 hashtag) "
            "-> chạy lại tools/save_tiktok_session.py để cập nhật."
        )

    return {
        "hashtags": hashtags[:top_n],
        "sounds": sounds,
        "status": "ok" if hashtags else "empty_or_blocked",
        "session_expired": session_expired,
    }


def get_realtime_snapshot(
    force: bool = False,
    min_traffic: int = 2000,
    max_age_hours: float = 12.0,
    include_tiktok: bool = True,
    state_path: Path = REALTIME_STATE_PATH,
) -> dict[str, Any]:
    """Return latest realtime radar snapshot with 3-minute cache unless force=True."""
    if not force and state_path.exists():
        try:
            cached = json.loads(state_path.read_text(encoding="utf-8"))
            age_sec = time.time() - float(cached.get("fetched_at_ts", 0.0))
            if age_sec < CACHE_TTL_SECONDS and int(cached.get("min_traffic", 2000)) == min_traffic:
                cached["from_cache"] = True
                return cached
        except Exception:
            pass

    cfg = load_config()
    timeout = int(cfg.get("collector", {}).get("request_timeout", 15))
    bl_patterns = load_blacklist()

    gt_items: list[dict[str, Any]] = []
    gt_error = ""
    try:
        gt_items = fetch_google_trends_realtime(
            min_traffic=min_traffic,
            max_age_hours=max_age_hours,
            timeout=timeout,
            blacklist_patterns=bl_patterns,
        )
    except Exception as exc:
        gt_error = str(exc)
        logger.warning(f"[!] Lỗi tải Google Trends VN ({exc}).")

    tiktok_res = {"hashtags": [], "sounds": [], "status": "skipped"}
    if include_tiktok:
        tiktok_res = fetch_tiktok_realtime(top_n=15, blacklist_patterns=bl_patterns)

    now_vn = _utc_now().astimezone(VN_TZ)
    state = {
        "fetched_at_ts": time.time(),
        "fetched_at_vn": now_vn.strftime("%H:%M:%S %d/%m/%Y"),
        "min_traffic": min_traffic,
        "max_age_hours": max_age_hours,
        "from_cache": False,
        "google_trends": gt_items,
        "google_error": gt_error,
        "tiktok_hashtags": tiktok_res["hashtags"],
        "tiktok_sounds": tiktok_res["sounds"],
        "tiktok_status": tiktok_res["status"],
        "tiktok_session_expired": bool(tiktok_res.get("session_expired", False)),
    }
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return state

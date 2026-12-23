"""Module 1C (Hot Ranker): Fuse Google Trends VN velocity, Most-Viewed RSS, and TikTok CC + Google News bridge."""

from __future__ import annotations

import json
import math
import re
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

import requests

from modules import BASE_DIR, get_logger, load_config
from modules.collector import (
    DEFAULT_BLACKLIST_PATH,
    DEFAULT_DB_PATH,
    HEADERS,
    VN_TZ,
    _utc_now,
    build_item_from_url,
    canonicalize_url,
    clean_html,
    find_blacklist_match,
    has_vietnamese_text,
    init_db,
    is_item_available,
    load_blacklist,
    make_item_id,
    normalize_title_key,
    parse_pub_date,
)
from modules.realtime_radar import fetch_google_trends_realtime, fetch_tiktok_realtime, format_age_vi
from modules.video_builder import prepare_valid_images

LATEST_TOP5_PATH = BASE_DIR / "data" / "latest_top5.json"
SKIPPED_RECENT_PATH = BASE_DIR / "data" / "skipped_recent.json"
MAX_SKIPPED_RECENT = 60
DEFAULT_QUERY_LABEL = "🔥 TOP TIN HOT HÔM NAY"
GOOGLE_NEWS_RSS_TEMPLATE = "https://news.google.com/rss/search?q={query}&hl=vi&gl=VN&ceid=VN:vi"
_GNEWS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
}

_GENERIC_TIKTOK_TAGS = frozenset(
    {
        "fyp", "xuhuong", "trending", "tiktok", "viral", "xh", "learnontiktok",
        "review", "comedy", "meme", "dance", "music", "vn", "vietnam", "shorts", "reels",
    }
)
_MOST_VIEWED_BONUS = {
    1: 30.0,
    2: 24.0,
    3: 18.0,
    4: 14.0,
    5: 10.0,
}

_LAST_RANK_STATE: dict[str, Any] = {
    "session_expired": False,
    "window_hours": 4.0,
    "tiktok_status": "",
    "generated_at_vn": "",
}

logger = get_logger("hot_ranker")


def get_last_rank_state() -> dict[str, Any]:
    """Return metadata from the most recent rank_hot_articles() call."""
    return dict(_LAST_RANK_STATE)


def _strip_vi_accents(text: str) -> str:
    norm = unicodedata.normalize("NFKD", (text or "").replace("đ", "d").replace("Đ", "D"))
    return "".join(ch for ch in norm if not unicodedata.combining(ch)).lower()


def _extract_domain(url: str) -> str:
    netloc = (urlparse((url or "").strip()).netloc or "").lower()
    return netloc[4:] if netloc.startswith("www.") else netloc


def _is_domain_in_list(url: str, domains: list[str]) -> bool:
    if not url or not domains:
        return False
    parsed = urlparse((url or "").strip())
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    host_path = f"{host}{parsed.path.lower()}"
    for raw_d in domains:
        d = (raw_d or "").strip().lower().removeprefix("www.")
        if not d:
            continue
        if "/" in d:
            if host_path.startswith(d) or f".{d}" in host_path:
                return True
        elif host == d or host.endswith(f".{d}"):
            return True
    return False


def _matches_exclude_keywords(text: str, exclude_keywords: list[str]) -> bool:
    low = (text or "").lower()
    return any((kw or "").strip().lower() in low for kw in exclude_keywords if (kw or "").strip())


def _score_boost_keywords(text: str, boost_keywords: list[str]) -> tuple[float, list[str]]:
    low = (text or "").lower()
    matched: list[str] = []
    for raw_kw in boost_keywords:
        kw = (raw_kw or "").strip().lower()
        if not kw:
            continue
        if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", low):
            matched.append(kw)
    return min(25.0, 8.0 * len(matched)), matched


def _resolve_window_schedule(
    cfg: dict,
    max_age_hours: float | None = None,
    now_vn: datetime | None = None,
    allow_24h: bool = False,
) -> list[float]:
    """Build freshness window escalation schedule with Smart Fallback for VN morning hours (05:00-09:00)."""
    hr_cfg = cfg.get("hot_ranker", {}) if isinstance(cfg.get("hot_ranker"), dict) else {}
    default_w = float(hr_cfg.get("default_window_hours", 4.0))
    morning_w = float(hr_cfg.get("morning_window_hours", 9.0))

    if now_vn is None:
        current_vn = _utc_now().astimezone(VN_TZ)
    elif now_vn.tzinfo is None:
        current_vn = now_vn.replace(tzinfo=VN_TZ)
    else:
        current_vn = now_vn.astimezone(VN_TZ)

    is_morning = 5 <= current_vn.hour < 9
    if is_morning and (max_age_hours is None or float(max_age_hours) <= default_w):
        start_w = morning_w
        candidates = [start_w, 10.0, 12.0]
    else:
        start_w = float(max_age_hours) if max_age_hours is not None else default_w
        candidates = [start_w, 4.0, 6.0, 10.0]

    if allow_24h:
        candidates.append(24.0)

    schedule: list[float] = []
    for w in candidates:
        if w < start_w:
            continue
        if not schedule or w > schedule[-1]:
            schedule.append(round(w, 2))
    return schedule or [default_w]


def load_latest_pool(path: Path = LATEST_TOP5_PATH) -> dict[str, Any]:
    """Load data/latest_top5.json supporting both new object schema and legacy plain list."""
    if not path.exists():
        return {
            "updated_at": "",
            "query_label": DEFAULT_QUERY_LABEL,
            "built_rank": None,
            "total": 0,
            "items": [],
        }
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"[!] Không đọc được {path.name}: {exc}")
        return {
            "updated_at": "",
            "query_label": DEFAULT_QUERY_LABEL,
            "built_rank": None,
            "total": 0,
            "items": [],
        }
    if isinstance(loaded, list):
        items = [x for x in loaded if isinstance(x, dict)]
        return {
            "updated_at": "",
            "query_label": DEFAULT_QUERY_LABEL,
            "built_rank": None,
            "total": len(items),
            "items": items,
        }
    if isinstance(loaded, dict):
        items = [x for x in (loaded.get("items") or []) if isinstance(x, dict)]
        return {
            **loaded,
            "updated_at": str(loaded.get("updated_at") or loaded.get("generated_at_vn") or ""),
            "query_label": str(loaded.get("query_label") or DEFAULT_QUERY_LABEL),
            "built_rank": loaded.get("built_rank"),
            "total": len(items),
            "items": items,
        }
    return {
        "updated_at": "",
        "query_label": DEFAULT_QUERY_LABEL,
        "built_rank": None,
        "total": 0,
        "items": [],
    }


def save_latest_pool(
    path: Path,
    items: list[dict[str, Any]],
    query_label: str = DEFAULT_QUERY_LABEL,
    built_rank: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist ranked/searched article pool in unified JSON object format."""
    payload: dict[str, Any] = {
        **(extra or {}),
        "updated_at": _utc_now().astimezone(VN_TZ).isoformat(timespec="seconds"),
        "query_label": query_label or DEFAULT_QUERY_LABEL,
        "built_rank": built_rank,
        "total": len(items),
        "items": items,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def load_skipped_recent(path: Path = SKIPPED_RECENT_PATH) -> list[str]:
    if not path.exists():
        return []
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            urls = loaded.get("urls") or []
        elif isinstance(loaded, list):
            urls = loaded
        else:
            urls = []
        return [str(u).strip() for u in urls if str(u).strip()]
    except Exception:
        return []


def append_skipped_recent(
    urls: list[str],
    path: Path = SKIPPED_RECENT_PATH,
    max_items: int = MAX_SKIPPED_RECENT,
) -> list[str]:
    """Append canonicalized URLs to rolling skipped_recent.json capped at max_items (default 60)."""
    existing = load_skipped_recent(path)
    seen = {canonicalize_url(u) for u in existing if u}
    merged = list(existing)
    for raw_u in urls:
        clean_u = canonicalize_url(raw_u)
        if clean_u and clean_u not in seen:
            seen.add(clean_u)
            merged.append(clean_u)
    trimmed = merged[-max_items:] if max_items > 0 else []
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "updated_at": _utc_now().astimezone(VN_TZ).isoformat(timespec="seconds"),
                "urls": trimmed,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return trimmed


def reset_skipped_recent(path: Path = SKIPPED_RECENT_PATH) -> None:
    if path.exists():
        try:
            path.write_text(
                json.dumps(
                    {"updated_at": _utc_now().astimezone(VN_TZ).isoformat(timespec="seconds"), "urls": []},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass


def _fetch_most_viewed_rss(
    feeds: list[dict[str, str]],
    max_age_hours: float,
    timeout: int,
    bl_patterns: list[tuple[str, re.Pattern]],
) -> list[dict[str, Any]]:
    """Fetch 'Most Viewed' / 'Featured' RSS feeds and attach rank bonus (Top 1-5 priority)."""
    now_utc = _utc_now()
    out: list[dict[str, Any]] = []
    for feed in feeds:
        name = (feed.get("name") or "most_viewed").strip()
        url = (feed.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
        except Exception as exc:
            logger.warning(f"[!] Không tải được RSS xem nhiều '{name}': {exc}")
            continue

        for rank_idx, el in enumerate(root.findall(".//item"), start=1):
            title = clean_html(el.findtext("title") or "")
            link = (el.findtext("link") or "").strip()
            raw_desc = el.findtext("description") or ""
            summary = clean_html(raw_desc) or title
            if not title or not link.startswith("http"):
                continue

            pub_dt = parse_pub_date(el.findtext("pubDate") or "")
            if pub_dt is None:
                continue
            age_hours = (now_utc - pub_dt).total_seconds() / 3600.0
            if age_hours > max_age_hours or age_hours < -2.0:
                continue
            age_minutes = max(0.0, age_hours * 60.0)

            combined = f"{title} {summary}"
            if not has_vietnamese_text(combined, min_markers=2):
                continue
            if find_blacklist_match(combined, bl_patterns):
                continue

            if rank_idx in _MOST_VIEWED_BONUS:
                rank_bonus = _MOST_VIEWED_BONUS[rank_idx]
            elif rank_idx <= 10:
                rank_bonus = 5.0
            else:
                rank_bonus = 2.0

            out.append(
                {
                    "source": name,
                    "title": title,
                    "summary": summary,
                    "url": link,
                    "trend_keyword": "",
                    "age_minutes": round(age_minutes, 1),
                    "age_label": format_age_vi(age_minutes),
                    "published_vn": pub_dt.astimezone(VN_TZ).strftime("%H:%M %d/%m"),
                    "published_ts": pub_dt.timestamp(),
                    "most_viewed_rank": rank_idx,
                    "most_viewed_bonus": rank_bonus,
                    "hot_score": 0.0,
                }
            )
    return out


def _match_tiktok_hashtag(
    title: str,
    trend_keyword: str,
    summary: str,
    tt_hashtags: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Match an article against trending TikTok Creative Center hashtags (ignoring generic spam tags)."""
    hay_norm = _strip_vi_accents(f"{trend_keyword} {title} {summary}")
    hay_compact = re.sub(r"[^a-z0-9]", "", hay_norm)
    hay_tokens = {tok for tok in re.findall(r"[a-z0-9]+", hay_norm) if len(tok) >= 2}

    best: dict[str, Any] | None = None
    best_score = 0
    for tag_obj in tt_hashtags:
        raw_tag = str(tag_obj.get("hashtag") or "").strip().lstrip("#")
        if not raw_tag:
            continue
        tag_norm = _strip_vi_accents(raw_tag)
        tag_compact = re.sub(r"[^a-z0-9]", "", tag_norm)
        if not tag_compact or tag_compact in _GENERIC_TIKTOK_TAGS or len(tag_compact) < 4:
            continue

        score = 0
        if tag_compact in hay_compact:
            score = 10 + (3 if tag_obj.get("is_rising") else 0)
        else:
            tag_tokens = [tok for tok in re.findall(r"[a-z0-9]+", tag_norm) if len(tok) >= 3]
            overlap = [tok for tok in tag_tokens if tok in hay_tokens]
            if len(overlap) >= 2 or (len(overlap) == 1 and len(overlap[0]) >= 5):
                score = len(overlap) * 4 + (2 if tag_obj.get("is_rising") else 0)

        if score > best_score:
            best_score = score
            best = tag_obj
    return best


def _fetch_google_news_bridge(
    hashtag: dict[str, Any],
    preferred_domains: list[str],
    blocked_domains: list[str],
    exclude_keywords: list[str],
    bl_patterns: list[tuple[str, re.Pattern]],
    max_age_hours: float = 6.0,
    timeout: int = 12,
) -> tuple[list[dict[str, Any]], bool]:
    """Query Google News RSS VN for an unmatched trending TikTok hashtag within the last 6 hours.

    Returns (items, rate_limited). Stops immediately when HTTP 429 is returned.
    """
    raw_tag = str(hashtag.get("hashtag") or "").strip().lstrip("#")
    if not raw_tag:
        return [], False
    url = GOOGLE_NEWS_RSS_TEMPLATE.format(query=quote_plus(raw_tag))
    try:
        resp = requests.get(url, headers=_GNEWS_HEADERS, timeout=timeout)
        if resp.status_code == 429:
            logger.warning("[!] Google News RSS trả HTTP 429 (Too Many Requests) -> dừng gọi cầu nối trong lượt này.")
            return [], True
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
    except Exception as exc:
        logger.warning(f"[!] Cầu nối Google News cho '#{raw_tag}' lỗi: {exc}")
        return [], False

    now_utc = _utc_now()
    found: list[dict[str, Any]] = []
    for el in root.findall(".//item")[:10]:
        title = clean_html(el.findtext("title") or "")
        link = (el.findtext("link") or "").strip()
        summary = clean_html(el.findtext("description") or "") or title
        src_el = el.find("source")
        src_url = (src_el.attrib.get("url") if src_el is not None else "") or ""
        src_name = clean_html(src_el.text if src_el is not None and src_el.text else "") or "Google News VN"

        if not title or not link.startswith("http"):
            continue
        pub_dt = parse_pub_date(el.findtext("pubDate") or "")
        if pub_dt is None:
            continue
        age_hours = (now_utc - pub_dt).total_seconds() / 3600.0
        if age_hours > max_age_hours or age_hours < -2.0:
            continue

        check_url = src_url or link
        if _is_domain_in_list(check_url, blocked_domains) or _is_domain_in_list(link, blocked_domains):
            continue
        is_trusted = _is_domain_in_list(link, preferred_domains) or _is_domain_in_list(src_url, preferred_domains)
        if not is_trusted:
            continue

        combined = f"{title} {summary}"
        if not has_vietnamese_text(combined, min_markers=2):
            continue
        if find_blacklist_match(combined, bl_patterns):
            continue
        if _matches_exclude_keywords(combined, exclude_keywords):
            continue

        resolved_url = link
        if "news.google.com" in _extract_domain(link):
            try:
                rd = requests.get(link, headers=_GNEWS_HEADERS, timeout=min(timeout, 8), allow_redirects=True, stream=True)
                try:
                    if rd.status_code == 429:
                        logger.warning("[!] Google News trả HTTP 429 khi giải link -> dừng gọi cầu nối trong lượt này.")
                        return found, True
                    if rd.url and _is_domain_in_list(rd.url, preferred_domains):
                        resolved_url = rd.url
                    elif rd.url and _is_domain_in_list(rd.url, blocked_domains):
                        continue
                finally:
                    rd.close()
            except Exception:
                continue
            if "news.google.com" in _extract_domain(resolved_url):
                continue

        age_minutes = max(0.0, age_hours * 60.0)
        found.append(
            {
                "source": f"gnews_bridge:{_extract_domain(resolved_url) or src_name}",
                "title": title,
                "summary": summary,
                "url": resolved_url,
                "trend_keyword": raw_tag,
                "matched_tiktok_hashtag": f"#{raw_tag}",
                "age_minutes": round(age_minutes, 1),
                "age_label": format_age_vi(age_minutes),
                "published_vn": pub_dt.astimezone(VN_TZ).strftime("%H:%M %d/%m"),
                "published_ts": pub_dt.timestamp(),
                "hot_score": 0.0,
                "most_viewed_bonus": 0.0,
                "tiktok_bridge": True,
            }
        )
        if len(found) >= 2:
            break
    return found, False


def _save_top5(top5_path: Path, payload: dict[str, Any]) -> None:
    items = payload.get("items") if isinstance(payload, dict) else []
    extra = {k: v for k, v in payload.items() if k not in ("items", "total", "updated_at", "query_label", "built_rank")}
    save_latest_pool(
        top5_path,
        list(items or []),
        query_label=str(payload.get("query_label") or DEFAULT_QUERY_LABEL),
        built_rank=payload.get("built_rank"),
        extra=extra,
    )


def _collect_supplemental_rss_feeds(config: dict, most_viewed_rss: list[dict[str, str]]) -> list[dict[str, str]]:
    seen_urls = {(f.get("url") or "").strip().lower() for f in most_viewed_rss if isinstance(f, dict)}
    rss_cfg = config.get("rss_sources", {}) if isinstance(config.get("rss_sources"), dict) else {}
    out: list[dict[str, str]] = []
    for track_key in ("huong_b", "huong_a"):
        for src in rss_cfg.get(track_key, []) or []:
            if not isinstance(src, dict):
                continue
            if str(src.get("type") or "").lower() == "google_trends":
                continue
            u = (src.get("url") or "").strip()
            if not u.startswith("http") or u.lower() in seen_urls:
                continue
            seen_urls.add(u.lower())
            out.append({"name": str(src.get("name") or "rss"), "url": u})
    return out


def rank_hot_articles(
    cfg: dict | None = None,
    max_age_hours: float = 4.0,
    top_n: int = 25,
    db_path: Path = DEFAULT_DB_PATH,
    blacklist_path: Path = DEFAULT_BLACKLIST_PATH,
    top5_path: Path = LATEST_TOP5_PATH,
    now_vn: datetime | None = None,
    exclude_urls: set[str] | None = None,
    query_label: str | None = None,
    built_rank: int | None = None,
    max_probe_seconds: float = 85.0,
) -> list[dict[str, Any]]:
    """Rank Top N freshest, highest-velocity, unbuilt, clean Vietnamese articles across multiple signals."""
    config = cfg or load_config()
    hr_cfg = config.get("hot_ranker", {}) if isinstance(config.get("hot_ranker"), dict) else {}
    video_cfg = config.get("video", {}) if isinstance(config.get("video"), dict) else {}
    collector_cfg = config.get("collector", {}) if isinstance(config.get("collector"), dict) else {}

    preferred_domains = list(hr_cfg.get("preferred_domains") or [])
    blocked_domains = list(hr_cfg.get("blocked_domains") or [])
    boost_keywords = list(hr_cfg.get("boost_keywords") or [])
    exclude_keywords = list(hr_cfg.get("exclude_keywords") or [])
    most_viewed_rss = list(hr_cfg.get("most_viewed_rss") or [])
    supplemental_rss = _collect_supplemental_rss_feeds(config, most_viewed_rss)
    min_valid_images = max(1, int(hr_cfg.get("min_valid_images", 1)))
    req_timeout = int(collector_cfg.get("request_timeout", 15))
    article_timeout = int(collector_cfg.get("article_timeout", 10))
    min_img_w = int(video_cfg.get("min_image_width", 600))
    max_portrait_aspect = float(video_cfg.get("max_image_aspect_portrait", 1.65))

    excluded_canon = {canonicalize_url(u) for u in (exclude_urls or set()) if u}
    resolved_label = (query_label or DEFAULT_QUERY_LABEL).strip() or DEFAULT_QUERY_LABEL

    bl_patterns = load_blacklist(blacklist_path)
    schedule = _resolve_window_schedule(
        config,
        max_age_hours=max_age_hours,
        now_vn=now_vn,
        allow_24h=bool(excluded_canon),
    )

    # Fetch TikTok Creative Center ONCE per run
    tiktok_res = fetch_tiktok_realtime(top_n=15, blacklist_patterns=bl_patterns)
    tt_hashtags = list(tiktok_res.get("hashtags") or [])
    session_expired = bool(tiktok_res.get("session_expired", False))
    tiktok_status = str(tiktok_res.get("status") or "")

    # Cache inspected URLs and Google News queries across escalating windows (avoid HTTP 429 & duplicate downloads)
    validated_cache: dict[str, dict[str, Any] | None] = {}
    gnews_cache: dict[str, list[dict[str, Any]]] = {}
    gnews_calls_made = 0
    gnews_rate_limited = False
    final_validated: list[dict[str, Any]] = []
    used_window = schedule[0]
    target_stop = 3 if top_n <= 5 else min(top_n, 15)
    probe_start = time.monotonic()

    conn = init_db(db_path)
    try:
        for window_h in schedule:
            used_window = window_h
            merged: dict[str, dict[str, Any]] = {}
            title_to_key: dict[str, str] = {}

            def _upsert(raw: dict[str, Any], signal_name: str) -> None:
                url = (raw.get("url") or "").strip()
                title = (raw.get("title") or "").strip()
                summary = (raw.get("summary") or raw.get("snippet") or "").strip()
                if not url.startswith("http") or not title:
                    return
                if _is_domain_in_list(url, blocked_domains):
                    return
                canon = canonicalize_url(url)
                if canon in excluded_canon:
                    return
                hay = f"{raw.get('trend_keyword', '')} {title} {summary}"
                if _matches_exclude_keywords(hay, exclude_keywords):
                    return
                if find_blacklist_match(hay, bl_patterns):
                    return

                item_id_probe = make_item_id("url", url, title)
                if not is_item_available(conn, item_id_probe):
                    return

                t_key = normalize_title_key(title)
                rec_key = canon if canon in merged else title_to_key.get(t_key, canon)
                if rec_key not in merged:
                    merged[rec_key] = {
                        "url": url,
                        "title": title,
                        "summary": summary,
                        "source": raw.get("source") or _extract_domain(url),
                        "trend_keyword": raw.get("trend_keyword") or "",
                        "matched_tiktok_hashtag": raw.get("matched_tiktok_hashtag") or "",
                        "age_minutes": float(raw.get("age_minutes") or 0.0),
                        "age_label": raw.get("age_label") or "",
                        "published_vn": raw.get("published_vn") or "",
                        "published_ts": float(raw.get("published_ts") or 0.0),
                        "hot_score": float(raw.get("hot_score") or 0.0),
                        "most_viewed_bonus": float(raw.get("most_viewed_bonus") or 0.0),
                        "most_viewed_rank": raw.get("most_viewed_rank"),
                        "tiktok_bridge": bool(raw.get("tiktok_bridge", False)),
                        "signals": [signal_name],
                    }
                    title_to_key[t_key] = rec_key
                else:
                    ex = merged[rec_key]
                    if signal_name not in ex["signals"]:
                        ex["signals"].append(signal_name)
                    ex["hot_score"] = max(ex["hot_score"], float(raw.get("hot_score") or 0.0))
                    ex["most_viewed_bonus"] = max(ex["most_viewed_bonus"], float(raw.get("most_viewed_bonus") or 0.0))
                    if raw.get("trend_keyword") and not ex["trend_keyword"]:
                        ex["trend_keyword"] = raw["trend_keyword"]
                    if raw.get("matched_tiktok_hashtag") and not ex["matched_tiktok_hashtag"]:
                        ex["matched_tiktok_hashtag"] = raw["matched_tiktok_hashtag"]
                    if len(summary) > len(ex["summary"]):
                        ex["summary"] = summary
                    if float(raw.get("published_ts") or 0.0) > ex["published_ts"]:
                        ex["published_ts"] = float(raw["published_ts"])
                        ex["age_minutes"] = float(raw.get("age_minutes") or ex["age_minutes"])
                        ex["age_label"] = raw.get("age_label") or ex["age_label"]
                        ex["published_vn"] = raw.get("published_vn") or ex["published_vn"]

            # Signal 1: Google Trends VN velocity
            try:
                gt_items = fetch_google_trends_realtime(
                    min_traffic=2000,
                    max_age_hours=window_h,
                    timeout=req_timeout,
                    blacklist_patterns=bl_patterns,
                )
                for gt in gt_items:
                    _upsert(gt, "google_trends")
            except Exception as exc:
                logger.warning(f"[!] Google Trends VN lỗi ({exc}).")

            # Signal 2: Most-Viewed / Featured RSS
            mv_items = _fetch_most_viewed_rss(
                most_viewed_rss,
                max_age_hours=window_h,
                timeout=req_timeout,
                bl_patterns=bl_patterns,
            )
            for mv in mv_items:
                _upsert(mv, "most_viewed")

            # Supplemental news RSS feeds to populate a rich 15-25 article pool
            if supplemental_rss:
                supp_items = _fetch_most_viewed_rss(
                    supplemental_rss,
                    max_age_hours=window_h,
                    timeout=min(req_timeout, 10),
                    bl_patterns=bl_patterns,
                )
                for sp in supp_items:
                    sp["most_viewed_bonus"] = min(4.0, float(sp.get("most_viewed_bonus") or 0.0))
                    _upsert(sp, "rss_feed")

            # Signal 3: TikTok Creative Center intersection + Google News bridge
            matched_tag_set: set[str] = set()
            for cand in merged.values():
                if tt_hashtags and not cand["matched_tiktok_hashtag"]:
                    hit = _match_tiktok_hashtag(
                        cand["title"], cand["trend_keyword"], cand["summary"], tt_hashtags
                    )
                    if hit:
                        cand["matched_tiktok_hashtag"] = hit["hashtag"]
                        cand["tiktok_rising"] = bool(hit.get("is_rising", False))
                        if "tiktok_cc" not in cand["signals"]:
                            cand["signals"].append("tiktok_cc")
                if cand["matched_tiktok_hashtag"]:
                    matched_tag_set.add(cand["matched_tiktok_hashtag"].lower())

            # Bridge top unmatched news/entertainment hashtags via Google News RSS (cached, max 3/run, stop on 429)
            for tag_obj in tt_hashtags:
                tag_str = str(tag_obj.get("hashtag") or "").strip()
                raw_tag = tag_str.lstrip("#")
                tag_key = tag_str.lower()
                tag_compact = re.sub(r"[^a-z0-9]", "", _strip_vi_accents(raw_tag))
                if not raw_tag or tag_compact in _GENERIC_TIKTOK_TAGS or len(tag_compact) < 4:
                    continue
                if tag_key in matched_tag_set:
                    continue
                if tag_key in gnews_cache:
                    bridged = gnews_cache[tag_key]
                else:
                    if gnews_rate_limited or gnews_calls_made >= 3:
                        break
                    if gnews_calls_made > 0:
                        time.sleep(1.2)
                    gnews_calls_made += 1
                    bridged, hit_429 = _fetch_google_news_bridge(
                        tag_obj,
                        preferred_domains=preferred_domains,
                        blocked_domains=blocked_domains,
                        exclude_keywords=exclude_keywords,
                        bl_patterns=bl_patterns,
                        max_age_hours=6.0,
                        timeout=min(req_timeout, 12),
                    )
                    gnews_cache[tag_key] = bridged
                    if hit_429:
                        gnews_rate_limited = True
                        for b_it in bridged:
                            _upsert(b_it, "tiktok_bridge")
                        break
                for b_it in bridged:
                    _upsert(b_it, "tiktok_bridge")

            # Score all merged candidates
            scored_list: list[dict[str, Any]] = []
            for cand in merged.values():
                hay = f"{cand['trend_keyword']} {cand['title']} {cand['summary']}"
                velocity_score = min(45.0, math.log1p(max(0.0, cand["hot_score"])) * 4.2) if cand["hot_score"] > 0 else 0.0
                primary_signals = {s for s in cand["signals"] if s != "rss_feed"}
                multi_source_bonus = 18.0 if len(primary_signals) >= 2 else 0.0
                mv_bonus = float(cand.get("most_viewed_bonus") or 0.0)
                if cand.get("tiktok_bridge"):
                    tt_bonus = 22.0
                elif cand.get("matched_tiktok_hashtag"):
                    tt_bonus = 30.0 if cand.get("tiktok_rising") else 25.0
                else:
                    tt_bonus = 0.0
                kw_bonus, matched_kws = _score_boost_keywords(hay, boost_keywords)
                domain_bonus = 10.0 if _is_domain_in_list(cand["url"], preferred_domains) else 0.0

                cand["viral_score"] = round(
                    velocity_score + multi_source_bonus + mv_bonus + tt_bonus + kw_bonus + domain_bonus, 1
                )
                cand["boost_matches"] = matched_kws
                scored_list.append(cand)

            scored_list.sort(key=lambda x: (x["viral_score"], x["published_ts"]), reverse=True)

            # Quality gate bounded by max_probe_seconds so 1 scan stays under ~90s
            window_validated: list[dict[str, Any]] = []
            max_probes = max(top_n * 2, 15)
            for cand in scored_list[:max_probes]:
                if time.monotonic() - probe_start >= max_probe_seconds:
                    logger.info(f"[*] Chạm giới hạn thời gian quét ({max_probe_seconds:.0f}s), chốt danh sách hiện có.")
                    break
                canon_url = canonicalize_url(cand["url"])
                if canon_url not in validated_cache:
                    try:
                        built = build_item_from_url(
                            url=cand["url"],
                            trend_keyword=cand["trend_keyword"],
                            title=cand["title"],
                            summary=cand["summary"],
                            timeout=article_timeout,
                        )
                        excerpt = (built.get("body_excerpt") or "").strip()
                        if (
                            not is_item_available(conn, built["item_id"])
                            or canonicalize_url(built.get("url", "")) in excluded_canon
                            or len(excerpt) < 120
                            or find_blacklist_match(f"{built.get('title', '')} {excerpt}", bl_patterns)
                        ):
                            validated_cache[canon_url] = None
                        else:
                            with tempfile.TemporaryDirectory() as td:
                                valid_imgs = prepare_valid_images(
                                    built.get("images", []),
                                    Path(td),
                                    min_width=min_img_w,
                                    max_images=max(3, min_valid_images),
                                    max_portrait_aspect=max_portrait_aspect,
                                    image_meta=built.get("image_meta"),
                                    script_text=excerpt,
                                    fallback_min_width=600,
                                )
                            if len(valid_imgs) < min_valid_images:
                                logger.info(
                                    f"  [RANK-SKIP] '{cand['title'][:50]}' chỉ có {len(valid_imgs)}/{min_valid_images} ảnh đạt chuẩn."
                                )
                                validated_cache[canon_url] = None
                            else:
                                built["valid_image_count"] = len(valid_imgs)
                                validated_cache[canon_url] = built
                    except Exception as exc:
                        logger.warning(f"  [RANK-SKIP] Lỗi kiểm tra ứng viên '{cand['url'][:60]}': {exc}")
                        validated_cache[canon_url] = None

                cached_item = validated_cache[canon_url]
                if cached_item is None:
                    continue

                img_cnt = int(cached_item.get("valid_image_count") or 0)
                image_bonus = 15.0 if img_cnt >= 3 else (8.0 if img_cnt == 2 else 0.0)
                item_out = dict(cached_item)
                item_out.update(
                    {
                        "viral_score": round(cand["viral_score"] + image_bonus, 1),
                        "image_bonus": image_bonus,
                        "signals": list(cand["signals"]),
                        "matched_tiktok_hashtag": cand["matched_tiktok_hashtag"],
                        "age_label": cand["age_label"],
                        "published_vn": cand["published_vn"],
                        "boost_matches": list(cand.get("boost_matches") or []),
                        "tiktok_session_expired": session_expired,
                    }
                )
                window_validated.append(item_out)
                if len(window_validated) >= top_n:
                    break

            final_validated = window_validated
            if len(final_validated) >= target_stop or time.monotonic() - probe_start >= max_probe_seconds:
                break
            if window_h != schedule[-1]:
                logger.info(
                    f"[*] Khung {window_h:.0f}h mới có {len(final_validated)} bài đạt chuẩn -> tự nới cửa sổ thời gian."
                )
    finally:
        conn.close()

    final_validated.sort(key=lambda x: x["viral_score"], reverse=True)
    top_items = final_validated[:top_n]
    for rank_idx, it in enumerate(top_items, start=1):
        it["rank"] = rank_idx

    gen_vn = _utc_now().astimezone(VN_TZ).strftime("%H:%M:%S %d/%m/%Y")
    _LAST_RANK_STATE.update(
        {
            "session_expired": session_expired,
            "window_hours": used_window,
            "tiktok_status": tiktok_status,
            "generated_at_vn": gen_vn,
        }
    )
    _save_top5(
        top5_path,
        {
            "query_label": resolved_label,
            "built_rank": built_rank,
            "generated_at_vn": gen_vn,
            "window_hours": used_window,
            "session_expired": session_expired,
            "tiktok_status": tiktok_status,
            "items": top_items,
        },
    )
    return top_items


def search_articles_by_keyword(
    cfg: dict | None,
    keyword: str,
    top_n: int = 15,
    db_path: Path = DEFAULT_DB_PATH,
    blacklist_path: Path = DEFAULT_BLACKLIST_PATH,
    top5_path: Path = LATEST_TOP5_PATH,
    max_probe_seconds: float = 85.0,
) -> list[dict[str, Any]]:
    """Search Google News RSS VN + configured RSS feeds for a user keyword and persist up to top_n items."""
    clean_kw = re.sub(r"\s+", " ", (keyword or "").strip())
    if not clean_kw:
        return []

    config = cfg or load_config()
    hr_cfg = config.get("hot_ranker", {}) if isinstance(config.get("hot_ranker"), dict) else {}
    video_cfg = config.get("video", {}) if isinstance(config.get("video"), dict) else {}
    collector_cfg = config.get("collector", {}) if isinstance(config.get("collector"), dict) else {}

    preferred_domains = list(hr_cfg.get("preferred_domains") or [])
    blocked_domains = list(hr_cfg.get("blocked_domains") or [])
    most_viewed_rss = list(hr_cfg.get("most_viewed_rss") or [])
    all_rss = [*most_viewed_rss, *_collect_supplemental_rss_feeds(config, most_viewed_rss)]
    req_timeout = int(collector_cfg.get("request_timeout", 15))
    article_timeout = int(collector_cfg.get("article_timeout", 10))
    min_img_w = int(video_cfg.get("min_image_width", 600))
    max_portrait_aspect = float(video_cfg.get("max_image_aspect_portrait", 1.65))
    bl_patterns = load_blacklist(blacklist_path)

    kw_norm = _strip_vi_accents(clean_kw)
    kw_tokens = [tok for tok in re.findall(r"[a-z0-9]+", kw_norm) if len(tok) >= 2]
    candidates: dict[str, dict[str, Any]] = {}
    conn = init_db(db_path)
    try:
        def _add_cand(url: str, title: str, summary: str, source: str, pub_dt: datetime | None, base_score: float) -> None:
            if not url.startswith("http") or not title:
                return
            if _is_domain_in_list(url, blocked_domains):
                return
            combined = f"{title} {summary}"
            if not has_vietnamese_text(combined, min_markers=2):
                return
            if find_blacklist_match(combined, bl_patterns):
                return
            if not is_item_available(conn, make_item_id("url", url, title)):
                return
            canon = canonicalize_url(url)
            age_minutes = max(0.0, (_utc_now() - pub_dt).total_seconds() / 60.0) if pub_dt else 0.0
            domain_bonus = 15.0 if _is_domain_in_list(url, preferred_domains) else 0.0
            recency_bonus = max(0.0, 20.0 - (age_minutes / 180.0)) if pub_dt else 5.0
            score = round(base_score + domain_bonus + recency_bonus, 1)
            prev = candidates.get(canon)
            if prev is None or score > prev["score"]:
                candidates[canon] = {
                    "url": url,
                    "title": title,
                    "summary": summary,
                    "source": source or _extract_domain(url),
                    "age_label": format_age_vi(age_minutes) if pub_dt else "",
                    "published_vn": pub_dt.astimezone(VN_TZ).strftime("%H:%M %d/%m") if pub_dt else "",
                    "score": score,
                }

        # 1. Google News RSS VN search
        gnews_url = GOOGLE_NEWS_RSS_TEMPLATE.format(query=quote_plus(clean_kw))
        try:
            resp = requests.get(gnews_url, headers=_GNEWS_HEADERS, timeout=min(req_timeout, 15))
            if resp.status_code == 429:
                logger.warning("[!] Google News RSS trả HTTP 429 khi tìm từ khóa -> chuyển sang lọc RSS nội bộ.")
            else:
                resp.raise_for_status()
                root = ET.fromstring(resp.content)
                now_utc = _utc_now()
                for el in root.findall(".//item")[:25]:
                    title = clean_html(el.findtext("title") or "")
                    link = (el.findtext("link") or "").strip()
                    summary = clean_html(el.findtext("description") or "") or title
                    src_el = el.find("source")
                    src_url = (src_el.attrib.get("url") if src_el is not None else "") or ""
                    src_name = clean_html(src_el.text if src_el is not None and src_el.text else "") or "Google News VN"
                    pub_dt = parse_pub_date(el.findtext("pubDate") or "")
                    if pub_dt is not None and (now_utc - pub_dt).total_seconds() / 3600.0 > 72.0:
                        continue
                    if _is_domain_in_list(src_url or link, blocked_domains):
                        continue

                    resolved_url = link
                    if "news.google.com" in _extract_domain(link):
                        try:
                            rd = requests.get(link, headers=_GNEWS_HEADERS, timeout=8, allow_redirects=True, stream=True)
                            try:
                                if rd.status_code == 429:
                                    logger.warning("[!] Google News trả HTTP 429 khi giải link tìm kiếm -> dừng giải link.")
                                    break
                                if rd.url and "news.google.com" not in _extract_domain(rd.url):
                                    resolved_url = rd.url
                            finally:
                                rd.close()
                        except Exception:
                            continue
                        if "news.google.com" in _extract_domain(resolved_url):
                            continue

                    base_sc = 35.0 if kw_norm in _strip_vi_accents(title) else 25.0
                    _add_cand(resolved_url, title, summary, _extract_domain(resolved_url) or src_name, pub_dt, base_sc)
        except Exception as exc:
            logger.warning(f"[!] Lỗi tìm Google News cho '{clean_kw}': {exc}")

        # 2. Match across configured RSS feeds
        rss_items = _fetch_most_viewed_rss(all_rss, max_age_hours=72.0, timeout=min(req_timeout, 10), bl_patterns=bl_patterns)
        for it in rss_items:
            t_norm = _strip_vi_accents(it["title"])
            s_norm = _strip_vi_accents(it["summary"])
            exact_hit = kw_norm in t_norm or kw_norm in s_norm
            token_hits = sum(1 for tok in kw_tokens if tok in t_norm or tok in s_norm)
            if exact_hit or (kw_tokens and token_hits >= len(kw_tokens)):
                base_sc = 40.0 if kw_norm in t_norm else (30.0 if exact_hit else 20.0)
                pub_dt = datetime.fromtimestamp(it["published_ts"], tz=VN_TZ) if it.get("published_ts") else None
                _add_cand(it["url"], it["title"], it["summary"], it["source"], pub_dt, base_sc)

        ordered = sorted(candidates.values(), key=lambda x: x["score"], reverse=True)
        validated: list[dict[str, Any]] = []
        probe_start = time.monotonic()
        for cand in ordered[: max(top_n * 2, 20)]:
            if time.monotonic() - probe_start >= max_probe_seconds:
                break
            try:
                built = build_item_from_url(
                    url=cand["url"],
                    trend_keyword=clean_kw,
                    title=cand["title"],
                    summary=cand["summary"],
                    timeout=article_timeout,
                )
                excerpt = (built.get("body_excerpt") or "").strip()
                if (
                    not is_item_available(conn, built["item_id"])
                    or len(excerpt) < 120
                    or find_blacklist_match(f"{built.get('title', '')} {excerpt}", bl_patterns)
                ):
                    continue
                with tempfile.TemporaryDirectory() as td:
                    valid_imgs = prepare_valid_images(
                        built.get("images", []),
                        Path(td),
                        min_width=min_img_w,
                        max_images=3,
                        max_portrait_aspect=max_portrait_aspect,
                        image_meta=built.get("image_meta"),
                        script_text=excerpt,
                        fallback_min_width=600,
                    )
                if len(valid_imgs) < 1:
                    continue
                img_cnt = len(valid_imgs)
                image_bonus = 15.0 if img_cnt >= 3 else (8.0 if img_cnt == 2 else 0.0)
                built.update(
                    {
                        "valid_image_count": img_cnt,
                        "image_bonus": image_bonus,
                        "viral_score": round(cand["score"] + image_bonus, 1),
                        "age_label": cand["age_label"],
                        "published_vn": cand["published_vn"],
                        "signals": ["keyword_search"],
                        "matched_tiktok_hashtag": "",
                    }
                )
                validated.append(built)
                if len(validated) >= top_n:
                    break
            except Exception as exc:
                logger.warning(f"  [SEARCH-SKIP] Lỗi kiểm tra '{cand['url'][:60]}': {exc}")
    finally:
        conn.close()

    validated.sort(key=lambda x: x["viral_score"], reverse=True)
    top_items = validated[:top_n]
    for rank_idx, it in enumerate(top_items, start=1):
        it["rank"] = rank_idx

    label = f"🔍 KẾT QUẢ TÌM: {clean_kw}"
    save_latest_pool(
        top5_path,
        top_items,
        query_label=label,
        built_rank=None,
        extra={"search_keyword": clean_kw},
    )
    return top_items

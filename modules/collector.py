"""Module 1: Collect Vietnamese RSS / Google Trends items, filter blacklist/noise, enrich excerpts, and manage SQLite history."""

from __future__ import annotations

import hashlib
import html
import re
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests

from modules import BASE_DIR, get_logger, load_config

DEFAULT_DB_PATH = BASE_DIR / "data" / "history.db"
DEFAULT_BLACKLIST_PATH = BASE_DIR / "config" / "blacklist.txt"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AutoShortsVN/1.0"}

_TAG_RE = re.compile(r"<[^>]+>")
_IMG_SRC_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)
# Exclude á/é/í/ó/ú so Spanish/Portuguese headlines (e.g. Google Trends sports noise) do not pass as Vietnamese.
_VI_UNIQUE_RE = re.compile(
    r"[ăâđêôơưàảãạằắẳẵặầấẩẫậèẻẽẹềếểễệìỉĩịòỏõọồốổỗộờớởỡợùủũụừứửữựỳýỷỹỵ]",
    re.IGNORECASE,
)
_BOILERPLATE_PREFIXES = (
    "ảnh:",
    "video:",
    "nguồn:",
    "xem thêm:",
    "đọc thêm:",
    "theo dõi",
    "bình luận",
    "chia sẻ",
    "mời bạn đọc",
    "©",
)

logger = get_logger("collector")


_BAD_IMG_URL_PARTS = (
    ".svg",
    ".gif",
    "logo",
    "icon",
    "avatar",
    "ava_",
    "banner",
    "thumb_w/",
    "ggnews",
    "placeholder",
    "base64",
    "nguonuutien",
    "restruct/i/",
    "static.mediacdn.vn/thanhnien.vn/",
    "static.thanhnien.com.vn/thanhnien.vn/image/",
)
_SMALL_ZOOM_RE = re.compile(r"/zoom/(\d+)_(\d+)/", re.IGNORECASE)


def _image_dedup_key(url: str) -> str:
    """Normalize image URL path without query string so ?w=680 and ?w=1020 of the same photo deduplicate."""
    parsed = urlparse((url or "").strip())
    return f"{parsed.netloc.lower()}{parsed.path}"


def _is_candidate_article_img(url: str) -> bool:
    if not url or not url.startswith("http"):
        return False
    low = url.lower()
    if any(bad in low for bad in _BAD_IMG_URL_PARTS):
        return False
    # Reject small CDN zoom thumbnails (e.g. /zoom/222_290/) while allowing high-res /zoom/1200_630/
    m = _SMALL_ZOOM_RE.search(low)
    if m and int(m.group(1)) < 600:
        return False
    return True


def _pick_largest_from_srcset(srcset_val: str) -> str:
    """Parse srcset / data-srcset safely (splitting only before http/https) and pick the highest-res URL."""
    if not srcset_val:
        return ""
    entries = re.split(r",\s*(?=https?://)", srcset_val.strip())
    best_url = ""
    best_score = -1.0
    for entry in entries:
        parts = entry.strip().split()
        if not parts:
            continue
        url = html.unescape(parts[0].strip())
        if not _is_candidate_article_img(url):
            continue
        score = 1.0
        if len(parts) > 1:
            desc = parts[1].lower()
            m_w = re.match(r"(\d+)w", desc)
            m_x = re.match(r"(\d+(?:\.\d+)?)x", desc)
            if m_w:
                score = float(m_w.group(1))
            elif m_x:
                score = float(m_x.group(1)) * 1000.0
        if score > best_score:
            best_score = score
            best_url = url
    return best_url


class _ArticleParser(HTMLParser):
    """Lightweight HTML parser to extract leading <p> paragraphs, og:image, and in-article images/srcset."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._skip_tag_stack: list[str] = []
        self._in_p = False
        self._buf: list[str] = []
        self.paragraphs: list[str] = []
        self.og_image: str | None = None
        self.meta_desc: str = ""
        self.article_images: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        class_l = attr_map.get("class", "").lower()

        if (
            tag_l in ("script", "style", "nav", "footer", "header", "aside", "figcaption")
            or "location-stamp" in class_l
            or (
                tag_l == "p"
                and any(tok in class_l for tok in ("image", "caption", "author", "credit"))
            )
        ):
            self._skip_depth += 1
            self._skip_tag_stack.append(tag_l)
            return

        if tag_l == "meta":
            meta_key = (attr_map.get("property") or attr_map.get("name") or "").lower()
            if meta_key in ("og:image", "twitter:image"):
                og = attr_map.get("content", "")
                if _is_candidate_article_img(og) and not self.og_image:
                    self.og_image = og
            elif meta_key in ("description", "og:description"):
                desc = clean_html(attr_map.get("content", ""))
                if len(desc) > len(self.meta_desc) and has_vietnamese_text(desc, min_markers=2):
                    self.meta_desc = desc
        elif tag_l in ("img", "source") and self._skip_depth == 0:
            picked = ""
            for key in ("data-srcset", "srcset"):
                if attr_map.get(key):
                    picked = _pick_largest_from_srcset(attr_map[key])
                    if picked:
                        break
            if not picked:
                for key in ("data-src", "data-original", "src"):
                    cand = html.unescape(attr_map.get(key, ""))
                    if _is_candidate_article_img(cand):
                        picked = cand
                        break
            if picked:
                self.article_images.append(picked)
        elif tag_l == "p" and self._skip_depth == 0:
            self._in_p = True
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._skip_tag_stack and self._skip_tag_stack[-1] == tag_l:
            self._skip_tag_stack.pop()
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if tag_l == "p" and self._in_p:
            self._in_p = False
            text = re.sub(r"\s+", " ", html.unescape("".join(self._buf))).strip()
            if text:
                self.paragraphs.append(text)
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_p and self._skip_depth == 0:
            self._buf.append(data)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


_DATELINE_PREFIX_RE = re.compile(
    r"^(?:Hà Nội|TP\.?\s*HCM|TP\s+Hồ\s+Chí\s+Minh|Đà Nẵng|Hải Phòng|Cần Thơ|Đức|Mỹ|Nhật Bản|Hàn Quốc|Trung Quốc)\s*[-–—:]\s*",
    re.IGNORECASE,
)
_INLINE_BYLINE_RE = re.compile(
    r"^(?:Theo\s+)?[^|\n]{2,50}\|\s*\d{1,2}[/-]\d{1,2}[/-]\d{2,4}(?:\s*[-–]\s*\d{1,2}:\d{2}(?:\s*[AP]M)?)?(?:\s*\|\s*(?:Tài chính\s*-\s*ngân hàng|Kinh doanh|Bất động sản|Chứng khoán|Thời sự|Đời sống|Công nghệ|Thị trường|Xã hội|Sức khỏe|Giải trí|Vĩ mô|Doanh nghiệp)?)?\s*",
    re.IGNORECASE,
)
_PIPE_BYLINE_PARA_RE = re.compile(r"\|\s*\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b")


def strip_dateline_prefix(text: str) -> str:
    """Remove news dateline prefixes and CafeF-style pipe bylines at the start of sentences."""
    cleaned = _INLINE_BYLINE_RE.sub("", (text or "").strip()).strip()
    return _DATELINE_PREFIX_RE.sub("", cleaned).strip()


def clean_html(raw: str) -> str:
    """Unescape HTML entities, strip HTML tags, collapse whitespace, and fix stray mid-sentence periods."""
    if not raw:
        return ""
    text = html.unescape(raw)
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.I | re.S)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    text = strip_dateline_prefix(text)
    # Fix stray periods before lowercase Vietnamese words (e.g. 'tên tuổi. trong show')
    return re.sub(r"(?<!\.)\.(?=\s+[a-zàáảãạăằắẳẵặâầấẩẫậđèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵ])", ",", text)


def has_vietnamese_text(text: str, min_markers: int = 3) -> bool:
    """Return True if text contains enough distinctive Vietnamese characters."""
    if not text:
        return False
    return len(_VI_UNIQUE_RE.findall(text)) >= min_markers


def normalize_title_key(title: str) -> str:
    """Normalize a title for deduplication across overlapping RSS feeds."""
    text = clean_html(title).lower()
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def canonicalize_url(url: str) -> str:
    """Strip UTM tracking parameters and fragments for consistent URL hashing."""
    url = (url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    filtered_qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
    ]
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            parsed.params,
            urlencode(filtered_qs),
            "",
        )
    )


def make_item_id(source_type: str, url: str, title: str) -> str:
    """Build a deterministic ID so already-processed articles are never repeated."""
    if source_type == "google_trends":
        seed = f"google_trends:{normalize_title_key(title)}"
    else:
        canon = canonicalize_url(url)
        seed = f"url:{canon}" if canon else f"title:{normalize_title_key(title)}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def load_blacklist(blacklist_path: Path = DEFAULT_BLACKLIST_PATH) -> list[tuple[str, re.Pattern]]:
    """Compile boundary-aware regex patterns for blocked phrases from config/blacklist.txt."""
    if not blacklist_path.exists():
        logger.warning(f"[!] Không tìm thấy blacklist tại {blacklist_path}, bỏ qua lọc từ khóa cấm.")
        return []

    patterns: list[tuple[str, re.Pattern]] = []
    for raw_line in blacklist_path.read_text(encoding="utf-8").splitlines():
        term = raw_line.strip()
        if not term or term.startswith("#"):
            continue
        pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE)
        patterns.append((term, pattern))
    return patterns


def find_blacklist_match(text: str, patterns: list[tuple[str, re.Pattern]]) -> str | None:
    """Return the first matched blacklisted term in text, or None if clean."""
    if not text or not patterns:
        return None
    normalized = re.sub(r"\s+", " ", text).strip()
    for term, pattern in patterns:
        if pattern.search(normalized):
            return term
    return None


def init_db(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Initialize SQLite history database and return an open connection."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS items (
            item_id TEXT PRIMARY KEY,
            track TEXT NOT NULL,
            source TEXT NOT NULL,
            title TEXT NOT NULL,
            url TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            retry_count INTEGER NOT NULL DEFAULT 0,
            output_path TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def is_item_available(
    conn: sqlite3.Connection,
    item_id: str,
    max_retries: int = 2,
    pending_timeout_hours: float = 2.0,
) -> bool:
    """Query whether an item should be processed (reclaiming stale pending rows after timeout)."""
    row = conn.execute(
        "SELECT status, retry_count, updated_at FROM items WHERE item_id = ?",
        (item_id,),
    ).fetchone()
    if row is None:
        return True
    if row["status"] == "done":
        return False
    if row["status"] == "failed":
        return row["retry_count"] < max_retries
    if row["status"] == "pending":
        updated_dt = _parse_utc_iso(row["updated_at"])
        if updated_dt is None:
            return True
        return (_utc_now() - updated_dt) >= timedelta(hours=pending_timeout_hours)
    return True


def mark_pending(conn: sqlite3.Connection, item: dict) -> None:
    """Record or refresh an item as pending right before script/video generation starts."""
    now = _utc_now_iso()
    conn.execute(
        """
        INSERT INTO items (item_id, track, source, title, url, status, retry_count, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET
            status = 'pending',
            updated_at = excluded.updated_at
        """,
        (
            item["item_id"],
            item["track"],
            item["source"],
            item["title"],
            item.get("url", ""),
            now,
            now,
        ),
    )
    conn.commit()


def mark_done(conn: sqlite3.Connection, item_id: str, output_path: str | Path) -> None:
    """Mark an item as completed ONLY after final video rendering succeeds."""
    conn.execute(
        """
        UPDATE items
        SET status = 'done',
            output_path = ?,
            last_error = NULL,
            updated_at = ?
        WHERE item_id = ?
        """,
        (str(output_path), _utc_now_iso(), item_id),
    )
    conn.commit()


def mark_failed(conn: sqlite3.Connection, item_id: str, error_msg: str) -> None:
    """Mark an item as failed and increment retry_count so transient failures can be retried."""
    conn.execute(
        """
        UPDATE items
        SET status = 'failed',
            retry_count = retry_count + 1,
            last_error = ?,
            updated_at = ?
        WHERE item_id = ?
        """,
        ((error_msg or "")[:500], _utc_now_iso(), item_id),
    )
    conn.commit()


def _extract_images(item_el: ET.Element, raw_description: str) -> list[str]:
    """Extract unique image URLs from RSS enclosure, media tags, or HTML description."""
    urls: list[str] = []

    for enc in item_el.findall("enclosure"):
        enc_url = (enc.attrib.get("url") or "").strip()
        enc_type = (enc.attrib.get("type") or "").lower()
        if enc_url and (not enc_type or enc_type.startswith("image/")):
            urls.append(html.unescape(enc_url))

    for child in item_el.iter():
        tag_name = child.tag.split("}")[-1].lower()
        if tag_name in ("content", "thumbnail", "picture", "news_item_picture"):
            attr_url = (child.attrib.get("url") or "").strip()
            if attr_url:
                urls.append(html.unescape(attr_url))
            elif tag_name in ("picture", "news_item_picture") and child.text:
                urls.append(html.unescape(child.text.strip()))

    if raw_description:
        for match in _IMG_SRC_RE.findall(html.unescape(raw_description)):
            if match.strip():
                urls.append(match.strip())

    seen: set[str] = set()
    unique_urls: list[str] = []
    for u in urls:
        if u.startswith("http") and u not in seen:
            seen.add(u)
            unique_urls.append(u)
    return unique_urls


def fetch_source_items(
    source_cfg: dict,
    track: str,
    timeout: int = 15,
    min_title_length: int = 12,
) -> list[dict]:
    """Fetch and normalize items from either a Google Trends RSS or standard Vietnamese RSS feed."""
    name = source_cfg["name"]
    url = source_cfg["url"]
    source_type = source_cfg.get("type", "rss")

    resp = requests.get(url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)

    parsed: list[dict] = []
    for el in root.findall(".//item"):
        raw_title = el.findtext("title") or ""
        title = clean_html(raw_title)
        if not title:
            continue

        raw_desc = el.findtext("description") or ""
        link = (el.findtext("link") or "").strip()

        if source_type == "google_trends":
            trend_keyword = title
            news_items = [
                node for node in el.iter() if node.tag.split("}")[-1] == "news_item"
            ]
            first_title = ""
            first_snippet = ""
            first_url = ""
            if news_items:
                n0 = news_items[0]
                for child in n0:
                    tag_short = child.tag.split("}")[-1]
                    if tag_short == "news_item_title" and child.text and not first_title:
                        first_title = clean_html(child.text)
                    elif tag_short == "news_item_snippet" and child.text and not first_snippet:
                        first_snippet = clean_html(child.text)
                    elif tag_short == "news_item_url" and child.text and not first_url:
                        first_url = child.text.strip()

            # Use the main lead article title/snippet instead of short 1-2 word keyword or mixing 2 unrelated stories
            title = first_title if len(first_title) >= min_title_length else trend_keyword
            summary = f"{first_title}. {first_snippet}".strip(". ") if first_snippet else (first_title or trend_keyword)
            article_url = first_url or link
            item_id = make_item_id(source_type, article_url, trend_keyword)
        else:
            if len(title) < min_title_length:
                continue
            summary = clean_html(raw_desc) or title
            article_url = link
            item_id = make_item_id(source_type, article_url, title)

        parsed.append(
            {
                "item_id": item_id,
                "track": track,
                "source": name,
                "source_type": source_type,
                "title": title,
                "summary": summary,
                "body_excerpt": summary,
                "url": article_url,
                "images": _extract_images(el, raw_desc),
            }
        )
    return parsed


_ACTIONABLE_HINT_RE = re.compile(
    r"\b(?:cách|bước|nên|tắt|bật|khắc phục|xử lý|giải pháp|mẹo|lưu ý|hướng dẫn|thay vì|tránh)\b",
    re.IGNORECASE,
)


def fetch_article_excerpt(
    url: str,
    fallback_summary: str,
    timeout: int = 10,
    max_paragraphs: int = 3,
    max_chars: int = 750,
    max_images: int = 10,
    prefer_actionable: bool = False,
) -> tuple[str, list[str]]:
    """Fetch leading <p> paragraphs (plus actionable/tail paragraph for huong_a) and up to max_images."""
    if not url or not url.startswith("http") or "trends.google.com" in url:
        return fallback_summary, []

    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or "utf-8"

        parser = _ArticleParser()
        parser.feed(resp.text)
        parser.close()

        clean_paras: list[str] = []
        for p in parser.paragraphs:
            p_clean = strip_dateline_prefix(p)
            p_clean = re.sub(
                r"(?<!\.)\.(?=\s+[a-zàáảãạăằắẳẵặâầấẩẫậđèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵ])",
                ",",
                p_clean,
            )
            p_low = p_clean.lower()
            if len(p_clean) < 40:
                continue
            if len(p_clean) < 120 and _PIPE_BYLINE_PARA_RE.search(p_clean):
                continue
            if any(p_low.startswith(prefix) for prefix in _BOILERPLATE_PREFIXES):
                continue
            if not has_vietnamese_text(p_clean, min_markers=2):
                continue
            clean_paras.append(p_clean)

        good_paras: list[str] = []
        total_len = 0
        for p in clean_paras:
            good_paras.append(p)
            total_len += len(p)
            if len(good_paras) >= max_paragraphs or total_len >= max_chars:
                break

        # For how-to/tips (huong_a), also append an actionable/solution paragraph from later in the article if missed
        if prefer_actionable and len(clean_paras) > len(good_paras):
            tail_candidates = [
                p for p in clean_paras[len(good_paras) :] if _ACTIONABLE_HINT_RE.search(p)
            ]
            chosen_tail = tail_candidates[-1] if tail_candidates else clean_paras[-1]
            if chosen_tail not in good_paras:
                good_paras.append(chosen_tail)

        # Put verified og:image/twitter:image cover first so UI icons can never crowd it out, then in-article images
        imgs: list[str] = []
        seen_keys: set[str] = set()
        for img_url in [*([parser.og_image] if parser.og_image else []), *parser.article_images]:
            key = _image_dedup_key(img_url)
            if key not in seen_keys:
                seen_keys.add(key)
                imgs.append(img_url)
            if len(imgs) >= max_images:
                break

        excerpt = " ".join(good_paras).strip()
        if len(excerpt) >= len(fallback_summary):
            return excerpt, imgs
        if len(parser.meta_desc) > len(fallback_summary):
            return parser.meta_desc, imgs
        return fallback_summary, imgs
    except Exception as exc:
        logger.warning(f"[!] Không lấy được thân bài '{url}' ({exc}), dùng summary RSS.")
        return fallback_summary, []


def enrich_selected_items(items: list[dict], timeout: int = 10) -> list[dict]:
    """Enrich ONLY selected items with 2-3 leading <p> paragraphs and up to 5 article images."""
    for item in items:
        excerpt, article_imgs = fetch_article_excerpt(
            item.get("url", ""),
            item.get("summary", ""),
            timeout=timeout,
            prefer_actionable=(item.get("track") == "huong_a"),
        )
        item["body_excerpt"] = excerpt
        merged: list[str] = []
        seen_keys: set[str] = set()
        for img_url in [*article_imgs, *item.get("images", [])]:
            if not _is_candidate_article_img(img_url):
                continue
            key = _image_dedup_key(img_url)
            if key not in seen_keys:
                seen_keys.add(key)
                merged.append(img_url)
            if len(merged) >= 10:
                break
        item["images"] = merged
    return items


def _allocate_counts(video_count: int, mix_ratio: dict) -> dict[str, int]:
    """Allocate target item counts across huong_a and huong_b according to mix_ratio."""
    w_a = max(0, int(mix_ratio.get("huong_a", 1)))
    w_b = max(0, int(mix_ratio.get("huong_b", 1)))
    total_w = w_a + w_b
    if total_w == 0:
        return {"huong_a": video_count, "huong_b": 0}
    target_a = round(video_count * (w_a / total_w))
    target_a = min(video_count, max(0, target_a))
    target_b = video_count - target_a
    return {"huong_a": target_a, "huong_b": target_b}


def _collect_track_pool(
    sources: list[dict],
    track: str,
    conn: sqlite3.Connection,
    blacklist_patterns: list[tuple[str, re.Pattern]],
    seen_ids: set[str],
    seen_titles: set[str],
    timeout: int,
    max_retries: int,
    pending_timeout_hours: float,
    min_title_length: int,
    min_rss_summary_length: int,
    min_trends_summary_length: int,
) -> list[dict]:
    """Fetch candidates across sources in round-robin order while filtering noise, blacklist, and duplicates."""
    per_source_lists: list[list[dict]] = []
    for src in sources:
        try:
            items = fetch_source_items(
                src, track=track, timeout=timeout, min_title_length=min_title_length
            )
            per_source_lists.append(items)
        except Exception as exc:
            logger.warning(f"[!] Lỗi lấy RSS '{src['name']}': {exc}")

    candidates: list[dict] = []
    max_len = max((len(lst) for lst in per_source_lists), default=0)
    for idx in range(max_len):
        for lst in per_source_lists:
            if idx >= len(lst):
                continue
            item = lst[idx]
            item_id = item["item_id"]
            title_key = normalize_title_key(item["title"])

            if item_id in seen_ids or title_key in seen_titles:
                continue

            min_sum_len = (
                min_trends_summary_length
                if item["source_type"] == "google_trends"
                else min_rss_summary_length
            )
            if len(item["summary"]) < min_sum_len:
                logger.info(
                    f"[SKIP-SHORT] Bỏ qua '{item['title'][:50]}' (summary={len(item['summary'])} < {min_sum_len} ký tự)"
                )
                continue

            if not has_vietnamese_text(item["summary"], min_markers=3):
                logger.info(
                    f"[SKIP-NON-VI] Bỏ qua '{item['title'][:50]}' (summary thiếu nội dung tiếng Việt)"
                )
                continue

            matched = find_blacklist_match(f"{item['title']} {item['summary']}", blacklist_patterns)
            if matched:
                logger.info(
                    f"[BLACKLIST] Bỏ qua '{item['title'][:55]}...' (khớp từ khóa: '{matched}')"
                )
                continue

            if not is_item_available(
                conn,
                item_id,
                max_retries=max_retries,
                pending_timeout_hours=pending_timeout_hours,
            ):
                continue

            seen_ids.add(item_id)
            seen_titles.add(title_key)
            candidates.append(item)
    return candidates


def _select_and_enrich(
    pool: list[dict],
    target_count: int,
    enrich_excerpt: bool,
    article_timeout: int,
    min_excerpt_length: int,
) -> list[dict]:
    """Pick up to target_count items from pool, enriching with <p> excerpts and dropping thin articles."""
    chosen: list[dict] = []
    for item in pool:
        if len(chosen) >= target_count:
            break
        if enrich_excerpt:
            excerpt, article_imgs = fetch_article_excerpt(
                item.get("url", ""),
                item.get("summary", ""),
                timeout=article_timeout,
                prefer_actionable=(item.get("track") == "huong_a"),
            )
            item["body_excerpt"] = excerpt
            merged: list[str] = []
            seen_keys: set[str] = set()
            for img_url in [*article_imgs, *item.get("images", [])]:
                if not _is_candidate_article_img(img_url):
                    continue
                key = _image_dedup_key(img_url)
                if key not in seen_keys:
                    seen_keys.add(key)
                    merged.append(img_url)
                if len(merged) >= 10:
                    break
            item["images"] = merged
        if len(item.get("body_excerpt", "")) < min_excerpt_length:
            logger.info(
                f"[SKIP-THIN] Bỏ qua '{item['title'][:50]}' (excerpt={len(item.get('body_excerpt', ''))} < {min_excerpt_length} ký tự)"
            )
            continue
        chosen.append(item)
    return chosen


def collect_batch(
    config: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    blacklist_path: Path = DEFAULT_BLACKLIST_PATH,
    enrich_excerpt: bool = True,
) -> list[dict]:
    """Collect a deduplicated, blacklist-filtered batch for huong_a and huong_b without marking done."""
    cfg = config or load_config()
    collector_cfg = cfg.get("collector", {})
    timeout = int(collector_cfg.get("request_timeout", 15))
    article_timeout = int(collector_cfg.get("article_timeout", 10))
    max_retries = int(collector_cfg.get("max_retries_failed", 2))
    pending_timeout_hours = float(collector_cfg.get("pending_timeout_hours", 2.0))
    min_title_length = int(collector_cfg.get("min_title_length", 12))
    min_rss_summary_length = int(collector_cfg.get("min_rss_summary_length", 35))
    min_trends_summary_length = int(collector_cfg.get("min_trends_summary_length", 100))
    min_excerpt_length = int(collector_cfg.get("min_excerpt_length", 100))
    video_count = int(cfg.get("video_count", 3))
    mix_ratio = cfg.get("mix_ratio", {"huong_a": 1, "huong_b": 2})

    blacklist_patterns = load_blacklist(blacklist_path)
    rss_sources = cfg.get("rss_sources", {})

    seen_ids: set[str] = set()
    seen_titles: set[str] = set()

    conn = init_db(db_path)
    try:
        pool_a = _collect_track_pool(
            rss_sources.get("huong_a", []),
            "huong_a",
            conn,
            blacklist_patterns,
            seen_ids,
            seen_titles,
            timeout,
            max_retries,
            pending_timeout_hours,
            min_title_length,
            min_rss_summary_length,
            min_trends_summary_length,
        )
        pool_b = _collect_track_pool(
            rss_sources.get("huong_b", []),
            "huong_b",
            conn,
            blacklist_patterns,
            seen_ids,
            seen_titles,
            timeout,
            max_retries,
            pending_timeout_hours,
            min_title_length,
            min_rss_summary_length,
            min_trends_summary_length,
        )
    finally:
        conn.close()

    targets = _allocate_counts(video_count, mix_ratio)
    selected_a = _select_and_enrich(
        pool_a, targets["huong_a"], enrich_excerpt, article_timeout, min_excerpt_length
    )
    selected_b = _select_and_enrich(
        pool_b, targets["huong_b"], enrich_excerpt, article_timeout, min_excerpt_length
    )
    selected = selected_a + selected_b

    if len(selected) < video_count:
        picked_ids = {i["item_id"] for i in selected}
        leftover_pool = [i for i in (pool_a + pool_b) if i["item_id"] not in picked_ids]
        selected.extend(
            _select_and_enrich(
                leftover_pool,
                video_count - len(selected),
                enrich_excerpt,
                article_timeout,
                min_excerpt_length,
            )
        )

    return selected


def main() -> None:
    cfg = load_config()
    logger.info("[*] Đang chạy Module 1 (Collector v2 + Body Excerpt + SQLite Timeout)...")
    items = collect_batch(cfg)
    if not items:
        logger.warning("[!] Không có bài mới hợp lệ.")
        return

    logger.info(f"[+] Đã chọn {len(items)} bài hợp lệ (chưa ghi 'done' vào history.db):")
    for idx, item in enumerate(items, start=1):
        logger.info(
            f"  {idx}. [{item['track']}] ({item['source']}) ID={item['item_id']} | "
            f"{item['title']} | images={len(item['images'])} | excerpt_len={len(item['body_excerpt'])}"
        )
        logger.info(f"     Excerpt: {item['body_excerpt'][:160]}...")


if __name__ == "__main__":
    main()

"""Module 1: Collect Vietnamese RSS / Google Trends items, filter blacklist/noise, enrich excerpts, and manage SQLite history."""

from __future__ import annotations

import csv
import hashlib
import html
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests

from modules import BASE_DIR, get_logger, load_config

DEFAULT_DB_PATH = BASE_DIR / "data" / "history.db"
DEFAULT_BLACKLIST_PATH = BASE_DIR / "config" / "blacklist.txt"
REVIEW_CSV_PATH = BASE_DIR / "data" / "duyet_tin.csv"
TRENDS_TODAY_CSV_PATH = BASE_DIR / "data" / "trends_today.csv"
SCAN_CACHE_PATH = BASE_DIR / "data" / "scan_cache.json"
CSV_COLUMNS = ("Chon", "Ma_bai", "Huong", "Nguon", "Thoi_gian", "So_anh", "Tieu_de", "Tom_tat", "Link")
VN_TZ = timezone(timedelta(hours=7))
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
    "chọn vnexpress",
    "bước 1: bấm vào nút",
    "khi ô vuông chuyển thành",
    "khi nhìn thấy dấu tích xanh",
    "thêm vnexpress trên google",
    "©",
)
_SKIP_CLASS_TOKENS = (
    "location-stamp",
    "title-popup",
    "gabox",
    "note-text",
    "box-comment",
    "box_comment",
    "box-related",
    "related-news",
    "more-news",
    "box-tin",
    "recommend",
    "pin-comment",
    "list-news",
    "item-news",
    "article-related",
    "box-tin-lien-quan",
    "zone-related",
    "sponsor",
)
_SKIP_ADS_CLASS_RE = re.compile(r"(?:^|[\s_-])ads(?:$|[\s_-])", re.IGNORECASE)
_SKIP_SIDEBAR_RE = re.compile(
    r"(?:^|\s)(?:sidebar(?!-1(?:\s|$))[^\s]*|[^\s]*-sidebar)(?:\s|$)",
    re.IGNORECASE,
)
_ARTICLE_BODY_CLASS_TOKENS = (
    "fck_detail",
    "singular-content",
    "detail-content",
    "detail__content",
    "knc-content",
    "content-detail",
    "maincontent",
    "cms-body",
)
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


def _has_skip_class(class_l: str) -> bool:
    if not class_l:
        return False
    return (
        any(tok in class_l for tok in _SKIP_CLASS_TOKENS)
        or bool(_SKIP_ADS_CLASS_RE.search(class_l))
        or bool(_SKIP_SIDEBAR_RE.search(class_l))
    )
_SAPO_P_H2_CLASS_RE = re.compile(
    r"(?:^|\s)(?:description|sapo|singular-sapo|content-detail-sapo|detail-sapo|article-sapo|article__sapo|cms-desc|sapo-detail|k14h-content-sapo|sapo_detail)(?:\s|$)",
    re.IGNORECASE,
)
_SAPO_BOX_CLASS_RE = re.compile(
    r"(?:^|\s)(?:sapo|singular-sapo|content-detail-sapo|detail-sapo|article-sapo|article__sapo|cms-desc|sapo-detail|k14h-content-sapo|sapo_detail)(?:\s|$)",
    re.IGNORECASE,
)
_BRAND_SUFFIX_RE = re.compile(
    r"\s*[-–|]\s*(?:VnExpress|Dân\s*Trí|VietNamNet|Tuổi\s*Trẻ(?:\s*Online)?|Thanh\s*Niên|Kenh14|CafeF|Lao\s*Động|Báo\s+[^\n]{2,30})\s*$",
    re.IGNORECASE,
)

logger = get_logger("collector")


_BAD_IMG_URL_PARTS = (
    "data:image/",
    ".svg",
    ".gif",
    "logo",
    "icon",
    "avatar",
    "ava_",
    "banner",
    "ggnews",
    "placeholder",
    "base64",
    "nguonuutien",
    "restruct/i/",
    "static.mediacdn.vn/thanhnien.vn/",
    "static.thanhnien.com.vn/thanhnien.vn/image/",
)
_SMALL_ZOOM_RE = re.compile(r"/zoom/(\d+)_(\d+)/", re.IGNORECASE)
_SMALL_THUMB_W_RE = re.compile(r"/(?:thumb_w|resize_w)/(\d+)/", re.IGNORECASE)
_THUMB_STRIP_RE = re.compile(r"/(?:thumb_w|resize_w)/\d+/", re.IGNORECASE)
_SIGNED_URL_RE = re.compile(r"[?&]s=", re.IGNORECASE)
_QUERY_W_RE = re.compile(r"[?&]w=(\d+)", re.IGNORECASE)
_UNSIGNED_THUMB_CDNS = ("dantricdn.com", "kenh14cdn.com", "cafefcdn.com")


def _extract_url_width_hint(url: str) -> int | None:
    if not url:
        return None
    for rx in (_SMALL_ZOOM_RE, _SMALL_THUMB_W_RE, _QUERY_W_RE):
        m = rx.search(url)
        if m:
            try:
                val = int(m.group(1))
                if val > 0:
                    return val
            except ValueError:
                continue
    return None


def _image_dedup_key(url: str) -> str:
    """Normalize image URL path without query string or thumb_w/resize_w prefix so variants deduplicate."""
    parsed = urlparse((url or "").strip())
    norm_path = re.sub(r"/{2,}", "/", _THUMB_STRIP_RE.sub("/", parsed.path))
    return f"{parsed.netloc.lower()}{norm_path}"


def _upgrade_cdn_image_url(url: str, verify: bool = False, timeout: int = 5) -> str:
    """Upgrade unsigned Vietnamese news CDN thumbnail URLs without touching signed URLs (avoiding HTTP 401)."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return raw
    # Never mutate signed URLs (e.g. vnecdn.net with ?s= / &s=) or CDN returns HTTP 401
    if _SIGNED_URL_RE.search(raw):
        return raw

    parsed = urlparse(raw)
    host = parsed.netloc.lower()
    if not any(host == d or host.endswith(f".{d}") for d in _UNSIGNED_THUMB_CDNS):
        return raw

    new_path = re.sub(r"/{2,}", "/", _THUMB_STRIP_RE.sub("/", parsed.path))
    if new_path == parsed.path:
        return raw

    upgraded = urlunparse(
        (parsed.scheme, parsed.netloc, new_path, parsed.params, parsed.query, parsed.fragment)
    )
    if verify and upgraded != raw:
        try:
            resp = requests.head(upgraded, headers=HEADERS, timeout=timeout, allow_redirects=True)
            if resp.status_code == 405:
                resp.close()
                resp = requests.get(upgraded, headers=HEADERS, timeout=timeout, stream=True)
            status = resp.status_code
            resp.close()
            if status != 200:
                return raw
        except Exception:
            return raw
    return upgraded


def _is_candidate_article_img(url: str) -> bool:
    if not url or not url.startswith("http"):
        return False
    low = url.lower()
    if any(bad in low for bad in _BAD_IMG_URL_PARTS):
        return False
    # Reject small CDN zoom/thumb thumbnails while allowing upgradeable /thumb_w/680/ and /zoom/1200_630/
    m = _SMALL_ZOOM_RE.search(low)
    if m and int(m.group(1)) < 600:
        return False
    m_thumb = _SMALL_THUMB_W_RE.search(low)
    if m_thumb and int(m_thumb.group(1)) < 300:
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
        score = float(_extract_url_width_hint(url) or 1)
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
    """Lightweight HTML parser to extract Sapo, body paragraphs, og:image, and body-locked images with captions."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._skip_tag_stack: list[str] = []
        self._body_depth: int = 0
        self.found_article_body: bool = False
        self._figcaption_depth = 0
        self._figcaption_buf: list[str] = []
        self._figure_depth = 0
        self._figure_entries: list[dict[str, Any]] = []
        self._figure_pending_caption: str = ""
        self._picture_depth = 0
        self._picture_entry: dict[str, Any] | None = None
        self._sapo_tag_stack: list[str] = []
        self._sapo_buf: list[str] = []
        self._in_p = False
        self._in_h1 = False
        self._buf: list[str] = []
        self._h1_buf: list[str] = []
        self.sapo: str = ""
        self.paragraphs: list[str] = []
        self.og_image: str | None = None
        self.og_title: str = ""
        self.h1_title: str = ""
        self.meta_desc: str = ""
        self.body_image_meta: list[dict[str, Any]] = []
        self.page_image_meta: list[dict[str, Any]] = []
        self.article_images: list[str] = []

    @property
    def in_article_body(self) -> bool:
        return self._body_depth > 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        class_l = attr_map.get("class", "").lower()

        if self._skip_tag_stack:
            if tag_l == self._skip_tag_stack[-1] and tag_l not in _VOID_TAGS:
                self._skip_tag_stack.append(tag_l)
            return

        if self._figcaption_depth > 0:
            if tag_l in ("script", "style"):
                self._skip_depth += 1
                self._skip_tag_stack.append(tag_l)
                return
            if self._body_depth > 0 and tag_l not in _VOID_TAGS:
                self._body_depth += 1
            if tag_l == "figcaption":
                self._figcaption_depth += 1
            elif tag_l == "br":
                self._figcaption_buf.append(" ")
            return

        if (
            tag_l in ("script", "style", "nav", "footer", "header", "aside")
            or _has_skip_class(class_l)
            or (
                tag_l == "p"
                and any(tok in class_l for tok in ("image", "caption", "author", "credit"))
            )
        ):
            if tag_l not in _VOID_TAGS:
                self._skip_depth += 1
                self._skip_tag_stack.append(tag_l)
            return

        if self._body_depth > 0:
            if tag_l not in _VOID_TAGS:
                self._body_depth += 1
        elif tag_l == "article" or any(tok in class_l for tok in _ARTICLE_BODY_CLASS_TOKENS):
            if tag_l not in _VOID_TAGS:
                self.found_article_body = True
                self._body_depth = 1

        if tag_l == "figure":
            self._figure_depth += 1
            if self._figure_depth == 1:
                self._figure_entries = []
                self._figure_pending_caption = ""
            return
        if tag_l == "figcaption":
            self._figcaption_depth = 1
            self._figcaption_buf = []
            return
        if tag_l == "picture":
            self._picture_depth += 1
            if self._picture_depth == 1:
                self._picture_entry = None
            return

        if tag_l == "meta":
            meta_key = (attr_map.get("property") or attr_map.get("name") or "").lower()
            if meta_key in ("og:image", "twitter:image"):
                og = attr_map.get("content", "")
                if _is_candidate_article_img(og) and not self.og_image:
                    self.og_image = og
            elif meta_key in ("og:title", "twitter:title"):
                t_val = clean_html(attr_map.get("content", ""))
                if t_val and not self.og_title:
                    self.og_title = t_val
            elif meta_key in ("description", "og:description"):
                desc = _BRAND_SUFFIX_RE.sub("", clean_html(attr_map.get("content", ""))).strip()
                if len(desc) > len(self.meta_desc) and has_vietnamese_text(desc, min_markers=2):
                    self.meta_desc = desc
        elif tag_l == "h1" and not self.h1_title:
            self._in_h1 = True
            self._h1_buf = []
        elif tag_l in ("img", "source"):
            alt_txt = re.sub(r"\s+", " ", html.unescape(attr_map.get("alt", ""))).strip()
            raw_w_attr = attr_map.get("width", "")
            attr_w_hint = int(raw_w_attr) if raw_w_attr.isdigit() else None

            picked = ""
            for key in ("data-srcset", "srcset"):
                if attr_map.get(key):
                    picked = _pick_largest_from_srcset(attr_map[key])
                    if picked:
                        break
            if not picked:
                for key in ("data-src", "data-original", "data-lazy-src", "src"):
                    cand = html.unescape(attr_map.get(key, ""))
                    if _is_candidate_article_img(cand):
                        picked = cand
                        break

            width_hint = attr_w_hint or (_extract_url_width_hint(picked) if picked else None)
            if self._picture_depth > 0 and self._picture_entry is not None:
                if alt_txt and not self._picture_entry["caption"]:
                    self._picture_entry["caption"] = alt_txt
                prev_w = self._picture_entry.get("width_hint") or 0
                if picked and (width_hint or 0) > prev_w:
                    self._picture_entry["url"] = picked
                    self._picture_entry["width_hint"] = width_hint
                return
            if picked:
                entry: dict[str, Any] = {
                    "url": picked,
                    "caption": self._figure_pending_caption or alt_txt,
                    "width_hint": width_hint,
                }
                self.page_image_meta.append(entry)
                self.article_images.append(picked)
                if self.in_article_body:
                    self.body_image_meta.append(entry)
                if self._figure_depth > 0:
                    self._figure_entries.append(entry)
                if self._picture_depth > 0 and self._picture_entry is None:
                    self._picture_entry = entry
        elif self._sapo_tag_stack:
            if tag_l == self._sapo_tag_stack[-1]:
                self._sapo_tag_stack.append(tag_l)
            elif tag_l == "br":
                self._sapo_buf.append(" ")
        elif (
            not self.sapo
            and (
                (tag_l in ("p", "h2") and _SAPO_P_H2_CLASS_RE.search(class_l))
                or (tag_l in ("div", "span") and _SAPO_BOX_CLASS_RE.search(class_l))
            )
        ):
            self._sapo_tag_stack = [tag_l]
            self._sapo_buf = []
        elif tag_l == "p":
            self._in_p = True
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._skip_tag_stack:
            if self._skip_tag_stack[-1] == tag_l:
                self._skip_tag_stack.pop()
                if self._skip_depth > 0:
                    self._skip_depth -= 1
            return
        if self._body_depth > 0 and tag_l not in _VOID_TAGS:
            self._body_depth -= 1
        if self._figcaption_depth > 0:
            if tag_l == "figcaption":
                self._figcaption_depth -= 1
                if self._figcaption_depth == 0:
                    cap = re.sub(r"\s+", " ", html.unescape("".join(self._figcaption_buf))).strip()
                    self._figcaption_buf = []
                    if cap:
                        if self._figure_depth > 0:
                            if self._figure_entries:
                                for entry in self._figure_entries:
                                    entry["caption"] = cap
                            else:
                                self._figure_pending_caption = cap
                        elif self.in_article_body and self.body_image_meta:
                            self.body_image_meta[-1]["caption"] = cap
                        elif self.page_image_meta:
                            self.page_image_meta[-1]["caption"] = cap
            return
        if tag_l == "figure" and self._figure_depth > 0:
            self._figure_depth -= 1
            if self._figure_depth == 0:
                self._figure_entries = []
                self._figure_pending_caption = ""
            return
        if tag_l == "picture" and self._picture_depth > 0:
            self._picture_depth -= 1
            if self._picture_depth == 0:
                self._picture_entry = None
            return
        if self._sapo_tag_stack and self._sapo_tag_stack[-1] == tag_l:
            self._sapo_tag_stack.pop()
            if not self._sapo_tag_stack:
                sapo_txt = re.sub(r"\s+", " ", html.unescape("".join(self._sapo_buf))).strip()
                if len(sapo_txt) >= 20 and has_vietnamese_text(sapo_txt, min_markers=2) and not self.sapo:
                    self.sapo = sapo_txt
                self._sapo_buf = []
            return
        if tag_l == "h1" and self._in_h1:
            self._in_h1 = False
            h1_txt = re.sub(r"\s+", " ", html.unescape("".join(self._h1_buf))).strip()
            if h1_txt and not self.h1_title:
                self.h1_title = clean_html(h1_txt)
            self._h1_buf = []
            return
        if tag_l == "p" and self._in_p:
            self._in_p = False
            text = re.sub(r"\s+", " ", html.unescape("".join(self._buf))).strip()
            if text:
                self.paragraphs.append(text)
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._skip_tag_stack:
            return
        if self._figcaption_depth > 0:
            self._figcaption_buf.append(data)
            return
        if self._sapo_tag_stack:
            self._sapo_buf.append(data)
        elif self._in_p:
            self._buf.append(data)
        elif self._in_h1:
            self._h1_buf.append(data)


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


def parse_pub_date(raw_val: str) -> datetime | None:
    """Parse RSS RFC-2822 / ISO-8601 pubDate (handling 2-digit years and timezone offsets) into UTC datetime."""
    text = (raw_val or "").strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=VN_TZ)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=VN_TZ)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _extract_item_pub_date(el: ET.Element) -> datetime | None:
    for tag in ("pubDate", "published", "updated", "{http://purl.org/dc/elements/1.1/}date"):
        raw = el.findtext(tag)
        if raw:
            parsed = parse_pub_date(raw)
            if parsed is not None:
                return parsed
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
    max_age_hours: float | None = 10.0,
    require_today_vn: bool = True,
) -> list[dict]:
    """Fetch, validate <pubDate> (today UTC+7 & <= max_age_hours), and sort newest-first items from RSS / Google Trends feeds."""
    name = source_cfg["name"]
    url = source_cfg["url"]
    source_type = source_cfg.get("type", "rss")

    resp = requests.get(url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)

    now_utc = _utc_now()
    today_vn = now_utc.astimezone(VN_TZ).date()
    parsed: list[dict] = []
    for el in root.findall(".//item"):
        pub_dt = _extract_item_pub_date(el)
        if pub_dt is None:
            continue
        if require_today_vn and pub_dt.astimezone(VN_TZ).date() != today_vn:
            continue
        if max_age_hours is not None and max_age_hours > 0:
            age_hours = (now_utc - pub_dt).total_seconds() / 3600.0
            if age_hours > max_age_hours or age_hours < -2.0:
                continue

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

        published_ts = pub_dt.timestamp() if pub_dt else 0.0
        published_str = pub_dt.astimezone(VN_TZ).strftime("%Y-%m-%d %H:%M") if pub_dt else ""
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
                "published_ts": published_ts,
                "published_str": published_str,
            }
        )

    parsed.sort(key=lambda x: x["published_ts"], reverse=True)
    return parsed


_ACTIONABLE_HINT_RE = re.compile(
    r"\b(?:cách|bước|nên|tắt|bật|khắc phục|xử lý|giải pháp|mẹo|lưu ý|hướng dẫn|thay vì|tránh)\b",
    re.IGNORECASE,
)


def _clean_article_paragraph(raw_para: str) -> str:
    p_clean = strip_dateline_prefix(raw_para)
    return re.sub(
        r"(?<!\.)\.(?=\s+[a-zàáảãạăằắẳẵặâầấẩẫậđèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵ])",
        ",",
        p_clean,
    ).strip()


def _is_duplicate_text(text_a: str, text_b: str) -> bool:
    if not text_a or not text_b:
        return False
    na = re.sub(r"\W+", "", text_a.lower())
    nb = re.sub(r"\W+", "", text_b.lower())
    if not na or not nb:
        return False
    if na == nb or (len(na) >= 30 and na in nb) or (len(nb) >= 30 and nb in na):
        return True
    wa = set(re.findall(r"\w+", text_a.lower()))
    wb = set(re.findall(r"\w+", text_b.lower()))
    if not wa or not wb:
        return False
    return (len(wa & wb) / min(len(wa), len(wb))) >= 0.78


def fetch_article_details(
    url: str,
    fallback_summary: str = "",
    timeout: int = 10,
    max_paragraphs: int = 12,
    max_chars: int = 3000,
    max_images: int = 10,
    prefer_actionable: bool = False,
) -> dict[str, Any]:
    """Fetch article title, Sapo, body paragraphs, full text, meta description, and up to max_images."""
    clean_fallback = _BRAND_SUFFIX_RE.sub("", clean_html(fallback_summary or "")).strip()
    if not url or not url.startswith("http") or "trends.google.com" in url:
        return {
            "title": "",
            "sapo": clean_fallback,
            "summary": clean_fallback,
            "excerpt": clean_fallback,
            "full_text": clean_fallback,
            "paragraphs": [clean_fallback] if clean_fallback else [],
            "images": [],
            "image_meta": [],
        }

    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or "utf-8"

        parser = _ArticleParser()
        parser.feed(resp.text)
        parser.close()

        meta_clean = _BRAND_SUFFIX_RE.sub("", parser.meta_desc or "").strip()
        sapo_clean = _clean_article_paragraph(parser.sapo or meta_clean or "")
        if sapo_clean and not has_vietnamese_text(sapo_clean, min_markers=2):
            sapo_clean = ""

        clean_paras: list[str] = []
        for p in parser.paragraphs:
            p_clean = _clean_article_paragraph(p)
            p_low = p_clean.lower()
            has_metric = bool(re.search(r"\d", p_clean)) and bool(
                re.search(r"\b(?:đồng|triệu|tỷ|lít|kg|ron|e5|diesel)\b|%", p_low)
            )
            if len(p_clean) < (24 if has_metric else 35):
                continue
            if len(p_clean) < 120 and _PIPE_BYLINE_PARA_RE.search(p_clean):
                continue
            if any(p_low.startswith(prefix) for prefix in _BOILERPLATE_PREFIXES):
                continue
            if not has_vietnamese_text(p_clean, min_markers=2):
                continue
            if sapo_clean and _is_duplicate_text(p_clean, sapo_clean):
                continue
            clean_paras.append(p_clean)

        ordered_paras: list[str] = []
        if sapo_clean:
            ordered_paras.append(sapo_clean)
        elif meta_clean and has_vietnamese_text(meta_clean, min_markers=2):
            sapo_clean = _clean_article_paragraph(meta_clean)
            ordered_paras.append(sapo_clean)
        for p in clean_paras:
            if not any(_is_duplicate_text(p, prev) for prev in ordered_paras):
                ordered_paras.append(p)

        good_paras: list[str] = []
        total_len = 0
        for p in ordered_paras:
            good_paras.append(p)
            total_len += len(p)
            if len(good_paras) >= max_paragraphs or total_len >= max_chars:
                break

        if prefer_actionable and len(ordered_paras) > len(good_paras):
            tail_candidates = [
                p for p in ordered_paras[len(good_paras) :] if _ACTIONABLE_HINT_RE.search(p)
            ]
            chosen_tail = tail_candidates[-1] if tail_candidates else ordered_paras[-1]
            if chosen_tail not in good_paras:
                good_paras.append(chosen_tail)

        imgs: list[str] = []
        image_meta: list[dict[str, str]] = []
        meta_by_key: dict[str, dict[str, str]] = {}
        seen_keys: set[str] = set()

        def _append_meta(entries: list[dict[str, Any]], min_hint_width: int = 0) -> None:
            for entry in entries:
                img_url = (entry.get("url") or "").strip()
                cap = (entry.get("caption") or "").strip()
                if not img_url:
                    continue
                if min_hint_width > 0:
                    w_hint = entry.get("width_hint") or _extract_url_width_hint(img_url)
                    if w_hint is not None and w_hint < min_hint_width:
                        continue
                key = _image_dedup_key(img_url)
                if key in seen_keys:
                    if cap and not meta_by_key[key]["caption"]:
                        meta_by_key[key]["caption"] = cap
                    continue
                if len(imgs) >= max_images:
                    break
                seen_keys.add(key)
                rec = {"url": img_url, "caption": cap}
                meta_by_key[key] = rec
                imgs.append(img_url)
                image_meta.append(rec)

        if parser.found_article_body:
            _append_meta(parser.body_image_meta)
        # Auto-expand to filtered page images (>= 400px) when article body is absent or yielded < 2 images
        if (not parser.found_article_body or len(imgs) < 2) and len(imgs) < max_images:
            _append_meta(parser.page_image_meta, min_hint_width=400)

        # Push og:image to the end as fallback only when body has fewer than 3 images
        if len(imgs) < 3 and len(imgs) < max_images and parser.og_image:
            og_key = _image_dedup_key(parser.og_image)
            if og_key not in seen_keys:
                seen_keys.add(og_key)
                og_rec = {"url": parser.og_image, "caption": (parser.h1_title or parser.og_title or "").strip()}
                imgs.append(parser.og_image)
                image_meta.append(og_rec)

        excerpt = " ".join(good_paras).strip()
        chosen_excerpt = (
            excerpt
            if len(excerpt) >= len(clean_fallback)
            else (meta_clean if len(meta_clean) > len(clean_fallback) else clean_fallback)
        )
        full_text = "\n\n".join(ordered_paras[:35]).strip() or chosen_excerpt
        resolved_sapo = sapo_clean or meta_clean or (ordered_paras[0] if ordered_paras else clean_fallback)
        return {
            "title": parser.h1_title or parser.og_title,
            "sapo": resolved_sapo,
            "summary": resolved_sapo or clean_fallback or chosen_excerpt[:240],
            "excerpt": chosen_excerpt,
            "full_text": full_text,
            "paragraphs": ordered_paras[:35],
            "images": imgs,
            "image_meta": image_meta,
        }
    except Exception as exc:
        logger.warning(f"[!] Không lấy được thân bài '{url}' ({exc}), dùng summary RSS.")
        return {
            "title": "",
            "sapo": clean_fallback,
            "summary": clean_fallback,
            "excerpt": clean_fallback,
            "full_text": clean_fallback,
            "paragraphs": [clean_fallback] if clean_fallback else [],
            "images": [],
            "image_meta": [],
        }


def fetch_article_excerpt(
    url: str,
    fallback_summary: str,
    timeout: int = 10,
    max_paragraphs: int = 12,
    max_chars: int = 3000,
    max_images: int = 10,
    prefer_actionable: bool = False,
) -> tuple[str, list[str]]:
    """Fetch Sapo + leading <p> paragraphs (plus actionable/tail paragraph for huong_a) and up to max_images."""
    details = fetch_article_details(
        url,
        fallback_summary=fallback_summary,
        timeout=timeout,
        max_paragraphs=max_paragraphs,
        max_chars=max_chars,
        max_images=max_images,
        prefer_actionable=prefer_actionable,
    )
    return details["excerpt"], details["images"]


def build_item_from_url(
    url: str,
    trend_keyword: str = "",
    title: str = "",
    monetization_goal: str = "",
    product_hint: str = "",
    summary: str = "",
    timeout: int = 10,
) -> dict[str, Any]:
    """Build an enriched collector item directly from any article URL for realtime 1-click or Draft rendering."""
    clean_url = (url or "").strip()
    if not clean_url.startswith("http"):
        raise ValueError(f"Link bài báo không hợp lệ: {url}")

    track = "huong_a" if "affiliate" in (monetization_goal or "").lower() else "huong_b"
    details = fetch_article_details(
        clean_url,
        fallback_summary=summary or title,
        timeout=timeout,
        prefer_actionable=(track == "huong_a"),
    )
    resolved_title = (title or "").strip() or details["title"] or (trend_keyword or "").strip().lstrip("#") or "Tin mới hôm nay"
    resolved_sapo = (details.get("sapo") or "").strip() or (summary or "").strip()
    resolved_excerpt = details["excerpt"] or summary or resolved_title
    resolved_full_text = details.get("full_text") or resolved_excerpt
    resolved_summary = resolved_sapo or (summary or "").strip() or details["summary"] or resolved_excerpt[:240]

    raw_meta = details.get("image_meta") or [{"url": u, "caption": ""} for u in details["images"]]
    candidate_imgs: list[str] = []
    candidate_meta: list[dict[str, str]] = []
    meta_by_key: dict[str, dict[str, str]] = {}
    seen_keys: set[str] = set()
    for entry in raw_meta:
        img_url = (entry.get("url") or "").strip()
        cap = (entry.get("caption") or "").strip()
        if not _is_candidate_article_img(img_url):
            continue
        k = _image_dedup_key(img_url)
        if k in seen_keys:
            if cap and not meta_by_key[k]["caption"]:
                meta_by_key[k]["caption"] = cap
            continue
        seen_keys.add(k)
        rec = {"url": img_url, "caption": cap}
        meta_by_key[k] = rec
        candidate_imgs.append(img_url)
        candidate_meta.append(rec)

    domain = urlparse(clean_url).netloc.lower() or "manual_url"
    return {
        "item_id": make_item_id("url", clean_url, resolved_title),
        "track": track,
        "source": domain,
        "source_type": "google_trends" if trend_keyword else "rss",
        "title": resolved_title,
        "sapo": resolved_sapo,
        "summary": resolved_summary,
        "body_excerpt": resolved_excerpt,
        "full_text": resolved_full_text,
        "paragraphs": details.get("paragraphs") or [],
        "url": clean_url,
        "images": candidate_imgs,
        "image_meta": candidate_meta,
        "published_str": datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M"),
        "trend_keyword": (trend_keyword or "").strip(),
        "monetization_goal": (monetization_goal or "").strip(),
        "product_hint": (product_hint or "").strip(),
    }


def _enrich_one_item(item: dict, timeout: int = 10) -> dict:
    """Fetch Sapo, full body excerpt, and deduplicate valid image URLs/captions for one item."""
    details = fetch_article_details(
        item.get("url", ""),
        fallback_summary=item.get("summary", ""),
        timeout=timeout,
        prefer_actionable=(item.get("track") == "huong_a"),
    )
    item["body_excerpt"] = details["excerpt"]
    if details.get("sapo"):
        item["sapo"] = details["sapo"]
    if details.get("full_text"):
        item["full_text"] = details["full_text"]
    detail_meta = details.get("image_meta") or [{"url": u, "caption": ""} for u in details.get("images", [])]
    fallback_entries = [{"url": u, "caption": ""} for u in item.get("images", [])]
    merged: list[str] = []
    merged_meta: list[dict[str, str]] = []
    meta_by_key: dict[str, dict[str, str]] = {}
    seen_keys: set[str] = set()
    for entry in [*detail_meta, *fallback_entries]:
        img_url = (entry.get("url") or "").strip()
        cap = (entry.get("caption") or "").strip()
        if not _is_candidate_article_img(img_url):
            continue
        key = _image_dedup_key(img_url)
        if key in seen_keys:
            if cap and not meta_by_key[key]["caption"]:
                meta_by_key[key]["caption"] = cap
            continue
        if len(merged) >= 10:
            break
        seen_keys.add(key)
        rec = {"url": img_url, "caption": cap}
        meta_by_key[key] = rec
        merged.append(img_url)
        merged_meta.append(rec)
    item["images"] = merged
    item["image_meta"] = merged_meta
    return item


def enrich_selected_items(items: list[dict], timeout: int = 10) -> list[dict]:
    """Enrich selected items with 2-3 leading <p> paragraphs and deduplicated article images."""
    for item in items:
        _enrich_one_item(item, timeout=timeout)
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
    max_age_hours: float | None = 10.0,
    require_today_vn: bool = True,
) -> list[dict]:
    """Fetch candidates across sources, filter noise/blacklist/duplicates, and sort newest-first."""
    candidates: list[dict] = []
    for src in sources:
        try:
            items = fetch_source_items(
                src,
                track=track,
                timeout=timeout,
                min_title_length=min_title_length,
                max_age_hours=max_age_hours,
                require_today_vn=require_today_vn,
            )
            candidates.extend(items)
        except Exception as exc:
            logger.warning(f"[!] Lỗi lấy RSS '{src['name']}': {exc}")

    candidates.sort(key=lambda x: x.get("published_ts", 0.0), reverse=True)
    filtered: list[dict] = []
    for item in candidates:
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
        filtered.append(item)
    return filtered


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
            _enrich_one_item(item, timeout=article_timeout)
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
    """Collect a deduplicated, blacklist-filtered, newest-first batch for huong_a and huong_b."""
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
    raw_max_age = collector_cfg.get("max_age_hours", 10.0)
    max_age_hours = float(raw_max_age) if raw_max_age is not None else None
    require_today_vn = bool(collector_cfg.get("require_today_vn", True))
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
            max_age_hours=max_age_hours,
            require_today_vn=require_today_vn,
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
            max_age_hours=max_age_hours,
            require_today_vn=require_today_vn,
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
        leftover_pool.sort(key=lambda x: x.get("published_ts", 0.0), reverse=True)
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


def scan_articles_for_review(
    config: dict | None = None,
    limit: int | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    blacklist_path: Path = DEFAULT_BLACKLIST_PATH,
    csv_path: Path = REVIEW_CSV_PATH,
    cache_path: Path = SCAN_CACHE_PATH,
) -> tuple[list[dict], Path]:
    """Scan up to 30 today-only (UTC+7, <=10h) fresh articles newest-first, enrich in parallel, and export Excel-ready data/duyet_tin.csv."""
    cfg = config or load_config()
    collector_cfg = cfg.get("collector", {})
    timeout = int(collector_cfg.get("request_timeout", 15))
    article_timeout = min(8, int(collector_cfg.get("article_timeout", 10)))
    max_retries = int(collector_cfg.get("max_retries_failed", 2))
    pending_timeout_hours = float(collector_cfg.get("pending_timeout_hours", 2.0))
    min_title_length = int(collector_cfg.get("min_title_length", 12))
    min_rss_summary_length = int(collector_cfg.get("min_rss_summary_length", 35))
    min_trends_summary_length = int(collector_cfg.get("min_trends_summary_length", 40))
    min_excerpt_length = int(collector_cfg.get("min_excerpt_length", 100))
    raw_max_age = collector_cfg.get("max_age_hours", 10.0)
    max_age_hours = float(raw_max_age) if raw_max_age is not None else 10.0
    require_today_vn = bool(collector_cfg.get("require_today_vn", True))
    max_items = int(limit if limit is not None else collector_cfg.get("scan_limit", 30))

    blacklist_patterns = load_blacklist(blacklist_path)
    rss_sources = cfg.get("rss_sources", {})
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()

    conn = init_db(db_path)
    try:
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
            max_age_hours=max_age_hours,
            require_today_vn=require_today_vn,
        )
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
            max_age_hours=max_age_hours,
            require_today_vn=require_today_vn,
        )
    finally:
        conn.close()

    combined = sorted([*pool_b, *pool_a], key=lambda x: x.get("published_ts", 0.0), reverse=True)
    probe_slice = combined[: min(len(combined), max(max_items + 15, int(max_items * 1.4)))]

    with ThreadPoolExecutor(max_workers=3) as pool_exec:
        enriched = list(pool_exec.map(lambda it: _enrich_one_item(it, timeout=article_timeout), probe_slice))

    valid_items = [it for it in enriched if len(it.get("body_excerpt", "")) >= min_excerpt_length][:max_items]

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for it in valid_items:
            raw_sum = re.sub(r"\s+", " ", it.get("body_excerpt") or it.get("summary") or "").strip()
            short_sum = f"{raw_sum[:237]}..." if len(raw_sum) > 240 else raw_sum
            writer.writerow(
                {
                    "Chon": "",
                    "Ma_bai": it["item_id"],
                    "Huong": it["track"],
                    "Nguon": it["source"],
                    "Thoi_gian": it.get("published_str", ""),
                    "So_anh": len(it.get("images", [])),
                    "Tieu_de": it["title"],
                    "Tom_tat": short_sum,
                    "Link": it.get("url", ""),
                }
            )

    cache_map = {it["item_id"]: it for it in valid_items}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache_map, ensure_ascii=False, indent=2), encoding="utf-8")
    return valid_items, csv_path


def load_selected_review_items(
    csv_path: Path = REVIEW_CSV_PATH,
    cache_path: Path = SCAN_CACHE_PATH,
    config: dict | None = None,
) -> list[dict]:
    """Load rows marked with 'x' in Chon column from data/duyet_tin.csv for selective rendering."""
    if not csv_path.exists():
        raise FileNotFoundError(
            f"Chưa có file duyệt tin {csv_path}. Hãy chạy 'python auto_shorts.py --scan' trước."
        )

    cfg = config or load_config()
    article_timeout = int(cfg.get("collector", {}).get("article_timeout", 10))
    cache: dict[str, dict] = {}
    if cache_path.exists():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cache = loaded
        except Exception as exc:
            logger.warning(f"[!] Không đọc được scan_cache.json ({exc}), sẽ tải trực tiếp từ link.")

    selected: list[dict] = []
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            mark = (row.get("Chon") or "").strip().lower()
            if mark not in ("x", "v", "1", "yes", "true", "chon"):
                continue

            item_id = (row.get("Ma_bai") or "").strip()
            link = (row.get("Link") or "").strip()
            title = (row.get("Tieu_de") or "").strip()
            source = (row.get("Nguon") or "manual_csv").strip()
            track = (row.get("Huong") or "huong_b").strip()
            if track not in ("huong_a", "huong_b"):
                track = "huong_b"
            if not item_id:
                item_id = make_item_id("rss", link, title)

            if item_id in cache:
                item = dict(cache[item_id])
                item["track"] = track
                if title:
                    item["title"] = title
                if link:
                    item["url"] = link
            else:
                summary = (row.get("Tom_tat") or title).strip()
                item = {
                    "item_id": item_id,
                    "track": track,
                    "source": source,
                    "source_type": "google_trends" if "trends" in source else "rss",
                    "title": title,
                    "summary": summary,
                    "body_excerpt": summary,
                    "url": link,
                    "images": [],
                    "published_str": (row.get("Thoi_gian") or row.get("Gio_dang") or "").strip(),
                }
                _enrich_one_item(item, timeout=article_timeout)

            if not item.get("images") and item.get("url"):
                _enrich_one_item(item, timeout=article_timeout)
            selected.append(item)

    return selected


_NON_ARTICLE_URL_PARTS = (
    "tiktok.com/tag/",
    "ads.tiktok.com/business/creativecenter/hashtag",
    "trends.google.com/trending/rss",
)


def _is_valid_article_source_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    low = url.lower()
    return not any(bad in low for bad in _NON_ARTICLE_URL_PARTS)


def load_selected_trends_items(
    csv_path: Path = TRENDS_TODAY_CSV_PATH,
    config: dict | None = None,
) -> list[dict]:
    """Load rows marked 'x'/'X'/'1' from data/trends_today.csv with valid article URLs and enrich via collector."""
    if not csv_path.exists():
        raise FileNotFoundError(
            f"Chưa có file xu hướng {csv_path}. Hãy chạy 'python trend_radar.py' trước."
        )

    cfg = config or load_config()
    article_timeout = int(cfg.get("collector", {}).get("article_timeout", 10))
    selected: list[dict] = []

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            mark = (row.get("Chon") or "").strip().lower()
            if mark not in ("x", "1"):
                continue

            trend_keyword = (row.get("Chu_de_xu_huong") or "").strip()
            link = (row.get("Link_nguon") or "").strip()
            if not _is_valid_article_source_url(link):
                logger.warning(
                    f"[!] Bỏ qua xu hướng '{trend_keyword}' vì Link_nguon chưa phải link bài báo hợp lệ ({link})."
                )
                continue

            raw_title = (row.get("Tieu_de_bai_bao") or "").strip()
            title = raw_title or trend_keyword.lstrip("#")
            source = (row.get("Nguon") or "google_trends_vn").strip()
            goal = (row.get("Muc_tieu") or "").strip()
            product_hint = (row.get("Goi_y_san_pham") or "").strip()
            track = "huong_a" if "affiliate" in goal.lower() else "huong_b"

            item = {
                "item_id": make_item_id("trends_today", link, title or trend_keyword),
                "track": track,
                "source": source,
                "source_type": "google_trends" if "trends" in source.lower() else "rss",
                "title": title,
                "summary": title,
                "body_excerpt": "",
                "url": link,
                "images": [],
                "published_str": (row.get("Gio_dang") or "").strip(),
                "trend_keyword": trend_keyword,
                "monetization_goal": goal,
                "product_hint": product_hint,
            }
            _enrich_one_item(item, timeout=article_timeout)
            if not item.get("summary") and item.get("body_excerpt"):
                item["summary"] = item["body_excerpt"][:240]
            selected.append(item)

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

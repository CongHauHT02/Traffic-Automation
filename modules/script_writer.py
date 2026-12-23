"""Module 2: Hybrid script writer (Ollama PC / Template & optional Playwright Laptop), Vietnamese TTS normalizer, and Affiliate caption generator."""

from __future__ import annotations

import json
import random
import re
import unicodedata
from pathlib import Path

import requests

from modules import BASE_DIR, get_logger, load_config, resolve_export_platforms

DEFAULT_AFFILIATE_PATH = BASE_DIR / "config" / "affiliate_catalog.json"

MIN_WORDS = 90
MAX_WORDS = 130

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE00-\U0000FE0F"
    "\u200d"
    "]+",
    flags=re.UNICODE,
)
_STAGE_LABEL_RE = re.compile(
    r"^\s*(?:[\[\(]?\s*(?:hook|mở đầu|body|thân bài|cta|kết bài|cảnh\s*\d+|lời thoại|tiêu đề)\s*[\]\)]?\s*[:\-–]\s*)",
    flags=re.IGNORECASE,
)
_BRACKET_TAG_RE = re.compile(r"\[[^\]]{1,40}\]")
_URL_RE = re.compile(r"https?://\S+", flags=re.IGNORECASE)

logger = get_logger("script_writer")

_VI_DIGITS = ("không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín")


def _read_two_digits(n: int) -> str:
    tens, ones = divmod(n, 10)
    if tens == 0:
        return _VI_DIGITS[ones]
    if tens == 1:
        if ones == 0:
            return "mười"
        if ones == 5:
            return "mười lăm"
        return f"mười {_VI_DIGITS[ones]}"
    base = f"{_VI_DIGITS[tens]} mươi"
    if ones == 0:
        return base
    if ones == 1:
        return f"{base} mốt"
    if ones == 4:
        return f"{base} tư"
    if ones == 5:
        return f"{base} lăm"
    return f"{base} {_VI_DIGITS[ones]}"


def _read_three_digits(n: int, read_zero_hundred: bool = False) -> str:
    hundreds, rem = divmod(n, 100)
    parts: list[str] = []
    if hundreds > 0 or read_zero_hundred:
        parts.append(f"{_VI_DIGITS[hundreds]} trăm")
        if 0 < rem < 10:
            parts.append("lẻ")
    if rem > 0:
        if rem < 10:
            parts.append(_VI_DIGITS[rem])
        else:
            parts.append(_read_two_digits(rem))
    elif not parts:
        parts.append("không")
    return " ".join(parts)


def int_to_vi(n: int) -> str:
    """Convert a non-negative integer (< 1 billion) to natural Vietnamese words."""
    if n < 0:
        return f"âm {int_to_vi(-n)}"
    if n < 10:
        return _VI_DIGITS[n]
    if n < 100:
        return _read_two_digits(n)
    if n < 1000:
        return _read_three_digits(n)

    millions, rem_m = divmod(n, 1_000_000)
    thousands, rem_t = divmod(rem_m, 1_000)
    parts: list[str] = []
    if millions > 0:
        parts.append(f"{_read_three_digits(millions)} triệu")
    if thousands > 0:
        parts.append(f"{_read_three_digits(thousands, read_zero_hundred=bool(millions))} nghìn")
    if rem_t > 0:
        parts.append(_read_three_digits(rem_t, read_zero_hundred=bool(millions or thousands)))
    return " ".join(parts)


_CURRENCY_UNIT_LEFT_MAP: dict[str, str] = {
    "usd": "đô la Mỹ",
    "đô la mỹ": "đô la Mỹ",
    "đô la": "đô la",
    "vnđ": "đồng",
    "vnd": "đồng",
    "đồng": "đồng",
    "đ": "đồng",
}
_UNIT_SLASH_RIGHT_MAP: dict[str, str] = {
    "ounce": "ao",
    "oz": "ao",
    "kg": "ki lô gam",
    "g": "gam",
    "m2": "mét vuông",
    "m²": "mét vuông",
    "m3": "mét khối",
    "m³": "mét khối",
    "kwh": "ki lô oát giờ",
    "kw": "ki lô oát",
}
_UNIT_SLASH_RE = re.compile(
    r"(?<![^\W\d_])"
    r"(đô\s+la(?:\s+mỹ)?|usd|vnđ|vnd|đồng|đ|triệu|nghìn|ngàn|tỷ|tỉ|euro|eur|yên|tệ|bảng|cây|kg|g|lít|ml|cái|chiếc|người|lần|giờ|bài|video|hộ)"
    r"\s*/\s*"
    r"(cổ\s+phiếu|ounce|oz|thùng|lít|ml|kg|g|lượng|chỉ|cây|cái|chiếc|hộp|gói|tấn|tạ|yến|mét|m2|m²|m3|m³|người|lượt|hộ|suất|căn|vé|ngày|tuần|tháng|năm|giờ|lần|bài|video|phiên|kwh|kw)"
    r"(?![^\W\d_])",
    re.IGNORECASE,
)


def _normalize_unit_slashes(text: str) -> str:
    """Expand currency/measure and unit/unit slash forms into natural Vietnamese 'mỗi <đơn vị>'."""
    def _repl(match: re.Match[str]) -> str:
        raw_left = re.sub(r"\s+", " ", match.group(1).strip())
        raw_right = re.sub(r"\s+", " ", match.group(2).strip())
        left_spoken = _CURRENCY_UNIT_LEFT_MAP.get(raw_left.lower(), raw_left)
        right_spoken = _UNIT_SLASH_RIGHT_MAP.get(
            raw_right.lower(),
            raw_right.lower() if raw_right.isupper() else raw_right,
        )
        return f"{left_spoken} mỗi {right_spoken}"

    spaced = re.sub(r"(?<=\d)(vnđ|vnd|đồng|đ|usd)(?=\s*/)", r" \1", text, flags=re.IGNORECASE)
    return _UNIT_SLASH_RE.sub(_repl, spaced)


def normalize_for_tts(text: str) -> str:
    """Normalize Vietnamese abbreviations, currency shorthand, dates, times, and percentages for TTS ONLY."""
    if not text:
        return ""

    # Run slash-unit conversion BEFORE expanding USD -> 'đô la Mỹ' and BEFORE generic '/' -> ' hoặc '
    out = _normalize_unit_slashes(text)

    # 1. Standard abbreviations (longest/specific patterns first)
    abbr_replacements = [
        (r"\bTP\.?\s*HCM\b", "thành phố Hồ Chí Minh", re.IGNORECASE),
        (r"\bTPHCM\b", "thành phố Hồ Chí Minh", re.IGNORECASE),
        (r"\bTP\.\s*(?=[A-ZĐÂĂÊÔƠƯ])", "thành phố ", 0),
        (r"\bVNĐ\b|\bVND\b", "đồng", re.IGNORECASE),
        (r"\bUSD\b", "đô la Mỹ", 0),
        (r"\bUBND\b", "Ủy ban nhân dân", 0),
        (r"\bHĐND\b", "Hội đồng nhân dân", 0),
        (r"\bCSGT\b", "cảnh sát giao thông", 0),
        (r"\bPCCC\b", "phòng cháy chữa cháy", 0),
        (r"\bBHXH\b", "bảo hiểm xã hội", 0),
        (r"\bBHYT\b", "bảo hiểm y tế", 0),
        (r"\bCCCD\b", "căn cước công dân", 0),
        (r"\bVNeID\b", "vê en e ai đi", re.IGNORECASE),
        (r"\bPGS\.?\s*TS\.?\b", "phó giáo sư tiến sĩ", 0),
        (r"\bPGS\b", "phó giáo sư", 0),
        (r"\bBS\.(?=\s+[A-ZĐÂĂÊÔƠƯa-zà-ỹ])|\bBS\b", "bác sĩ", 0),
        (r"\bSJC\b", "ét gi xi", re.IGNORECASE),
        (r"\bPNJ\b", "pi en gi", re.IGNORECASE),
        (r"\bDOJI\b", "đô gi", re.IGNORECASE),
        (r"\b9999\b", "bốn số chín", 0),
        (r"\bMXH\b", "mạng xã hội", 0),
        (r"\bCLB\b", "câu lạc bộ", 0),
        (r"\bGD\s*[&\-]\s*ĐT\b", "giáo dục và đào tạo", 0),
        (r"\bHUST\b", "Đại học Bách khoa Hà Nội", 0),
        (r"\bĐHBK(?:\s+Hà\s+Nội)?\b", "Đại học Bách khoa Hà Nội", 0),
        (r"\bSAT\b", "ét ây ti", 0),
        (r"\bTSA\b", "tê ét ây", 0),
        (r"\bChat\s*GPT\b", "chát gi pi ti", re.IGNORECASE),
        (r"\bOpen\s*AI\b", "âu pần ai", re.IGNORECASE),
        (r"\bprompts?\b", "câu lệnh", re.IGNORECASE),
        (r"\bOPEC\s*\+(?!\w)", "ô péc cộng", re.IGNORECASE),
        (r"\bOPEC\b", "ô péc", re.IGNORECASE),
        (r"\bCEO\b", "xi i âu", 0),
        (r"\bTNHH\b", "trách nhiệm hữu hạn", 0),
        (r"\bIT\b", "ai ti", 0),
    ]
    for pattern, repl, flags in abbr_replacements:
        out = re.sub(pattern, repl, out, flags=flags)

    # Read remaining acronym '+' suffixes (e.g. Disney+, 5G+, A+) naturally as 'cộng' without affecting numbers like 5 + 3
    out = re.sub(r"(?<=[A-Za-zÀ-ỹĐđ])\s*\+(?!\s*\d|[A-Za-zÀ-ỹĐđ+])", " cộng", out)

    # 2. Times HH:MM -> HH giờ MM phút (before dates, protecting aspect ratio 9:16), then dates dd/mm/yyyy, dd/mm, dd-mm, dd.mm
    def _repl_hhmm(m: re.Match) -> str:
        raw_hhmm = m.group(0)
        prefix_ctx = m.string[max(0, m.start() - 16) : m.start()].lower()
        if raw_hhmm == "9:16" and not re.search(r"(?:lúc|hồi|vào|giờ)\s*$", prefix_ctx):
            return raw_hhmm
        if re.search(r"(?:tỷ\s*lệ|tỉ\s*lệ|khung\s*hình)\s*$", prefix_ctx):
            return raw_hhmm
        h, mi = int(m.group(1)), int(m.group(2))
        return f"{h} giờ {mi} phút" if mi > 0 else f"{h} giờ"

    out = re.sub(r"(?<!\d)\b([01]?\d|2[0-3]):([0-5]\d)\b(?!:\d)", _repl_hhmm, out)

    def _repl_full_date(m: re.Match) -> str:
        prefix = m.group(1) or ""
        d, mo, y = int(m.group(2)), int(m.group(3)), int(m.group(4))
        if 1 <= d <= 31 and 1 <= mo <= 12:
            return f"{prefix}ngày {d} tháng {mo} năm {y}"
        return m.group(0)

    _DOT_NON_DATE_PREFIX_RE = re.compile(
        r"(?:\b(?:ios|android|windows|gpt|macos|gemini|llama|qwen|python|version|phiên\s+bản|bản|ldl|chỉ\s+số|mức|hệ\s+số|v)\s*[-]?)$",
        re.IGNORECASE,
    )

    _HOLIDAY_DATE_PREFIXES = (
        "lễ",
        "tết",
        "tết dương lịch",
        "tết âm lịch",
        "dịp",
        "kỷ niệm",
        "quốc khánh",
        "lao động",
        "chiến thắng",
        "giải phóng",
        "hùng vương",
        "giỗ tổ",
        "nhà giáo",
        "phụ nữ",
        "thầy thuốc",
        "khai giảng",
        "dương lịch",
        "âm lịch",
        "nghỉ",
        "kỳ nghỉ",
        "ngày lễ",
        "áp dụng",
        "bắt đầu",
        "dự kiến",
        "mùng",
    )

    def _repl_short_date(m: re.Match) -> str:
        prefix_word = re.sub(r"\s+", " ", (m.group(1) or "").strip())
        raw_spacing = m.group(2) or ""
        spacing = " " if ("-" in raw_spacing or "–" in raw_spacing or "—" in raw_spacing) else raw_spacing
        d_raw, sep, mo_raw = m.group(3), m.group(4), m.group(5)
        suffix_raw = m.group(6) or ""
        d, mo = int(d_raw), int(mo_raw)
        if d == 24 and mo == 7 and sep == "/":
            return m.group(0)
        if not (1 <= d <= 31 and 1 <= mo <= 12):
            return m.group(0)
        has_context = bool(prefix_word or suffix_raw)
        # Hyphenated dd-mm MUST have a time/date context word so ranges like 25-35 or 10-12 stay numeric ranges.
        if sep == "-" and not prefix_word:
            return m.group(0)
        # Dotted dd.mm: allow with date context OR unambiguous calendar day (>12 or zero-padded 01-09) when not a version/metric.
        if sep == ".":
            before = m.string[max(0, m.start() - 24) : m.start()]
            if _DOT_NON_DATE_PREFIX_RE.search(before):
                return m.group(0)
            if not has_context and d <= 12 and not (len(d_raw) == 2 and d_raw.startswith("0") and len(mo_raw) == 2):
                return m.group(0)
        # Slash dd/mm with d <= 12 (e.g. 1/5, 2/9, 10/3 âm lịch) requires a date/holiday/lunar context.
        if sep == "/" and d <= 12 and not has_context:
            return m.group(0)

        pref_low = prefix_word.lower()
        if pref_low in ("ngày", "hôm", "mùng"):
            prefix_label = f"{prefix_word} " if pref_low in ("hôm", "mùng") else "ngày "
            return f"{prefix_label}{d} tháng {mo}{suffix_raw}"

        day_label = "mùng" if (d <= 10 and (suffix_raw or pref_low in _HOLIDAY_DATE_PREFIXES)) else "ngày"
        prefix_out = f"{prefix_word}{spacing}" if prefix_word else spacing
        return f"{prefix_out}{day_label} {d} tháng {mo}{suffix_raw}"

    out = re.sub(r"(?i)(?:\bngày\s+)?(\s*)(?<![\d.,])(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b", _repl_full_date, out)
    out = re.sub(
        r"(?i)(?<![\d.,])(\d{1,2}[./]\d{1,2})\s*[-–—]\s*(\d{1,2}[./]\d{1,2})\b",
        r"\1 đến \2",
        out,
    )
    out = re.sub(
        r"(?i)\b((?:hôm|ngày|sáng|trưa|chiều|tối|đêm)\s+(?:nay|qua|mai)|(?:chốt\s+)?phiên(?:\s+giao\s+dịch)?|giao\s+dịch|ngày)\s*\(\s*(\d{1,2}[./-]\d{1,2}(?:[./-]\d{4})?)\s*\)",
        r"\1 \2",
        out,
    )
    out = re.sub(
        r"(?i)(?:\b(ngày|(?:trưa|tối|sáng|chiều|đêm|hôm)\s+nay|trưa|tối|sáng|chiều|đêm|hôm|chốt\s+phiên(?:\s+giao\s+dịch)?|phiên\s+giao\s+dịch|giao\s+dịch|phiên(?:\s+ngày)?|tới|từ|đến|mùng|hạn|đợt|kỳ\s+nghỉ|kỳ|vào|lịch|nghỉ|ngày\s+lễ|lễ|áp\s+dụng|bắt\s+đầu|dự\s+kiến|phút|giờ|lúc|tết(?:\s+(?:dương|âm)\s+lịch)?|dịp|kỷ\s+niệm|quốc\s+khánh|lao\s+động|chiến\s+thắng|giải\s+phóng|hùng\s+vương|giỗ\s+tổ|nhà\s+giáo|phụ\s+nữ|thầy\s+thuốc|khai\s+giảng)(\s+(?:[-–—]\s+)?))?"
        r"(?<![\d.,])(\d{1,2})([./-])(\d{1,2})(\s+(?:âm\s+lịch|dương\s+lịch|âl|dl))?\b"
        r"(?!\.\d|\s*(?:độ|tỷ|tỉ|triệu|nghìn|ngàn|%|tuổi|năm|giờ|phút|giây|ngày|tháng|tuần|người|lần|k\b|tr\b|w\b|kw\b|m2|m²|cm|mm|kg|g\b|lít|m\b|km\b|ha\b|usd|đồng|tấn))",
        _repl_short_date,
        out,
    )
    out = re.sub(r"\b(hôm)\s+ngày\s+", r"\1 ", out, flags=re.IGNORECASE)

    # Convert numeric ranges (30-35, 30–35, etc.) right after date parsing so money/unit rules don't expand the right digit first
    out = re.sub(r"(\d)\s*[-\u2010-\u2015\u2212]\s*(\d)", r"\1 đến \2", out)

    # 3. Times: 15h30, 15g30, 20h
    out = re.sub(r"\b(\d{1,2})[hg](\d{1,2})\b", r"\1 giờ \2 phút", out, flags=re.IGNORECASE)
    out = re.sub(r"\b(\d{1,2})h\b", r"\1 giờ", out, flags=re.IGNORECASE)

    # 4. Money shorthand: 500k, 1.5tr, 2tr, 100%
    def _repl_k(m: re.Match) -> str:
        num = int(m.group(1))
        return f"{int_to_vi(num)} nghìn" if num < 10_000 else f"{num} nghìn"

    def _repl_tr(m: re.Match) -> str:
        raw_num = m.group(1).replace(",", ".")
        if "." in raw_num:
            whole, frac = raw_num.split(".", 1)
            frac_trimmed = frac.rstrip("0")
            if not frac_trimmed:
                return f"{int_to_vi(int(whole))} triệu"
            frac_spoken = f"không {int_to_vi(int(frac_trimmed))}" if frac_trimmed.startswith("0") else int_to_vi(int(frac_trimmed))
            return f"{int_to_vi(int(whole))} phẩy {frac_spoken} triệu"
        return f"{int_to_vi(int(raw_num))} triệu"

    def _repl_pct(m: re.Match) -> str:
        # Keep decimal/number notation compact (e.g. '3,5 phần trăm') so subtitles stay crisp and TTS reads naturally
        return f"{m.group(1)} phần trăm"

    out = re.sub(r"\b(\d{1,4})k\b", _repl_k, out, flags=re.IGNORECASE)
    out = re.sub(r"\b(\d+(?:[.,]\d+)?)\s*tr(?:iệu)?\b", _repl_tr, out, flags=re.IGNORECASE)
    out = re.sub(r"\b(\d+(?:[.,]\d+)?)\s*%", _repl_pct, out)
    out = re.sub(r"(\d)\s*kW\b", r"\1 ki lô oát", out, flags=re.IGNORECASE)
    out = re.sub(r"(\d)\s*W\b", r"\1 oát", out, flags=re.IGNORECASE)
    out = re.sub(r"(\d+(?:[.,]\d+)?)\s*m(?:2|²)\b", r"\1 mét vuông", out, flags=re.IGNORECASE)

    # 5. Unit slashes (đồng/lượng, km/h, người/ngày -> mỗi / trên) BEFORE generic 'hoặc', plus ranges & symbols
    out = re.sub(r"\bkm\s*/\s*h\b", "ki lô mét trên giờ", out, flags=re.IGNORECASE)
    out = re.sub(r"\bm\s*/\s*s\b", "mét trên giây", out, flags=re.IGNORECASE)
    out = _normalize_unit_slashes(out)
    out = out.replace("&", " và ")
    out = re.sub(r"(?<=[^\W\d_])/(?=[^\W\d_])", " hoặc ", out)
    out = add_breathing_pauses(out)
    out = re.sub(r"\s+([,.!?])", r"\1", out)
    return re.sub(r"\s+", " ", out).strip()


_TRANSITION_PAUSE_RE = re.compile(
    r"(?<![,.;:!?])\s+\b(tuy nhiên|tuy vậy|đáng chú ý|ngoài ra|nhờ đó|vì vậy|do đó|trong khi đó|ngược lại|đặc biệt|cụ thể|theo đó|không chỉ vậy)\b",
    re.IGNORECASE,
)


def add_breathing_pauses(text: str) -> str:
    """Insert subtle comma pauses before transition words and inside long unpunctuated clauses so TTS breathes naturally."""
    if not text:
        return ""
    out = _TRANSITION_PAUSE_RE.sub(lambda m: f", {m.group(1)}", text)
    # Break extra-long clauses (>20 words with no comma) before explanatory connectors
    clauses = re.split(r"([.!?])", out)
    rebuilt: list[str] = []
    for part in clauses:
        if len(part.split()) > 20 and "," not in part:
            part = re.sub(
                r"\s+\b(khiến|giúp|nhằm|đồng thời|trong bối cảnh)\b",
                r", \1",
                part,
                count=1,
                flags=re.IGNORECASE,
            )
        rebuilt.append(part)
    return "".join(rebuilt)


def clean_spoken_segment(text: str) -> str:
    """Strip markdown formatting, emojis, URLs, and stage labels before sending text to TTS."""
    if not text:
        return ""
    out = _URL_RE.sub(" ", text)
    out = _EMOJI_RE.sub(" ", out)
    out = _BRACKET_TAG_RE.sub(" ", out)
    out = _STAGE_LABEL_RE.sub("", out)
    out = re.sub(r"[*_`#>~|]", " ", out)
    out = out.replace("“", "").replace("”", "").replace('"', "").replace("‘", "").replace("’", "").replace("'", "")
    out = re.sub(r"\s+([,.!?])", r"\1", out)
    return re.sub(r"\s+", " ", out).strip()


def load_affiliate_catalog(catalog_path: Path = DEFAULT_AFFILIATE_PATH) -> dict:
    """Load config/affiliate_catalog.json."""
    if not catalog_path.exists():
        return {"min_keyword_hits": 2, "huong_a_categories": []}
    with open(catalog_path, "r", encoding="utf-8") as f:
        return json.load(f)


def match_affiliate_product(item: dict, catalog: dict) -> dict | None:
    """Match an affiliate-eligible item to a catalog product or trend product_hint without forcing product CTAs on view-only items."""
    goal = (item.get("monetization_goal") or "").strip().lower()
    if "kéo view" in goal or "follow" in goal:
        return None

    is_trend_affiliate = "affiliate" in goal
    if item.get("track") != "huong_a" and not is_trend_affiliate:
        return None

    min_hits = 1 if (is_trend_affiliate and item.get("product_hint")) else int(catalog.get("min_keyword_hits", 2))
    haystack = " ".join(
        [
            item.get("trend_keyword", ""),
            item.get("product_hint", ""),
            item.get("title", ""),
            item.get("summary", ""),
            item.get("body_excerpt", ""),
        ]
    ).lower()

    best_cat: dict | None = None
    best_hits = 0

    for cat in catalog.get("huong_a_categories", []):
        hits = 0
        for kw in cat.get("keywords", []):
            kw_clean = kw.strip().lower()
            if kw_clean and re.search(rf"(?<!\w){re.escape(kw_clean)}(?!\w)", haystack):
                hits += 1
        if hits > best_hits:
            best_hits = hits
            best_cat = cat

    hint = (item.get("product_hint") or "").strip()
    if best_cat and best_hits >= min_hits:
        return {
            "id": best_cat["id"],
            "product_name": hint or best_cat["product_name"],
            "cta": best_cat["cta"],
            "affiliate_link": best_cat["affiliate_link"],
            "matched_hits": best_hits,
        }

    if is_trend_affiliate and hint:
        default_cat = catalog.get("default") or {}
        return {
            "id": default_cat.get("id", "trend_affiliate"),
            "product_name": hint,
            "cta": default_cat.get(
                "cta",
                "Mình có tổng hợp gợi ý sản phẩm phù hợp với chủ đề này ở giỏ hàng/link ghim bên dưới nhé!",
            ),
            "affiliate_link": default_cat.get("affiliate_link", ""),
            "matched_hits": 1,
        }
    return None


def resolve_profile(cfg: dict) -> str:
    """Resolve effective execution profile: 'ollama', 'playwright', or 'template'."""
    profile = (cfg.get("profile") or "auto").strip().lower()
    ollama_cfg = cfg.get("ollama", {})
    base_url = ollama_cfg.get("base_url", "http://localhost:11434").rstrip("/")

    if profile == "pc":
        return "ollama"
    if profile == "laptop":
        return "template"
    if profile == "playwright":
        return "playwright"

    # Auto mode: use Ollama if local service responds quickly, else lightweight template for Laptop 8GB.
    try:
        resp = requests.get(f"{base_url}/api/tags", timeout=1.5)
        if resp.status_code == 200:
            return "ollama"
    except Exception:
        pass
    return "template"


def resolve_script_mode(cfg: dict) -> str:
    """Resolve script generation mode, defaulting to hallucination-free 'extractive' mode."""
    raw_mode = (cfg.get("script_mode") or "extractive").strip().lower()
    if raw_mode in ("extractive", "trich_xuat"):
        return "extractive"
    if raw_mode == "template":
        return "template"
    if raw_mode == "playwright":
        return "playwright"
    if raw_mode in ("ollama", "ai", "auto"):
        profile_mode = resolve_profile(cfg)
        if profile_mode == "ollama":
            return "ollama"
        if profile_mode == "playwright":
            return "playwright"
        return "extractive"
    return "extractive"


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<!\d)(?<=[.!?])\s+", (text or "").strip())
    return [p.strip() for p in parts if len(p.strip()) >= 15]


def _trim_text_cleanly(text: str, max_words_allowed: int, min_words_preferred: int = 20) -> str:
    """Drop overflowing trailing sentences rather than slicing at a comma; fall back only if sentence 1 itself exceeds limit."""
    words = (text or "").split()
    if len(words) <= max_words_allowed:
        return (text or "").strip()

    candidate = " ".join(words[:max_words_allowed])

    # 1. Drop the overflowing sentence cleanly whenever ANY complete sentence terminator exists before the cap
    for m in reversed(list(re.finditer(r"(?<!\d)(?<!\.)\.(?!\d)(?!\.)|[!?]+", candidate))):
        cut = candidate[: m.end()].strip()
        if len(cut.split()) >= 5:
            return cut

    # 2. Only when sentence 1 itself exceeds max_words_allowed (zero periods inside candidate)
    min_chars_guard = max(1, int(len(candidate) * 0.55))
    for punct in (",", ";", ":"):
        idx = candidate.rfind(punct)
        if idx != -1:
            cut = candidate[: idx + 1].strip()
            if len(cut) >= min_chars_guard:
                return cut[:-1].rstrip() + "."

    if candidate and candidate[-1] not in ".!?":
        candidate = candidate.rstrip(",;:") + "."
    return candidate


def _enforce_word_budget(
    hook: str,
    body: str,
    cta: str,
    fallback_text: str,
    min_words: int = MIN_WORDS,
    max_words: int = MAX_WORDS,
) -> tuple[str, str, str]:
    """Ensure combined spoken script stays within [min_words, max_words] without cutting off CTA."""
    hook_c = clean_spoken_segment(hook)
    body_c = clean_spoken_segment(body)
    cta_c = clean_spoken_segment(cta)

    def _combined_words(h: str, b: str, c: str) -> list[str]:
        return f"{h} {b} {c}".split()

    # 1. Trim body cleanly at sentence/comma boundary if total exceeds max_words
    fixed_words = len(hook_c.split()) + len(cta_c.split())
    max_body_words = max(25, max_words - fixed_words)
    min_body_words = max(20, min_words - fixed_words)
    if len(body_c.split()) > max_body_words:
        body_c = _trim_text_cleanly(body_c, max_body_words, min_words_preferred=min_body_words)

    # 2. Expand body from real complete article sentences without cutting any sentence in half at a comma
    if len(_combined_words(hook_c, body_c, cta_c)) < min_words:
        existing_low = f"{hook_c} {body_c}".lower()
        extra_sentences = _split_sentences(clean_spoken_segment(fallback_text))
        for sent in extra_sentences:
            if sent.lower()[:25] in existing_low:
                continue
            cand_body = f"{body_c} {sent}".strip()
            if len(_combined_words(hook_c, cand_body, cta_c)) <= max_words:
                body_c = cand_body
                existing_low += " " + sent.lower()
            if len(_combined_words(hook_c, body_c, cta_c)) >= min_words:
                break

    # 3. Gentle pacing bridge if source article itself was still short
    bridges = (
        "Nhiều người thường bỏ qua chi tiết nhỏ này cho đến khi gặp sự cố thật sự ngoài ý muốn.",
        "Bạn nên lưu lại ngay thông tin này để áp dụng hoặc chia sẻ cho người thân cùng biết.",
    )
    for bridge in bridges:
        if len(_combined_words(hook_c, body_c, cta_c)) >= min_words:
            break
        if len(_combined_words(hook_c, f"{body_c} {bridge}", cta_c)) <= max_words:
            body_c = f"{body_c} {bridge}".strip()

    # Final hard safety cap at max_words preserving sentence/comma boundary
    if len(_combined_words(hook_c, body_c, cta_c)) > max_words:
        room = max(20, max_words - len(hook_c.split()) - len(cta_c.split()))
        body_c = _trim_text_cleanly(body_c, room, min_words_preferred=min(room, min_body_words))

    return hook_c, body_c, cta_c


_HOWTO_KEYWORDS_RE = re.compile(
    r"\b(?:cách|mẹo|hướng dẫn|bí quyết|lưu ý|khắc phục|xử lý|giải pháp|bí kíp)\b",
    re.IGNORECASE,
)

_DEFAULT_PLATFORM_NEWS_CTA = {
    "tiktok": {
        "news_prefixes": (
            "Đó là những điểm đáng chú ý nhất",
            "Cập nhật nhanh đến đây",
        ),
        "caption_footer": "Lưu kênh để cập nhật tin mới mỗi ngày!",
    },
    "facebook": {
        "news_prefixes": (
            "Nhấn theo dõi trang bên dưới để đón tin nóng mỗi ngày",
            "Theo dõi trang để cập nhật nhanh chuyện đang hot mỗi ngày",
        ),
        "caption_footer": "Theo dõi trang để cập nhật bản tin mới mỗi ngày!",
    },
}
_LEGACY_NEWS_CTA_PREFIXES = (
    "Bấm dấu cộng kế bên để đón tin nóng mỗi ngày",
    "Lưu kênh để cập nhật nhanh chuyện đang hot mỗi ngày",
)
_DEFAULT_NEWS_CTA_PREFIXES = _DEFAULT_PLATFORM_NEWS_CTA["tiktok"]["news_prefixes"]
_DEFAULT_CAPTION_FOOTER = _DEFAULT_PLATFORM_NEWS_CTA["tiktok"]["caption_footer"]
_CTA_STATE_PATH = BASE_DIR / "data" / "cta_state.json"

_BANNED_BAIT_RE = re.compile(
    r"\b(?:follow\s+ngay|thả\s+tim|like\s+share(?:\s+subscribe)?|comment\s+số\s*1|subscribe\s+kênh|bấm\s+like)\b",
    flags=re.IGNORECASE,
)

_HUONG_A_HOWTO_CTAS = (
    "bạn còn cách nào xử lý nhanh gọn hơn không?",
    "bạn đã từng thử áp dụng mẹo nhỏ này chưa?",
    "theo bạn cách này có dễ áp dụng hằng ngày không?",
    "bạn muốn xem thêm mẹo đời sống hữu ích nào tiếp theo?",
    "bạn có kinh nghiệm nào hay hơn về vấn đề này không?",
)

_NEUTRAL_CTAS = (
    "bạn nghĩ sao về câu chuyện này?",
    "góc nhìn của bạn về thông tin này như thế nào?",
    "bạn đánh giá thế nào về diễn biến mới này?",
    "theo bạn câu chuyện này sẽ còn diễn biến ra sao?",
    "ý kiến của bạn về vấn đề này như thế nào?",
)

_HOLIDAY_SCHEDULE_CTAS = (
    "bạn đã lên kế hoạch gì cho kỳ nghỉ sắp tới chưa?",
    "dự định của bạn cho lịch nghỉ sắp tới thế nào?",
)

_FUEL_PRICE_SETTLED_CTAS = (
    "mức điều chỉnh này có giúp bạn nhẹ ví hơn chút nào không?",
    "tầm giá mới này bạn thấy đã hợp lý chưa?",
    "tình hình giá cả thế này ảnh hưởng tới bạn thế nào?",
)
_FUEL_PRICE_PENDING_CTAS = (
    "theo bạn đợt điều chỉnh này giá tăng hay hạ?",
    "bạn dự đoán đợt điều chỉnh này sẽ tăng hay giảm?",
)
_FUEL_PRICE_CTAS = _FUEL_PRICE_SETTLED_CTAS

_NOTICE_POLICY_CTAS = (
    "bạn thấy quy định mới này có thuận tiện không?",
    "bạn đánh giá thế nào về thay đổi và lịch trình mới này?",
)

_HOLIDAY_TOPIC_RE = re.compile(
    r"\b(?:lịch\s+nghỉ|nghỉ\s+lễ|kỳ\s+nghỉ|nghỉ\s+tết|tết\s+dương\s+lịch|tết\s+âm\s+lịch|tết\s+nguyên\s+đán|tết)\b",
    re.IGNORECASE,
)
_FUEL_PRICE_TOPIC_RE = re.compile(
    r"\b(?:giá\s+xăng|giá\s+dầu|xăng\s+dầu|điều\s+chỉnh\s+giá|giá\s+điện|giá\s+vàng)\b",
    re.IGNORECASE,
)
_FUEL_PRICE_SETTLED_RE = re.compile(
    r"(?<!\w)(?:cùng\s+giảm|đồng\s+loạt\s+giảm|giảm\s+mạnh|cùng\s+tăng|đồng\s+loạt\s+tăng|"
    r"chính\s+thức\s+tăng|chính\s+thức\s+giảm|xuống\s+còn|đã\s+điều\s+chỉnh\s+(?:tăng|giảm)|"
    r"vừa\s+(?:tăng|giảm|hạ)|(?:giảm|hạ|tăng)\s+(?:tới\s+|hơn\s+)?\d[\d.,-]*\s*(?:đồng|nghìn|triệu|%)|"
    r"giá\s+xăng\s*,?\s*dầu\s+(?:trong\s+nước\s+)?(?:cùng\s+)?(?:giảm|tăng|hạ))(?!\w)",
    re.IGNORECASE,
)
_FUEL_PRICE_PENDING_RE = re.compile(
    r"(?<!\w)(?:chiều\s+nay\s+điều\s+chỉnh|sắp\s+điều\s+chỉnh|dự\s+báo|dự\s+kiến|có\s+thể\s+tăng|"
    r"có\s+thể\s+giảm|trước\s+giờ\s+điều\s+chỉnh|kỳ\s+điều\s+hành\s+tới|trong\s+nước\s+điều\s+chỉnh|"
    r"phương\s+án\s+điều\s+chỉnh)(?!\w)",
    re.IGNORECASE,
)
_NOTICE_TOPIC_RE = re.compile(
    r"\b(?:thông\s+báo|quy\s+định|lịch\s+trình|nghị\s+định|luật|mức\s+phạt|thông\s+tư|chính\s+sách|ban\s+hành|bảo\s+hiểm|thuế)\b",
    re.IGNORECASE,
)


def _is_howto_article(item: dict) -> bool:
    title = item.get("title", "")
    if _HOWTO_KEYWORDS_RE.search(title):
        return True
    body = " ".join([item.get("summary", ""), item.get("body_excerpt", "")])
    hits = {m.group(0).lower() for m in _HOWTO_KEYWORDS_RE.finditer(body)}
    return len(hits) >= 2


def _token_overlap_ratio(text_a: str, text_b: str) -> float:
    words_a = set(re.findall(r"\w+", (text_a or "").lower()))
    words_b = set(re.findall(r"\w+", (text_b or "").lower()))
    if not words_a or not words_b:
        return 0.0
    return len(words_a & words_b) / min(len(words_a), len(words_b))


def _drop_duplicate_lead_sentence(title: str, excerpt: str) -> str:
    """Drop the first sentence of body_excerpt if >60% of its words duplicate the title."""
    sentences = _split_sentences(excerpt)
    if len(sentences) >= 2 and _token_overlap_ratio(title, sentences[0]) > 0.60:
        return " ".join(sentences[1:]).strip()
    return excerpt


_METRIC_TOKEN_RE = re.compile(
    r"(?<!\w)(?:đồng|vnđ|vnd|triệu|tỷ|tỉ|ron\s*\d+|e5|e10|diesel|mazut|lít|kg|lượng|chỉ|kwh|"
    r"giảm|tăng|hạ|xuống|còn|lên\s+mức|ở\s+mức)(?!\w)|%|\d+(?:[.,]\d+)?\s*(?:đồng|%|usd|lít|kg)",
    re.IGNORECASE,
)
_DOMESTIC_RESULT_RE = re.compile(
    r"(?<!\w)(?:trong\s+nước|liên\s+bộ|ron\s*95|e5\s*ron\s*92|e10|diesel|mazut|sjc|9999|"
    r"vàng\s+nhẫn|quỹ\s+bình\s+ổn|\d{1,3}(?:[.,]\d{3})+\s*đồng)(?!\w)",
    re.IGNORECASE,
)
_WORLD_BG_NOISE_RE = re.compile(
    r"(?<!\w)(?:trung\s+đông|nga\s*-\s*ukraine|xung\s+đột|chịu\s+tác\s+động|cơ\s+sở\s+năng\s+lượng|"
    r"opec\+?|usd\s+một\s+thùng|usd/thùng)(?!\w)",
    re.IGNORECASE,
)


def _is_near_duplicate_sentence(text_a: str, text_b: str) -> bool:
    words_a = set(re.findall(r"\w+", (text_a or "").lower()))
    words_b = set(re.findall(r"\w+", (text_b or "").lower()))
    if not words_a or not words_b:
        return False
    inter = len(words_a & words_b)
    jaccard = inter / len(words_a | words_b)
    if jaccard >= 0.68:
        return True
    # Only use min-denominator overlap when lengths are comparable (prevent 5-word titles from dropping 30-word data sentences)
    min_ratio = inter / min(len(words_a), len(words_b))
    max_ratio = inter / max(len(words_a), len(words_b))
    return min_ratio > 0.78 and max_ratio >= 0.45


def _score_news_sentence(sent: str, idx: int, sapo_count: int, track: str = "huong_b") -> float:
    """Score sentences so Sapo and concrete domestic metric/result sentences rank above background context."""
    score = 0.0
    if idx < sapo_count:
        score += 120.0
    low = (sent or "").lower()
    has_vnd_price = bool(
        re.search(r"\d+(?:[.,]\d+)?\s*(?:đồng|vnđ|vnd)(?!\s*(?:một|/)\s*thùng)", low)
    )
    has_usd = bool(re.search(r"(?<!\w)usd(?!\w)", low))
    metric_hits = len(_METRIC_TOKEN_RE.findall(low))
    if metric_hits:
        score += min(45.0, metric_hits * 10.0)
    if has_vnd_price:
        score += 42.0
    elif re.search(r"\d", sent) and re.search(r"(?<!\w)(?:đồng|triệu|tỷ|tỉ|lít|kg|kwh|lượng)(?!\w)|%", low):
        score += 24.0
    domestic_hits = len(_DOMESTIC_RESULT_RE.findall(low))
    if domestic_hits and not (has_usd and not has_vnd_price):
        score += min(55.0, domestic_hits * 20.0)
    if has_usd and not has_vnd_price:
        score -= 36.0
    elif _WORLD_BG_NOISE_RE.search(low) and domestic_hits == 0:
        score -= 24.0
    if track == "huong_a" and _HOWTO_KEYWORDS_RE.search(low):
        score += 18.0
    # Slight earlier-order preference when scores tie cleanly
    score -= idx * 0.25
    return score


def _collect_article_sentences(item: dict, title_clean: str) -> tuple[list[str], int]:
    """Build ordered unique sentences placing Sapo first, followed by clean body paragraphs."""
    sapo_raw = clean_spoken_segment(item.get("sapo") or item.get("summary") or "")
    body_raw = clean_spoken_segment(item.get("full_text") or item.get("body_excerpt") or "")
    summary_raw = clean_spoken_segment(item.get("summary") or "")

    candidates: list[str] = []

    def _add_block(block: str, limit_sents: int | None = None) -> None:
        if not block:
            return
        added = 0
        for sent in _split_sentences(block):
            has_num_data = bool(re.search(r"\d", sent)) and bool(_METRIC_TOKEN_RE.search(sent))
            if _is_near_duplicate_sentence(title_clean, sent) and not has_num_data:
                continue
            if any(_is_near_duplicate_sentence(prev, sent) for prev in candidates):
                continue
            candidates.append(sent)
            added += 1
            if limit_sents is not None and added >= limit_sents:
                break

    _add_block(sapo_raw)
    sapo_count = len(candidates)
    _add_block(body_raw)
    _add_block(summary_raw)
    return candidates, sapo_count


def _extract_caption_description(item: dict, title_clean: str) -> str:
    """Build caption MÔ TẢ from Sapo + 1 main result sentence instead of truncating lead background."""
    sapo_raw = _clean_caption_text(item.get("sapo") or item.get("summary") or "")
    if sapo_raw and _is_near_duplicate_sentence(title_clean, sapo_raw):
        sapo_raw = ""

    body_clean = _clean_caption_text(item.get("full_text") or item.get("body_excerpt") or item.get("summary") or "")
    body_sents = _split_sentences(body_clean)
    filtered_sents: list[str] = []
    for s in body_sents:
        if _is_near_duplicate_sentence(title_clean, s):
            continue
        if sapo_raw and _is_near_duplicate_sentence(sapo_raw, s):
            continue
        filtered_sents.append(s)

    picked: list[str] = []
    if sapo_raw:
        picked.append(sapo_raw)
    if filtered_sents:
        best_result = max(
            enumerate(filtered_sents),
            key=lambda pair: _score_news_sentence(pair[1], pair[0] + 1, sapo_count=0, track=item.get("track", "huong_b")),
        )[1]
        picked.append(best_result)
    elif not picked and body_sents:
        picked.append(body_sents[0])

    return " ".join(picked).strip() if picked else (sapo_raw or title_clean)


def _get_platform_cta_cfg(cfg: dict | None, platform: str) -> dict:
    """Resolve CTA dict for a specific platform ('tiktok' or 'facebook') from config['cta']."""
    plat = "facebook" if platform == "facebook" else "tiktok"
    cta_root = (cfg or {}).get("cta", {}) if isinstance((cfg or {}).get("cta"), dict) else {}
    plat_block = cta_root.get(plat)
    defaults = _DEFAULT_PLATFORM_NEWS_CTA[plat]
    if isinstance(plat_block, dict):
        raw_prefixes = plat_block.get("news_prefixes")
        return {
            "news_prefixes": raw_prefixes if isinstance(raw_prefixes, list) else defaults["news_prefixes"],
            "caption_footer": plat_block.get("caption_footer") or defaults["caption_footer"],
        }
    raw_root_prefixes = cta_root.get("news_prefixes")
    return {
        "news_prefixes": raw_root_prefixes if isinstance(raw_root_prefixes, list) else defaults["news_prefixes"],
        "caption_footer": cta_root.get("caption_footer") or defaults["caption_footer"],
    }


def _advance_news_prefix_index(
    state_path: Path = _CTA_STATE_PATH,
    persist: bool = True,
) -> int:
    """Advance shared news CTA rotation index once per video so consecutive videos alternate prefixes."""
    last_idx = -1
    state: dict = {}
    if state_path.exists():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
                last_idx = int(state.get("news_prefix_idx", -1))
        except Exception:
            state = {}

    next_idx = (last_idx + 1) % 1000
    if persist:
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state["news_prefix_idx"] = next_idx
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return next_idx


def _pick_platform_news_prefix(platform: str, prefix_idx: int, cfg: dict | None = None) -> str:
    p_cfg = _get_platform_cta_cfg(cfg, platform)
    raw_pool = p_cfg.get("news_prefixes")
    if isinstance(raw_pool, (list, tuple)):
        if len(raw_pool) == 0:
            return ""
        pool = [str(p).strip().rstrip(",.") for p in raw_pool]
        return pool[prefix_idx % len(pool)]
    defaults = list(_DEFAULT_PLATFORM_NEWS_CTA["facebook" if platform == "facebook" else "tiktok"]["news_prefixes"])
    return defaults[prefix_idx % len(defaults)] if defaults else ""


def _sanitize_policy_cta(text: str) -> str:
    cleaned = _BANNED_BAIT_RE.sub("", text or "")
    return re.sub(r"\s+", " ", cleaned).strip(" ,;-")


def _strip_existing_channel_prefix(text: str) -> str:
    cleaned = _sanitize_policy_cta(text)
    known_prefixes: list[str] = list(_LEGACY_NEWS_CTA_PREFIXES)
    for plat in ("tiktok", "facebook"):
        known_prefixes.extend(_DEFAULT_PLATFORM_NEWS_CTA[plat]["news_prefixes"])
    for p in known_prefixes:
        if p and cleaned.lower().startswith(p.lower()):
            cleaned = cleaned[len(p) :].lstrip(" ,.:;-")
    return cleaned


def _compose_platform_cta(
    question_or_cta: str,
    platform: str,
    prefix_idx: int,
    cfg: dict | None = None,
) -> str:
    """Pair a contextual open question with the platform's rotating policy-safe transition prefix."""
    prefix = _pick_platform_news_prefix(platform, prefix_idx, cfg=cfg)
    body_q = _strip_existing_channel_prefix(question_or_cta)
    if not body_q:
        body_q = "bạn nghĩ sao về thông tin này?"

    if not prefix:
        return body_q[0].upper() + body_q[1:]

    first_tok = body_q.split(" ", 1)[0]
    if len(first_tok) > 1 and not first_tok.isupper():
        body_q = body_q[0].lower() + body_q[1:]
    return f"{prefix}, {body_q}"


def _compose_channel_cta(
    question_or_cta: str,
    used_ctas: set[str] | None = None,
    cfg: dict | None = None,
    platform: str = "tiktok",
    prefix_idx: int | None = None,
) -> str:
    """Compatibility wrapper composing a policy-safe CTA for the requested platform."""
    idx = _advance_news_prefix_index() if prefix_idx is None else prefix_idx
    combined = _compose_platform_cta(question_or_cta, platform=platform, prefix_idx=idx, cfg=cfg)
    if used_ctas is not None:
        used_ctas.add(combined)
    return combined


def _select_question_stem(
    track: str,
    matched_product: dict | None,
    is_howto: bool = False,
    used_ctas: set[str] | None = None,
    item: dict | None = None,
) -> str:
    if track == "huong_a" and matched_product:
        return str(matched_product["cta"])

    haystack = " ".join(
        [
            item.get("title", ""),
            item.get("sapo", ""),
            item.get("summary", ""),
            item.get("body_excerpt", ""),
        ]
    ) if item else ""
    lead_haystack = " ".join([item.get("title", ""), item.get("sapo", ""), item.get("summary", "")]) if item else ""
    if _HOLIDAY_TOPIC_RE.search(haystack):
        pool = _HOLIDAY_SCHEDULE_CTAS
    elif _FUEL_PRICE_TOPIC_RE.search(haystack):
        if _FUEL_PRICE_SETTLED_RE.search(lead_haystack):
            pool = _FUEL_PRICE_SETTLED_CTAS
        elif _FUEL_PRICE_PENDING_RE.search(haystack):
            pool = _FUEL_PRICE_PENDING_CTAS
        else:
            pool = _FUEL_PRICE_SETTLED_CTAS
    elif _NOTICE_TOPIC_RE.search(haystack):
        pool = _NOTICE_POLICY_CTAS
    elif track == "huong_a" and is_howto:
        pool = _HUONG_A_HOWTO_CTAS
    else:
        pool = _NEUTRAL_CTAS

    chosen_q = pool[0]
    if used_ctas:
        used_low = " || ".join(u.lower() for u in used_ctas)
        available_qs = [q for q in pool if q.lower() not in used_low]
        if available_qs:
            chosen_q = available_qs[0]
    return chosen_q


def _default_cta(
    track: str,
    matched_product: dict | None,
    is_howto: bool = False,
    used_ctas: set[str] | None = None,
    item: dict | None = None,
    cfg: dict | None = None,
    platform: str = "tiktok",
    prefix_idx: int | None = None,
) -> str:
    chosen_q = _select_question_stem(
        track,
        matched_product,
        is_howto=is_howto,
        used_ctas=used_ctas,
        item=item,
    )
    return _compose_channel_cta(
        chosen_q,
        used_ctas=used_ctas,
        cfg=cfg,
        platform=platform,
        prefix_idx=prefix_idx,
    )


_TOPIC_IMAGE_KEYWORDS: tuple[tuple[tuple[str, ...], list[str]], ...] = (
    (("sân bay", "máy bay", "chuyến bay", "du học", "hàng không"), ["airport terminal airplane", "airplane window sky", "university student travel"]),
    (("bách khoa", "đại học", "sinh viên", "tuyển sinh", "ngành học", "trường", "sat", "tsa", "hust"), ["university campus architecture", "college lecture hall students", "library study university"]),
    (("ngân hàng", "lãi suất", "tiền gửi", "giá vàng", "chứng khoán", "bất động sản", "kinh doanh", "lương"), ["finance banking office", "modern city skyscrapers", "business laptop desk"]),
    (("điện thoại", "iphone", "android", "laptop", "máy tính", "ssd", "phần mềm", "công nghệ", "wifi"), ["laptop computer workspace", "modern smartphone technology", "software coding screen"]),
    (("ca sĩ", "concert", "đêm nhạc", "sân khấu", "diễn viên", "phim", "nghệ sĩ", "sao việt"), ["concert stage lights", "music live performance", "cinema film production"]),
    (("bếp", "nấu ăn", "tủ lạnh", "chảo", "dọn nhà", "gia dụng", "máy nước nóng"), ["modern kitchen interior", "cozy clean living room", "home appliance minimal"]),
    (("sức khỏe", "bác sĩ", "bệnh viện", "giấc ngủ", "văn phòng", "thể dục"), ["healthy lifestyle morning", "modern hospital clinic", "office worker desk"]),
    (("tòa án", "phiên tòa", "xét xử", "khởi tố", "lừa đảo", "pháp luật", "cảnh sát"), ["courthouse architecture", "modern office building", "business contract desk"]),
    (("chung cư", "đô thị", "nhà đất", "căn hộ", "shophouse"), ["modern apartment building", "urban street city", "interior design room"]),
)


def extract_visual_keywords(item: dict) -> list[str]:
    """Generate 2-3 clean English stock-photo search queries matching the article topic."""
    haystack = " ".join([item.get("title", ""), item.get("summary", "")]).lower()
    queries: list[str] = []
    for triggers, kw_list in _TOPIC_IMAGE_KEYWORDS:
        if any(re.search(rf"(?<!\w){re.escape(t)}(?!\w)", haystack) for t in triggers):
            for kw in kw_list:
                if kw not in queries:
                    queries.append(kw)
        if len(queries) >= 3:
            break
    if not queries:
        queries = (
            ["modern lifestyle technology", "minimal clean workspace"]
            if item.get("track") == "huong_a"
            else ["modern city street", "news studio media"]
        )
    return queries[:3]


def _format_two_line_upper(text: str) -> str:
    words = text.split()
    if len(words) <= 4 or len(text) <= 26:
        return " ".join(words).upper()
    target = len(text) // 2
    best_idx = len(words) // 2
    best_diff = 999
    running = 0
    for idx in range(1, len(words)):
        running += len(words[idx - 1]) + (1 if idx > 1 else 0)
        diff = abs(running - target)
        if diff < best_diff:
            best_diff = diff
            best_idx = idx
    return f"{' '.join(words[:best_idx]).upper()}\\N{' '.join(words[best_idx:]).upper()}"


_TRAILING_LOCATION_RE = re.compile(
    r"(?:\s+(?:tại|ở|trên|khu\s+vực|địa\s+bàn|tỉnh|thành\s+phố|tp\.?|quận|huyện|thị\s+xã)\s+[A-ZĐÂĂÊÔƠƯ][^\n]{1,34}"
    r"|\s+(?:[A-ZĐÂĂÊÔƠƯ][\wÀ-ỹ.-]*\s+){1,3}[A-ZĐÂĂÊÔƠƯ][\wÀ-ỹ.-]*)$"
)
_LEADING_FILLER_RE = re.compile(
    r"^(?:thông\s+tin\s+mới(?:\s+nhất)?\s+về(?:\s+dự\s+án)?|chi\s+tiết\s+về|hé\s+lộ\s+thông\s+tin|cận\s+cảnh)\s+",
    re.IGNORECASE,
)


def make_banner_title(title: str, max_chars: int = 72) -> tuple[str, int]:
    """Format a 1-2 line TopHook header, preferring compact scaling and preserving trailing province/proper-noun phrases."""
    clean = re.sub(r"\s+", " ", (title or "")).strip()
    # Remove trailing paper-series suffixes like '- Bài 1', '- Kỳ 1: ...', ': Phần 2'
    clean = re.sub(r"\s*[-–—:,]\s*(?:bài|kỳ|phần|tập)\s*\d+\b.*$", "", clean, flags=re.IGNORECASE).strip()
    clean = clean.rstrip(":-–—, ").strip()
    if not clean:
        return "", 46

    # Keep full title intact up to 86 chars by gently stepping down font size instead of truncating locations/nouns
    if len(clean) <= 52:
        return _format_two_line_upper(clean), 46
    if len(clean) <= max_chars:
        return _format_two_line_upper(clean), 40
    if len(clean) <= 86:
        return _format_two_line_upper(clean), 36

    # Strip redundant lead-in fluff if doing so keeps the whole core headline (including ending province) under 86 chars
    trimmed_lead = _LEADING_FILLER_RE.sub("", clean).strip()
    if trimmed_lead and len(trimmed_lead) <= 86:
        font_sz = 46 if len(trimmed_lead) <= 52 else (40 if len(trimmed_lead) <= max_chars else 36)
        return _format_two_line_upper(trimmed_lead), font_sz

    # Protect trailing location / proper noun tail (e.g. 'thành phố Đồng Nai', 'tại TP.HCM') by trimming middle filler words
    loc_match = _TRAILING_LOCATION_RE.search(clean)
    if loc_match:
        tail = loc_match.group(0).strip()
        head_source = trimmed_lead[:-len(tail)].strip() if trimmed_lead.endswith(tail) else clean[: loc_match.start()].strip()
        budget_for_head = 80 - len(tail)
        if budget_for_head >= 24 and head_source:
            head_words = head_source.split()
            kept_head: list[str] = []
            cur_len = 0
            for w in head_words:
                add = len(w) + (1 if kept_head else 0)
                if cur_len + add > budget_for_head and kept_head:
                    break
                kept_head.append(w)
                cur_len += add
            if kept_head:
                merged = f"{' '.join(kept_head).rstrip(',:-–— ')} {tail}"
                return _format_two_line_upper(merged), 36

    # Fallback >86 chars without a trailing proper-noun tail: cut cleanly at non-hyphen punctuation, else word boundary
    sub = clean[:84]
    best_cut = -1
    for sep in (",", ":", "–", ";"):
        idx = sub.rfind(sep)
        if idx >= 36:
            best_cut = max(best_cut, idx)
    if best_cut != -1:
        chosen = sub[:best_cut].rstrip(",:-–—; ").strip()
        if chosen:
            font_sz = 46 if len(chosen) <= 52 else (40 if len(chosen) <= max_chars else 36)
            return _format_two_line_upper(chosen), font_sz

    words = clean.split()
    picked: list[str] = []
    cur_len = 0
    for w in words:
        add = len(w) + (1 if picked else 0)
        if cur_len + add > 80 and picked:
            break
        picked.append(w)
        cur_len += add
    return _format_two_line_upper(" ".join(picked)), 36


_BANNED_SPAM_HASHTAGS = frozenset({"#fyp", "#fypシ", "#viral", "#tiktok"})

_TOPIC_HASHTAG_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("giá xăng", "xăng dầu", "xăng ron", "e5 ron"), ("#giaxangdau", "#xangdau")),
    (("giá dầu", "dầu thô", "dầu brent", "xăng dầu", "dầu hỏa", "dầu diesel"), ("#giadau",)),
    (("giá điện", "tiền điện", "giá bán lẻ điện", "evn"), ("#giadien",)),
    (("giá vàng", "vàng sjc", "vàng 9999"), ("#giavang", "#taichinh")),
    (("bụi mịn", "ô nhiễm", "không khí", "aqi", "pm2.5"), ("#khongkhi",)),
    (("sức khỏe", "giảm cân", "mỡ máu", "tiểu đường", "giấc ngủ", "mất ngủ", "cổ vai gáy", "bác sĩ"), ("#suckhoe",)),
    (("điện thoại", "iphone", "samsung", "ai", "chatgpt", "openai", "công nghệ", "laptop", "sạc", "pin"), ("#congnghe",)),
    (("thời tiết", "rét", "mưa", "bão", "nồm", "nắng nóng", "tia uv"), ("#thoitiet",)),
    (("skincare", "làm đẹp", "dưỡng da", "mỹ phẩm"), ("#lamdep",)),
    (("gia dụng", "dọn nhà", "nhà bếp", "nấu ăn", "tết", "noel"), ("#giadung",)),
    (("luật", "nghị định", "quy định", "mức phạt", "thuế", "bảo hiểm"), ("#phapluat",)),
    (("ngân hàng", "chứng khoán", "lãi suất", "bất động sản", "doanh nghiệp"), ("#kinhte",)),
    (("bóng đá", "huy chương", "thể thao", "chung kết", "đại hội"), ("#thethao",)),
    (("đại học", "tuyển sinh", "học sinh", "sinh viên", "sat", "tsa", "hust"), ("#giaoduc",)),
)

_TITLE_STOPWORDS = frozenset(
    {
        "nhung",
        "trong",
        "ngoai",
        "duoc",
        "nhieu",
        "khong",
        "ngay",
        "hom",
        "qua",
        "mai",
        "tuan",
        "thang",
        "nam",
        "gio",
        "phut",
        "sang",
        "trua",
        "chieu",
        "toi",
        "dem",
        "vua",
        "hien",
        "dang",
        "cung",
        "nhu",
        "cua",
        "cho",
        "voi",
        "nay",
        "sau",
        "truoc",
        "tai",
        "ve",
        "tu",
        "den",
        "khi",
        "theo",
        "moi",
        "hon",
        "se",
        "la",
        "co",
        "va",
        "bi",
        "de",
    }
)


def _normalize_caption_platform(platform: str | None) -> str:
    norm = str(platform or "tiktok").strip().lower()
    if norm in ("youtube", "yt", "youtube_shorts"):
        return "youtube"
    if norm in ("facebook", "fb", "reels", "fb_reels"):
        return "facebook"
    return "tiktok"


def _phrase_to_hashtag(phrase: str) -> str:
    raw = (phrase or "").strip().lstrip("#")
    if not raw:
        return ""
    # Focus on the lead topic clause before ':' or '-' separators so headlines do not glue dangling tail fragments
    lead_clause = re.split(r"[:|–—]|(?:\s-\s)", raw, maxsplit=1)[0].strip()
    candidate_src = lead_clause if len(re.findall(r"[^\W\d_]{2,}", lead_clause)) >= 2 else raw
    norm = unicodedata.normalize("NFKD", candidate_src)
    ascii_str = norm.replace("đ", "d").replace("Đ", "D").encode("ascii", "ignore").decode("ascii").lower()
    ascii_str = re.sub(r"\b\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?\b", " ", ascii_str)
    ascii_str = re.sub(
        r"\b(?:hom nay|hom qua|ngay mai|sang nay|trua nay|chieu nay|toi nay|dem nay|moi nhat|vua qua|hien nay)\b",
        " ",
        ascii_str,
    )
    words = [
        w
        for w in re.findall(r"[a-z0-9]+", ascii_str)
        if len(w) >= 2 and not w.isdigit() and w not in _TITLE_STOPWORDS
    ]
    if not words:
        return ""
    parts: list[str] = []
    cur_len = 0
    for w in words[:3]:
        if parts and cur_len + len(w) > 18:
            break
        parts.append(w)
        cur_len += len(w)
    slug = "".join(parts)
    if len(slug) < 3:
        return ""
    tag = f"#{slug}"
    if tag in _BANNED_SPAM_HASHTAGS or tag in ("#tintuc", "#tinhot", "#xuhuong", "#shorts"):
        return ""
    return tag


def _clean_hashtags(
    raw_tags: list[str],
    item: dict,
    is_howto: bool = False,
    platform: str = "tiktok",
) -> list[str]:
    """Ensure 4-5 SEO hashtags with complete word boundaries, keeping #shorts ONLY for YouTube."""
    plat = _normalize_caption_platform(platform)
    source = (item.get("source") or "").lower()
    haystack = " ".join(
        [
            item.get("trend_keyword", ""),
            item.get("title", ""),
            item.get("product_hint", ""),
            item.get("summary", ""),
        ]
    ).lower()

    specific: list[str] = []
    for triggers, tags in _TOPIC_HASHTAG_RULES:
        if any(re.search(rf"(?<!\w){re.escape(t)}(?!\w)", haystack) for t in triggers):
            for tag in tags:
                if tag.lower() not in {t.lower() for t in specific}:
                    specific.append(tag)
                if len(specific) >= 3:
                    break
        if len(specific) >= 3:
            break

    trend_tag = _phrase_to_hashtag(item.get("trend_keyword", ""))
    if trend_tag and trend_tag.lower() not in {t.lower() for t in specific} and len(specific) < 3:
        specific.append(trend_tag)

    if len(specific) < 2:
        title_tag = _phrase_to_hashtag(item.get("title", ""))
        if title_tag and title_tag.lower() not in {t.lower() for t in specific}:
            specific.append(title_tag)

    cleaned: list[str] = []
    seen_low: set[str] = set()

    def _add(tag_val: str) -> None:
        t = tag_val.strip()
        if not t:
            return
        if not t.startswith("#"):
            t = f"#{t}"
        t_low = t.lower()
        if t_low in _BANNED_SPAM_HASHTAGS:
            return
        if t_low == "#shorts" and plat != "youtube":
            return
        if source != "vnexpress_giai_tri" and t_low == "#giaitri" and "giải trí" not in haystack:
            return
        if t_low not in seen_low:
            seen_low.add(t_low)
            cleaned.append(t)

    if plat == "tiktok" and item.get("matched_tiktok_hashtag"):
        matched_tt = re.sub(r"\s+", "", str(item.get("matched_tiktok_hashtag") or "").strip())
        if matched_tt:
            _add(matched_tt)

    for t in specific[:3]:
        _add(t)
    for t in raw_tags:
        _add(t)

    if item.get("track") == "huong_a" and is_howto:
        fallback_pool = ["#meovat", "#doisong", "#xuhuong", "#tintuc", "#kienthuc"]
    else:
        fallback_pool = ["#tintuc", "#xuhuong", "#tinhot", "#tinmoi", "#capnhat"]
    if plat == "youtube":
        fallback_pool = [*fallback_pool[:-1], "#shorts"]

    for fb in fallback_pool:
        if len(cleaned) >= 5:
            break
        _add(fb)

    return cleaned[:4] if plat == "facebook" else cleaned[:5]


def _default_hashtags(item: dict, is_howto: bool = False, platform: str = "tiktok") -> list[str]:
    track = item.get("track", "huong_b")
    source = (item.get("source") or "").lower()
    if track == "huong_a":
        base = ["#meovat", "#doisong", "#xuhuong", "#tintuc"] if is_howto else ["#doisong", "#gocnhin", "#xuhuong", "#tintuc"]
    elif source == "vnexpress_giai_tri":
        base = ["#giaitri", "#tinhot", "#xuhuong", "#tintuc", "#tinmoi"]
    else:
        base = ["#tintuc", "#xuhuong", "#tinhot", "#tinmoi"]
    return _clean_hashtags(base, item, is_howto=is_howto, platform=platform)


def _clean_caption_text(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    return re.sub(
        r"(?<!\.)\.(?=\s+[a-zàáảãạăằắẳẵặâầấẩẫậđèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵ])",
        ",",
        cleaned,
    )


def _build_factual_hook(item: dict, title: str) -> tuple[str, bool]:
    """Build direct <2s opening hook, weaving trend_keyword naturally when helpful and zero clickbait fabrication."""
    track = item.get("track", "huong_b")
    is_howto = _is_howto_article(item)
    trend_kw = clean_spoken_segment((item.get("trend_keyword") or "").lstrip("#"))

    lead_title = title
    if (
        trend_kw
        and len(trend_kw) >= 3
        and not trend_kw.isdigit()
        and trend_kw.lower() not in title.lower()
        and _token_overlap_ratio(trend_kw, title) < 0.65
    ):
        lead_title = f"Chủ đề {trend_kw}: {title}"

    if track == "huong_a" and is_howto:
        if re.match(r"^(?:\d+|vì sao|tại sao|cách|mẹo|đừng|chủ đề)\b", lead_title, re.I):
            hook = f"{lead_title}."
        else:
            hook = f"Mẹo cần biết: {lead_title}."
    else:
        hook = f"{lead_title}."
    return hook, is_howto


def _finalize_factual_script(
    item: dict,
    hook: str,
    initial_body: str,
    fallback_pool: str,
    matched_product: dict | None,
    used_ctas: set[str] | None,
    is_howto: bool,
    generator: str,
    cfg: dict | None = None,
    persist_cta: bool = True,
) -> dict:
    track = item.get("track", "huong_b")
    question_stem = _select_question_stem(
        track, matched_product, is_howto=is_howto, used_ctas=used_ctas, item=item
    )
    prefix_idx = _advance_news_prefix_index(persist=persist_cta)
    cta = _compose_platform_cta(question_stem, platform="tiktok", prefix_idx=prefix_idx, cfg=cfg)
    hook_c, body_c, cta_c = _enforce_word_budget(hook, initial_body, cta, fallback_pool)

    title_clean = _clean_caption_text(item.get("title", ""))
    return {
        "hook": hook_c,
        "body": body_c,
        "cta": cta_c,
        "question_stem": question_stem,
        "prefix_idx": prefix_idx,
        "title": title_clean,
        "description": _extract_caption_description(item, title_clean),
        "hashtags": _default_hashtags(item, is_howto=is_howto),
        "image_keywords": extract_visual_keywords(item),
        "generator": generator,
    }


def _build_template_script(
    item: dict,
    matched_product: dict | None,
    used_ctas: set[str] | None = None,
    cfg: dict | None = None,
    persist_cta: bool = True,
) -> dict:
    """Lightweight CPU/RAM-friendly script generator (<50MB RAM) that opens straight into the topic in <2s."""
    title = clean_spoken_segment(item.get("title", ""))
    raw_excerpt = clean_spoken_segment(item.get("body_excerpt") or item.get("summary") or title)
    excerpt = _drop_duplicate_lead_sentence(title, raw_excerpt)
    hook, is_howto = _build_factual_hook(item, title)
    return _finalize_factual_script(
        item,
        hook=hook,
        initial_body=excerpt,
        fallback_pool=excerpt,
        matched_product=matched_product,
        used_ctas=used_ctas,
        is_howto=is_howto,
        generator="template",
        cfg=cfg,
        persist_cta=persist_cta,
    )


def _build_extractive_script(
    item: dict,
    matched_product: dict | None,
    used_ctas: set[str] | None = None,
    cfg: dict | None = None,
    persist_cta: bool = True,
) -> dict:
    """Fact-locked extractive script: prioritizes Sapo + concrete domestic result figures within 90-130 TTS words."""
    track = item.get("track", "huong_b")
    title = clean_spoken_segment(item.get("title", ""))
    hook, is_howto = _build_factual_hook(item, title)
    question_stem = _select_question_stem(
        track, matched_product, is_howto=is_howto, used_ctas=used_ctas, item=item
    )
    sample_cta = _compose_platform_cta(question_stem, platform="facebook", prefix_idx=0, cfg=cfg)
    fixed_tts_words = len(normalize_for_tts(f"{hook} {sample_cta}".strip()).split())
    target_body_max = max(45, (MAX_WORDS - 2) - fixed_tts_words)

    candidate_sentences, sapo_count = _collect_article_sentences(item, title)
    if not candidate_sentences:
        fallback_seed = clean_spoken_segment(item.get("sapo") or item.get("body_excerpt") or item.get("summary") or title)
        candidate_sentences = _split_sentences(fallback_seed) or ([fallback_seed] if fallback_seed else [])
        sapo_count = 1 if candidate_sentences else 0

    ranked = sorted(
        enumerate(candidate_sentences),
        key=lambda pair: _score_news_sentence(pair[1], pair[0], sapo_count=sapo_count, track=track),
        reverse=True,
    )

    picked_indices: list[int] = []
    cur_body_tts = 0
    for idx, sent in ranked:
        sent_tts_words = len(normalize_for_tts(sent).split())
        if not picked_indices and sent_tts_words <= target_body_max + 8:
            picked_indices.append(idx)
            cur_body_tts += sent_tts_words
            continue
        if cur_body_tts + sent_tts_words <= target_body_max:
            picked_indices.append(idx)
            cur_body_tts += sent_tts_words
        if cur_body_tts + fixed_tts_words >= MAX_WORDS - 10:
            break

    if not picked_indices and candidate_sentences:
        picked_indices = [ranked[0][0]]

    picked_set = set(picked_indices)
    ordered_picked = [candidate_sentences[i] for i in sorted(picked_indices)]
    remaining_ranked = [sent for idx, sent in ranked if idx not in picked_set]

    initial_body = " ".join(ordered_picked).strip()
    fallback_pool = " ".join([*ordered_picked, *remaining_ranked]).strip() or title
    return _finalize_factual_script(
        item,
        hook=hook,
        initial_body=initial_body,
        fallback_pool=fallback_pool,
        matched_product=matched_product,
        used_ctas=used_ctas,
        is_howto=is_howto,
        generator="extractive",
        cfg=cfg,
        persist_cta=persist_cta,
    )


def _extract_json_obj(raw_text: str) -> dict:
    text = (raw_text or "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            raise
        return json.loads(match.group(0))


def _generate_with_ollama(
    item: dict,
    cfg: dict,
    matched_product: dict | None,
    used_ctas: set[str] | None = None,
) -> dict:
    """Generate structured JSON script via local Ollama and unload VRAM immediately (keep_alive=0)."""
    ollama_cfg = cfg.get("ollama", {})
    base_url = ollama_cfg.get("base_url", "http://localhost:11434").rstrip("/")
    model = ollama_cfg.get("model", "qwen2.5:3b")
    keep_alive = ollama_cfg.get("keep_alive", 0)
    timeout = int(ollama_cfg.get("timeout", 60))

    track = item.get("track", "huong_b")
    cta_hint = (
        f"CTA bắt buộc dẫn về sản phẩm: {matched_product['cta']}"
        if matched_product
        else "CTA chỉ đặt câu hỏi mở tự nhiên theo ngữ cảnh bài báo, TUYỆT ĐỐI KHÔNG dùng từ khóa 'follow ngay', 'thả tim', 'like share', 'comment số 1'."
    )
    track_rule = (
        "Riêng với Hướng A (mẹo/hướng dẫn), phần body BẮT BUỘC phải trích hoặc rút ra ít nhất 1 hành động, cách xử lý hoặc mẹo cụ thể để người xem làm theo ngay (không chỉ kể lại lỗi/sự việc suông)."
        if track == "huong_a"
        else "Với Hướng B (tin tức/xu hướng), tóm gọn diễn biến chính hấp dẫn, không bịa chi tiết ngoài bài."
    )

    trend_line = f"Từ khóa xu hướng: {item['trend_keyword']}\n" if item.get("trend_keyword") else ""
    prompt = (
        "Bạn là biên kịch video ngắn TikTok/Shorts tiếng Việt 25-35 giây.\n"
        "Dựa CHỈ trên dữ liệu thật dưới đây (không tự bịa số liệu/tên riêng), hãy trả về DUY NHẤT 1 JSON object hợp lệ:\n"
        "QUY TẮC BẮT BUỘC CHỐNG BỊA ĐẶT:\n"
        "- Chỉ tóm tắt/diễn đạt lại đúng các sự kiện, số liệu, thời gian đã nêu rõ trong Tiêu đề gốc và Nội dung gốc.\n"
        "- TUYỆT ĐỐI KHÔNG tự suy diễn bối cảnh (như 'trong buổi ra mắt', 'chính thức công bố') và KHÔNG biến tin đồn, dự báo, kỳ vọng hoặc khảo sát thành sự kiện đã xảy ra.\n"
        "{\n"
        '  "hook": "1 câu mở đầu gây tò mò trong 2 giây đầu (10-16 từ, đi thẳng vào chủ đề, không ghi chữ Hook, không emoji)",\n'
        '  "body": "phần nội dung chính câu ngắn dễ đọc (55-80 từ, không markdown, không đánh số)",\n'
        '  "cta": "1 câu kết ngắn gọn (12-20 từ)",\n'
        '  "title": "tiêu đề ngắn hấp dẫn để đăng bài",\n'
        '  "description": "mô tả ngắn 1 câu",\n'
        '  "hashtags": ["#tukhoachinh", "#chude", "#xuhuong", "#tintuc", "#shorts"],\n'
        '  "image_keywords": ["2-3 cum tu khoa tieng Anh ngan de tim anh minh hoa"]\n'
        "}\n"
        f"Hướng kênh: {track}. {track_rule} {cta_hint}\n"
        f"{trend_line}"
        f"Tiêu đề gốc: {item.get('title', '')}\n"
        f"Nội dung gốc: {item.get('body_excerpt', '')}\n"
    )

    resp = requests.post(
        f"{base_url}/api/generate",
        json={
            "model": model,
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "keep_alive": keep_alive,
            "options": {"temperature": 0.2, "num_predict": 450},
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    data = _extract_json_obj(resp.json().get("response", ""))

    is_howto = _is_howto_article(item)
    fallback_excerpt = _drop_duplicate_lead_sentence(
        item.get("title", ""), item.get("body_excerpt") or item.get("summary") or ""
    )
    raw_cta = data.get("cta") or ""
    if matched_product:
        raw_cta = matched_product["cta"]
    elif raw_cta:
        raw_cta = _strip_existing_channel_prefix(raw_cta)
        if not raw_cta or (used_ctas is not None and any(raw_cta.lower() in u.lower() for u in used_ctas)):
            raw_cta = _select_question_stem(
                track, matched_product, is_howto=is_howto, used_ctas=used_ctas, item=item
            )
    else:
        raw_cta = _select_question_stem(
            track, matched_product, is_howto=is_howto, used_ctas=used_ctas, item=item
        )

    prefix_idx = _advance_news_prefix_index()
    primary_cta = _compose_platform_cta(raw_cta, platform="tiktok", prefix_idx=prefix_idx, cfg=cfg)
    if used_ctas is not None:
        used_ctas.add(primary_cta)

    hook_c, body_c, cta_c = _enforce_word_budget(
        data.get("hook") or item.get("title", ""),
        data.get("body") or fallback_excerpt,
        primary_cta,
        fallback_excerpt,
    )

    raw_tags = [t.strip() for t in (data.get("hashtags") or []) if isinstance(t, str) and t.strip()]
    tags = _clean_hashtags(raw_tags, item, is_howto=is_howto)

    title_clean = _clean_caption_text(data.get("title") or item.get("title", ""))
    desc_raw = _clean_caption_text(data.get("description") or "")
    desc_clean = (
        desc_raw
        if desc_raw and _token_overlap_ratio(title_clean, desc_raw) <= 0.75
        else _extract_caption_description(item, title_clean)
    )

    raw_kws = data.get("image_keywords")
    kw_list: list[str] = []
    if isinstance(raw_kws, list):
        for kw in raw_kws:
            if isinstance(kw, str):
                cleaned_kw = re.sub(r"[^A-Za-z0-9\s-]", " ", kw).strip()
                cleaned_kw = re.sub(r"\s+", " ", cleaned_kw)
                if 2 <= len(cleaned_kw) <= 45:
                    kw_list.append(cleaned_kw)
    if not kw_list:
        kw_list = extract_visual_keywords(item)

    return {
        "hook": hook_c,
        "body": body_c,
        "cta": cta_c,
        "question_stem": raw_cta,
        "prefix_idx": prefix_idx,
        "title": title_clean,
        "description": desc_clean,
        "hashtags": tags,
        "image_keywords": kw_list[:3],
        "generator": f"ollama:{model}",
    }


def _generate_with_playwright(item: dict, matched_product: dict | None) -> dict:
    """Optional Playwright hook for Laptop web-AI workflow; falls back safely if unavailable."""
    try:
        import playwright  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("Chưa cài playwright trong .venv") from exc
    raise RuntimeError("Chế độ Playwright cần cấu hình phiên web AI riêng; chuyển về template an toàn.")


def format_caption_txt(
    item: dict,
    script_data: dict,
    matched_product: dict | None,
    cfg: dict | None = None,
    platform: str = "tiktok",
) -> str:
    """Build platform-tailored caption_tiktok.txt or caption_fb.txt keeping natural Vietnamese formatting."""
    plat = _normalize_caption_platform(platform)
    default_pool = ["#tinhot", "#xuhuong", "#tintuc", "#tinmoi"] + (["#shorts"] if plat == "youtube" else ["#capnhat"])
    raw_tags = list(script_data.get("hashtags") or default_pool)
    plat_tags = [
        t
        for t in raw_tags
        if t.lower() not in _BANNED_SPAM_HASHTAGS and (plat == "youtube" or t.lower() != "#shorts")
    ]
    if plat == "facebook":
        for fb_tag in ["#xuhuong", "#tintuc", "#tinhot", "#tinmoi"]:
            if len(plat_tags) >= 4:
                break
            if fb_tag.lower() not in {t.lower() for t in plat_tags}:
                plat_tags.append(fb_tag)
        plat_tags = plat_tags[:4]
    else:
        for tt_tag in default_pool:
            if len(plat_tags) >= 5:
                break
            if tt_tag.lower() not in {t.lower() for t in plat_tags}:
                plat_tags.append(tt_tag)
        plat_tags = plat_tags[:5]
    hashtags_str = " ".join(plat_tags)

    track = item.get("track", "huong_b")
    plat_cta_cfg = _get_platform_cta_cfg(cfg, "facebook" if plat == "facebook" else "tiktok")
    caption_footer = str(plat_cta_cfg["caption_footer"]).strip()
    raw_question = str(script_data.get("question_stem") or script_data.get("cta") or "").strip()
    pure_question = _strip_existing_channel_prefix(raw_question).strip()
    pure_question = re.sub(
        r"^(?:câu\s+hỏi\s+(?:tương\s+tác|thảo\s+luận)|gợi\s+ý\s+thảo\s+luận)\s*:\s*",
        "",
        pure_question,
        flags=re.IGNORECASE,
    ).strip()
    if pure_question:
        pure_question = pure_question[0].upper() + pure_question[1:]

    if track == "huong_a" and matched_product:
        pinned_comment = (
            f"{matched_product['cta']}\n"
            f"Sản phẩm gợi ý: {matched_product['product_name']}\n"
            f"Link Affiliate: {matched_product['affiliate_link']}"
        )
    elif track == "huong_a":
        pinned_comment = (
            "[Chưa khớp sản phẩm - tự chọn link hoặc để trống]\n"
            f"{pure_question}"
        )
    else:
        pinned_comment = pure_question

    comment_block_title = "GỢI Ý THẢO LUẬN" if plat == "facebook" else "BÌNH LUẬN GHIM"
    return (
        f"TIÊU ĐỀ:\n{script_data.get('title', item.get('title', ''))}\n\n"
        f"MÔ TẢ:\n{script_data.get('description', item.get('summary', ''))}\n\n"
        f"HASHTAGS:\n{hashtags_str}\n\n"
        f"{comment_block_title}:\n{pinned_comment}\n\n"
        f"NGUỒN THAM KHẢO:\n{item.get('url', '')}\n\n"
        f"{caption_footer}\n"
    )


def _assemble_script_package(
    item: dict,
    script_data: dict,
    matched_product: dict | None,
    question_stem: str,
    prefix_idx: int,
    config: dict,
    export_platforms: list[str],
    used_ctas: set[str] | None = None,
    platform_tags_override: dict[str, list[str]] | None = None,
    enforce_budget: bool = True,
) -> dict:
    """Assemble dual-platform scripts, normalized TTS text, captions, and banner metadata."""
    platforms_pkg: dict[str, dict] = {}
    max_cta_words = 0
    for plat in ("tiktok", "facebook"):
        p_cta = clean_spoken_segment(
            _compose_platform_cta(question_stem, platform=plat, prefix_idx=int(prefix_idx), cfg=config)
        )
        max_cta_words = max(max_cta_words, len(p_cta.split()))
        platforms_pkg[plat] = {"cta": p_cta}

    body_display = " ".join(part for part in (script_data.get("hook", ""), script_data.get("body", "")) if part).strip()
    if enforce_budget and script_data.get("body"):
        longest_cta = max((v["cta"] for v in platforms_pkg.values()), key=lambda s: len(s.split()))
        for _ in range(10):
            probe_tts = normalize_for_tts(f"{body_display} {longest_cta}".strip())
            tts_words = probe_tts.split()
            if len(tts_words) <= MAX_WORDS:
                break
            excess = max(1, len(tts_words) - MAX_WORDS)
            body_words = script_data["body"].split()
            if len(body_words) <= excess + 20:
                break
            script_data["body"] = _trim_text_cleanly(
                script_data["body"],
                len(body_words) - excess,
                min_words_preferred=max(20, MIN_WORDS - len(script_data.get("hook", "").split()) - max_cta_words),
            )
            body_display = " ".join(part for part in (script_data.get("hook", ""), script_data.get("body", "")) if part).strip()

    body_tts = normalize_for_tts(body_display)
    is_howto_flag = _is_howto_article(item)
    for plat, p_data in platforms_pkg.items():
        p_cta = p_data["cta"]
        p_disp = f"{body_display} {p_cta}".strip()
        p_tts = normalize_for_tts(p_disp)
        p_cta_tts = normalize_for_tts(p_cta)
        raw_tags_for_plat = (
            list(platform_tags_override[plat])
            if platform_tags_override and platform_tags_override.get(plat)
            else list(script_data.get("hashtags") or [])
        )
        plat_tags = _clean_hashtags(
            raw_tags_for_plat,
            item,
            is_howto=is_howto_flag,
            platform=plat,
        )
        p_script_copy = {**script_data, "cta": p_cta, "question_stem": question_stem, "hashtags": plat_tags}
        p_caption = format_caption_txt(item, p_script_copy, matched_product, cfg=config, platform=plat)
        p_data.update(
            {
                "display_text": p_disp,
                "tts_text": p_tts,
                "cta_tts_text": p_cta_tts,
                "tts_word_count": len(p_tts.split()),
                "caption_txt": p_caption,
                "hashtags": plat_tags,
            }
        )
        if used_ctas is not None and plat in export_platforms:
            used_ctas.add(p_cta)

    primary_plat = export_platforms[0]
    primary_data = platforms_pkg[primary_plat]
    raw_title = (script_data.get("title") or item.get("title", "")).strip()
    banner_seed = (
        (script_data.get("description") or item.get("summary") or raw_title).strip()
        if len(raw_title.split()) <= 3
        else raw_title
    )
    banner_title, banner_font_size = make_banner_title(banner_seed)
    return {
        "hook": script_data.get("hook", ""),
        "body": script_data.get("body", ""),
        "cta": primary_data["cta"],
        "question_stem": question_stem,
        "title": raw_title,
        "description": script_data.get("description", ""),
        "body_display_text": body_display,
        "body_tts_text": body_tts,
        "platforms": platforms_pkg,
        "export_platforms": export_platforms,
        "banner_title": banner_title,
        "banner_font_size": banner_font_size,
        "display_text": primary_data["display_text"],
        "tts_text": primary_data["tts_text"],
        "tts_word_count": primary_data["tts_word_count"],
        "caption_txt": primary_data["caption_txt"],
        "image_keywords": script_data.get("image_keywords") or extract_visual_keywords(item),
        "matched_product": matched_product,
        "generator": script_data.get("generator", "extractive"),
    }


def generate_script_package(
    item: dict,
    cfg: dict | None = None,
    catalog: dict | None = None,
    used_ctas: set[str] | None = None,
    persist_cta: bool = True,
) -> dict:
    """Produce shared body + per-platform TikTok/Facebook scripts, normalized TTS text, and captions."""
    config = cfg or load_config()
    aff_catalog = catalog if catalog is not None else load_affiliate_catalog()
    export_platforms = resolve_export_platforms(config)

    matched_product = match_affiliate_product(item, aff_catalog)
    mode = resolve_script_mode(config)

    if mode == "ollama":
        try:
            script_data = _generate_with_ollama(item, config, matched_product, used_ctas=used_ctas)
        except Exception as exc:
            logger.warning(f"[!] Lỗi Ollama ({exc}), tự chuyển về extractive an toàn.")
            script_data = _build_extractive_script(
                item, matched_product, used_ctas=used_ctas, cfg=config, persist_cta=persist_cta
            )
    elif mode == "playwright":
        try:
            script_data = _generate_with_playwright(item, matched_product)
        except Exception as exc:
            logger.warning(f"[!] Fallback từ Playwright sang extractive ({exc}).")
            script_data = _build_extractive_script(
                item, matched_product, used_ctas=used_ctas, cfg=config, persist_cta=persist_cta
            )
    elif mode == "template":
        script_data = _build_template_script(
            item, matched_product, used_ctas=used_ctas, cfg=config, persist_cta=persist_cta
        )
    else:
        script_data = _build_extractive_script(
            item, matched_product, used_ctas=used_ctas, cfg=config, persist_cta=persist_cta
        )

    question_stem = script_data.get("question_stem") or _strip_existing_channel_prefix(script_data["cta"])
    prefix_idx = int(script_data.get("prefix_idx") or 0)
    return _assemble_script_package(
        item=item,
        script_data=script_data,
        matched_product=matched_product,
        question_stem=question_stem,
        prefix_idx=prefix_idx,
        config=config,
        export_platforms=export_platforms,
        used_ctas=used_ctas,
        enforce_budget=True,
    )


def _parse_hashtag_input(raw: list[str] | str | None) -> list[str]:
    if isinstance(raw, str):
        tokens = re.split(r"[\s,;]+", raw.strip())
    elif isinstance(raw, list):
        tokens = [str(x).strip() for x in raw]
    else:
        return []
    out: list[str] = []
    for t in tokens:
        t_clean = t.strip().lstrip("#")
        if t_clean:
            out.append(f"#{t_clean}")
    return out


def build_script_package_from_draft(
    item: dict,
    title: str = "",
    narration_text: str = "",
    description_text: str = "",
    cta_question: str = "",
    hashtags_tiktok: list[str] | str | None = None,
    hashtags_fb: list[str] | str | None = None,
    cfg: dict | None = None,
    catalog: dict | None = None,
) -> dict:
    """Build a synchronized dual-platform script package from user-edited Draft & Edit modal fields."""
    config = cfg or load_config()
    aff_catalog = catalog if catalog is not None else load_affiliate_catalog()
    export_platforms = resolve_export_platforms(config)
    matched_product = match_affiliate_product(item, aff_catalog)

    title_clean = _clean_caption_text(title or item.get("title", "")) or item.get("title", "")
    item_for_build = {**item, "title": title_clean}

    narration_clean = clean_spoken_segment(narration_text or "")
    sents = _split_sentences(narration_clean)
    if len(sents) >= 2:
        hook_part = sents[0]
        body_part = " ".join(sents[1:]).strip()
    else:
        hook_part = narration_clean
        body_part = ""

    raw_q = _strip_existing_channel_prefix(cta_question or "")
    if not raw_q:
        raw_q = _select_question_stem(
            item_for_build.get("track", "huong_b"),
            matched_product,
            is_howto=_is_howto_article(item_for_build),
            item=item_for_build,
        )

    tt_tags = _parse_hashtag_input(hashtags_tiktok)
    fb_tags = _parse_hashtag_input(hashtags_fb)
    default_tags = _default_hashtags(item_for_build, is_howto=_is_howto_article(item_for_build))

    desc_clean = _clean_caption_text(description_text or "") or _extract_caption_description(item_for_build, title_clean)
    script_data = {
        "hook": hook_part,
        "body": body_part,
        "cta": raw_q,
        "question_stem": raw_q,
        "title": title_clean,
        "description": desc_clean,
        "hashtags": tt_tags or default_tags,
        "image_keywords": extract_visual_keywords(item_for_build),
        "generator": "draft_edited",
    }
    prefix_idx = _advance_news_prefix_index(persist=True)
    return _assemble_script_package(
        item=item_for_build,
        script_data=script_data,
        matched_product=matched_product,
        question_stem=raw_q,
        prefix_idx=prefix_idx,
        config=config,
        export_platforms=export_platforms,
        platform_tags_override={"tiktok": tt_tags or default_tags, "facebook": fb_tags or tt_tags or default_tags},
        enforce_budget=False,
    )


def main() -> None:
    from modules.collector import collect_batch

    cfg = load_config()
    catalog = load_affiliate_catalog()
    mode = resolve_script_mode(cfg)
    logger.info(f"[*] Đang chạy Module 2 (Script Writer | script_mode={mode})...")

    items = collect_batch(cfg)
    if not items:
        logger.warning("[!] Không có bài nào từ Module 1 để viết kịch bản.")
        return

    for idx, item in enumerate(items, start=1):
        pkg = generate_script_package(item, cfg, catalog)
        aff_label = pkg["matched_product"]["id"] if pkg["matched_product"] else "Không khớp / Không ép CTA"
        logger.info(
            f"\n=== [{idx}/{len(items)}] {item['track']} | {pkg['generator']} | "
            f"Affiliate={aff_label} | TTS words={pkg['tts_word_count']} ==="
        )
        logger.info(f"HOOK: {pkg['hook']}")
        logger.info(f"TTS_TEXT: {pkg['tts_text']}")
        logger.info(f"CAPTION PREVIEW:\n{pkg['caption_txt'].strip()}")


if __name__ == "__main__":
    main()

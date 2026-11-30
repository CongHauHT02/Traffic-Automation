"""Module 2: Hybrid script writer (Ollama PC / Template & optional Playwright Laptop), Vietnamese TTS normalizer, and Affiliate caption generator."""

from __future__ import annotations

import json
import random
import re
from pathlib import Path

import requests

from modules import BASE_DIR, get_logger, load_config

DEFAULT_AFFILIATE_PATH = BASE_DIR / "config" / "affiliate_catalog.json"

MIN_WORDS = 85
MAX_WORDS = 125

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


def normalize_for_tts(text: str) -> str:
    """Normalize Vietnamese abbreviations, currency shorthand, dates, times, and percentages for TTS ONLY."""
    if not text:
        return ""

    out = text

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
        (r"\bPGS\.?\s*TS\b", "phó giáo sư tiến sĩ", 0),
        (r"\bPGS\b", "phó giáo sư", 0),
        (r"\bBS\.(?=\s+[A-ZĐÂĂÊÔƠƯa-zà-ỹ])|\bBS\b", "bác sĩ", 0),
        (r"\bMXH\b", "mạng xã hội", 0),
        (r"\bCLB\b", "câu lạc bộ", 0),
        (r"\bGD\s*[&\-]\s*ĐT\b", "giáo dục và đào tạo", 0),
        (r"\bIT\b", "ai ti", 0),
    ]
    for pattern, repl, flags in abbr_replacements:
        out = re.sub(pattern, repl, out, flags=flags)

    # 2. Dates: dd/mm/yyyy, dd-mm-yyyy, dd/mm and contextual dd-mm (e.g. 'tối 29-11', 'từ 29-11 đến 4-12')
    def _repl_full_date(m: re.Match) -> str:
        prefix = m.group(1) or ""
        d, mo, y = int(m.group(2)), int(m.group(3)), int(m.group(4))
        if 1 <= d <= 31 and 1 <= mo <= 12:
            return f"{prefix}ngày {d} tháng {mo} năm {y}"
        return m.group(0)

    def _repl_short_date(m: re.Match) -> str:
        prefix_word = (m.group(1) or "").strip()
        spacing = m.group(2) or ""
        d, sep, mo = int(m.group(3)), m.group(4), int(m.group(5))
        if d == 24 and mo == 7 and sep == "/":
            return m.group(0)
        if not (1 <= d <= 31 and 1 <= mo <= 12):
            return m.group(0)
        # Hyphenated dd-mm MUST have a time/date context word so ranges like 25-35 or 10-12 stay numeric ranges.
        if sep == "-" and not prefix_word:
            return m.group(0)
        # Slash dd/mm with d <= 12 (e.g. 10/10, 2/9) also requires a date context word.
        if sep == "/" and d <= 12 and not prefix_word:
            return m.group(0)
        if prefix_word.lower() in ("ngày", "hôm"):
            prefix_label = f"{prefix_word} " if prefix_word.lower() == "hôm" else "ngày "
            return f"{prefix_label}{d} tháng {mo}"
        prefix_out = f"{prefix_word}{spacing}" if prefix_word else spacing
        return f"{prefix_out}ngày {d} tháng {mo}"

    out = re.sub(r"(?i)(?:\bngày\s+)?(\s*)(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b", _repl_full_date, out)
    out = re.sub(
        r"(?i)(?:\b(ngày|tối|sáng|chiều|đêm|hôm|từ|đến|mùng|hạn|đợt|kỳ|vào|lịch)(\s+))?(\d{1,2})([/-])(\d{1,2})\b"
        r"(?!\s*(?:tuổi|năm|giờ|phút|giây|ngày|tháng|tuần|người|triệu|nghìn|tỷ|%|k\b|w\b|kw\b|m2|m²|cm|mm|kg|lít|m\b))",
        _repl_short_date,
        out,
    )
    out = re.sub(r"\b(hôm)\s+ngày\s+", r"\1 ", out, flags=re.IGNORECASE)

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
            return f"{int_to_vi(int(whole))} phẩy {int_to_vi(int(frac))} triệu"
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
    out = re.sub(
        r"\b(đồng|triệu|nghìn|ngàn|tỷ|cây|kg|g|lít|ml|cái|chiếc|người|lần|giờ|bài|video|hộ)\s*/\s*"
        r"(lượng|chỉ|cây|kg|g|lít|ml|cái|chiếc|hộp|gói|tấn|tạ|yến|mét|m2|m²|ngày|tuần|tháng|năm|giờ|lần|người|lượt|hộ|suất)\b",
        r"\1 mỗi \2",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(r"(\d)\s*[-–]\s*(\d)", r"\1 đến \2", out)
    out = out.replace("&", " và ")
    out = re.sub(r"(?<=[^\W\d_])/(?=[^\W\d_])", " hoặc ", out)
    out = re.sub(r"\s+([,.!?])", r"\1", out)
    return re.sub(r"\s+", " ", out).strip()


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
    """Match a huong_a item to an Affiliate category only if keyword hits meet threshold."""
    if item.get("track") != "huong_a":
        return None

    min_hits = int(catalog.get("min_keyword_hits", 2))
    haystack = " ".join(
        [item.get("title", ""), item.get("summary", ""), item.get("body_excerpt", "")]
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

    if best_cat and best_hits >= min_hits:
        return {
            "id": best_cat["id"],
            "product_name": best_cat["product_name"],
            "cta": best_cat["cta"],
            "affiliate_link": best_cat["affiliate_link"],
            "matched_hits": best_hits,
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


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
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

_HUONG_A_HOWTO_CTAS = (
    "Lưu lại mẹo này ngay kẻo cần dùng tới nhé, bạn còn cách nào hay hơn không?",
    "Thử áp dụng cách này xem sao rồi quay lại bình luận kết quả cho mình biết nha!",
    "Đừng quên chia sẻ mẹo nhỏ này cho người thân hoặc bạn bè cùng biết nhé!",
    "Bạn đã biết thêm mẹo nào giúp xử lý gọn hơn chưa? Chia sẻ ở bình luận nhé!",
    "Thấy hữu ích nhớ lưu video lại để lúc cần mở ra làm theo ngay nhé!",
)

_NEUTRAL_CTAS = (
    "Bạn nghĩ sao về câu chuyện này? Để lại ý kiến ở phần bình luận bên dưới nhé!",
    "Quan điểm của bạn về thông tin này như thế nào? Bình luận bên dưới cùng bàn luận nha!",
    "Bạn có góc nhìn nào khác về vấn đề này không? Chia sẻ ở phần bình luận nhé!",
    "Bạn đã từng gặp tình huống tương tự chưa? Chia sẻ trải nghiệm ở phần bình luận nhé!",
    "Bạn đánh giá thế nào về diễn biến này? Gửi bình luận ở phía dưới nhé!",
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


def _extract_caption_description(item: dict, title_clean: str) -> str:
    """Pick 1-2 informative sentences from body_excerpt for caption MÔ TẢ instead of repeating TIÊU ĐỀ."""
    summary_clean = _clean_caption_text(item.get("summary") or "")
    need_from_excerpt = (
        item.get("source") == "google_trends_vn"
        or not summary_clean
        or _token_overlap_ratio(title_clean, summary_clean) > 0.75
    )
    if not need_from_excerpt:
        return summary_clean

    excerpt = _clean_caption_text(item.get("body_excerpt") or summary_clean or title_clean)
    sentences = _split_sentences(excerpt)
    picked: list[str] = []
    for sent in sentences:
        if _token_overlap_ratio(title_clean, sent) > 0.60:
            continue
        picked.append(sent)
        if len(picked) >= 2 or sum(len(s) for s in picked) >= 200:
            break

    # If every sentence exceeded 0.60 overlap with a long title, still prefer the least-overlapping excerpt sentence over repeating TIÊU ĐỀ
    if not picked and sentences:
        candidates = sentences[1:] if len(sentences) > 1 else sentences
        best_sent = min(candidates, key=lambda s: _token_overlap_ratio(title_clean, s))
        if _token_overlap_ratio(title_clean, best_sent) < 0.90:
            picked.append(best_sent)

    return " ".join(picked).strip() if picked else (summary_clean or title_clean)


def _default_cta(
    track: str,
    matched_product: dict | None,
    is_howto: bool = False,
    used_ctas: set[str] | None = None,
) -> str:
    if track == "huong_a" and matched_product:
        return matched_product["cta"]
    pool = _HUONG_A_HOWTO_CTAS if (track == "huong_a" and is_howto) else _NEUTRAL_CTAS
    if used_ctas:
        available = [c for c in pool if c not in used_ctas]
        if available:
            chosen = random.choice(available)
            used_ctas.add(chosen)
            return chosen
    chosen = random.choice(pool)
    if used_ctas is not None:
        used_ctas.add(chosen)
    return chosen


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


def make_banner_title(title: str, max_chars: int = 72) -> tuple[str, int]:
    """Format a 1-2 line TopHook header without chopping key trailing words, adjusting font size if needed."""
    clean = re.sub(r"\s+", " ", (title or "")).strip()
    # Remove trailing paper-series suffixes like '- Bài 1', '- Kỳ 1: ...', ': Phần 2'
    clean = re.sub(r"\s*[-–—:,]\s*(?:bài|kỳ|phần|tập)\s*\d+\b.*$", "", clean, flags=re.IGNORECASE).strip()
    clean = clean.rstrip(":-–—, ").strip()
    if not clean:
        return "", 46

    # If within 72 chars, keep full meaning intact and scale TopHook font size down gently instead of truncating!
    if len(clean) <= 52:
        return _format_two_line_upper(clean), 46
    if len(clean) <= max_chars:
        return _format_two_line_upper(clean), 40

    # Above 72 chars: prefer cutting at a complete semantic clause before ',', ':', '–', '-', ';'
    sub = clean[:max_chars]
    best_cut = -1
    for sep in (",", ":", "–", " - ", ";"):
        idx = sub.rfind(sep)
        if idx >= 30:
            best_cut = max(best_cut, idx)
    if best_cut != -1:
        chosen = sub[:best_cut].rstrip(",:-–—; ").strip()
        if chosen:
            font_sz = 46 if len(chosen) <= 52 else 40
            return _format_two_line_upper(chosen), font_sz

    # Otherwise keep full clause up to 84 chars at compact font size 36 instead of chopping a trailing keyword
    if len(clean) <= 84:
        return _format_two_line_upper(clean), 36

    words = clean.split()
    picked: list[str] = []
    cur_len = 0
    for w in words:
        add = len(w) + (1 if picked else 0)
        if cur_len + add > 78 and picked:
            break
        picked.append(w)
        cur_len += add
    return _format_two_line_upper(" ".join(picked)), 36


def _default_hashtags(item: dict, is_howto: bool = False) -> list[str]:
    track = item.get("track", "huong_b")
    source = (item.get("source") or "").lower()
    if track == "huong_a":
        if is_howto:
            return ["#meovat", "#doisong", "#congnghe", "#xuhuong", "#shorts"]
        return ["#doisong", "#gocnhin", "#xuhuong", "#shorts"]
    if source == "vnexpress_giai_tri":
        return ["#tinhot", "#xuhuong", "#giaitri", "#tintuc", "#shorts"]
    return ["#tinhot", "#xuhuong", "#tintuc", "#shorts"]


def _clean_caption_text(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    return re.sub(
        r"(?<!\.)\.(?=\s+[a-zàáảãạăằắẳẵặâầấẩẫậđèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵ])",
        ",",
        cleaned,
    )


def _build_template_script(
    item: dict,
    matched_product: dict | None,
    used_ctas: set[str] | None = None,
) -> dict:
    """Lightweight CPU/RAM-friendly script generator (<50MB RAM) that opens straight into the topic in <2s."""
    track = item.get("track", "huong_b")
    title = clean_spoken_segment(item.get("title", ""))
    raw_excerpt = clean_spoken_segment(item.get("body_excerpt") or item.get("summary") or title)
    excerpt = _drop_duplicate_lead_sentence(title, raw_excerpt)
    is_howto = _is_howto_article(item)

    # Direct <2s hooks; only use "Mẹo cần biết" when the article actually contains actionable how-to tips
    if track == "huong_a" and is_howto:
        if re.match(r"^(?:\d+|vì sao|tại sao|cách|mẹo|đừng)\b", title, re.I):
            hook = f"{title}."
        else:
            hook = f"Mẹo cần biết: {title}."
    else:
        hook = f"{title}."

    cta = _default_cta(track, matched_product, is_howto=is_howto, used_ctas=used_ctas)
    hook_c, body_c, cta_c = _enforce_word_budget(hook, excerpt, cta, excerpt)

    title_clean = _clean_caption_text(item.get("title", ""))
    return {
        "hook": hook_c,
        "body": body_c,
        "cta": cta_c,
        "title": title_clean,
        "description": _extract_caption_description(item, title_clean),
        "hashtags": _default_hashtags(item, is_howto=is_howto),
        "generator": "template",
    }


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
        else "CTA chỉ kêu gọi bình luận tự nhiên, KHÔNG nhắc đến mua hàng hay sản phẩm nếu bài không liên quan."
    )
    track_rule = (
        "Riêng với Hướng A (mẹo/hướng dẫn), phần body BẮT BUỘC phải trích hoặc rút ra ít nhất 1 hành động, cách xử lý hoặc mẹo cụ thể để người xem làm theo ngay (không chỉ kể lại lỗi/sự việc suông)."
        if track == "huong_a"
        else "Với Hướng B (tin tức/xu hướng), tóm gọn diễn biến chính hấp dẫn, không bịa chi tiết ngoài bài."
    )

    prompt = (
        "Bạn là biên kịch video ngắn TikTok/Shorts tiếng Việt 25-35 giây.\n"
        "Dựa CHỈ trên dữ liệu thật dưới đây (không tự bịa số liệu/tên riêng), hãy trả về DUY NHẤT 1 JSON object hợp lệ:\n"
        "{\n"
        '  "hook": "1 câu mở đầu gây tò mò trong 2 giây đầu (10-16 từ, đi thẳng vào chủ đề, không ghi chữ Hook, không emoji)",\n'
        '  "body": "phần nội dung chính câu ngắn dễ đọc (55-80 từ, không markdown, không đánh số)",\n'
        '  "cta": "1 câu kết ngắn gọn (12-20 từ)",\n'
        '  "title": "tiêu đề ngắn hấp dẫn để đăng bài",\n'
        '  "description": "mô tả ngắn 1 câu",\n'
        '  "hashtags": ["#tag1", "#tag2", "#tag3", "#tag4", "#shorts"]\n'
        "}\n"
        f"Hướng kênh: {track}. {track_rule} {cta_hint}\n"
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
            "options": {"temperature": 0.5, "num_predict": 450},
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    data = _extract_json_obj(resp.json().get("response", ""))

    is_howto = _is_howto_article(item)
    fallback_excerpt = _drop_duplicate_lead_sentence(
        item.get("title", ""), item.get("body_excerpt") or item.get("summary") or ""
    )
    raw_cta = data.get("cta") or _default_cta(track, matched_product, is_howto=is_howto, used_ctas=used_ctas)
    if matched_product:
        raw_cta = matched_product["cta"]
    elif used_ctas is not None and raw_cta in used_ctas:
        raw_cta = _default_cta(track, matched_product, is_howto=is_howto, used_ctas=used_ctas)
    elif used_ctas is not None:
        used_ctas.add(raw_cta)

    hook_c, body_c, cta_c = _enforce_word_budget(
        data.get("hook") or item.get("title", ""),
        data.get("body") or fallback_excerpt,
        raw_cta,
        fallback_excerpt,
    )

    tags = [t.strip() for t in (data.get("hashtags") or []) if isinstance(t, str) and t.strip()]
    tags = [t if t.startswith("#") else f"#{t}" for t in tags][:6]
    if item.get("source") != "vnexpress_giai_tri":
        tags = [t for t in tags if t.lower() != "#giaitri"]
    if not tags:
        tags = _default_hashtags(item, is_howto=is_howto)

    title_clean = _clean_caption_text(data.get("title") or item.get("title", ""))
    desc_raw = _clean_caption_text(data.get("description") or "")
    desc_clean = (
        desc_raw
        if desc_raw and _token_overlap_ratio(title_clean, desc_raw) <= 0.75
        else _extract_caption_description(item, title_clean)
    )

    return {
        "hook": hook_c,
        "body": body_c,
        "cta": cta_c,
        "title": title_clean,
        "description": desc_clean,
        "hashtags": tags,
        "generator": f"ollama:{model}",
    }


def _generate_with_playwright(item: dict, matched_product: dict | None) -> dict:
    """Optional Playwright hook for Laptop web-AI workflow; falls back safely if unavailable."""
    try:
        import playwright  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("Chưa cài playwright trong .venv") from exc
    raise RuntimeError("Chế độ Playwright cần cấu hình phiên web AI riêng; chuyển về template an toàn.")


def format_caption_txt(item: dict, script_data: dict, matched_product: dict | None) -> str:
    """Build ready-to-paste caption.txt keeping natural Vietnamese formatting."""
    hashtags_str = " ".join(script_data.get("hashtags") or ["#shorts", "#xuhuong"])
    track = item.get("track", "huong_b")

    if track == "huong_a" and matched_product:
        pinned_comment = (
            f"{matched_product['cta']}\n"
            f"Sản phẩm gợi ý: {matched_product['product_name']}\n"
            f"Link Affiliate: {matched_product['affiliate_link']}"
        )
    elif track == "huong_a":
        pinned_comment = (
            "[Chưa khớp sản phẩm - tự chọn link hoặc để trống]\n"
            f"Gợi ý hỏi tương tác: {script_data.get('cta', '')}"
        )
    else:
        pinned_comment = f"Câu hỏi tương tác: {script_data.get('cta', '')}"

    return (
        f"TIÊU ĐỀ:\n{script_data.get('title', item.get('title', ''))}\n\n"
        f"MÔ TẢ:\n{script_data.get('description', item.get('summary', ''))}\n\n"
        f"HASHTAGS:\n{hashtags_str}\n\n"
        f"BÌNH LUẬN GHIM:\n{pinned_comment}\n\n"
        f"NGUỒN THAM KHẢO:\n{item.get('url', '')}\n"
    )


def generate_script_package(
    item: dict,
    cfg: dict | None = None,
    catalog: dict | None = None,
    used_ctas: set[str] | None = None,
) -> dict:
    """Produce display_text, normalized tts_text (85-125 words), and caption_txt for one item."""
    config = cfg or load_config()
    aff_catalog = catalog if catalog is not None else load_affiliate_catalog()

    matched_product = match_affiliate_product(item, aff_catalog)
    mode = resolve_profile(config)

    if mode == "ollama":
        try:
            script_data = _generate_with_ollama(item, config, matched_product, used_ctas=used_ctas)
        except Exception as exc:
            logger.warning(f"[!] Lỗi Ollama ({exc}), tự chuyển về template an toàn.")
            script_data = _build_template_script(item, matched_product, used_ctas=used_ctas)
    elif mode == "playwright":
        try:
            script_data = _generate_with_playwright(item, matched_product)
        except Exception as exc:
            logger.warning(f"[!] Fallback từ Playwright sang template ({exc}).")
            script_data = _build_template_script(item, matched_product, used_ctas=used_ctas)
    else:
        script_data = _build_template_script(item, matched_product, used_ctas=used_ctas)

    display_text = " ".join(
        part for part in (script_data["hook"], script_data["body"], script_data["cta"]) if part
    ).strip()

    # Apply TTS normalization ONLY to tts_text; caption.txt keeps natural Vietnamese spelling.
    tts_text = normalize_for_tts(display_text)
    for _ in range(10):
        tts_words = tts_text.split()
        if len(tts_words) <= MAX_WORDS:
            break
        excess = max(1, len(tts_words) - MAX_WORDS)
        body_words = script_data["body"].split()
        if len(body_words) <= excess + 20:
            break
        script_data["body"] = _trim_text_cleanly(
            script_data["body"],
            len(body_words) - excess,
            min_words_preferred=max(20, MIN_WORDS - len(script_data["hook"].split()) - len(script_data["cta"].split())),
        )
        display_text = " ".join(
            part for part in (script_data["hook"], script_data["body"], script_data["cta"]) if part
        ).strip()
        tts_text = normalize_for_tts(display_text)

    caption_txt = format_caption_txt(item, script_data, matched_product)
    raw_title = (script_data.get("title") or item.get("title", "")).strip()
    banner_seed = (
        (script_data.get("description") or item.get("summary") or raw_title).strip()
        if len(raw_title.split()) <= 3
        else raw_title
    )
    banner_title, banner_font_size = make_banner_title(banner_seed)
    return {
        "hook": script_data["hook"],
        "body": script_data["body"],
        "cta": script_data["cta"],
        "banner_title": banner_title,
        "banner_font_size": banner_font_size,
        "display_text": display_text,
        "tts_text": tts_text,
        "tts_word_count": len(tts_text.split()),
        "caption_txt": caption_txt,
        "matched_product": matched_product,
        "generator": script_data["generator"],
    }


def main() -> None:
    from modules.collector import collect_batch

    cfg = load_config()
    catalog = load_affiliate_catalog()
    mode = resolve_profile(cfg)
    logger.info(f"[*] Đang chạy Module 2 (Script Writer | profile={mode})...")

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

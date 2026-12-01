"""Module 2B (Gold Realtime): Live Vietnamese gold scraper, snapshot delta alerts, 3 Playwright 1080x1920 slides, and 1-click MP4 builder."""

from __future__ import annotations

import asyncio
import html
import json
import math
import random
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from modules import BASE_DIR, get_logger, load_config
from modules.collector import HEADERS, VN_TZ, _utc_now
from modules.script_writer import normalize_for_tts
from modules.video_builder import (
    FONTS_DIR,
    OUT_DIR,
    TEMP_DIR,
    _find_music_tracks,
    _rel_posix,
    check_ffmpeg_tools,
    detect_video_encoder,
    generate_voice_and_ass,
)

GOLD_SNAPSHOTS_PATH = BASE_DIR / "data" / "gold_snapshots.json"

SJC_JSON_URL = "https://sjc.com.vn/GoldPrice/Services/PriceService.ashx"
GOLD_24H_URL = "https://www.24h.com.vn/gia-vang-hom-nay-c425.html"
GOLD_WEBGIA_URL = "https://webgia.com/gia-vang/"
GOLD_WEBGIA_PNJ_URL = "https://webgia.com/gia-vang/pnj/"
GOLD_WEBGIA_DOJI_URL = "https://webgia.com/gia-vang/doji/"
GOLD_WEBGIA_BTMC_URL = "https://webgia.com/gia-vang/bao-tin-minh-chau/"
GOLD_CAFEF_URL = "https://cafef.vn/du-lieu/gia-vang-hom-nay/trong-nuoc.chn"

VOLATILITY_THRESHOLD_VND = 300_000
MIN_GOLD_WORDS = 60
MAX_GOLD_WORDS = 80

logger = get_logger("gold_realtime")

_BROWSER_HEADERS = {
    **HEADERS,
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
}


def _clean_cell_text(raw_html: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw_html or "")
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def _parse_vnd_from_24h(cell_text: str) -> int:
    """Parse 24h.com.vn cells like '130,800 400' (first token in nghin dong/luong -> VND/luong)."""
    first_tok = (cell_text or "").strip().split(" ")[0]
    digits = re.sub(r"[^\d]", "", first_tok)
    if not digits:
        return 0
    val = int(digits) * 1_000
    return val if 60_000_000 <= val <= 250_000_000 else 0


def _parse_vnd_from_webgia_chi(cell_text: str) -> int:
    """Parse Webgia cells formatted per chi like '13.080.000' -> VND/luong (*10)."""
    low = (cell_text or "").lower()
    if "webgia" in low or "web giá" in low:
        return 0
    first_tok = (cell_text or "").strip().split(" ")[0]
    digits = re.sub(r"[^\d]", "", first_tok)
    if not digits:
        return 0
    raw = int(digits)
    if 6_000_000 <= raw <= 25_000_000:
        return raw * 10
    if 60_000_000 <= raw <= 250_000_000:
        return raw
    return 0


def _parse_vnd_from_cafef_trieu(cell_text: str) -> int:
    """Parse CafeF cells like '130.80 0.40' (trieu/luong) -> VND/luong."""
    m = re.search(r"(\d{2,3}[.,]\d{1,2})", (cell_text or ""))
    if not m:
        return 0
    val = int(round(float(m.group(1).replace(",", ".")) * 1_000_000))
    return val if 60_000_000 <= val <= 250_000_000 else 0


def _extract_html_rows(page_html: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page_html or "", flags=re.I | re.S):
        cells = [_clean_cell_text(c) for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, flags=re.I | re.S)]
        if cells:
            rows.append(cells)
    return rows


def _fmt_trieu(vnd: int) -> str:
    return f"{vnd / 1_000_000:.2f}" if vnd > 0 else "—"


def _fmt_delta_short(delta_vnd: int) -> str:
    if delta_vnd == 0:
        return "Đi ngang (0đ)"
    sign = "+" if delta_vnd > 0 else "-"
    abs_k = abs(delta_vnd) // 1_000
    if abs_k >= 1_000:
        return f"{sign}{abs(delta_vnd) / 1_000_000:.2f} triệu/lượng"
    return f"{sign}{abs_k:,}k/lượng".replace(",", ".")


def _fetch_sjc_json(timeout: int = 12) -> dict[str, Any] | None:
    resp = requests.get(SJC_JSON_URL, headers=_BROWSER_HEADERS, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict) or not payload.get("data"):
        return None

    latest_raw = str(payload.get("latestDate") or "").strip()
    dt_vn = _utc_now().astimezone(VN_TZ)
    m_dt = re.match(r"(\d{1,2}:\d{2})\s+(\d{2}/\d{2}/\d{4})", latest_raw)
    if m_dt:
        try:
            dt_vn = datetime.strptime(f"{m_dt.group(1)} {m_dt.group(2)}", "%H:%M %d/%m/%Y").replace(tzinfo=VN_TZ)
        except ValueError:
            pass

    sjc_bar: dict[str, int] | None = None
    sjc_ring: dict[str, int] | None = None

    for row in payload["data"]:
        tname = str(row.get("TypeName") or "").lower()
        bname = str(row.get("BranchName") or "").lower()
        buy_v = int(round(float(row.get("BuyValue") or 0)))
        sell_v = int(round(float(row.get("SellValue") or 0)))
        if buy_v <= 0 or sell_v <= 0:
            continue

        is_hcm = "hồ chí minh" in bname or "hcm" in bname
        if "vàng sjc 1l" in tname:
            if sjc_bar is None or is_hcm:
                sjc_bar = {"buy_vnd": buy_v, "sell_vnd": sell_v}
        elif "vàng nhẫn sjc 99,99% 1 chỉ" in tname:
            if sjc_ring is None or is_hcm:
                sjc_ring = {"buy_vnd": buy_v, "sell_vnd": sell_v}

    if not sjc_bar and not sjc_ring:
        return None
    return {
        "updated_vn": dt_vn,
        "updated_raw": latest_raw or dt_vn.strftime("%H:%M %d/%m/%Y"),
        "sjc_bar": sjc_bar,
        "sjc_ring": sjc_ring,
    }


def _fetch_24h_table(timeout: int = 12) -> dict[str, Any]:
    out: dict[str, Any] = {"bars": {}, "rings": {}, "yesterday": {}}
    try:
        resp = requests.get(GOLD_24H_URL, headers=_BROWSER_HEADERS, timeout=timeout)
        resp.raise_for_status()
        for cells in _extract_html_rows(resp.text):
            if len(cells) < 3:
                continue
            name = cells[0].strip()
            low = name.lower()
            buy_v = _parse_vnd_from_24h(cells[1])
            sell_v = _parse_vnd_from_24h(cells[2])
            if buy_v <= 0 or sell_v <= 0:
                continue
            y_buy = _parse_vnd_from_24h(cells[3]) if len(cells) > 3 else 0
            y_sell = _parse_vnd_from_24h(cells[4]) if len(cells) > 4 else 0

            if low == "sjc":
                out["bars"]["SJC"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
                if y_sell > 0:
                    out["yesterday"]["SJC"] = {"buy_vnd": y_buy, "sell_vnd": y_sell}
            elif low.startswith("doji"):
                out["bars"].setdefault("DOJI", {"buy_vnd": buy_v, "sell_vnd": sell_v})
            elif "btmc sjc" in low:
                out["bars"]["Bảo Tín Minh Châu"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
            elif "btmc vrtl" in low or low == "btmh":
                out["rings"].setdefault("Bảo Tín Minh Châu", {"buy_vnd": buy_v, "sell_vnd": sell_v})
                if y_sell > 0:
                    out["yesterday"].setdefault("BTMC_VRTL", {"buy_vnd": y_buy, "sell_vnd": y_sell})
            elif "phú qúy" in low or "phú quý" in low:
                out["bars"].setdefault("Phú Quý SJC", {"buy_vnd": buy_v, "sell_vnd": sell_v})
            elif low.startswith("pnj"):
                out["rings"].setdefault("PNJ 9999", {"buy_vnd": buy_v, "sell_vnd": sell_v})
    except Exception as exc:
        logger.warning(f"[!] Fallback 24h.com.vn lỗi ({exc}).")
    return out


def _fetch_webgia_supplement(need_bars: bool, need_pnj_bar: bool, need_doji_ring: bool, need_btmc_ring: bool, timeout: int = 10) -> dict[str, Any]:
    out: dict[str, Any] = {"bars": {}, "rings": {}}
    urls: list[tuple[str, str]] = []
    if need_bars:
        urls.append(("main", GOLD_WEBGIA_URL))
    if need_pnj_bar:
        urls.append(("pnj", GOLD_WEBGIA_PNJ_URL))
    if need_doji_ring:
        urls.append(("doji", GOLD_WEBGIA_DOJI_URL))
    if need_btmc_ring:
        urls.append(("btmc", GOLD_WEBGIA_BTMC_URL))

    for kind, url in urls:
        try:
            resp = requests.get(url, headers=_BROWSER_HEADERS, timeout=timeout)
            resp.raise_for_status()
            for cells in _extract_html_rows(resp.text):
                if len(cells) < 3:
                    continue
                buy_v = _parse_vnd_from_webgia_chi(cells[-2])
                sell_v = _parse_vnd_from_webgia_chi(cells[-1])
                if buy_v <= 0 or sell_v <= 0:
                    continue
                joined = " ".join(cells[:-2]).lower()
                if kind == "main":
                    if "sjc" in joined and "SJC" not in out["bars"]:
                        out["bars"]["SJC"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
                    elif "pnj" in joined and "PNJ" not in out["bars"]:
                        out["bars"]["PNJ"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
                    elif "doji" in joined and "DOJI" not in out["bars"]:
                        out["bars"]["DOJI"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
                elif kind == "pnj":
                    if "sjc" in joined and "PNJ" not in out["bars"]:
                        out["bars"]["PNJ"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
                    elif "pnj" in joined and "PNJ 9999" not in out["rings"]:
                        out["rings"]["PNJ 9999"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
                elif kind == "doji":
                    if "avpl" in joined and "DOJI 9999" not in out["rings"]:
                        out["rings"]["DOJI 9999"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
                    elif "sjc" in joined and "DOJI" not in out["bars"]:
                        out["bars"]["DOJI"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
                elif kind == "btmc":
                    if ("nhẫn tròn" in joined or "vrtl" in joined) and "Bảo Tín Minh Châu" not in out["rings"]:
                        out["rings"]["Bảo Tín Minh Châu"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
                    elif "sjc" in joined and "Bảo Tín Minh Châu" not in out["bars"]:
                        out["bars"]["Bảo Tín Minh Châu"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
        except Exception:
            continue
    return out


def _fetch_cafef_fallback(timeout: int = 10) -> dict[str, Any]:
    out: dict[str, Any] = {"bars": {}, "rings": {}}
    try:
        resp = requests.get(GOLD_CAFEF_URL, headers=_BROWSER_HEADERS, timeout=timeout)
        resp.raise_for_status()
        for cells in _extract_html_rows(resp.text):
            if len(cells) < 3:
                continue
            label = cells[0].lower()
            buy_v = _parse_vnd_from_cafef_trieu(cells[1])
            sell_v = _parse_vnd_from_cafef_trieu(cells[2])
            if buy_v <= 0 or sell_v <= 0:
                continue
            if "vàng miếng sjc" in label:
                out["bars"]["SJC"] = {"buy_vnd": buy_v, "sell_vnd": sell_v}
            elif "nhẫn" in label and ("999" in label or "gia bảo" in label):
                out["rings"].setdefault("Bảo Tín Minh Châu", {"buy_vnd": buy_v, "sell_vnd": sell_v})
    except Exception as exc:
        logger.warning(f"[!] Fallback CafeF lỗi ({exc}).")
    return out


def update_gold_snapshots(
    gold_payload: dict[str, Any],
    snapshot_path: Path = GOLD_SNAPSHOTS_PATH,
    persist: bool = True,
) -> dict[str, Any]:
    """Compare current SJC sell price vs previous scan & start-of-day baseline and persist snapshot history."""
    now_vn_str = gold_payload["timestamp_vn"]
    today_vn = gold_payload["date_vn"]
    curr_sell = int(gold_payload["sjc_sell_vnd"])
    curr_buy = int(gold_payload["sjc_buy_vnd"])

    history: list[dict[str, Any]] = []
    if snapshot_path.exists():
        try:
            loaded = json.loads(snapshot_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                history = loaded
        except Exception:
            history = []

    prev_snap = history[-1] if history else None
    today_snaps = [s for s in history if s.get("date_vn") == today_vn]
    open_snap = today_snaps[0] if today_snaps else None

    delta_prev = (curr_sell - int(prev_snap["sjc_sell_vnd"])) if prev_snap else 0
    if open_snap and int(open_snap["sjc_sell_vnd"]) != curr_sell:
        delta_day = curr_sell - int(open_snap["sjc_sell_vnd"])
        baseline_label = f"so với {open_snap.get('hh_mm', 'đầu ngày')}"
    elif gold_payload.get("yesterday_sjc_sell_vnd", 0) > 0:
        delta_day = curr_sell - int(gold_payload["yesterday_sjc_sell_vnd"])
        baseline_label = "so với chốt hôm qua"
    elif open_snap:
        delta_day = 0
        baseline_label = f"so với {open_snap.get('hh_mm', 'đầu ngày')}"
    else:
        delta_day = 0
        baseline_label = "mốc đầu tiên hôm nay"

    max_move = max(abs(delta_prev), abs(delta_day))
    is_volatile = max_move >= VOLATILITY_THRESHOLD_VND
    ref_delta = delta_prev if abs(delta_prev) >= VOLATILITY_THRESHOLD_VND or delta_prev != 0 else delta_day

    if persist:
        new_entry = {
            "timestamp_vn": now_vn_str,
            "date_vn": today_vn,
            "hh_mm": gold_payload["hh_mm"],
            "sjc_buy_vnd": curr_buy,
            "sjc_sell_vnd": curr_sell,
            "ring_sjc_sell_vnd": gold_payload.get("ring_sjc_sell_vnd", 0),
            "source_used": gold_payload.get("source_used", "SJC"),
        }
        if not prev_snap or (
            prev_snap.get("sjc_sell_vnd") != curr_sell
            or prev_snap.get("sjc_buy_vnd") != curr_buy
            or prev_snap.get("hh_mm") != gold_payload["hh_mm"]
        ):
            history.append(new_entry)
            history = history[-200:]
            snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            snapshot_path.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")

    gold_payload["delta_prev_vnd"] = delta_prev
    gold_payload["delta_day_vnd"] = delta_day
    gold_payload["ref_delta_vnd"] = ref_delta
    gold_payload["baseline_label"] = baseline_label
    gold_payload["is_volatile"] = is_volatile
    gold_payload["alert_badge"] = "BIẾN ĐỘNG MẠNH" if is_volatile else ("TĂNG" if ref_delta > 0 else ("GIẢM" if ref_delta < 0 else "ỔN ĐỊNH"))
    gold_payload["delta_text"] = _fmt_delta_short(ref_delta)
    return gold_payload


def fetch_realtime_gold_prices(
    snapshot_path: Path = GOLD_SNAPSHOTS_PATH,
    persist: bool = True,
    timeout: int = 12,
) -> dict[str, Any]:
    """Fetch realtime SJC bars & 9999 gold rings across SJC API + 24h + Webgia + CafeF fallbacks."""
    now_vn = _utc_now().astimezone(VN_TZ)
    bars: dict[str, dict[str, int]] = {}
    rings: dict[str, dict[str, int]] = {}
    sources_used: list[str] = []
    updated_vn = now_vn

    try:
        sjc_data = _fetch_sjc_json(timeout=timeout)
        if sjc_data:
            sources_used.append("SJC")
            updated_vn = sjc_data["updated_vn"]
            if sjc_data.get("sjc_bar"):
                bars["SJC"] = sjc_data["sjc_bar"]
            if sjc_data.get("sjc_ring"):
                rings["SJC 9999"] = sjc_data["sjc_ring"]
    except Exception as exc:
        logger.warning(f"[!] Không gọi được SJC JSON ({exc}), dùng fallback HTML.")

    tbl_24h = _fetch_24h_table(timeout=timeout)
    if tbl_24h["bars"] or tbl_24h["rings"]:
        sources_used.append("24h")
        for k, v in tbl_24h["bars"].items():
            bars.setdefault(k, v)
        for k, v in tbl_24h["rings"].items():
            rings.setdefault(k, v)

    need_bars = "SJC" not in bars
    need_pnj_bar = "PNJ" not in bars
    need_doji_ring = "DOJI 9999" not in rings
    need_btmc_ring = "Bảo Tín Minh Châu" not in rings
    if need_bars or need_pnj_bar or need_doji_ring or need_btmc_ring:
        wg = _fetch_webgia_supplement(need_bars, need_pnj_bar, need_doji_ring, need_btmc_ring, timeout=min(timeout, 8))
        if wg["bars"] or wg["rings"]:
            sources_used.append("Webgia")
            for k, v in wg["bars"].items():
                bars.setdefault(k, v)
            for k, v in wg["rings"].items():
                rings.setdefault(k, v)

    if "SJC" not in bars:
        cf = _fetch_cafef_fallback(timeout=min(timeout, 8))
        if cf["bars"] or cf["rings"]:
            sources_used.append("CafeF")
            for k, v in cf["bars"].items():
                bars.setdefault(k, v)
            for k, v in cf["rings"].items():
                rings.setdefault(k, v)

    if "SJC" not in bars:
        raise RuntimeError("Không lấy được giá vàng realtime từ SJC, 24h, Webgia hay CafeF.")

    sjc_buy = bars["SJC"]["buy_vnd"]
    sjc_sell = bars["SJC"]["sell_vnd"]
    spread_vnd = max(0, sjc_sell - sjc_buy)

    bar_rows = []
    for brand in ("SJC", "DOJI", "Bảo Tín Minh Châu", "PNJ", "Phú Quý SJC"):
        if brand in bars:
            b = bars[brand]
            bar_rows.append(
                {
                    "brand": brand,
                    "buy_vnd": b["buy_vnd"],
                    "sell_vnd": b["sell_vnd"],
                    "buy_tr": _fmt_trieu(b["buy_vnd"]),
                    "sell_tr": _fmt_trieu(b["sell_vnd"]),
                    "spread_tr": _fmt_trieu(max(0, b["sell_vnd"] - b["buy_vnd"])),
                }
            )
        if len(bar_rows) >= 4:
            break

    ring_rows = []
    for brand in ("SJC 9999", "Bảo Tín Minh Châu", "PNJ 9999", "DOJI 9999"):
        if brand in rings:
            r = rings[brand]
            ring_rows.append(
                {
                    "brand": brand,
                    "buy_vnd": r["buy_vnd"],
                    "sell_vnd": r["sell_vnd"],
                    "buy_tr": _fmt_trieu(r["buy_vnd"]),
                    "sell_tr": _fmt_trieu(r["sell_vnd"]),
                    "spread_tr": _fmt_trieu(max(0, r["sell_vnd"] - r["buy_vnd"])),
                }
            )

    ring_sjc = rings.get("SJC 9999") or (ring_rows[0] if ring_rows else {"buy_vnd": 0, "sell_vnd": 0})
    yest_sjc = tbl_24h.get("yesterday", {}).get("SJC", {})

    # Use current local clock for real-minute badge while preserving SJC quote date/hour if very recent
    quote_hhmm = updated_vn.strftime("%H:%M")
    quote_ddmm = updated_vn.strftime("%d/%m")
    quote_full = updated_vn.strftime("%H:%M %d/%m/%Y")

    payload: dict[str, Any] = {
        "fetched_at_vn": now_vn.strftime("%H:%M:%S %d/%m/%Y"),
        "timestamp_vn": quote_full,
        "hh_mm": quote_hhmm,
        "dd_mm": quote_ddmm,
        "dd_mm_yyyy": updated_vn.strftime("%d/%m/%Y"),
        "date_vn": updated_vn.strftime("%Y-%m-%d"),
        "source_used": "+".join(sources_used) or "SJC",
        "sjc_buy_vnd": sjc_buy,
        "sjc_sell_vnd": sjc_sell,
        "sjc_spread_vnd": spread_vnd,
        "sjc_buy_tr": _fmt_trieu(sjc_buy),
        "sjc_sell_tr": _fmt_trieu(sjc_sell),
        "sjc_spread_tr": _fmt_trieu(spread_vnd),
        "ring_sjc_buy_vnd": int(ring_sjc.get("buy_vnd", 0)),
        "ring_sjc_sell_vnd": int(ring_sjc.get("sell_vnd", 0)),
        "ring_sjc_buy_tr": _fmt_trieu(int(ring_sjc.get("buy_vnd", 0))),
        "ring_sjc_sell_tr": _fmt_trieu(int(ring_sjc.get("sell_vnd", 0))),
        "yesterday_sjc_sell_vnd": int(yest_sjc.get("sell_vnd", 0)),
        "bars": bar_rows,
        "rings_9999": ring_rows,
    }
    return update_gold_snapshots(payload, snapshot_path=snapshot_path, persist=persist)


def _trim_gold_words(text: str, max_words: int = MAX_GOLD_WORDS) -> str:
    words = text.split()
    if len(words) <= max_words:
        return text.strip()
    cand = " ".join(words[:max_words])
    m = list(re.finditer(r"(?<!\d)\.(?!\d)|[!?]", cand))
    if m:
        return cand[: m[-1].end()].strip()
    return cand.rstrip(",;:") + "."


def build_gold_script_package(gold_data: dict[str, Any]) -> dict[str, Any]:
    """Generate a concise 22-28s (60-80 display words) factual gold script anchored on live HH:MM."""
    hh_mm = gold_data["hh_mm"]
    dd_mm = gold_data["dd_mm"]
    buy_tr = gold_data["sjc_buy_tr"].rstrip("0").rstrip(".")
    sell_tr = gold_data["sjc_sell_tr"].rstrip("0").rstrip(".")
    spread_tr = gold_data["sjc_spread_tr"].rstrip("0").rstrip(".")

    ref_delta = int(gold_data.get("ref_delta_vnd", 0))
    if abs(ref_delta) >= VOLATILITY_THRESHOLD_VND:
        direction = "tăng mạnh" if ref_delta > 0 else "giảm mạnh"
        abs_k = abs(ref_delta) // 1_000
        move_short = (
            f"{direction} {abs_k} nghìn" if abs_k < 1000 else f"{direction} {abs(ref_delta) / 1_000_000:.1f} triệu"
        )
    elif ref_delta > 0:
        move_short = "tăng nhẹ"
    elif ref_delta < 0:
        move_short = "giảm nhẹ"
    else:
        move_short = "tạm đi ngang"

    rings = gold_data.get("rings_9999") or []
    sjc_ring = next((r for r in rings if "SJC" in r["brand"]), None)
    other_ring = next((r for r in rings if "SJC" not in r["brand"]), None)

    ring_line = ""
    if sjc_ring:
        r_buy = sjc_ring["buy_tr"].rstrip("0").rstrip(".")
        r_sell = sjc_ring["sell_tr"].rstrip("0").rstrip(".")
        ring_line = f"Với vàng nhẫn 9999, SJC niêm yết {r_buy} triệu đến {r_sell} triệu đồng/lượng."
        if other_ring:
            o_sell = other_ring["sell_tr"].rstrip("0").rstrip(".")
            ring_line = (
                f"Ở nhóm vàng nhẫn 9999, SJC niêm yết {r_buy} triệu đến {r_sell} triệu, "
                f"trong khi {other_ring['brand']} bán ra quanh {o_sell} triệu đồng/lượng."
            )

    hook = f"Cập nhật giá vàng lúc {hh_mm} ngày {dd_mm}."
    body = (
        f"Giá vàng miếng SJC vừa {move_short} {gold_data.get('baseline_label', '')}, "
        f"mua vào {buy_tr} triệu và bán ra {sell_tr} triệu đồng/lượng, "
        f"chênh lệch mua bán giữ ở mức {spread_tr} triệu. {ring_line}"
    ).replace("  ", " ").strip()
    cta = "Theo bạn giá vàng chiều nay tăng tiếp hay hạ nhiệt? Bình luận ngay bên dưới nhé!"

    display_text = f"{hook} {body} {cta}".strip()
    if len(display_text.split()) > MAX_GOLD_WORDS:
        compact_body = (
            f"Giá vàng miếng SJC vừa {move_short}, mua vào {buy_tr} triệu, bán ra {sell_tr} triệu đồng/lượng, "
            f"chênh lệch {spread_tr} triệu. {ring_line}"
        ).strip()
        display_text = f"{hook} {compact_body} {cta}".strip()
    if len(display_text.split()) > MAX_GOLD_WORDS:
        display_text = _trim_gold_words(f"{hook} {body}", MAX_GOLD_WORDS - 18) + f" {cta}"
    if len(display_text.split()) < MIN_GOLD_WORDS:
        display_text = f"{hook} {body} Người mua nên theo dõi biến động theo giờ. {cta}".strip()

    tts_text = normalize_for_tts(display_text)

    hashtags = ["#giavanghomnay", "#vangSJC", "#vang9999", "#taichinh", "#xuhuong"]
    title = f"Giá vàng {hh_mm} ngày {gold_data['dd_mm_yyyy']}: SJC bán ra {sell_tr} triệu đồng/lượng"
    description = (
        f"Cập nhật giá vàng trực tiếp lúc {gold_data['timestamp_vn']}: "
        f"SJC mua vào {buy_tr} triệu - bán ra {sell_tr} triệu đồng/lượng ({gold_data['delta_text']})."
    )
    caption_txt = (
        f"TIÊU ĐỀ:\n{title}\n\n"
        f"MÔ TẢ:\n{description}\n\n"
        f"HASHTAGS:\n{' '.join(hashtags)}\n\n"
        f"BÌNH LUẬN GHIM:\nCâu hỏi tương tác: {cta}\n\n"
        f"NGUỒN THAM KHẢO:\n{SJC_JSON_URL}\n"
    )
    return {
        "hook": hook,
        "body": body,
        "cta": cta,
        "display_text": display_text,
        "tts_text": tts_text,
        "display_word_count": len(display_text.split()),
        "tts_word_count": len(tts_text.split()),
        "caption_txt": caption_txt,
        "hashtags": hashtags,
    }


def _build_gold_slides_html(gold_data: dict[str, Any], font_uri: str) -> list[str]:
    hh_mm = html.escape(gold_data["hh_mm"])
    dd_mm = html.escape(gold_data["dd_mm"])
    full_dt = html.escape(gold_data["timestamp_vn"])
    is_volatile = bool(gold_data.get("is_volatile"))
    delta_vnd = int(gold_data.get("ref_delta_vnd", 0))

    if delta_vnd > 0:
        arrow = "▲"
        delta_color = "#22C55E"
        delta_bg = "rgba(34, 197, 94, 0.16)"
    elif delta_vnd < 0:
        arrow = "▼"
        delta_color = "#F87171"
        delta_bg = "rgba(248, 113, 113, 0.16)"
    else:
        arrow = "▬"
        delta_color = "#F5C542"
        delta_bg = "rgba(245, 197, 66, 0.14)"

    base_css = f"""
    @font-face {{
      font-family: 'BeVietnamPro';
      src: url('{font_uri}');
      font-weight: 800;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      width: 1080px;
      height: 1920px;
      background: radial-gradient(circle at 50% 22%, #1E293B 0%, #0B1120 62%, #060A14 100%);
      color: #F8FAFC;
      font-family: 'BeVietnamPro', 'Segoe UI', Arial, sans-serif;
      padding: 205px 68px 455px 68px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      overflow: hidden;
    }}
    .live-badge {{
      display: inline-flex;
      align-items: center;
      gap: 14px;
      background: #DC2626;
      color: #FFFFFF;
      font-size: 34px;
      padding: 16px 32px;
      border-radius: 999px;
      letter-spacing: 0.5px;
      box-shadow: 0 10px 30px rgba(220, 38, 38, 0.4);
      align-self: flex-start;
    }}
    .alert-pill {{
      display: inline-block;
      margin-left: 14px;
      background: #F5C542;
      color: #0B1120;
      font-size: 30px;
      padding: 16px 28px;
      border-radius: 999px;
    }}
    .card {{
      background: rgba(15, 23, 42, 0.88);
      border: 2px solid rgba(245, 197, 66, 0.45);
      border-radius: 32px;
      padding: 44px;
      box-shadow: 0 24px 60px rgba(0, 0, 0, 0.5);
    }}
    .gold-label {{
      color: #F5C542;
      font-size: 40px;
      letter-spacing: 1px;
      margin-bottom: 14px;
      text-transform: uppercase;
    }}
    .sub-caption {{
      color: #94A3B8;
      font-size: 30px;
      margin-bottom: 26px;
    }}
    .hero-price {{
      font-size: 138px;
      line-height: 1.05;
      color: #F5C542;
      text-shadow: 0 6px 28px rgba(245, 197, 66, 0.25);
      margin: 12px 0;
    }}
    .unit {{
      font-size: 36px;
      color: #CBD5E1;
      margin-bottom: 30px;
    }}
    .grid-2 {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 24px;
      margin-top: 24px;
    }}
    .metric {{
      background: rgba(30, 41, 59, 0.85);
      border-radius: 22px;
      padding: 24px 28px;
      border: 1px solid rgba(148, 163, 184, 0.25);
    }}
    .metric-k {{ color: #94A3B8; font-size: 28px; margin-bottom: 8px; }}
    .metric-v {{ color: #FFFFFF; font-size: 48px; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 10px; }}
    th {{
      text-align: left;
      color: #94A3B8;
      font-size: 30px;
      padding: 18px 16px;
      border-bottom: 2px solid rgba(245, 197, 66, 0.35);
    }}
    th.num, td.num {{ text-align: right; }}
    td {{
      font-size: 38px;
      padding: 28px 16px;
      border-bottom: 1px solid rgba(148, 163, 184, 0.16);
      color: #F8FAFC;
    }}
    td.sell {{ color: #F5C542; }}
    .cta-box {{
      background: rgba(245, 197, 66, 0.13);
      border: 2px solid #F5C542;
      border-radius: 24px;
      padding: 28px 34px;
      font-size: 36px;
      color: #FDE68A;
      text-align: center;
      line-height: 1.35;
    }}
    """

    alert_html = '<span class="alert-pill">⚡ BIẾN ĐỘNG MẠNH</span>' if is_volatile else ""
    slide1 = f"""<!DOCTYPE html><html lang="vi"><head><meta charset="utf-8"><style>{base_css}</style></head><body>
      <div style="display:flex;align-items:center;flex-wrap:wrap;gap:12px;">
        <div class="live-badge">● CẬP NHẬT LÚC {hh_mm} - {dd_mm}</div>{alert_html}
      </div>
      <div class="card">
        <div class="gold-label">GIÁ VÀNG MIẾNG SJC BÁN RA</div>
        <div class="hero-price">{html.escape(gold_data['sjc_sell_tr'])}</div>
        <div class="unit">TRIỆU ĐỒNG / LƯỢNG</div>
        <div style="display:inline-block;background:{delta_bg};color:{delta_color};padding:16px 28px;border-radius:18px;font-size:36px;border:1px solid {delta_color};">
          {arrow} {html.escape(gold_data['delta_text'])} ({html.escape(gold_data['baseline_label'])})
        </div>
        <div class="grid-2">
          <div class="metric">
            <div class="metric-k">MUA VÀO SJC</div>
            <div class="metric-v">{html.escape(gold_data['sjc_buy_tr'])} tr</div>
          </div>
          <div class="metric">
            <div class="metric-k">CHÊNH LỆCH MUA-BÁN</div>
            <div class="metric-v" style="color:#F5C542;">{html.escape(gold_data['sjc_spread_tr'])} tr</div>
          </div>
        </div>
      </div>
      <div class="sub-caption" style="margin-bottom:0;text-align:center;">Nguồn niêm yết công khai • {full_dt} (UTC+7)</div>
    </body></html>"""

    bar_rows_html = "".join(
        f"<tr><td>{html.escape(r['brand'])}</td><td class='num'>{html.escape(r['buy_tr'])}</td><td class='num sell'>{html.escape(r['sell_tr'])}</td></tr>"
        for r in gold_data["bars"]
    )
    slide2 = f"""<!DOCTYPE html><html lang="vi"><head><meta charset="utf-8"><style>{base_css}</style></head><body>
      <div class="live-badge">● BẢNG VÀNG MIẾNG LÚC {hh_mm} - {dd_mm}</div>
      <div class="card">
        <div class="gold-label">SO SÁNH VÀNG MIẾNG SJC</div>
        <div class="sub-caption">Đơn vị: Triệu đồng / lượng • Mốc {full_dt}</div>
        <table>
          <thead><tr><th>Thương hiệu</th><th class="num">Mua vào</th><th class="num">Bán ra</th></tr></thead>
          <tbody>{bar_rows_html}</tbody>
        </table>
      </div>
      <div class="cta-box">Chênh lệch mua – bán SJC hiện ở mức {html.escape(gold_data['sjc_spread_tr'])} triệu đồng/lượng</div>
    </body></html>"""

    rings_to_show = gold_data["rings_9999"] or [
        {"brand": "Nhẫn SJC 9999", "buy_tr": gold_data["sjc_buy_tr"], "sell_tr": gold_data["sjc_sell_tr"]}
    ]
    ring_rows_html = "".join(
        f"<tr><td>{html.escape(r['brand'])}</td><td class='num'>{html.escape(r['buy_tr'])}</td><td class='num sell'>{html.escape(r['sell_tr'])}</td></tr>"
        for r in rings_to_show
    )
    slide3 = f"""<!DOCTYPE html><html lang="vi"><head><meta charset="utf-8"><style>{base_css}</style></head><body>
      <div class="live-badge">● VÀNG NHẪN 9999 LÚC {hh_mm} - {dd_mm}</div>
      <div class="card">
        <div class="gold-label">BẢNG GIÁ VÀNG NHẪN 9999</div>
        <div class="sub-caption">Đơn vị: Triệu đồng / lượng • Cập nhật {full_dt}</div>
        <table>
          <thead><tr><th>Thương hiệu</th><th class="num">Mua vào</th><th class="num">Bán ra</th></tr></thead>
          <tbody>{ring_rows_html}</tbody>
        </table>
      </div>
      <div class="cta-box">Theo bạn giá vàng chiều nay TĂNG tiếp hay HẠ NHIỆT? Bình luận ngay bên dưới nhé!</div>
    </body></html>"""

    return [slide1, slide2, slide3]


def render_gold_slides(gold_data: dict[str, Any], out_dir: Path) -> list[Path]:
    """Render 3 crisp 1080x1920 PNG slides via headless Playwright Chromium."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Chưa cài Playwright trong .venv để render slide giá vàng. Chạy: .\\.venv\\Scripts\\pip install playwright && .\\.venv\\Scripts\\playwright install chromium"
        ) from exc

    font_path = FONTS_DIR / "BeVietnamPro-ExtraBold.ttf"
    font_uri = font_path.resolve().as_uri() if font_path.exists() else ""
    slides_html = _build_gold_slides_html(gold_data, font_uri=font_uri)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1080, "height": 1920}, device_scale_factor=1)
            for idx, slide_html in enumerate(slides_html, start=1):
                img_path = out_dir / f"gold_slide_{idx}.png"
                page.set_content(slide_html, wait_until="load")
                page.wait_for_timeout(120)
                page.screenshot(path=str(img_path), type="png")
                paths.append(img_path)
        finally:
            browser.close()
    return paths


def _render_gold_mp4(
    slide_paths: list[Path],
    voice_path: Path,
    ass_path: Path,
    output_mp4: Path,
    voice_dur: float,
    cfg: dict,
) -> None:
    video_cfg = cfg.get("video", {})
    width = int(video_cfg.get("width", 1080))
    height = int(video_cfg.get("height", 1920))
    fps = int(video_cfg.get("fps", 30))
    music_vol = float(video_cfg.get("music_volume", 0.11))

    total_dur = voice_dur + 0.4
    seg_dur = total_dur / max(1, len(slide_paths))
    seg_frames = max(30, int(math.ceil(seg_dur * fps)))

    input_args: list[str] = []
    filter_parts: list[str] = []
    seg_labels: list[str] = []
    for idx, sp in enumerate(slide_paths):
        input_args.extend(["-i", _rel_posix(sp)])
        zoom_expr = f"1.00+0.03*(on/{seg_frames})" if idx % 2 == 0 else f"1.03-0.03*(on/{seg_frames})"
        filter_parts.append(
            f"[{idx}:v]scale={width}:{height},zoompan=z='{zoom_expr}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':"
            f"d={seg_frames}:s={width}x{height}:fps={fps},setsar=1[vseg{idx}]"
        )
        seg_labels.append(f"[vseg{idx}]")

    filter_parts.append(f"{''.join(seg_labels)}concat=n={len(slide_paths)}:v=1:a=0[vbase]")
    ass_rel = _rel_posix(ass_path)
    fonts_rel = _rel_posix(FONTS_DIR)
    filter_parts.append(f"[vbase]ass=filename='{ass_rel}':fontsdir='{fonts_rel}'[vout]")

    voice_idx = len(slide_paths)
    input_args.extend(["-i", _rel_posix(voice_path)])
    music_tracks = _find_music_tracks()
    if music_tracks:
        music_idx = voice_idx + 1
        input_args.extend(["-stream_loop", "-1", "-i", _rel_posix(random.choice(music_tracks))])
        fade_start = max(0.0, total_dur - 1.0)
        filter_parts.append(
            f"[{voice_idx}:a]loudnorm=I=-16:TP=-1.5:LRA=11,apad=pad_dur=0.4[va];"
            f"[{music_idx}:a]volume={music_vol:.2f},afade=t=out:st={fade_start:.2f}:d=1.0[ma];"
            f"[va][ma]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
        )
    else:
        filter_parts.append(f"[{voice_idx}:a]loudnorm=I=-16:TP=-1.5:LRA=11,apad=pad_dur=0.4[aout]")

    _, enc_args = detect_video_encoder()
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        *input_args,
        "-filter_complex",
        ";".join(filter_parts),
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        *enc_args,
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-b:a",
        "192k",
        "-t",
        f"{total_dur:.2f}",
        "-movflags",
        "+faststart",
        str(output_mp4.resolve()),
    ]
    proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg lỗi khi xuất video giá vàng (code={proc.returncode}): {(proc.stderr or '')[-1000:]}")


def build_gold_video_package(
    cfg: dict | None = None,
    gold_data: dict[str, Any] | None = None,
    out_base_dir: Path = OUT_DIR,
    save_slides_preview_dir: Path | None = None,
) -> dict[str, Any]:
    """Build output/YYYY-MM-DD/HHMM_gia_vang/ (video.mp4 + caption.txt) with natural HoaiMyNeural voice."""
    config = cfg or load_config()
    check_ffmpeg_tools()

    gold = gold_data or fetch_realtime_gold_prices()
    script_pkg = build_gold_script_package(gold)

    now_vn = _utc_now().astimezone(VN_TZ)
    day_folder = now_vn.strftime("%Y-%m-%d")
    hhmm_folder = f"{now_vn.strftime('%H%M')}_gia_vang"
    out_dir = out_base_dir / day_folder / hhmm_folder
    out_dir.mkdir(parents=True, exist_ok=True)
    output_mp4 = out_dir / "video.mp4"
    caption_path = out_dir / "caption.txt"

    voice_cfg = config.get("voice", {})
    voice = voice_cfg.get("gold") or voice_cfg.get("huong_b") or "vi-VN-HoaiMyNeural"
    rate = voice_cfg.get("rate", "+0%")
    sentence_pause = float(voice_cfg.get("sentence_pause_sec", 0.28))
    cta_pause = float(voice_cfg.get("cta_pause_sec", 0.45))

    job_temp = TEMP_DIR / f"gold_{int(time.time())}"
    job_temp.mkdir(parents=True, exist_ok=True)
    try:
        voice_path = job_temp / "voice.mp3"
        ass_path = job_temp / "subs.ass"
        voice_dur = asyncio.run(
            generate_voice_and_ass(
                script_pkg["tts_text"],
                voice=voice,
                rate=rate,
                audio_path=voice_path,
                ass_path=ass_path,
                banner_title="",
                cfg=config,
                cta_text=script_pkg["cta"],
                sentence_pause_sec=sentence_pause,
                cta_pause_sec=cta_pause,
                review_studio_filter=False,
                subtitle_text=script_pkg.get("display_text", ""),
            )
        )
        slide_paths = render_gold_slides(gold, job_temp)
        if save_slides_preview_dir is not None:
            save_slides_preview_dir.mkdir(parents=True, exist_ok=True)
            for sp in slide_paths:
                shutil.copy2(sp, save_slides_preview_dir / sp.name)

        _render_gold_mp4(slide_paths, voice_path, ass_path, output_mp4, voice_dur, config)
        if not output_mp4.exists() or output_mp4.stat().st_size < 10_000:
            raise RuntimeError("File video giá vàng không hợp lệ hoặc quá nhỏ.")
        caption_path.write_text(script_pkg["caption_txt"], encoding="utf-8")
    finally:
        shutil.rmtree(job_temp, ignore_errors=True)

    return {
        "out_dir": out_dir,
        "video_path": output_mp4,
        "caption_path": caption_path,
        "gold": gold,
        "script": script_pkg,
        "voice_dur": voice_dur,
    }

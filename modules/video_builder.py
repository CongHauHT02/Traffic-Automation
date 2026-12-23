"""Module 3: Generate edge-tts voice, clause-aligned safe-zone ASS subtitles, top title banner, Ken Burns / multi-clip 9:16 visuals, and render MP4 via FFmpeg."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import time
import unicodedata
import wave
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote_plus

import edge_tts
import requests

from modules import BASE_DIR, PLATFORM_OUTPUT_FILES, get_logger, load_config, resolve_export_platforms
from modules.collector import _image_dedup_key, _upgrade_cdn_image_url

TEMP_DIR = BASE_DIR / "temp"
FONTS_DIR = BASE_DIR / "assets" / "fonts"
BG_DIR = BASE_DIR / "backgrounds"
MUSIC_DIR = BASE_DIR / "music"
OUT_DIR = BASE_DIR / "output"
SECRETS_PATH = BASE_DIR / "config" / "tts_secrets.json"
CLONE_SAMPLE_PATH = BASE_DIR / "assets" / "voice_sample.wav"
CLONE_TEXT_PATH = BASE_DIR / "assets" / "voice_sample.txt"

# Natural female voice audio chain: gentle leveling compressor only (no bass EQ or asetrate pitch shift)
_SOFT_COMP_AF = "acompressor=threshold=-18dB:ratio=2.5:attack=5:release=60"


def _is_male_voice_id(voice_name: str) -> bool:
    return "namminh" in (voice_name or "").lower()

HEADERS = {"User-Agent": "AutoShortsVN/1.0 (https://github.com/CongHauHT02/Traffic-Automation)"}
AUDIO_EXTS = ("*.mp3", "*.wav", "*.m4a", "*.aac", "*.ogg")

logger = get_logger("video_builder")


def _resolve_runtime_keys(cfg: dict | None = None) -> dict[str, str]:
    """Resolve optional TTS/stock API keys cleanly from env vars, gitignored config/tts_secrets.json, and config.json."""
    config = cfg or {}
    tts_cfg = config.get("tts_provider", {}) if isinstance(config.get("tts_provider"), dict) else {}
    video_cfg = config.get("video", {}) if isinstance(config.get("video"), dict) else {}

    secrets: dict = {}
    if SECRETS_PATH.exists():
        try:
            loaded = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                secrets = loaded
        except Exception as exc:
            logger.warning(f"  [!] Không đọc được {SECRETS_PATH.name}: {exc}")

    def pick(env_name: str, secret_key: str, cfg_val: str = "") -> str:
        return (os.environ.get(env_name) or str(secrets.get(secret_key, "")) or str(cfg_val or "")).strip()

    cfg_pref = str(tts_cfg.get("preferred", "")).strip().lower()
    if cfg_pref and cfg_pref != "auto":
        preferred_tts = cfg_pref
    else:
        preferred_tts = (
            os.environ.get("TTS_PREFERRED")
            or str(secrets.get("preferred", ""))
            or cfg_pref
            or "auto"
        ).strip().lower()

    return {
        "preferred_tts": preferred_tts,
        "fpt_api_key": pick("FPT_API_KEY", "fpt_api_key", tts_cfg.get("fpt_api_key", "")),
        "fpt_voice": pick("FPT_TTS_VOICE", "fpt_voice", tts_cfg.get("fpt_voice", "banmai")) or "banmai",
        "viettel_token": pick("VIETTEL_TTS_TOKEN", "viettel_token", tts_cfg.get("viettel_token", "")),
        "viettel_voice": pick("VIETTEL_TTS_VOICE", "viettel_voice", tts_cfg.get("viettel_voice", "hn-quynhanh")) or "hn-quynhanh",
        "pexels_api_key": pick("PEXELS_API_KEY", "pexels_api_key", video_cfg.get("pexels_api_key", "")),
        "pixabay_api_key": pick("PIXABAY_API_KEY", "pixabay_api_key", video_cfg.get("pixabay_api_key", "")),
    }


def slugify_vi(text: str, max_len: int = 45) -> str:
    """Create a clean ASCII folder name from a Vietnamese title."""
    norm = unicodedata.normalize("NFKD", text or "video")
    ascii_str = norm.replace("đ", "d").replace("Đ", "D").encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", ascii_str).strip("_").lower()
    return (slug[:max_len].strip("_")) or "video"


def _rel_posix(path: Path) -> str:
    """Return path relative to BASE_DIR using forward slashes (safe for Windows FFmpeg filters)."""
    return path.resolve().relative_to(BASE_DIR.resolve()).as_posix()


def check_ffmpeg_tools() -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError(
            "Không tìm thấy ffmpeg/ffprobe trong PATH. Cài trên Windows bằng: winget install Gyan.FFmpeg"
        )


@lru_cache(maxsize=1)
def detect_video_encoder() -> tuple[str, list[str]]:
    """Probe whether h264_nvenc actually works on this GPU; fallback safely to libx264 veryfast."""
    check_ffmpeg_tools()
    probe_cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=64x64:d=0.1:r=30",
        "-pix_fmt",
        "yuv420p",
        "-c:v",
        "h264_nvenc",
        "-preset",
        "fast",
        "-f",
        "null",
        "-",
    ]
    try:
        res = subprocess.run(
            probe_cmd,
            cwd=BASE_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        if res.returncode == 0:
            logger.info("[*] GPU probe thành công: dùng encoder 'h264_nvenc'.")
            return "h264_nvenc", ["-c:v", "h264_nvenc", "-preset", "fast", "-cq", "23"]
    except Exception:
        pass

    logger.info("[*] Không có GPU NVENC khả dụng: dùng encoder CPU 'libx264 -preset veryfast'.")
    return "libx264", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-threads", "4"]


def get_media_duration(file_path: Path) -> float:
    """Return duration in seconds via ffprobe."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(file_path),
    ]
    out = subprocess.check_output(cmd, text=True, timeout=15).strip()
    return max(0.1, float(out))


def get_image_dimensions(img_path: Path) -> tuple[int, int] | None:
    """Probe decoded image dimensions via ffprobe without extra Python dependencies."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "csv=s=x:p=0",
        str(img_path),
    ]
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=10).strip()
        if "x" not in out:
            return None
        w_str, h_str = out.splitlines()[0].split("x", 1)
        return int(w_str), int(h_str)
    except Exception:
        return None


def _fmt_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    cs = int(round((seconds - int(seconds)) * 100))
    if cs >= 100:
        s += 1
        cs -= 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _norm_token(word: str) -> str:
    return re.sub(r"[^\w]", "", (word or "").lower())


def _split_clauses_to_balanced_chunks(text: str, max_words: int = 4) -> list[list[str]]:
    """Split text strictly along punctuation boundaries (never splitting decimal numbers like 3,1) and balance into 2-4 word chunks."""
    raw_clauses = re.split(r"(?<!\d)[.!?,;:](?!\d)\s*|[\(\)\n]+|\s+[-–—]+\s+", text or "")
    chunks: list[list[str]] = []
    for clause in raw_clauses:
        words = [
            re.sub(r"^[^\w]+|[^\w%]+$", "", w) if w != "%" else ""
            for w in clause.split()
        ]
        words = [w for w in words if w]
        if not words:
            continue
        if len(words) <= max_words:
            chunks.append(words)
            continue

        n_lines = math.ceil(len(words) / max_words)
        q, r = divmod(len(words), n_lines)
        pos = 0
        for line_i in range(n_lines):
            take = q + (1 if line_i < r else 0)
            chunks.append(words[pos : pos + take])
            pos += take
    return chunks


def _interpolate_missing_words(
    flat_words: list[str],
    anchors: list[tuple[float, float] | None],
    total_dur: float,
) -> list[tuple[float, float]]:
    """Fill any missing WordBoundary word timings proportionally by character weight so no word ever vanishes."""
    n = len(flat_words)
    if n == 0:
        return []

    resolved: list[tuple[float, float] | None] = list(anchors)
    i = 0
    while i < n:
        if resolved[i] is not None:
            i += 1
            continue
        j = i
        while j < n and resolved[j] is None:
            j += 1
        t_start = resolved[i - 1][1] if i > 0 and resolved[i - 1] is not None else 0.0
        t_end = resolved[j][0] if j < n and resolved[j] is not None else max(total_dur, t_start + 0.3 * (j - i))
        if t_end <= t_start:
            t_end = t_start + 0.15 * (j - i)

        weights = [max(1, len(flat_words[k])) for k in range(i, j)]
        total_w = sum(weights)
        cursor = t_start
        for offset, k in enumerate(range(i, j)):
            dur = (t_end - t_start) * (weights[offset] / total_w)
            seg_end = t_end if k == j - 1 else cursor + dur
            resolved[k] = (cursor, max(seg_end, cursor + 0.08))
            cursor = seg_end
        i = j

    return [r for r in resolved if r is not None]


def _distribute_words_in_span(words: list[str], start: float, end: float) -> list[tuple[float, float]]:
    if not words:
        return []
    weights = [max(1, len(w)) for w in words]
    tot_w = max(1, sum(weights))
    span = max(0.15 * len(words), end - start)
    out: list[tuple[float, float]] = []
    cur = start
    for idx, w_len in enumerate(weights):
        dur = span * (w_len / tot_w)
        nxt = end if idx == len(weights) - 1 else cur + dur
        out.append((cur, max(nxt, cur + 0.08)))
        cur = nxt
    return out


def _align_chunks_to_events(
    tts_text: str,
    events: list[dict],
    voice_dur: float,
    max_words: int = 4,
    subtitle_text: str = "",
) -> list[dict]:
    """Build clause-respecting 2-4 word cues aligned to WordBoundary or SentenceBoundary timestamps."""
    sb_events: list[dict] = []
    wb_tokens: list[tuple[str, float, float]] = []
    for ev in events:
        txt = (ev.get("text") or "").strip()
        if not txt:
            continue
        ev_words = txt.split()
        if len(ev_words) == 1:
            wb_tokens.append((_norm_token(ev_words[0]), ev["start"], max(ev["end"], ev["start"] + 0.06)))
        else:
            sb_events.append(ev)

    clean_sub = re.sub(r"\s+", " ", re.sub(r"[\"'‘’“”<>]", "", subtitle_text or "")).strip()
    if clean_sub and sb_events:
        sub_sentences = _split_sentences_clean(clean_sub)
        if len(sub_sentences) == len(sb_events):
            cues_sub: list[dict] = []
            for disp_sent, ev in zip(sub_sentences, sb_events):
                sent_chunks = _split_clauses_to_balanced_chunks(disp_sent, max_words=max_words)
                flat_sent = [w for ch in sent_chunks for w in ch]
                if not flat_sent:
                    continue
                span_timings = _distribute_words_in_span(
                    flat_sent,
                    ev["start"],
                    max(ev["end"], ev["start"] + 0.2),
                )
                cur = 0
                for ch in sent_chunks:
                    k = len(ch)
                    ch_start = span_timings[cur][0]
                    ch_end = max(span_timings[cur + k - 1][1], ch_start + 0.18)
                    cues_sub.append({"start": ch_start, "end": ch_end, "text": " ".join(ch)})
                    cur += k
            if cues_sub:
                return cues_sub

    chunks = _split_clauses_to_balanced_chunks(tts_text, max_words=max_words)
    if not chunks:
        return []

    flat_words = [w for ch in chunks for w in ch]

    anchors: list[tuple[float, float] | None] = [None] * len(flat_words)
    if len(wb_tokens) >= max(3, int(len(flat_words) * 0.4)):
        wb_idx = 0
        total_w_cnt = max(1, len(flat_words))
        total_wb_cnt = max(1, len(wb_tokens))
        for w_idx, w in enumerate(flat_words):
            norm_w = _norm_token(w)
            if not norm_w:
                continue
            expected_ratio = w_idx / total_w_cnt
            limit = min(len(wb_tokens), wb_idx + 5)
            for k in range(wb_idx, limit):
                token_ratio = k / total_wb_cnt
                # Reject out-of-position matches (prevents late CTA words from snapping to early tokens)
                if abs(token_ratio - expected_ratio) > 0.18:
                    continue
                if wb_tokens[k][0] == norm_w:
                    anchors[w_idx] = (wb_tokens[k][1], wb_tokens[k][2])
                    wb_idx = k + 1
                    break
        speech_end = max(0.5, voice_dur - 0.04)
        timings = _interpolate_missing_words(flat_words, anchors, speech_end)
    elif sb_events:
        # Align each SentenceBoundary slice accurately to flat_words so per-sentence timing never drifts
        timings = [(0.0, 0.0)] * len(flat_words)
        word_cursor = 0
        for s_idx, ev in enumerate(sb_events):
            sb_chunks = _split_clauses_to_balanced_chunks(ev["text"], max_words=max_words)
            sb_word_count = sum(len(c) for c in sb_chunks)
            if s_idx == len(sb_events) - 1:
                take = len(flat_words) - word_cursor
            else:
                take = min(sb_word_count, len(flat_words) - word_cursor)
            if take <= 0:
                continue
            span_timings = _distribute_words_in_span(
                flat_words[word_cursor : word_cursor + take],
                ev["start"],
                max(ev["end"], ev["start"] + 0.2),
            )
            timings[word_cursor : word_cursor + take] = span_timings
            word_cursor += take
        if word_cursor < len(flat_words):
            t_tail = timings[word_cursor - 1][1] if word_cursor > 0 else 0.0
            timings[word_cursor:] = _distribute_words_in_span(
                flat_words[word_cursor:], t_tail, max(t_tail + 0.5, voice_dur - 0.04)
            )
    else:
        speech_end = max(0.5, voice_dur - 0.04)
        timings = _interpolate_missing_words(flat_words, anchors, speech_end)

    speech_end = max(0.5, voice_dur - 0.04)
    # Guarantee 100% trailing CTA coverage up to speech_end if trailing anchors drifted or ended early
    if timings and timings[-1][1] < speech_end - 0.6:
        last_true_anchor = -1
        for idx in range(len(anchors) - 1, -1, -1):
            if anchors[idx] is not None and anchors[idx][1] <= speech_end - 0.5:
                last_true_anchor = idx
                break
        tail_from = last_true_anchor + 1 if last_true_anchor >= 0 and last_true_anchor < len(flat_words) - 3 else max(0, int(len(flat_words) * 0.78))
        t0 = timings[tail_from - 1][1] if tail_from > 0 else 0.0
        if speech_end > t0 + 0.4:
            timings[tail_from:] = _distribute_words_in_span(flat_words[tail_from:], t0, speech_end)

    cues: list[dict] = []
    cursor = 0
    for ch in chunks:
        k = len(ch)
        ch_start = timings[cursor][0]
        ch_end = max(timings[cursor + k - 1][1], ch_start + 0.18)
        cues.append({"start": ch_start, "end": ch_end, "text": " ".join(ch)})
        cursor += k
    return cues


def build_ass_subtitles(
    tts_text: str,
    events: list[dict],
    ass_path: Path,
    voice_dur: float,
    total_dur: float,
    banner_title: str = "",
    banner_font_size: int = 46,
    font_name: str = "Be Vietnam Pro ExtraBold",
    words_per_line: int = 4,
    subtitle_text: str = "",
    show_follow_badge: bool = False,
    follow_badge_text: str = "",
    badge_platform: str = "",
) -> None:
    """Write ASS with TopHook header box (MarginV=195), clause-clean subtitles (MarginV=330), and optional platform-specific final-4s FollowBadge."""
    # Style TopHook: BorderStyle=3 uses OutlineColour as background box color (&H101818B8 = rich crimson badge)
    plat = (badge_platform or "").strip().lower()
    active_badge = show_follow_badge or bool(plat)
    resolved_badge_text = follow_badge_text.strip()
    if active_badge and not resolved_badge_text:
        resolved_badge_text = (
            "↙ Theo dõi trang đón tin mỗi ngày" if plat == "facebook" else "Đón tin mới mỗi ngày ➔"
        )

    badge_style_line = ""
    if active_badge and resolved_badge_text:
        if plat == "facebook":
            # Bottom-left above subtitles (MarginV=485) & above Facebook bottom 420px Page Name bar
            badge_style_line = (
                f"Style: FollowBadge,{font_name},28,&H00FFFFFF,&H00FFFFFF,&H550F172A,&H550F172A,"
                "0,0,0,0,100,100,0,0,3,13,0,1,36,30,485,1\n"
            )
        else:
            # Bottom-right directly under card edge, aligned horizontally with Facebook badge above subtitles
            badge_style_line = (
                f"Style: FollowBadge,{font_name},28,&H00FFFFFF,&H00FFFFFF,&H550F172A,&H550F172A,"
                "0,0,0,0,100,100,0,0,3,13,0,3,30,36,485,1\n"
            )

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_name},62,&H0000FFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,5,2,2,90,90,330,1
Style: TopHook,{font_name},{banner_font_size},&H00FFFFFF,&H00FFFFFF,&H101818B8,&H80000000,0,0,0,0,100,100,0,0,3,16,0,8,90,90,195,1
{badge_style_line}
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    cues = _align_chunks_to_events(tts_text, events, voice_dur, max_words=words_per_line, subtitle_text=subtitle_text)
    if cues:
        # Ensure the final subtitle cue always stays visible until the very last syllable of the CTA finishes
        cues[-1]["end"] = max(cues[-1]["end"], min(total_dur - 0.05, voice_dur))

    lines: list[str] = []
    if banner_title.strip():
        safe_banner = banner_title.replace("{", "").replace("}", "").strip()
        lines.append(
            f"Dialogue: 1,{_fmt_ass_time(0.0)},{_fmt_ass_time(total_dur)},TopHook,,0,0,0,,{safe_banner}"
        )

    if active_badge and resolved_badge_text:
        badge_start = max(0.0, total_dur - 4.0)
        safe_badge = resolved_badge_text.replace("{", "").replace("}", "").strip()
        lines.append(
            f"Dialogue: 2,{_fmt_ass_time(badge_start)},{_fmt_ass_time(total_dur)},FollowBadge,,0,0,0,,{{\\fad(250,0)}}{safe_badge}"
        )

    for idx, cue in enumerate(cues):
        start = cue["start"]
        end = cue["end"]
        if idx + 1 < len(cues):
            next_start = cues[idx + 1]["start"]
            # Bridge pauses under 0.55s so subtitles never blink blank between phrases/dashes
            if 0 < next_start - end < 0.55:
                end = next_start
            elif end > next_start:
                end = max(start + 0.12, next_start)
        clean_txt = re.sub(r"\s+", " ", cue["text"]).replace("{", "").replace("}", "").strip().upper()
        if clean_txt:
            lines.append(
                f"Dialogue: 0,{_fmt_ass_time(start)},{_fmt_ass_time(end)},Default,,0,0,0,,{clean_txt}"
            )

    ass_path.write_text(header + "\n".join(lines), encoding="utf-8-sig")


def _split_sentences_clean(safe_text: str) -> list[str]:
    sentences = [s.strip() for s in re.split(r"(?<!\d)(?<=[.!?])\s+", safe_text) if s.strip()]
    return sentences or ([safe_text] if safe_text else [])


def _resolve_cta_start_index(sentences: list[str], cta_text: str = "") -> int | None:
    """Return sentence index where CTA starts so extra pause precedes CTA without splitting multi-sentence CTAs."""
    if len(sentences) < 2:
        return None
    if cta_text:
        clean_cta = re.sub(r"[\"'‘’“”<>]", "", cta_text)
        cta_sents = _split_sentences_clean(re.sub(r"\s+", " ", clean_cta).strip())
        if 1 <= len(cta_sents) < len(sentences):
            return len(sentences) - len(cta_sents)
    return len(sentences) - 1


def _trim_wav_silence(
    src_path: Path,
    dst_wav: Path,
    tempo: float = 1.0,
    review_pitch_tempo: bool = False,
) -> None:
    """Normalize voice snippet to trimmed 48kHz mono WAV preserving natural vocal pitch."""
    filters: list[str] = []
    if abs(tempo - 1.0) > 0.01:
        filters.append(f"atempo={tempo:.2f}")
    filters.extend(
        [
            "silenceremove=start_periods=1:start_threshold=-45dB:detection=peak",
            "areverse,silenceremove=start_periods=1:start_threshold=-45dB:detection=peak,areverse",
        ]
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(src_path),
            "-af",
            ",".join(filters),
            "-ar",
            "48000",
            "-ac",
            "1",
            str(dst_wav),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )


def _stitch_sentence_wavs_with_pauses(
    part_wavs: list[Path],
    sentences: list[str],
    audio_path: Path,
    cta_start_idx: int | None,
    sentence_pause_sec: float = 0.28,
    cta_pause_sec: float = 0.45,
    post_af: str = _SOFT_COMP_AF,
) -> list[dict]:
    """Concatenate per-sentence WAVs with exact pauses and studio compression/EQ filter."""
    sentence_events: list[dict] = []
    input_args: list[str] = []
    concat_labels: list[str] = []
    cursor = 0.0
    in_idx = 0

    for idx, (wav, sent) in enumerate(zip(part_wavs, sentences)):
        s_dur = get_media_duration(wav)
        sentence_events.append({"start": cursor, "end": cursor + s_dur, "text": sent})
        input_args.extend(["-i", str(wav)])
        concat_labels.append(f"[{in_idx}:a]")
        in_idx += 1

        if idx < len(part_wavs) - 1:
            pause_sec = cta_pause_sec if (cta_start_idx is not None and idx + 1 == cta_start_idx) else sentence_pause_sec
            if pause_sec > 0.01:
                input_args.extend(["-f", "lavfi", "-t", f"{pause_sec:.2f}", "-i", "anullsrc=r=48000:cl=mono"])
                concat_labels.append(f"[{in_idx}:a]")
                in_idx += 1
            cursor += s_dur + pause_sec

    if post_af:
        filter_graph = f"{''.join(concat_labels)}concat=n={len(concat_labels)}:v=0:a=1[aconc];[aconc]{post_af}[aout]"
    else:
        filter_graph = f"{''.join(concat_labels)}concat=n={len(concat_labels)}:v=0:a=1[aout]"

    codec_args = ["-c:a", "pcm_s16le"] if audio_path.suffix.lower() == ".wav" else ["-b:a", "192k"]
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            *input_args,
            "-filter_complex",
            filter_graph,
            "-map",
            "[aout]",
            "-ar",
            "48000",
            *codec_args,
            str(audio_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=45,
    )
    return sentence_events


def _apply_full_clip_review_fx(
    raw_audio: Path,
    out_mp3: Path,
    raw_events: list[dict],
    apply_pitch_tempo: bool = False,
    post_af: str = _SOFT_COMP_AF,
) -> list[dict]:
    """Fallback gentle compression processor for unsplit audio tracks preserving natural pitch."""
    if not post_af:
        shutil.move(str(raw_audio), str(out_mp3))
        return raw_events

    old_dur = get_media_duration(raw_audio)
    filters: list[str] = [post_af]

    codec_args = ["-c:a", "pcm_s16le"] if out_mp3.suffix.lower() == ".wav" else ["-b:a", "192k"]
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(raw_audio),
            "-af",
            ",".join(filters),
            "-ar",
            "48000",
            *codec_args,
            str(out_mp3),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=45,
    )
    raw_audio.unlink(missing_ok=True)
    new_dur = get_media_duration(out_mp3)
    ratio = (new_dur / old_dur) if old_dur > 0.1 else 1.0
    return [
        {**ev, "start": ev["start"] * ratio, "end": ev["end"] * ratio}
        for ev in raw_events
    ]


def _detect_internal_silences(audio_path: Path, min_dur: float = 0.14) -> list[tuple[float, float]]:
    """Return (start, end) silence intervals detected inside an audio file."""
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-i",
                str(audio_path),
                "-af",
                f"silencedetect=noise=-38dB:d={min_dur:.2f}",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        starts = [float(x) for x in re.findall(r"silence_start:\s*([0-9.]+)", proc.stderr or "")]
        ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", proc.stderr or "")]
        return list(zip(starts, ends))
    except Exception:
        return []


def _find_sentence_cut_points(
    raw_mp3: Path,
    raw_events: list[dict],
    sentences: list[str],
    voice_dur: float,
) -> list[float] | None:
    """Locate exactly len(sentences)-1 split timestamps between sentences from boundaries or silence."""
    needed = len(sentences) - 1
    if needed <= 0:
        return []

    cuts: list[float] = []
    if len(raw_events) == len(sentences):
        cuts = [
            (raw_events[i]["end"] + raw_events[i + 1]["start"]) / 2.0
            for i in range(needed)
        ]
    else:
        sent_word_counts = [len(re.findall(r"\w+", s)) for s in sentences]
        total_w = sum(sent_word_counts)
        if total_w > 0 and len(raw_events) >= total_w and abs(len(raw_events) - total_w) <= max(2, len(sentences)):
            cursor = 0
            for idx in range(needed):
                cursor += sent_word_counts[idx]
                left_ev = raw_events[min(cursor - 1, len(raw_events) - 1)]
                right_ev = raw_events[min(cursor, len(raw_events) - 1)]
                cuts.append((left_ev["end"] + right_ev["start"]) / 2.0)

    if len(cuts) != needed:
        # Real edge-tts periods produce ~0.75-1.0s silences whereas commas are ~0.2-0.4s; prefer true sentence breaks >= 0.50s
        long_silences = [
            (s, e)
            for s, e in _detect_internal_silences(raw_mp3, min_dur=0.50)
            if s > 0.25 and e < voice_dur - 0.15
        ]
        if len(long_silences) == needed:
            cuts = [(s + e) / 2.0 for s, e in long_silences]
        elif len(long_silences) > needed:
            picked = sorted(
                sorted(long_silences, key=lambda x: x[1] - x[0], reverse=True)[:needed],
                key=lambda x: x[0],
            )
            cuts = [(s + e) / 2.0 for s, e in picked]
        else:
            silences = [
                (s, e)
                for s, e in _detect_internal_silences(raw_mp3, min_dur=0.14)
                if s > 0.20 and e < voice_dur - 0.15
            ]
            if len(silences) == needed:
                cuts = [(s + e) / 2.0 for s, e in silences]

    if len(cuts) == needed and all(0.1 < cuts[i] < voice_dur - 0.1 for i in range(needed)):
        if all(cuts[i] < cuts[i + 1] - 0.15 for i in range(needed - 1)):
            return cuts
    return None


def _expand_edge_audio_pauses(
    raw_mp3: Path,
    raw_events: list[dict],
    sentences: list[str],
    out_mp3: Path,
    cta_start_idx: int | None,
    sentence_pause_sec: float,
    cta_pause_sec: float,
    review_studio_filter: bool = False,
    is_male_voice: bool = False,
) -> list[dict]:
    """Re-space edge-tts audio with 0.28s/0.45s pauses; keep natural pitch + gentle compressor without bass shift."""
    apply_male_fx = False
    post_af = _SOFT_COMP_AF
    voice_dur = get_media_duration(raw_mp3)
    cuts = _find_sentence_cut_points(raw_mp3, raw_events, sentences, voice_dur)
    if not cuts:
        return _apply_full_clip_review_fx(
            raw_mp3,
            out_mp3,
            raw_events,
            apply_pitch_tempo=apply_male_fx,
            post_af=post_af,
        )

    bounds = [0.0, *cuts, voice_dur]
    work_dir = out_mp3.parent
    part_wavs: list[Path] = []
    try:
        for idx in range(len(sentences)):
            slice_wav = work_dir / f"edge_slice_{idx}.wav"
            trimmed_wav = work_dir / f"edge_part_{idx}.wav"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(raw_mp3),
                    "-ss",
                    f"{bounds[idx]:.3f}",
                    "-to",
                    f"{bounds[idx + 1]:.3f}",
                    "-ar",
                    "48000",
                    "-ac",
                    "1",
                    str(slice_wav),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
            )
            _trim_wav_silence(
                slice_wav,
                trimmed_wav,
                tempo=1.0,
                review_pitch_tempo=apply_male_fx,
            )
            slice_wav.unlink(missing_ok=True)
            part_wavs.append(trimmed_wav)
        events = _stitch_sentence_wavs_with_pauses(
            part_wavs,
            sentences,
            out_mp3,
            cta_start_idx=cta_start_idx,
            sentence_pause_sec=sentence_pause_sec,
            cta_pause_sec=cta_pause_sec,
            post_af=post_af,
        )
        raw_mp3.unlink(missing_ok=True)
        return events
    except Exception as exc:
        logger.warning(f"  [!] Không tách được khoảng nghỉ edge-tts ({exc}), dùng xử lý nguyên đoạn.")
        if raw_mp3.exists():
            return _apply_full_clip_review_fx(
                raw_mp3,
                out_mp3,
                raw_events,
                apply_pitch_tempo=apply_male_fx,
                post_af=post_af,
            )
        return raw_events
    finally:
        for w in part_wavs:
            w.unlink(missing_ok=True)


_VIENEU_CACHE: dict[str, object] = {}


@lru_cache(maxsize=1)
def _has_gpu_for_voice_clone() -> bool:
    """Detect CUDA GPU availability (via NVENC probe or nvidia-smi) without requiring PyTorch."""
    try:
        enc_name, _ = detect_video_encoder()
        if enc_name == "h264_nvenc":
            return True
    except Exception:
        pass
    if shutil.which("nvidia-smi"):
        try:
            res = subprocess.run(
                ["nvidia-smi", "-L"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if res.returncode == 0:
                return True
        except Exception:
            pass
    return False


def _synthesize_voice_clone(
    safe_text: str,
    audio_path: Path,
    sample_path: Path,
    sample_text: str = "",
    cta_start_idx: int | None = None,
    sentence_pause_sec: float = 0.28,
    cta_pause_sec: float = 0.45,
) -> list[dict]:
    """Optional GPU zero-shot voice cloning from assets/voice_sample.wav using VieNeu-TTS or F5-TTS CLI."""
    sentences = _split_sentences_clean(safe_text)
    work_dir = audio_path.parent
    part_wavs: list[Path] = []
    ref_text = (sample_text or "").strip()
    if not ref_text and CLONE_TEXT_PATH.exists():
        try:
            ref_text = CLONE_TEXT_PATH.read_text(encoding="utf-8").strip()
        except Exception:
            ref_text = ""

    try:
        try:
            from vieneu import Vieneu  # type: ignore

            if "default" not in _VIENEU_CACHE:
                _VIENEU_CACHE["default"] = Vieneu()
            tts = _VIENEU_CACHE["default"]
            for idx, sent in enumerate(sentences):
                raw_wav = work_dir / f"clone_raw_{idx}.wav"
                part_wav = work_dir / f"clone_part_{idx}.wav"
                audio_arr = tts.infer(text=sent, ref_audio=str(sample_path), denoise=True)
                tts.save(audio_arr, str(raw_wav))
                _trim_wav_silence(raw_wav, part_wav, tempo=1.0, review_pitch_tempo=False)
                raw_wav.unlink(missing_ok=True)
                part_wavs.append(part_wav)

            return _stitch_sentence_wavs_with_pauses(
                part_wavs,
                sentences,
                audio_path,
                cta_start_idx=cta_start_idx,
                sentence_pause_sec=sentence_pause_sec,
                cta_pause_sec=cta_pause_sec,
                post_af="",
            )
        except ImportError:
            pass

        f5_cli = shutil.which("f5-tts_infer-cli")
        if f5_cli:
            for idx, sent in enumerate(sentences):
                out_sub = work_dir / f"f5_out_{idx}"
                out_sub.mkdir(parents=True, exist_ok=True)
                raw_wav = out_sub / "infer_cli_out.wav"
                part_wav = work_dir / f"clone_part_{idx}.wav"
                cmd = [
                    f5_cli,
                    "--ref_audio",
                    str(sample_path),
                    "--gen_text",
                    sent,
                    "--output_dir",
                    str(out_sub),
                    "--output_file",
                    raw_wav.name,
                ]
                if ref_text:
                    cmd.extend(["--ref_text", ref_text])
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
                if not raw_wav.exists():
                    wavs = sorted(out_sub.glob("*.wav"))
                    if not wavs:
                        raise RuntimeError("f5-tts_infer-cli không xuất file WAV.")
                    raw_wav = wavs[0]
                _trim_wav_silence(raw_wav, part_wav, tempo=1.0, review_pitch_tempo=False)
                shutil.rmtree(out_sub, ignore_errors=True)
                part_wavs.append(part_wav)

            return _stitch_sentence_wavs_with_pauses(
                part_wavs,
                sentences,
                audio_path,
                cta_start_idx=cta_start_idx,
                sentence_pause_sec=sentence_pause_sec,
                cta_pause_sec=cta_pause_sec,
                post_af="",
            )

        raise RuntimeError("Chưa cài thư viện VieNeu-TTS ('vieneu') hoặc 'f5-tts_infer-cli'.")
    finally:
        for w in part_wavs:
            w.unlink(missing_ok=True)


def _build_sentence_events_from_audio(audio_path: Path, safe_text: str) -> list[dict]:
    """Derive SentenceBoundary timings for pre-synthesized audio via ffmpeg silencedetect with proportional fallback."""
    voice_dur = get_media_duration(audio_path)
    sentences = _split_sentences_clean(safe_text)
    if not sentences:
        return []

    speech_end = max(0.25, voice_dur - 0.12)
    spans: list[tuple[float, float]] = []
    starts_ends = _detect_internal_silences(audio_path, min_dur=0.16)
    cursor = 0.0
    for s_pos, e_pos in starts_ends:
        if s_pos > cursor + 0.20 and s_pos < speech_end - 0.15:
            spans.append((cursor, s_pos))
            cursor = max(cursor, e_pos)
    if speech_end > cursor + 0.15:
        spans.append((cursor, speech_end))

    if len(spans) == len(sentences):
        return [
            {"start": st, "end": en, "text": sent}
            for sent, (st, en) in zip(sentences, spans)
        ]

    # Proportional distribution across spoken span when detected silences don't match sentence count
    weights = [max(1, len(s)) for s in sentences]
    total_w = sum(weights)
    cursor = 0.0
    events: list[dict] = []
    for sent, w in zip(sentences, weights):
        dur = speech_end * (w / total_w)
        events.append({"start": cursor, "end": cursor + dur, "text": sent})
        cursor += dur
    return events


def _normalize_external_tts_audio(raw_bytes: bytes, audio_path: Path, provider_tag: str) -> None:
    """Save raw MP3 response to *_raw.mp3, trim silence, and normalize with _SOFT_COMP_AF to 48kHz mono PCM/MP3."""
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    raw_mp3 = audio_path.parent / f"{audio_path.stem}_{provider_tag}_raw.mp3"
    trimmed_wav = audio_path.parent / f"{audio_path.stem}_{provider_tag}_trimmed.wav"
    try:
        raw_mp3.write_bytes(raw_bytes)
        _trim_wav_silence(raw_mp3, trimmed_wav, tempo=1.0)
        codec_args = ["-c:a", "pcm_s16le"] if audio_path.suffix.lower() == ".wav" else ["-b:a", "192k"]
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(trimmed_wav),
                "-af",
                _SOFT_COMP_AF,
                "-ar",
                "48000",
                "-ac",
                "1",
                *codec_args,
                str(audio_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=45,
        )
    finally:
        raw_mp3.unlink(missing_ok=True)
        trimmed_wav.unlink(missing_ok=True)


def _synthesize_fpt_ai(safe_text: str, audio_path: Path, api_key: str, voice: str = "banmai") -> list[dict]:
    """Optional FPT.AI v5 free-tier Vietnamese TTS provider (used only when fpt_api_key is configured)."""
    resp = requests.post(
        "https://api.fpt.ai/hmi/tts/v5",
        headers={"api-key": api_key, "voice": voice, "speed": "0"},
        data=safe_text.encode("utf-8"),
        timeout=15,
    )
    resp.raise_for_status()
    payload = resp.json()
    audio_url = (payload.get("async") or "").strip()
    if not audio_url:
        raise RuntimeError(f"FPT.AI không trả link audio: {payload}")

    for _ in range(14):
        time.sleep(0.8)
        dl = requests.get(audio_url, timeout=15)
        ctype = (dl.headers.get("content-type") or "").lower()
        if dl.status_code == 200 and len(dl.content) > 1000 and "json" not in ctype:
            _normalize_external_tts_audio(dl.content, audio_path, provider_tag="fpt")
            return _build_sentence_events_from_audio(audio_path, safe_text)
    raise RuntimeError("FPT.AI timeout khi chờ file audio async.")


def _synthesize_viettel_ai(
    safe_text: str,
    audio_path: Path,
    token: str,
    voice: str = "hn-quynhanh",
) -> list[dict]:
    """Optional Viettel AI free-tier Vietnamese TTS provider (used only when viettel_token is configured)."""
    resp = requests.post(
        "https://viettelai.vn/tts/speech_synthesis",
        headers={"accept": "*/*", "Content-Type": "application/json"},
        json={
            "text": safe_text,
            "voice": voice,
            "speed": 1.0,
            "tts_return_option": 3,
            "token": token,
            "without_filter": False,
        },
        timeout=20,
    )
    resp.raise_for_status()
    ctype = (resp.headers.get("content-type") or "").lower()
    if "application/json" in ctype or len(resp.content) <= 1000:
        raise RuntimeError(f"Viettel AI trả lỗi hoặc audio rỗng ({resp.text[:160]})")
    _normalize_external_tts_audio(resp.content, audio_path, provider_tag="viettel")
    return _build_sentence_events_from_audio(audio_path, safe_text)


_EDGE_TTS_CIRCUIT_OPEN = False
_EDGE_TTS_CIRCUIT_OPENED_AT = 0.0
_EDGE_TTS_CIRCUIT_COOLDOWN_SEC = 60.0


def reset_edge_tts_circuit() -> None:
    """Reset module-level edge-tts circuit breaker flag."""
    global _EDGE_TTS_CIRCUIT_OPEN, _EDGE_TTS_CIRCUIT_OPENED_AT
    _EDGE_TTS_CIRCUIT_OPEN = False
    _EDGE_TTS_CIRCUIT_OPENED_AT = 0.0


def _is_edge_tts_circuit_open() -> bool:
    """Return True if circuit is open and still within cooldown; auto-reset after cooldown expires."""
    global _EDGE_TTS_CIRCUIT_OPEN, _EDGE_TTS_CIRCUIT_OPENED_AT
    if not _EDGE_TTS_CIRCUIT_OPEN:
        return False
    elapsed = time.monotonic() - _EDGE_TTS_CIRCUIT_OPENED_AT
    if elapsed >= _EDGE_TTS_CIRCUIT_COOLDOWN_SEC:
        logger.info(
            f"  [*] Circuit breaker edge-tts đã hết thời gian chờ ({int(elapsed)}s >= {int(_EDGE_TTS_CIRCUIT_COOLDOWN_SEC)}s) -> tự động mở lại kết nối."
        )
        reset_edge_tts_circuit()
        return False
    remaining = max(1, int(_EDGE_TTS_CIRCUIT_COOLDOWN_SEC - elapsed))
    logger.warning(
        f"  [!] Circuit breaker edge-tts đang mở (còn ~{remaining}s cooldown), bỏ qua lần gọi này."
    )
    return True


async def _synthesize_audio_clip(
    safe_text: str,
    voice: str,
    rate: str,
    audio_path: Path,
    config: dict,
    cta_text: str = "",
    sentence_pause_sec: float = 0.28,
    cta_pause_sec: float = 0.45,
    use_review_fx: bool = False,
) -> list[dict]:
    """Synthesize a single TTS clip via (1) GPU clone -> (2) Viettel/FPT -> (3) edge-tts with 1006 backoff."""
    global _EDGE_TTS_CIRCUIT_OPEN, _EDGE_TTS_CIRCUIT_OPENED_AT

    sentences = _split_sentences_clean(safe_text)
    cta_start_idx = _resolve_cta_start_index(sentences, cta_text=cta_text)
    alt_voice = "vi-VN-NamMinhNeural" if "hoaimy" in (voice or "").lower() else "vi-VN-HoaiMyNeural"
    events: list[dict] = []
    synthesized = False

    keys = _resolve_runtime_keys(config)
    pref = keys["preferred_tts"]

    raw_clone_rel = str(
        (config.get("voice", {}) if isinstance(config.get("voice"), dict) else {}).get(
            "clone_sample_path", "assets/voice_sample.wav"
        )
        or "assets/voice_sample.wav"
    )
    clone_sample = Path(raw_clone_rel)
    if not clone_sample.is_absolute():
        clone_sample = BASE_DIR / clone_sample
    clone_require_gpu = bool((config.get("voice", {}) or {}).get("clone_require_gpu", True))
    if pref not in ("edge", "viettel", "fpt") and clone_sample.exists() and clone_sample.stat().st_size > 10_000:
        if not clone_require_gpu or _has_gpu_for_voice_clone():
            try:
                events = _synthesize_voice_clone(
                    safe_text,
                    audio_path,
                    sample_path=clone_sample,
                    sample_text=str((config.get("voice", {}) or {}).get("clone_sample_text", "") or ""),
                    cta_start_idx=cta_start_idx,
                    sentence_pause_sec=sentence_pause_sec,
                    cta_pause_sec=cta_pause_sec,
                )
                if audio_path.exists() and audio_path.stat().st_size > 1000:
                    logger.info(f"  [*] TTS provider=clone | Đã dùng giọng clone offline từ '{clone_sample.name}'.")
                    synthesized = True
            except Exception as exc:
                logger.warning(f"  [!] Không thể clone giọng từ '{clone_sample.name}' ({exc}), chuyển về edge-tts.")
                audio_path.unlink(missing_ok=True)
        else:
            logger.info("  [*] Phát hiện voice_sample.wav nhưng máy không có GPU CUDA -> dùng edge-tts + EQ Review Phim.")

    vn_order: list[str] = []
    if pref == "fpt":
        vn_order = ["fpt", "viettel"]
    elif pref not in ("edge", "piper"):
        vn_order = ["viettel", "fpt"]

    if not synthesized:
        for provider in vn_order:
            if provider == "viettel":
                if not keys["viettel_token"]:
                    if pref == "viettel":
                        logger.warning("  [!] Đã chọn Viettel AI nhưng chưa cấu hình viettel_token -> chuyển nguồn kế tiếp.")
                    continue
                try:
                    events = _synthesize_viettel_ai(
                        safe_text,
                        audio_path,
                        token=keys["viettel_token"],
                        voice=keys["viettel_voice"],
                    )
                    if audio_path.exists() and audio_path.stat().st_size > 1000:
                        logger.info(f"  [*] TTS provider=viettel | Đã dùng giọng Viettel AI ({keys['viettel_voice']}).")
                        synthesized = True
                        break
                except Exception as exc:
                    logger.warning(f"  [!] Viettel AI TTS lỗi ({exc}), thử nguồn kế tiếp.")
                    audio_path.unlink(missing_ok=True)
            elif provider == "fpt":
                if not keys["fpt_api_key"]:
                    if pref == "fpt":
                        logger.warning("  [!] Đã chọn FPT.AI nhưng chưa cấu hình fpt_api_key -> chuyển nguồn kế tiếp.")
                    continue
                try:
                    events = _synthesize_fpt_ai(
                        safe_text,
                        audio_path,
                        api_key=keys["fpt_api_key"],
                        voice=keys["fpt_voice"],
                    )
                    if audio_path.exists() and audio_path.stat().st_size > 1000:
                        logger.info(f"  [*] TTS provider=fpt | Đã dùng giọng FPT.AI ({keys['fpt_voice']}).")
                        synthesized = True
                        break
                except Exception as exc:
                    logger.warning(f"  [!] FPT.AI TTS lỗi ({exc}), thử nguồn kế tiếp.")
                    audio_path.unlink(missing_ok=True)

    if not synthesized and not _is_edge_tts_circuit_open():
        last_exc: Exception | None = None
        raw_edge_mp3 = audio_path.parent / f"{audio_path.stem}_edge_raw_tmp.mp3"
        attempts = [
            (voice, "WordBoundary", 0.0),
            (voice, "SentenceBoundary", 2.0),
            (alt_voice, "WordBoundary", 4.0),
            (alt_voice, "SentenceBoundary", 6.0),
        ]
        total_attempts = len(attempts)

        for attempt_idx, (active_voice, boundary_mode, delay_sec) in enumerate(attempts, start=1):
            if delay_sec > 0:
                logger.info(
                    f"  [*] Chờ {delay_sec:.1f}s trước lần thử edge-tts {attempt_idx}/{total_attempts} ({active_voice}/{boundary_mode})..."
                )
                await asyncio.sleep(delay_sec)
            else:
                logger.info(
                    f"  [*] Thử edge-tts {attempt_idx}/{total_attempts} ({active_voice}/{boundary_mode})..."
                )
            events = []
            try:
                async def _fetch_tts() -> list[dict]:
                    local_events: list[dict] = []
                    # Never pass pitch so Microsoft edge-tts keeps natural default pitch and avoids 1006 blocks
                    communicate = edge_tts.Communicate(
                        safe_text,
                        active_voice,
                        rate=rate,
                        boundary=boundary_mode,
                        connect_timeout=10,
                        receive_timeout=40,
                        max_retries=2,
                    )
                    with open(raw_edge_mp3, "wb") as f:
                        async for chunk in communicate.stream():
                            if chunk["type"] == "audio":
                                f.write(chunk["data"])
                            elif chunk["type"] in ("WordBoundary", "SentenceBoundary"):
                                start = chunk["offset"] / 10_000_000
                                duration = chunk["duration"] / 10_000_000
                                text_val = (chunk.get("text") or "").strip()
                                if text_val:
                                    local_events.append(
                                        {"start": start, "end": start + duration, "text": text_val}
                                    )
                    return local_events

                events = await asyncio.wait_for(_fetch_tts(), timeout=50.0)
                if raw_edge_mp3.exists() and raw_edge_mp3.stat().st_size > 1000:
                    if active_voice != voice:
                        logger.warning(f"  [*] Đã tự chuyển dự phòng sang giọng '{active_voice}'.")
                    events = _expand_edge_audio_pauses(
                        raw_edge_mp3,
                        events,
                        sentences,
                        audio_path,
                        cta_start_idx=cta_start_idx,
                        sentence_pause_sec=sentence_pause_sec,
                        cta_pause_sec=cta_pause_sec,
                        review_studio_filter=use_review_fx,
                        is_male_voice=_is_male_voice_id(active_voice),
                    )
                    last_exc = None
                    synthesized = True
                    reset_edge_tts_circuit()
                    logger.info(f"  [*] TTS provider=edge | Đã dùng giọng edge-tts ({active_voice}, rate={rate}).")
                    break
                raise RuntimeError("edge-tts trả về file audio rỗng hoặc quá ngắn")
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    f"  [!] edge-tts lần {attempt_idx}/{total_attempts} ({active_voice}/{boundary_mode}) lỗi: {str(exc) or type(exc).__name__}"
                )
                raw_edge_mp3.unlink(missing_ok=True)
                audio_path.unlink(missing_ok=True)

        if last_exc is not None:
            _EDGE_TTS_CIRCUIT_OPEN = True
            _EDGE_TTS_CIRCUIT_OPENED_AT = time.monotonic()
            logger.error(
                f"  [!] edge-tts lỗi liên tiếp {total_attempts} lần (bị mạng/server 1006 chặn). "
                f"Tạm ngắt trong {int(_EDGE_TTS_CIRCUIT_COOLDOWN_SEC)}s và không dùng giọng robot thay thế."
            )

    if not synthesized:
        raise RuntimeError(
            "Không thể tạo giọng đọc tự nhiên: (1) chưa có GPU + assets/voice_sample.wav cho VieNeu-TTS, "
            "(2) chưa cấu hình key Viettel AI / FPT.AI trong config/tts_secrets.json, và (3) edge-tts bị lỗi 1006/kết nối. "
            "Hãy gắn key Viettel/FPT miễn phí, thêm voice_sample.wav trên PC GPU hoặc đổi sang mạng/4G không chặn Microsoft Edge TTS."
        )
    return events


def _normalize_events_to_sentences(safe_text: str, raw_events: list[dict], clip_dur: float) -> list[dict]:
    """Ensure a clip's event list consists of sentence-level events matching _split_sentences_clean(safe_text)."""
    sentences = _split_sentences_clean(safe_text)
    if not sentences:
        return []
    sb = [ev for ev in raw_events if len((ev.get("text") or "").split()) > 1]
    if len(sb) == len(sentences):
        return sb
    # Project proportionally by character weights across [0, clip_dur] (using wb bounds if available)
    t_start = raw_events[0]["start"] if raw_events else 0.0
    t_end = max(clip_dur, raw_events[-1]["end"]) if raw_events else clip_dur
    weights = [max(1, len(s)) for s in sentences]
    tot = max(1, sum(weights))
    out: list[dict] = []
    cur = t_start
    for idx, (sent, w) in enumerate(zip(sentences, weights)):
        span = (t_end - t_start) * (w / tot)
        nxt = t_end if idx == len(sentences) - 1 else cur + span
        out.append({"start": cur, "end": max(nxt, cur + 0.15), "text": sent})
        cur = nxt
    return out


async def generate_segmented_voice_and_ass(
    parts: list[dict[str, Any]],
    voice: str,
    rate: str,
    audio_path: Path,
    ass_path: Path,
    banner_title: str = "",
    banner_font_size: int = 46,
    font_name: str = "Be Vietnam Pro ExtraBold",
    cfg: dict | None = None,
    sentence_pause_sec: float = 0.28,
    cta_pause_sec: float = 0.45,
    show_follow_badge: bool = False,
) -> dict[str, Any]:
    """
    Synthesize multiple named TTS parts sequentially, measure each part's exact duration via ffprobe,
    concatenate them cleanly with inter-part pauses, and build synced ASS subtitles.
    """
    config = cfg or {}
    part_mp3s: list[Path] = []
    part_audio_durs: list[float] = []
    part_pauses: list[float] = []
    combined_events: list[dict] = []
    tts_segments: list[str] = []
    disp_segments: list[str] = []
    cursor = 0.0

    for idx, part in enumerate(parts):
        if idx > 0:
            await asyncio.sleep(0.9)
        raw_tts = re.sub(r"[\"'‘’“”<>]", "", str(part.get("tts_text", "")))
        safe_part_tts = re.sub(r"\s+", " ", raw_tts).strip()
        raw_disp = re.sub(r"[\"'‘’“”<>]", "", str(part.get("display_text", "") or safe_part_tts))
        safe_part_disp = re.sub(r"\s+", " ", raw_disp).strip()
        part_cta = str(part.get("cta_text", "") or "")
        pause_after = float(part.get("pause_after", sentence_pause_sec)) if idx < len(parts) - 1 else 0.0

        part_mp3 = audio_path.parent / f"{audio_path.stem}_part_{idx + 1}.mp3"
        raw_events = await _synthesize_audio_clip(
            safe_text=safe_part_tts,
            voice=voice,
            rate=rate,
            audio_path=part_mp3,
            config=config,
            cta_text=part_cta,
            sentence_pause_sec=sentence_pause_sec,
            cta_pause_sec=cta_pause_sec,
        )
        p_dur = get_media_duration(part_mp3)
        norm_events = _normalize_events_to_sentences(safe_part_tts, raw_events, p_dur)
        for ev in norm_events:
            combined_events.append(
                {"start": ev["start"] + cursor, "end": ev["end"] + cursor, "text": ev["text"]}
            )

        part_mp3s.append(part_mp3)
        part_audio_durs.append(p_dur)
        part_pauses.append(pause_after)
        tts_segments.append(safe_part_tts)
        disp_segments.append(safe_part_disp)
        cursor += p_dur + pause_after

    # Stitch all parts + inter-part pauses into audio_path cleanly
    input_args: list[str] = []
    concat_labels: list[str] = []
    in_idx = 0
    for idx, (mp3_p, p_pause) in enumerate(zip(part_mp3s, part_pauses)):
        input_args.extend(["-i", str(mp3_p)])
        concat_labels.append(f"[{in_idx}:a]")
        in_idx += 1
        if idx < len(part_mp3s) - 1 and p_pause > 0.01:
            input_args.extend(["-f", "lavfi", "-t", f"{p_pause:.2f}", "-i", "anullsrc=r=48000:cl=mono"])
            concat_labels.append(f"[{in_idx}:a]")
            in_idx += 1

    filter_graph = f"{''.join(concat_labels)}concat=n={len(concat_labels)}:v=0:a=1[aout]"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            *input_args,
            "-filter_complex",
            filter_graph,
            "-map",
            "[aout]",
            "-ar",
            "48000",
            "-ac",
            "1",
            "-b:a",
            "192k",
            str(audio_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=45,
    )
    for mp3_p in part_mp3s:
        mp3_p.unlink(missing_ok=True)

    voice_dur = get_media_duration(audio_path)
    total_dur = voice_dur + 0.4

    # Slide durations: slides 1 & 2 switch right as the next part begins speaking; final slide covers remaining time
    slide_durations: list[float] = []
    acc = 0.0
    for idx, (p_dur, p_pause) in enumerate(zip(part_audio_durs, part_pauses)):
        if idx < len(part_audio_durs) - 1:
            d = p_dur + p_pause
            slide_durations.append(d)
            acc += d
        else:
            slide_durations.append(max(0.5, total_dur - acc))

    combined_tts = " ".join(tts_segments).strip()
    combined_disp = " ".join(disp_segments).strip()
    build_ass_subtitles(
        tts_text=combined_tts,
        events=combined_events,
        ass_path=ass_path,
        voice_dur=voice_dur,
        total_dur=total_dur,
        banner_title=banner_title,
        banner_font_size=banner_font_size,
        font_name=font_name,
        words_per_line=4,
        subtitle_text=combined_disp,
        show_follow_badge=show_follow_badge,
    )
    return {
        "voice_dur": voice_dur,
        "total_dur": total_dur,
        "part_audio_durations": part_audio_durs,
        "slide_durations": slide_durations,
        "events": combined_events,
    }


async def synthesize_shared_body_and_platform_ctas(
    body_parts: list[dict[str, Any]],
    platform_ctas: dict[str, dict[str, str]],
    voice: str,
    rate: str,
    work_dir: Path,
    banner_title: str = "",
    banner_font_size: int = 46,
    font_name: str = "Be Vietnam Pro ExtraBold",
    cfg: dict | None = None,
    sentence_pause_sec: float = 0.28,
    cta_pause_sec: float = 0.45,
    apply_platform_badge: bool = False,
) -> dict[str, Any]:
    """
    Synthesize shared body audio parts ONCE (as uncompressed WAV for sample-accurate timing),
    then synthesize ONLY each platform's short CTA, stitch per-platform MP3s, and build synced ASS files.
    """
    config = cfg or {}
    work_dir.mkdir(parents=True, exist_ok=True)
    body_wavs: list[Path] = []
    cta_wavs: list[Path] = []
    body_durs: list[float] = []
    body_pauses: list[float] = []
    body_events: list[dict] = []
    body_tts_segs: list[str] = []
    body_disp_segs: list[str] = []
    body_cursor = 0.0

    try:
        # 1) Synthesize shared body parts ONCE
        for idx, part in enumerate(body_parts):
            if idx > 0:
                await asyncio.sleep(0.9)
            raw_tts = re.sub(r"[\"'‘’“”<>]", "", str(part.get("tts_text", "")))
            safe_part_tts = re.sub(r"\s+", " ", raw_tts).strip()
            raw_disp = re.sub(r"[\"'‘’“”<>]", "", str(part.get("display_text", "") or safe_part_tts))
            safe_part_disp = re.sub(r"\s+", " ", raw_disp).strip()
            pause_after = float(part.get("pause_after", cta_pause_sec if idx == len(body_parts) - 1 else sentence_pause_sec))

            part_wav = work_dir / f"shared_body_{idx + 1}.wav"
            raw_ev = await _synthesize_audio_clip(
                safe_text=safe_part_tts,
                voice=voice,
                rate=rate,
                audio_path=part_wav,
                config=config,
                cta_text="",
                sentence_pause_sec=sentence_pause_sec,
                cta_pause_sec=cta_pause_sec,
            )
            p_dur = get_media_duration(part_wav)
            norm_ev = _normalize_events_to_sentences(safe_part_tts, raw_ev, p_dur)
            for ev in norm_ev:
                body_events.append(
                    {"start": ev["start"] + body_cursor, "end": ev["end"] + body_cursor, "text": ev["text"]}
                )

            body_wavs.append(part_wav)
            body_durs.append(p_dur)
            body_pauses.append(pause_after)
            body_tts_segs.append(safe_part_tts)
            body_disp_segs.append(safe_part_disp)
            body_cursor += p_dur + pause_after

        # 2) Synthesize ONLY the short CTA for each target platform and stitch with shared body WAVs
        platform_outputs: dict[str, dict[str, Any]] = {}
        for plat, cta_info in platform_ctas.items():
            await asyncio.sleep(0.9)
            raw_cta_tts = re.sub(r"[\"'‘’“”<>]", "", str(cta_info.get("tts_text", "")))
            safe_cta_tts = re.sub(r"\s+", " ", raw_cta_tts).strip()
            raw_cta_disp = re.sub(r"[\"'‘’“”<>]", "", str(cta_info.get("display_text", "") or safe_cta_tts))
            safe_cta_disp = re.sub(r"\s+", " ", raw_cta_disp).strip()

            cta_wav = work_dir / f"cta_{plat}.wav"
            raw_cta_ev = await _synthesize_audio_clip(
                safe_text=safe_cta_tts,
                voice=voice,
                rate=rate,
                audio_path=cta_wav,
                config=config,
                cta_text=safe_cta_tts,
                sentence_pause_sec=sentence_pause_sec,
                cta_pause_sec=cta_pause_sec,
            )
            cta_wavs.append(cta_wav)
            cta_dur = get_media_duration(cta_wav)
            norm_cta_ev = _normalize_events_to_sentences(safe_cta_tts, raw_cta_ev, cta_dur)
            shifted_cta_ev = [
                {"start": ev["start"] + body_cursor, "end": ev["end"] + body_cursor, "text": ev["text"]}
                for ev in norm_cta_ev
            ]

            voice_mp3 = work_dir / f"voice_{plat}.mp3"
            ass_path = work_dir / f"subs_{plat}.ass"

            input_args: list[str] = []
            concat_labels: list[str] = []
            in_idx = 0
            for bw, p_pause in zip(body_wavs, body_pauses):
                input_args.extend(["-i", str(bw)])
                concat_labels.append(f"[{in_idx}:a]")
                in_idx += 1
                if p_pause > 0.01:
                    input_args.extend(["-f", "lavfi", "-t", f"{p_pause:.3f}", "-i", "anullsrc=r=48000:cl=mono"])
                    concat_labels.append(f"[{in_idx}:a]")
                    in_idx += 1
            input_args.extend(["-i", str(cta_wav)])
            concat_labels.append(f"[{in_idx}:a]")

            filter_graph = f"{''.join(concat_labels)}concat=n={len(concat_labels)}:v=0:a=1[aout]"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    *input_args,
                    "-filter_complex",
                    filter_graph,
                    "-map",
                    "[aout]",
                    "-ar",
                    "48000",
                    "-ac",
                    "1",
                    "-b:a",
                    "192k",
                    str(voice_mp3),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=45,
            )

            voice_dur = get_media_duration(voice_mp3)
            total_dur = voice_dur + 0.4

            # Exact slide durations: slide 1 & 2 match body_durs + body_pauses; final slide covers remaining time
            slide_durations: list[float] = []
            acc = 0.0
            for idx, (d_val, p_val) in enumerate(zip(body_durs, body_pauses)):
                if idx < len(body_durs) - 1:
                    seg_d = d_val + p_val
                    slide_durations.append(seg_d)
                    acc += seg_d
                else:
                    slide_durations.append(max(0.5, total_dur - acc))

            combined_tts = " ".join([*body_tts_segs, safe_cta_tts]).strip()
            combined_disp = " ".join([*body_disp_segs, safe_cta_disp]).strip()
            combined_events = [*body_events, *shifted_cta_ev]

            build_ass_subtitles(
                tts_text=combined_tts,
                events=combined_events,
                ass_path=ass_path,
                voice_dur=voice_dur,
                total_dur=total_dur,
                banner_title=banner_title,
                banner_font_size=banner_font_size,
                font_name=font_name,
                words_per_line=4,
                subtitle_text=combined_disp,
                show_follow_badge=apply_platform_badge,
                badge_platform=(plat if apply_platform_badge else ""),
            )

            platform_outputs[plat] = {
                "voice_path": voice_mp3,
                "ass_path": ass_path,
                "voice_dur": voice_dur,
                "total_dur": total_dur,
                "cta_dur": cta_dur,
                "slide_durations": slide_durations,
                "events": combined_events,
            }

        return {
            "body_part_durations": body_durs,
            "body_part_pauses": body_pauses,
            "platforms": platform_outputs,
        }
    finally:
        for p in body_wavs + cta_wavs:
            p.unlink(missing_ok=True)


async def generate_voice_and_ass(
    tts_text: str,
    voice: str,
    rate: str,
    audio_path: Path,
    ass_path: Path,
    banner_title: str = "",
    banner_font_size: int = 46,
    font_name: str = "Be Vietnam Pro ExtraBold",
    cfg: dict | None = None,
    cta_text: str = "",
    sentence_pause_sec: float = 0.28,
    cta_pause_sec: float = 0.45,
    review_studio_filter: bool | None = None,
    subtitle_text: str = "",
    show_follow_badge: bool = False,
) -> float:
    """Synthesize natural Vietnamese voice cleanly: (1) GPU VieNeu/F5 clone -> (2) Viettel/FPT free API -> (3) edge-tts. Fails cleanly instead of using robotic fallbacks."""
    config = cfg or {}
    use_review_fx = False if review_studio_filter is None else bool(review_studio_filter) and False

    safe_text = re.sub(r"[\"'‘’“”<>]", "", tts_text or "")
    safe_text = re.sub(r"\s+", " ", safe_text).strip()
    events = await _synthesize_audio_clip(
        safe_text=safe_text,
        voice=voice,
        rate=rate,
        audio_path=audio_path,
        config=config,
        cta_text=cta_text,
        sentence_pause_sec=sentence_pause_sec,
        cta_pause_sec=cta_pause_sec,
        use_review_fx=use_review_fx,
    )

    voice_dur = get_media_duration(audio_path)
    total_dur = voice_dur + 0.4
    build_ass_subtitles(
        tts_text=safe_text,
        events=events,
        ass_path=ass_path,
        voice_dur=voice_dur,
        total_dur=total_dur,
        banner_title=banner_title,
        banner_font_size=banner_font_size,
        font_name=font_name,
        words_per_line=4,
        subtitle_text=subtitle_text,
        show_follow_badge=show_follow_badge,
    )
    return voice_dur


def _is_text_table_image(img_path: Path) -> bool:
    """Detect dense white-background tables or text screenshots via FFmpeg 160x120 grayscale metrics."""
    w, h = 160, 120
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(img_path),
                "-vf",
                f"scale={w}:{h}:flags=bilinear,format=gray",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ],
            capture_output=True,
            timeout=10,
        )
        data = proc.stdout
        if proc.returncode != 0 or len(data) != w * h:
            return False
    except Exception:
        return False

    # Reject white-framed scans, tilted photo-mosaics, or document pages with pure-white margins
    band = 4 * w
    top_white = sum(1 for px in data[:band] if px >= 242) / band
    bot_white = sum(1 for px in data[-band:] if px >= 242) / band
    if top_white >= 0.85 and bot_white >= 0.85:
        return True

    white_ratio = sum(1 for px in data if px >= 225) / (w * h)
    if white_ratio < 0.42:
        return False

    edges = 0
    total_pairs = h * (w - 1) + (h - 1) * w
    for y in range(h):
        row_off = y * w
        for x in range(w - 1):
            if abs(data[row_off + x] - data[row_off + x + 1]) >= 30:
                edges += 1
    for y in range(h - 1):
        row_off = y * w
        next_off = (y + 1) * w
        for x in range(w):
            if abs(data[row_off + x] - data[next_off + x]) >= 30:
                edges += 1
    edge_ratio = edges / total_pairs
    return (white_ratio >= 0.45 and edge_ratio >= 0.06) or (white_ratio >= 0.72 and edge_ratio >= 0.03)


def _validate_and_store_candidate(
    raw_bytes: bytes,
    ctype: str,
    target_stem: Path,
    seen_hashes: set[str],
    min_width: int,
    min_height: int,
    max_portrait_aspect: float,
    source_label: str,
) -> tuple[Path, int, int] | None:
    """Deduplicate by SHA-256 and validate dimensions, collage aspect, and table/text-wall filters."""
    digest = hashlib.sha256(raw_bytes).hexdigest()
    if digest in seen_hashes:
        logger.info(f"  [IMG-SKIP] Ảnh trùng lặp nội dung: {source_label[:60]}")
        return None

    low_ct = (ctype or "").lower()
    ext = ".png" if "png" in low_ct else ".webp" if "webp" in low_ct else ".jpg"
    img_path = target_stem.with_suffix(ext)
    img_path.write_bytes(raw_bytes)

    dims = get_image_dimensions(img_path)
    if not dims:
        img_path.unlink(missing_ok=True)
        return None
    w, h = dims
    if w < min_width or h < min_height:
        logger.info(f"  [IMG-SKIP] Ảnh quá nhỏ ({w}x{h} < {min_width}px): {source_label[:60]}")
        img_path.unlink(missing_ok=True)
        return None
    if h / max(1, w) > max_portrait_aspect:
        logger.info(f"  [IMG-SKIP] Ảnh quá dọc / nghi ghép đôi ({w}x{h}): {source_label[:60]}")
        img_path.unlink(missing_ok=True)
        return None
    if w / max(1, h) > 2.6:
        logger.info(f"  [IMG-SKIP] Ảnh quá dẹt / banner ({w}x{h}): {source_label[:60]}")
        img_path.unlink(missing_ok=True)
        return None
    if _is_text_table_image(img_path):
        logger.info(f"  [IMG-SKIP] Ảnh bảng chữ / văn bản dày ({w}x{h}): {source_label[:60]}")
        img_path.unlink(missing_ok=True)
        return None

    seen_hashes.add(digest)
    return img_path, w, h


_VI_STOPWORDS = frozenset(
    {
        "của", "và", "là", "các", "những", "trong", "với", "cho", "được", "một",
        "này", "khi", "từ", "đã", "để", "tại", "về", "có", "không", "như", "sau",
        "trên", "theo", "bị", "do", "đến", "vào", "ra", "cũng", "nhưng", "rất",
        "ảnh", "nguồn", "minh", "họa", "hình",
    }
)


def _tokenize_vi_keywords(text: str) -> set[str]:
    tokens = re.findall(r"\w+", (text or "").lower())
    return {t for t in tokens if len(t) >= 2 and t not in _VI_STOPWORDS}


def _download_validated_url(
    url: str,
    target_stem: Path,
    seen_hashes: set[str],
    min_width: int,
    min_height: int,
    max_portrait_aspect: float,
    timeout: int = 10,
) -> tuple[Path, int, int] | None:
    """Download an image URL safely (trying upgraded CDN URL first with HTTP != 200 fallback) and validate it."""
    upgraded_url = _upgrade_cdn_image_url(url)
    resp = None
    if upgraded_url != url:
        try:
            cand_resp = requests.get(upgraded_url, headers=HEADERS, timeout=timeout)
            cand_ctype = (cand_resp.headers.get("content-type") or "").lower()
            if (
                cand_resp.status_code == 200
                and (not cand_ctype or cand_ctype.startswith("image/"))
                and "svg" not in cand_ctype
                and "gif" not in cand_ctype
                and len(cand_resp.content) >= 4096
            ):
                resp = cand_resp
            else:
                logger.info(
                    f"  [IMG] CDN upgrade trả HTTP {cand_resp.status_code} hoặc nội dung không hợp lệ -> fallback URL gốc."
                )
        except Exception as exc:
            logger.info(f"  [IMG] CDN upgrade lỗi ({exc}) -> fallback URL gốc.")

    if resp is None:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()

    ctype = (resp.headers.get("content-type") or "").lower()
    if ctype and not ctype.startswith("image/"):
        return None
    if "svg" in ctype or "gif" in ctype or len(resp.content) < 4096:
        return None
    return _validate_and_store_candidate(
        raw_bytes=resp.content,
        ctype=ctype,
        target_stem=target_stem,
        seen_hashes=seen_hashes,
        min_width=min_width,
        min_height=min_height,
        max_portrait_aspect=max_portrait_aspect,
        source_label=upgraded_url if resp.url == upgraded_url else url,
    )


def prepare_valid_images(
    image_urls: list[str],
    job_temp_dir: Path,
    min_width: int = 600,
    min_height: int = 300,
    max_images: int = 6,
    max_portrait_aspect: float = 1.65,
    seen_hashes: set[str] | None = None,
    image_meta: list[dict[str, str]] | None = None,
    script_text: str = "",
    fallback_min_width: int = 600,
) -> list[tuple[Path, int, int]]:
    """Download candidate article images with adaptive width (750->600), resolution priority, and caption-to-script ordering."""
    caption_by_url: dict[str, str] = {}
    caption_by_key: dict[str, str] = {}
    for entry in image_meta or []:
        if not isinstance(entry, dict):
            continue
        u = (entry.get("url") or "").strip()
        cap = (entry.get("caption") or "").strip()
        if not u:
            continue
        if cap:
            caption_by_url[u] = cap
            caption_by_key.setdefault(_image_dedup_key(u), cap)

    urls = list(image_urls or [])
    if not urls and image_meta:
        urls = [(m.get("url") or "").strip() for m in image_meta if isinstance(m, dict) and (m.get("url") or "").strip()]

    effective_min_w = min(min_width, fallback_min_width) if fallback_min_width > 0 else min_width
    local_hashes: set[str] = set(seen_hashes) if seen_hashes is not None else set()

    primary: list[tuple[Path, int, int, str]] = []
    fallback: list[tuple[Path, int, int, str]] = []
    for idx, url in enumerate(urls):
        try:
            res = _download_validated_url(
                url=url,
                target_stem=job_temp_dir / f"img_{idx}",
                seen_hashes=local_hashes,
                min_width=effective_min_w,
                min_height=min_height,
                max_portrait_aspect=max_portrait_aspect,
            )
            if res:
                img_path, w, h = res
                cap = caption_by_url.get(url) or caption_by_key.get(_image_dedup_key(url), "")
                if w >= min_width:
                    primary.append((img_path, w, h, cap))
                else:
                    fallback.append((img_path, w, h, cap))
        except Exception as exc:
            logger.warning(f"  [!] Không tải được ảnh '{url[:60]}': {exc}")

    if len(primary) >= 3 or not fallback:
        chosen = primary
        for fb_path, _, _, _ in fallback:
            fb_path.unlink(missing_ok=True)
    else:
        logger.info(
            f"  [IMG] Chỉ có {len(primary)} ảnh đạt >= {min_width}px -> tự hạ ngưỡng xuống {effective_min_w}px."
        )
        chosen = [*primary, *fallback]

    chosen.sort(key=lambda rec: (1 if rec[1] >= min_width else 0, rec[1] * rec[2]), reverse=True)
    kept = chosen[:max_images]
    for drop_path, _, _, _ in chosen[max_images:]:
        drop_path.unlink(missing_ok=True)

    if seen_hashes is not None:
        for img_path, _, _, _ in kept:
            try:
                seen_hashes.add(hashlib.sha256(img_path.read_bytes()).hexdigest())
            except Exception:
                pass

    if script_text and any(rec[3] for rec in kept):
        sentences = _split_sentences_clean(script_text) or [script_text]
        sent_token_sets = [_tokenize_vi_keywords(s) for s in sentences]
        all_script_tokens = set().union(*sent_token_sets) if sent_token_sets else set()
        if all_script_tokens:
            scored: list[tuple[int, int, int, tuple[Path, int, int, str]]] = []
            any_match = False
            for rec in kept:
                cap_tokens = _tokenize_vi_keywords(rec[3])
                total_hits = len(cap_tokens & all_script_tokens)
                best_sent_idx = len(sent_token_sets)
                if total_hits > 0:
                    any_match = True
                    best_sent_hits = 0
                    for s_idx, s_tokens in enumerate(sent_token_sets):
                        hits = len(cap_tokens & s_tokens)
                        if hits > best_sent_hits:
                            best_sent_hits = hits
                            best_sent_idx = s_idx
                scored.append((best_sent_idx, total_hits, rec[1] * rec[2], rec))
            if any_match:
                matched = [item for item in scored if item[1] > 0]
                unmatched = [item for item in scored if item[1] == 0]
                matched.sort(key=lambda item: (item[0], -item[1], -item[2]))
                unmatched.sort(key=lambda item: -item[2])
                kept = [item[3] for item in (*matched, *unmatched)]

    return [(p, w, h) for p, w, h, _ in kept]


def _search_pexels_urls(query: str, api_key: str, min_width: int, max_portrait_aspect: float) -> list[str]:
    resp = requests.get(
        f"https://api.pexels.com/v1/search?query={quote_plus(query)}&orientation=landscape&per_page=8",
        headers={**HEADERS, "Authorization": api_key},
        timeout=10,
    )
    resp.raise_for_status()
    urls: list[str] = []
    for ph in resp.json().get("photos", []):
        w = int(ph.get("width") or 0)
        h = int(ph.get("height") or 0)
        if w >= min_width and h > 0 and (h / w) <= max_portrait_aspect:
            src = ph.get("src") or {}
            chosen = src.get("large2x") or src.get("large") or src.get("original")
            if chosen:
                urls.append(chosen)
    return urls


def _search_pixabay_urls(query: str, api_key: str, min_width: int, max_portrait_aspect: float) -> list[str]:
    resp = requests.get(
        (
            f"https://pixabay.com/api/?key={quote_plus(api_key)}&q={quote_plus(query)}"
            "&image_type=photo&orientation=horizontal&safesearch=true&per_page=8"
        ),
        headers=HEADERS,
        timeout=10,
    )
    resp.raise_for_status()
    urls: list[str] = []
    for hit in resp.json().get("hits", []):
        w = int(hit.get("imageWidth") or 0)
        h = int(hit.get("imageHeight") or 0)
        if w >= min_width and h > 0 and (h / w) <= max_portrait_aspect:
            chosen = hit.get("largeImageURL") or hit.get("webformatURL")
            if chosen:
                urls.append(chosen)
    return urls


def _search_openverse_urls(query: str, min_width: int, max_portrait_aspect: float) -> list[str]:
    """Query keyless 0 VND Openverse CC image API for high-resolution landscape photos."""
    resp = requests.get(
        (
            f"https://api.openverse.org/v1/images/?q={quote_plus(query)}"
            "&page_size=10&license_type=commercial,modification&aspect_ratio=wide&category=photograph"
        ),
        headers=HEADERS,
        timeout=10,
    )
    resp.raise_for_status()
    urls: list[str] = []
    for item in resp.json().get("results", []):
        w = int(item.get("width") or 0)
        h = int(item.get("height") or 0)
        img_url = (item.get("url") or "").strip()
        if not img_url or img_url.lower().endswith(".svg"):
            continue
        if w >= min_width and h > 0 and (h / w) <= max_portrait_aspect:
            urls.append(img_url)
    return urls


def _search_wikimedia_urls(query: str, min_width: int, max_portrait_aspect: float) -> list[str]:
    """Query keyless 0 VND Wikimedia Commons bitmap search API with 1280px thumburl for fast downloads."""
    resp = requests.get(
        "https://commons.wikimedia.org/w/api.php",
        params={
            "action": "query",
            "generator": "search",
            "gsrsearch": f"{query} filetype:bitmap",
            "gsrnamespace": 6,
            "gsrlimit": 10,
            "prop": "imageinfo",
            "iiprop": "url|size|mime",
            "iiurlwidth": 1280,
            "format": "json",
        },
        headers=HEADERS,
        timeout=10,
    )
    resp.raise_for_status()
    pages = (resp.json().get("query") or {}).get("pages") or {}
    urls: list[str] = []
    for page in pages.values():
        infos = page.get("imageinfo") or []
        if not infos:
            continue
        info = infos[0]
        mime = (info.get("mime") or "").lower()
        if mime not in ("image/jpeg", "image/png", "image/webp"):
            continue
        w = int(info.get("width") or 0)
        h = int(info.get("height") or 0)
        if w < min_width or h <= 0 or (h / w) > max_portrait_aspect:
            continue
        chosen = info.get("thumburl") or info.get("url")
        if chosen:
            urls.append(chosen)
    return urls


def fetch_stock_images(
    keywords: list[str],
    needed_count: int,
    job_temp_dir: Path,
    seen_hashes: set[str] | None = None,
    cfg: dict | None = None,
    min_width: int = 600,
    min_height: int = 300,
    max_portrait_aspect: float = 1.35,
) -> list[tuple[Path, int, int]]:
    """Fetch up to needed_count royalty-free HD landscape photos using optional Pexels/Pixabay keys or keyless Openverse + Wikimedia Commons."""
    if needed_count <= 0:
        return []
    clean_kws = [k.strip() for k in (keywords or []) if isinstance(k, str) and k.strip()]
    if not clean_kws:
        clean_kws = ["modern city", "digital lifestyle"]

    keys = _resolve_runtime_keys(cfg)
    hashes = seen_hashes if seen_hashes is not None else set()
    candidate_urls: list[str] = []
    seen_urls: set[str] = set()

    def _collect(fn, *args) -> None:
        try:
            for u in fn(*args):
                if u not in seen_urls:
                    seen_urls.add(u)
                    candidate_urls.append(u)
        except Exception as exc:
            logger.warning(f"  [STOCK] Nguồn ảnh miễn phí lỗi nhẹ: {exc}")

    for kw in clean_kws[:3]:
        if len(candidate_urls) >= needed_count * 4:
            break
        if keys["pexels_api_key"]:
            _collect(_search_pexels_urls, kw, keys["pexels_api_key"], min_width, max_portrait_aspect)
        if keys["pixabay_api_key"]:
            _collect(_search_pixabay_urls, kw, keys["pixabay_api_key"], min_width, max_portrait_aspect)
        _collect(_search_openverse_urls, kw, min_width, max_portrait_aspect)
        if len(candidate_urls) < needed_count * 2:
            _collect(_search_wikimedia_urls, kw, min_width, max_portrait_aspect)

    stock_valid: list[tuple[Path, int, int]] = []
    for idx, url in enumerate(candidate_urls[: max(12, needed_count * 4)]):
        if len(stock_valid) >= needed_count:
            break
        try:
            res = _download_validated_url(
                url=url,
                target_stem=job_temp_dir / f"stock_{idx}",
                seen_hashes=hashes,
                min_width=min_width,
                min_height=min_height,
                max_portrait_aspect=max_portrait_aspect,
                timeout=12,
            )
            if res:
                stock_valid.append(res)
        except Exception:
            continue

    if stock_valid:
        logger.info(f"  [STOCK] Đã bổ sung {len(stock_valid)}/{needed_count} ảnh stock 0đ theo từ khóa {clean_kws[:3]}.")
    return stock_valid


def _find_background_clips(track: str) -> list[Path]:
    sub = BG_DIR / ("meo_vat" if track == "huong_a" else "tin_hot")
    clips = sorted(sub.glob("*.mp4")) if sub.exists() else []
    if not clips and BG_DIR.exists():
        clips = sorted(BG_DIR.glob("*.mp4"))
    return clips


def _find_music_tracks() -> list[Path]:
    if not MUSIC_DIR.exists():
        return []
    tracks: list[Path] = []
    for pattern in AUDIO_EXTS:
        tracks.extend(MUSIC_DIR.glob(pattern))
    return sorted(tracks)


def _fit_card_size(img_w: int, img_h: int, max_w: int = 1020, max_h: int = 880) -> tuple[int, int]:
    """Compute even foreground card dimensions after 2%-per-side crop, bounded cleanly between TopHook and subtitles."""
    cw = max(2, int(img_w * 0.96))
    ch = max(2, int(img_h * 0.96))
    scale = min(max_w / cw, max_h / ch)
    out_w = max(2, int(cw * scale) & ~1)
    out_h = max(2, int(ch * scale) & ~1)
    return out_w, out_h


def render_video(
    voice_path: Path,
    ass_path: Path,
    output_mp4: Path,
    track: str,
    valid_images: list[tuple[Path, int, int]],
    cfg: dict,
    voice_dur: float,
) -> None:
    """Assemble 9:16 Ken Burns / multi-clip visuals, burn TopHook + ASS subtitles, mix audio, and encode MP4."""
    video_cfg = cfg.get("video", {})
    width = int(video_cfg.get("width", 1080))
    height = int(video_cfg.get("height", 1920))
    fps = int(video_cfg.get("fps", 30))
    enable_music = bool(video_cfg.get("enable_music", True))
    tiktok_disable_music = bool(video_cfg.get("tiktok_disable_music", True))
    music_vol = float(video_cfg.get("music_volume", 0.11))
    card_max_w = int(video_cfg.get("card_max_width", 1020))
    card_max_h = int(video_cfg.get("card_max_height", 880))

    total_dur = voice_dur + 0.4
    bg_clips = _find_background_clips(track)
    music_tracks = _find_music_tracks()
    is_tiktok_output = output_mp4.name.lower() == "video_tiktok.mp4" or "tiktok" in output_mp4.stem.lower()
    use_music = bool(music_tracks) and enable_music and music_vol > 0 and not (is_tiktok_output and tiktok_disable_music)

    input_args: list[str] = []
    filter_parts: list[str] = []
    next_input_idx = 0

    use_images = len(valid_images) >= 1

    if use_images:
        if len(valid_images) >= 5:
            # Show each distinct valid image once without repeating when >=5 unique shots exist
            chosen_images = valid_images[: min(len(valid_images), 7)]
            seg_count = len(chosen_images)
        else:
            seg_target_dur = 5.5
            seg_count = max(2, int(math.ceil(total_dur / seg_target_dur)))
            chosen_images = [valid_images[idx % len(valid_images)] for idx in range(seg_count)]

        seg_dur = total_dur / seg_count
        seg_frames = max(30, int(math.ceil(seg_dur * fps)))

        seg_labels: list[str] = []
        for s_idx, (img_path, img_w, img_h) in enumerate(chosen_images):
            card_w, card_h = _fit_card_size(img_w, img_h, max_w=card_max_w, max_h=card_max_h)
            in_idx = next_input_idx
            next_input_idx += 1
            input_args.extend(["-i", _rel_posix(img_path)])

            # Fast steady blurred 9:16 backdrop (computed once per segment via loop) + 4-mode alternating Ken Burns 1.00x<->1.12x card motion
            kb_mode = s_idx % 4
            if kb_mode == 0:
                zoom_expr = f"1.00+0.12*(on/{seg_frames})"
                pan_x_expr = f"(iw-iw/zoom)*(0.30+0.40*(on/{seg_frames}))"
                pan_y_expr = "(ih-ih/zoom)/2"
            elif kb_mode == 1:
                zoom_expr = f"1.12-0.12*(on/{seg_frames})"
                pan_x_expr = f"(iw-iw/zoom)*(0.70-0.40*(on/{seg_frames}))"
                pan_y_expr = f"(ih-ih/zoom)*(0.40+0.20*(on/{seg_frames}))"
            elif kb_mode == 2:
                zoom_expr = f"1.00+0.12*(on/{seg_frames})"
                pan_x_expr = f"(iw-iw/zoom)*(0.70-0.40*(on/{seg_frames}))"
                pan_y_expr = f"(ih-ih/zoom)*(0.60-0.20*(on/{seg_frames}))"
            else:
                zoom_expr = f"1.12-0.12*(on/{seg_frames})"
                pan_x_expr = f"(iw-iw/zoom)*(0.30+0.40*(on/{seg_frames}))"
                pan_y_expr = "(ih-ih/zoom)/2"

            if (img_h / max(1, img_w)) >= 0.85:
                pan_y_expr = "(ih-ih/zoom)*0.25"

            filter_parts.append(
                f"[{in_idx}:v]split=2[bg_raw{s_idx}][fg_raw{s_idx}];"
                f"[bg_raw{s_idx}]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},boxblur=20:5,eq=brightness=-0.15:saturation=1.1,"
                f"loop=loop={seg_frames - 1}:size=1:start=0,setpts=N/({fps}*TB),setsar=1[bg{s_idx}];"
                f"[fg_raw{s_idx}]crop=iw*0.96:ih*0.96:iw*0.02:ih*0.02,"
                f"scale={card_w * 2}:{card_h * 2}:flags=lanczos,"
                f"zoompan=z='{zoom_expr}':x='{pan_x_expr}':y='{pan_y_expr}':"
                f"d={seg_frames}:s={card_w}x{card_h}:fps={fps},unsharp=5:5:0.45:3:3:0.0,setsar=1[fg{s_idx}];"
                f"[bg{s_idx}][fg{s_idx}]overlay=(W-w)/2:(H-h)/2-35:shortest=1,setsar=1[vseg{s_idx}]"
            )
            seg_labels.append(f"[vseg{s_idx}]")

        filter_parts.append(f"{''.join(seg_labels)}concat=n={seg_count}:v=1:a=0[vbase]")

    elif bg_clips:
        seg_labels = []
        elapsed = 0.0
        s_idx = 0
        while elapsed < total_dur:
            clip = random.choice(bg_clips)
            clip_dur = get_media_duration(clip)
            seg_dur = min(4.5, max(2.5, total_dur - elapsed))
            if clip_dur > seg_dur + 0.5:
                start_at = random.uniform(0.0, clip_dur - seg_dur - 0.2)
            else:
                start_at = 0.0
                seg_dur = min(seg_dur, clip_dur)

            in_idx = next_input_idx
            next_input_idx += 1
            input_args.extend(["-ss", f"{start_at:.2f}", "-t", f"{seg_dur:.2f}", "-i", _rel_posix(clip)])
            filter_parts.append(
                f"[{in_idx}:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},fps={fps},eq=brightness=-0.06:contrast=1.05,setsar=1[vseg{s_idx}]"
            )
            seg_labels.append(f"[vseg{s_idx}]")
            elapsed += seg_dur
            s_idx += 1
            if s_idx >= 15:
                break

        filter_parts.append(f"{''.join(seg_labels)}concat=n={len(seg_labels)}:v=1:a=0[vbase]")

    else:
        in_idx = next_input_idx
        next_input_idx += 1
        input_args.extend(
            ["-f", "lavfi", "-i", f"color=c=#111827:s={width}x{height}:r={fps}:d={total_dur:.2f}"]
        )
        filter_parts.append(f"[{in_idx}:v]setsar=1[vbase]")

    ass_rel = _rel_posix(ass_path)
    fonts_rel = _rel_posix(FONTS_DIR)
    filter_parts.append(f"[vbase]ass=filename='{ass_rel}':fontsdir='{fonts_rel}'[vout]")

    voice_idx = next_input_idx
    next_input_idx += 1
    input_args.extend(["-i", _rel_posix(voice_path)])

    if use_music:
        music_path = random.choice(music_tracks)
        music_idx = next_input_idx
        next_input_idx += 1
        input_args.extend(["-stream_loop", "-1", "-i", _rel_posix(music_path)])

        fade_start = max(0.0, total_dur - 1.0)
        filter_parts.append(
            f"[{voice_idx}:a]loudnorm=I=-16:TP=-1.5:LRA=11,apad=pad_dur=0.4[va];"
            f"[{music_idx}:a]volume={music_vol:.2f},afade=t=out:st={fade_start:.2f}:d=1.0[ma];"
            f"[va][ma]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]"
        )
    else:
        filter_parts.append(
            f"[{voice_idx}:a]loudnorm=I=-16:TP=-1.5:LRA=11,apad=pad_dur=0.4[aout]"
        )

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
        _rel_posix(output_mp4),
    ]

    proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        err_tail = (proc.stderr or "")[-1200:]
        raise RuntimeError(f"FFmpeg lỗi (code={proc.returncode}): {err_tail}")


def _resolve_ass_font_name(font_file: str) -> str:
    low = (font_file or "").lower()
    if "bevietnampro" in low and "extrabold" in low:
        return "Be Vietnam Pro ExtraBold"
    if "montserrat" in low and "extrabold" in low:
        return "Montserrat ExtraBold"
    return "Arial"


def build_video_package(
    item: dict,
    script_pkg: dict,
    cfg: dict | None = None,
    date_str: str | None = None,
) -> Path:
    """Build video_tiktok.mp4 + caption_tiktok.txt and video_fb.mp4 + caption_fb.txt in output/YYYY-MM-DD/<slug>/."""
    config = cfg or load_config()
    check_ffmpeg_tools()

    track = item.get("track", "huong_b")
    voice_cfg = config.get("voice", {})
    voice = voice_cfg.get(track, "vi-VN-HoaiMyNeural")
    rate = voice_cfg.get("rate", "+0%")
    sentence_pause_sec = float(voice_cfg.get("sentence_pause_sec", 0.28))
    cta_pause_sec = float(voice_cfg.get("cta_pause_sec", 0.45))

    video_cfg = config.get("video", {})
    min_img_w = int(video_cfg.get("min_image_width", 600))
    max_portrait_aspect = float(video_cfg.get("max_image_aspect_portrait", 1.65))
    target_img_count = max(1, int(video_cfg.get("target_image_count", 5)))
    font_name = _resolve_ass_font_name(video_cfg.get("font_file", "BeVietnamPro-ExtraBold.ttf"))
    active_platforms = resolve_export_platforms(config)

    day_folder = date_str or datetime.now().strftime("%Y-%m-%d")
    item_id = item.get("item_id", "item")
    folder_name = f"{slugify_vi(item.get('title', 'video'))}_{item_id[:6]}"
    out_dir = OUT_DIR / day_folder / folder_name
    out_dir.mkdir(parents=True, exist_ok=True)

    job_temp = TEMP_DIR / f"job_{item_id}_{int(time.time())}"
    job_temp.mkdir(parents=True, exist_ok=True)

    try:
        # Prepare shared body + per-platform CTAs (synthesizing shared body TTS ONLY once)
        platforms_map = script_pkg.get("platforms")
        if isinstance(platforms_map, dict) and all(p in platforms_map for p in active_platforms):
            body_disp = script_pkg.get("body_display_text") or " ".join(
                p for p in (script_pkg.get("hook", ""), script_pkg.get("body", "")) if p
            ).strip()
            body_tts = script_pkg.get("body_tts_text") or script_pkg["tts_text"]
            platform_ctas = {
                plat: {
                    "display_text": platforms_map[plat]["cta"],
                    "tts_text": platforms_map[plat]["cta_tts_text"],
                }
                for plat in active_platforms
            }
            caption_texts = {plat: platforms_map[plat]["caption_txt"] for plat in active_platforms}
        else:
            fallback_cta = script_pkg.get("cta", "")
            full_disp = script_pkg.get("display_text", "")
            body_disp = full_disp.removesuffix(fallback_cta).strip() if fallback_cta and full_disp.endswith(fallback_cta) else full_disp
            body_tts = script_pkg["tts_text"]
            platform_ctas = {
                plat: {"display_text": fallback_cta, "tts_text": fallback_cta}
                for plat in active_platforms
            }
            caption_texts = {plat: script_pkg["caption_txt"] for plat in active_platforms}

        tts_bundle = asyncio.run(
            synthesize_shared_body_and_platform_ctas(
                body_parts=[
                    {
                        "name": "body",
                        "display_text": body_disp,
                        "tts_text": body_tts,
                        "pause_after": cta_pause_sec,
                    }
                ],
                platform_ctas=platform_ctas,
                voice=voice,
                rate=rate,
                work_dir=job_temp,
                banner_title=script_pkg.get("banner_title", ""),
                banner_font_size=int(script_pkg.get("banner_font_size", 46)),
                font_name=font_name,
                cfg=config,
                sentence_pause_sec=sentence_pause_sec,
                cta_pause_sec=cta_pause_sec,
                apply_platform_badge=True,
            )
        )

        seen_hashes: set[str] = set()
        valid_images = prepare_valid_images(
            item.get("images", []),
            job_temp,
            min_width=min_img_w,
            max_images=max(target_img_count, 6),
            max_portrait_aspect=max_portrait_aspect,
            seen_hashes=seen_hashes,
            image_meta=item.get("image_meta"),
            script_text=body_disp,
            fallback_min_width=600,
        )
        # Disable foreign stock injection by default: keep >=2 real article photos, otherwise fallback to backgrounds/ clips
        enable_stock_fallback = bool(video_cfg.get("enable_stock_fallback", False))
        min_article_imgs = int(video_cfg.get("min_article_images_before_stock", 2))
        if enable_stock_fallback and len(valid_images) < min_article_imgs:
            kw_list = script_pkg.get("image_keywords") or item.get("image_keywords") or []
            stock_imgs = fetch_stock_images(
                keywords=kw_list,
                needed_count=target_img_count - len(valid_images),
                job_temp_dir=job_temp,
                seen_hashes=seen_hashes,
                cfg=config,
                min_width=min_img_w,
                max_portrait_aspect=max_portrait_aspect,
            )
            valid_images.extend(stock_imgs)

        for plat in active_platforms:
            mp4_name, cap_name = PLATFORM_OUTPUT_FILES[plat]
            out_mp4 = out_dir / mp4_name
            out_cap = out_dir / cap_name
            p_res = tts_bundle["platforms"][plat]
            music_cnt = len(_find_music_tracks())
            enable_music = bool(video_cfg.get("enable_music", True))
            tiktok_disable_music = bool(video_cfg.get("tiktok_disable_music", True))
            music_vol = float(video_cfg.get("music_volume", 0.11))
            music_status = (
                "off(tiktok)"
                if plat == "tiktok" and tiktok_disable_music
                else ("off" if (not enable_music or music_vol <= 0 or music_cnt == 0) else str(music_cnt))
            )
            logger.info(
                f"  [*] Render [{plat.upper()}]: voice={p_res['voice_dur']:.1f}s | valid_images={len(valid_images)} | "
                f"bg_clips={len(_find_background_clips(track))} | music={music_status}"
            )
            render_video(
                voice_path=p_res["voice_path"],
                ass_path=p_res["ass_path"],
                output_mp4=out_mp4,
                track=track,
                valid_images=valid_images,
                cfg=config,
                voice_dur=float(p_res["voice_dur"]),
            )
            if not out_mp4.exists() or out_mp4.stat().st_size < 10_000:
                raise RuntimeError(f"File {mp4_name} đầu ra không hợp lệ hoặc quá nhỏ.")
            out_cap.write_text(caption_texts[plat], encoding="utf-8")

        return out_dir
    finally:
        shutil.rmtree(job_temp, ignore_errors=True)


def main() -> None:
    from modules.collector import collect_batch
    from modules.script_writer import generate_script_package, load_affiliate_catalog

    cfg = load_config()
    test_cfg = {**cfg, "video_count": 1}
    catalog = load_affiliate_catalog()
    logger.info("[*] Đang chạy kiểm tra Module 3 v2 (Ken Burns + Nhiều ảnh + TopHook + Phụ đề theo câu)...")

    items = collect_batch(test_cfg)
    if not items:
        logger.warning("[!] Không lấy được bài nào để test Module 3.")
        return

    item = items[0]
    script_pkg = generate_script_package(item, test_cfg, catalog)
    logger.info(f"[*] Bài test: {item['title']} ({script_pkg['tts_word_count']} từ | images_raw={len(item['images'])})")

    out_dir = build_video_package(item, script_pkg, test_cfg)
    logger.info(f"[+] Đã xuất thành công: {out_dir}")


if __name__ == "__main__":
    main()

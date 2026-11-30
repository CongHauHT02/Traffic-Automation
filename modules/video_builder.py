"""Module 3: Generate edge-tts voice, clause-aligned safe-zone ASS subtitles, top title banner, Ken Burns / multi-clip 9:16 visuals, and render MP4 via FFmpeg."""

from __future__ import annotations

import asyncio
import math
import random
import re
import shutil
import subprocess
import time
import unicodedata
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import edge_tts
import requests

from modules import BASE_DIR, get_logger, load_config

TEMP_DIR = BASE_DIR / "temp"
FONTS_DIR = BASE_DIR / "assets" / "fonts"
BG_DIR = BASE_DIR / "backgrounds"
MUSIC_DIR = BASE_DIR / "music"
OUT_DIR = BASE_DIR / "output"

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AutoShortsVN/1.0"}
AUDIO_EXTS = ("*.mp3", "*.wav", "*.m4a", "*.aac", "*.ogg")

logger = get_logger("video_builder")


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
        words = [re.sub(r"^[^\w]+|[^\w]+$", "", w) for w in clause.split()]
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
) -> list[dict]:
    """Build clause-respecting 2-4 word cues aligned to WordBoundary or SentenceBoundary timestamps."""
    chunks = _split_clauses_to_balanced_chunks(tts_text, max_words=max_words)
    if not chunks:
        return []

    flat_words = [w for ch in chunks for w in ch]

    wb_tokens: list[tuple[str, float, float]] = []
    sb_events: list[dict] = []
    for ev in events:
        txt = (ev.get("text") or "").strip()
        if not txt:
            continue
        ev_words = txt.split()
        if len(ev_words) == 1:
            wb_tokens.append((_norm_token(ev_words[0]), ev["start"], max(ev["end"], ev["start"] + 0.06)))
        else:
            sb_events.append(ev)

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
        speech_end = max(0.5, voice_dur - 0.35)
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
                flat_words[word_cursor:], t_tail, max(t_tail + 0.5, voice_dur - 0.2)
            )
    else:
        speech_end = max(0.5, voice_dur - 0.35)
        timings = _interpolate_missing_words(flat_words, anchors, speech_end)

    speech_end = max(0.5, voice_dur - 0.35)
    # Guarantee 100% trailing CTA coverage up to speech_end if trailing anchors drifted or ended early
    if timings and timings[-1][1] < speech_end - 0.9:
        last_true_anchor = -1
        for idx in range(len(anchors) - 1, -1, -1):
            if anchors[idx] is not None and anchors[idx][1] <= speech_end - 0.8:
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
) -> None:
    """Write ASS with TopHook header box (y~265-420) and clause-clean centered subtitles (MarginL=90, MarginR=90, MarginV=380)."""
    # Style TopHook: BorderStyle=3 uses OutlineColour as background box color (&H101818B8 = rich crimson badge)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_name},62,&H0000FFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,5,2,2,90,90,380,1
Style: TopHook,{font_name},{banner_font_size},&H00FFFFFF,&H00FFFFFF,&H101818B8,&H80000000,0,0,0,0,100,100,0,0,3,16,0,8,90,90,265,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    cues = _align_chunks_to_events(tts_text, events, voice_dur, max_words=words_per_line)

    lines: list[str] = []
    if banner_title.strip():
        safe_banner = banner_title.replace("{", "").replace("}", "").strip()
        lines.append(
            f"Dialogue: 1,{_fmt_ass_time(0.0)},{_fmt_ass_time(total_dur)},TopHook,,0,0,0,,{safe_banner}"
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


def _synthesize_with_gtts_fallback(safe_text: str, audio_path: Path, tempo: float = 1.18) -> list[dict]:
    """Zero-cost fallback TTS via gTTS split per sentence with silence trim and exact SentenceBoundary events."""
    from gtts import gTTS

    sentences = [s.strip() for s in re.split(r"(?<!\d)(?<=[.!?])\s+", safe_text) if s.strip()]
    if not sentences:
        sentences = [safe_text]

    work_dir = audio_path.parent
    part_wavs: list[Path] = []
    sentence_events: list[dict] = []
    pause_sec = 0.18
    cursor = 0.0

    try:
        for idx, sent in enumerate(sentences):
            raw_mp3 = work_dir / f"gtts_raw_{idx}.mp3"
            part_wav = work_dir / f"gtts_part_{idx}.wav"
            gTTS(text=sent, lang="vi", slow=False).save(str(raw_mp3))
            # Speed up slightly & trim leading/trailing silence so subtitle timing matches exact speech
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(raw_mp3),
                    "-af",
                    (
                        f"atempo={tempo:.2f},"
                        "silenceremove=start_periods=1:start_threshold=-45dB:detection=peak,"
                        "areverse,silenceremove=start_periods=1:start_threshold=-45dB:detection=peak,areverse"
                    ),
                    "-ar",
                    "48000",
                    "-ac",
                    "1",
                    str(part_wav),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
            raw_mp3.unlink(missing_ok=True)
            s_dur = get_media_duration(part_wav)
            part_wavs.append(part_wav)
            sentence_events.append({"start": cursor, "end": cursor + s_dur, "text": sent})
            cursor += s_dur + (pause_sec if idx < len(sentences) - 1 else 0.0)

        # Concatenate trimmed sentence clips with clean 0.18s pauses
        input_args: list[str] = []
        filter_parts: list[str] = []
        concat_labels: list[str] = []
        in_idx = 0
        for idx, wav in enumerate(part_wavs):
            input_args.extend(["-i", str(wav)])
            concat_labels.append(f"[{in_idx}:a]")
            in_idx += 1
            if idx < len(part_wavs) - 1:
                input_args.extend(["-f", "lavfi", "-t", f"{pause_sec:.2f}", "-i", "anullsrc=r=48000:cl=mono"])
                concat_labels.append(f"[{in_idx}:a]")
                in_idx += 1

        filter_parts.append(f"{''.join(concat_labels)}concat=n={len(concat_labels)}:v=0:a=1[aout]")
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                *input_args,
                "-filter_complex",
                ";".join(filter_parts),
                "-map",
                "[aout]",
                "-ar",
                "48000",
                "-b:a",
                "192k",
                str(audio_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=45,
        )
        return sentence_events
    finally:
        for wav in part_wavs:
            wav.unlink(missing_ok=True)


_EDGE_TTS_CIRCUIT_OPEN = False


def reset_edge_tts_circuit() -> None:
    """Reset module-level edge-tts circuit breaker flag."""
    global _EDGE_TTS_CIRCUIT_OPEN
    _EDGE_TTS_CIRCUIT_OPEN = False


async def generate_voice_and_ass(
    tts_text: str,
    voice: str,
    rate: str,
    audio_path: Path,
    ass_path: Path,
    banner_title: str = "",
    banner_font_size: int = 46,
    font_name: str = "Be Vietnam Pro ExtraBold",
) -> float:
    """Synthesize Vietnamese voice MP3 and clause-aligned .ass subtitles via edge-tts (3-attempt circuit breaker) with synced gTTS fallback."""
    global _EDGE_TTS_CIRCUIT_OPEN

    safe_text = re.sub(r"[\"'‘’“”<>]", "", tts_text or "")
    safe_text = re.sub(r"\s+", " ", safe_text).strip()

    alt_voice = "vi-VN-HoaiMyNeural" if voice == "vi-VN-NamMinhNeural" else "vi-VN-NamMinhNeural"
    events: list[dict] = []

    if _EDGE_TTS_CIRCUIT_OPEN:
        logger.warning("  [*] edge-tts đã tạm tắt cho batch này (circuit breaker) -> dùng thẳng gTTS 0đ.")
        events = _synthesize_with_gtts_fallback(safe_text, audio_path, tempo=1.18)
    else:
        last_exc: Exception | None = None
        attempts = [
            (voice, "WordBoundary", 0.0),
            (alt_voice, "WordBoundary", 1.2),
            (voice, "SentenceBoundary", 1.8),
        ]

        for active_voice, boundary_mode, delay_sec in attempts:
            if delay_sec > 0:
                await asyncio.sleep(delay_sec)
            events = []
            try:
                async def _fetch_tts() -> list[dict]:
                    local_events: list[dict] = []
                    communicate = edge_tts.Communicate(
                        safe_text,
                        active_voice,
                        rate=rate,
                        boundary=boundary_mode,
                        connect_timeout=6,
                        receive_timeout=15,
                        max_retries=0,
                    )
                    with open(audio_path, "wb") as f:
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

                events = await asyncio.wait_for(_fetch_tts(), timeout=18.0)
                if audio_path.exists() and audio_path.stat().st_size > 1000:
                    if active_voice != voice:
                        logger.warning(f"  [*] Đã tự chuyển dự phòng sang giọng '{active_voice}'.")
                    last_exc = None
                    break
            except Exception as exc:
                last_exc = exc
                logger.warning(f"  [!] edge-tts thử ({active_voice}/{boundary_mode}) lỗi: {exc}")
                audio_path.unlink(missing_ok=True)

        if last_exc is not None:
            _EDGE_TTS_CIRCUIT_OPEN = True
            logger.warning(
                "  [*] edge-tts lỗi liên tiếp 3 lần -> bật circuit breaker cho các bài còn lại trong batch, chuyển sang gTTS 0đ đồng bộ từng câu."
            )
            events = _synthesize_with_gtts_fallback(safe_text, audio_path, tempo=1.18)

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
    )
    return voice_dur


def prepare_valid_images(
    image_urls: list[str],
    job_temp_dir: Path,
    min_width: int = 600,
    min_height: int = 300,
    max_images: int = 5,
) -> list[tuple[Path, int, int]]:
    """Download candidate images into temp/ and return [(path, w, h)] for images >= min_width x min_height."""
    valid: list[tuple[Path, int, int]] = []
    for idx, url in enumerate(image_urls):
        if len(valid) >= max_images:
            break
        try:
            resp = requests.get(url, headers=HEADERS, timeout=10)
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            if ctype and not ctype.startswith("image/"):
                continue
            ext = ".png" if "png" in ctype else ".webp" if "webp" in ctype else ".jpg"
            img_path = job_temp_dir / f"img_{idx}{ext}"
            img_path.write_bytes(resp.content)

            dims = get_image_dimensions(img_path)
            if not dims:
                img_path.unlink(missing_ok=True)
                continue
            w, h = dims
            if w < min_width or h < min_height:
                logger.info(f"  [IMG-SKIP] Ảnh quá nhỏ ({w}x{h} < {min_width}px): {url[:60]}")
                img_path.unlink(missing_ok=True)
                continue
            valid.append((img_path, w, h))
        except Exception as exc:
            logger.warning(f"  [!] Không tải được ảnh '{url[:60]}': {exc}")
    return valid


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


def _fit_card_size(img_w: int, img_h: int, max_w: int = 960, max_h: int = 720) -> tuple[int, int]:
    """Compute even foreground card dimensions after 5%-per-side crop, bounded cleanly between TopHook and subtitles."""
    cw = max(2, int(img_w * 0.90))
    ch = max(2, int(img_h * 0.90))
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
    music_vol = float(video_cfg.get("music_volume", 0.11))

    total_dur = voice_dur + 0.4
    bg_clips = _find_background_clips(track)
    music_tracks = _find_music_tracks()

    input_args: list[str] = []
    filter_parts: list[str] = []
    next_input_idx = 0

    use_images = len(valid_images) >= 2 or (len(valid_images) >= 1 and not bg_clips)

    if use_images:
        # Switch photo / motion direction every 5-6 seconds
        seg_target_dur = 5.5
        seg_count = max(2, int(math.ceil(total_dur / seg_target_dur)))
        seg_dur = total_dur / seg_count
        seg_frames = max(30, int(math.ceil(seg_dur * fps)))

        seg_labels: list[str] = []
        for s_idx in range(seg_count):
            img_path, img_w, img_h = valid_images[s_idx % len(valid_images)]
            card_w, card_h = _fit_card_size(img_w, img_h, max_w=960, max_h=720)
            in_idx = next_input_idx
            next_input_idx += 1
            input_args.extend(["-i", _rel_posix(img_path)])

            # Fast steady blurred 9:16 backdrop (computed once per segment via loop) + 2x supersampled Ken Burns 1.00x<->1.12x foreground card
            if s_idx % 2 == 0:
                zoom_expr = f"1.00+0.12*(on/{seg_frames})"
                pan_x_expr = f"(iw-iw/zoom)*(0.35+0.30*(on/{seg_frames}))"
            else:
                zoom_expr = f"1.12-0.12*(on/{seg_frames})"
                pan_x_expr = f"(iw-iw/zoom)*(0.65-0.30*(on/{seg_frames}))"

            filter_parts.append(
                f"[{in_idx}:v]split=2[bg_raw{s_idx}][fg_raw{s_idx}];"
                f"[bg_raw{s_idx}]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},boxblur=20:5,eq=brightness=-0.15:saturation=1.1,"
                f"loop=loop={seg_frames - 1}:size=1:start=0,setpts=N/({fps}*TB),setsar=1[bg{s_idx}];"
                f"[fg_raw{s_idx}]crop=iw*0.90:ih*0.90:iw*0.05:ih*0.05,"
                f"scale={card_w * 2}:{card_h * 2}:flags=lanczos,"
                f"zoompan=z='{zoom_expr}':x='{pan_x_expr}':y='(ih-ih/zoom)/2':"
                f"d={seg_frames}:s={card_w}x{card_h}:fps={fps},setsar=1[fg{s_idx}];"
                f"[bg{s_idx}][fg{s_idx}]overlay=(W-w)/2:(H-h)/2-20:shortest=1,setsar=1[vseg{s_idx}]"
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

    if music_tracks:
        music_path = random.choice(music_tracks)
        music_idx = next_input_idx
        next_input_idx += 1
        input_args.extend(["-stream_loop", "-1", "-i", _rel_posix(music_path)])

        fade_start = max(0.0, total_dur - 1.0)
        filter_parts.append(
            f"[{voice_idx}:a]loudnorm=I=-16:TP=-1.5:LRA=11,apad=pad_dur=0.4[va];"
            f"[{music_idx}:a]volume={music_vol:.2f},afade=t=out:st={fade_start:.2f}:d=1.0[ma];"
            f"[va][ma]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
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
    """Build video.mp4 + caption.txt in output/YYYY-MM-DD/<slug>/ with guaranteed temp cleanup."""
    config = cfg or load_config()
    check_ffmpeg_tools()

    track = item.get("track", "huong_b")
    voice_cfg = config.get("voice", {})
    voice = voice_cfg.get(track, "vi-VN-HoaiMyNeural")
    rate = voice_cfg.get("rate", "+10%")

    video_cfg = config.get("video", {})
    min_img_w = int(video_cfg.get("min_image_width", 600))
    font_name = _resolve_ass_font_name(video_cfg.get("font_file", "BeVietnamPro-ExtraBold.ttf"))

    day_folder = date_str or datetime.now().strftime("%Y-%m-%d")
    item_id = item.get("item_id", "item")
    folder_name = f"{slugify_vi(item.get('title', 'video'))}_{item_id[:6]}"
    out_dir = OUT_DIR / day_folder / folder_name
    out_dir.mkdir(parents=True, exist_ok=True)

    output_mp4 = out_dir / "video.mp4"
    caption_path = out_dir / "caption.txt"

    job_temp = TEMP_DIR / f"job_{item_id}_{int(time.time())}"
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
                banner_title=script_pkg.get("banner_title", ""),
                banner_font_size=int(script_pkg.get("banner_font_size", 46)),
                font_name=font_name,
            )
        )

        valid_images = prepare_valid_images(
            item.get("images", []),
            job_temp,
            min_width=min_img_w,
        )
        logger.info(
            f"  [*] Render: voice={voice_dur:.1f}s | valid_images={len(valid_images)} | "
            f"bg_clips={len(_find_background_clips(track))} | music={len(_find_music_tracks())}"
        )

        render_video(
            voice_path=voice_path,
            ass_path=ass_path,
            output_mp4=output_mp4,
            track=track,
            valid_images=valid_images,
            cfg=config,
            voice_dur=voice_dur,
        )

        if not output_mp4.exists() or output_mp4.stat().st_size < 10_000:
            raise RuntimeError("File video.mp4 đầu ra không hợp lệ hoặc quá nhỏ.")

        caption_path.write_text(script_pkg["caption_txt"], encoding="utf-8")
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

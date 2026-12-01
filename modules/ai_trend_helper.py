"""Module 4 (AI Trend Helper): Instant AI clip prompts grounded in live trends & 1-click 9:16 video finishing."""

from __future__ import annotations

import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from modules import BASE_DIR, get_logger, load_config
from modules.collector import VN_TZ, _utc_now
from modules.script_writer import _clean_hashtags, make_banner_title
from modules.video_builder import (
    FONTS_DIR,
    OUT_DIR,
    TEMP_DIR,
    _fmt_ass_time,
    _rel_posix,
    check_ffmpeg_tools,
    detect_video_encoder,
    get_media_duration,
)

logger = get_logger("ai_trend_helper")


def _has_audio_stream(video_path: Path) -> bool:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=codec_type",
        "-of",
        "csv=p=0",
        str(video_path),
    ]
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=10).strip()
        return bool(out)
    except Exception:
        return False


def generate_ai_trend_ideas(
    radar_state: dict[str, Any] | None = None,
    gold_data: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Generate 3 instant, copy-ready AI clip ideas (Viggle, Kling/Hailuo/Dreamina, Funny Quiz) from live trends."""
    state = radar_state or {}
    gt_items = state.get("google_trends") or []
    tt_tags = state.get("tiktok_hashtags") or []
    tt_sounds = state.get("tiktok_sounds") or []

    top_gt = gt_items[0] if gt_items else {}
    top_tag = (tt_tags[0]["hashtag"] if tt_tags else "") or (f"#{top_gt.get('trend_keyword', '').replace(' ', '')}" if top_gt else "#xuhuong")
    top_sound = tt_sounds[0]["title"] if tt_sounds else "Nhạc remix TikTok đang lên (lấy trong âm thanh thịnh hành)"
    hot_topic = top_gt.get("trend_keyword") or (
        f"Giá vàng {gold_data['sjc_sell_tr']} triệu" if gold_data and gold_data.get("sjc_sell_tr") else "Chủ đề nóng hôm nay"
    )

    tags_1 = _clean_hashtags([top_tag, "#danceai", "#xuhuong", "#shorts"], {"track": "huong_b", "trend_keyword": top_tag, "title": hot_topic})
    tags_2 = _clean_hashtags([top_tag, "#congngheai", "#klingai", "#tintuc", "#shorts"], {"track": "huong_b", "trend_keyword": hot_topic, "title": hot_topic})
    tags_3 = _clean_hashtags(["#dovuigiaitri", "#giaitri", "#xuhuong", "#shorts"], {"track": "huong_b", "title": "Đố vui nhanh mỗi ngày"})

    return [
        {
            "id": "viggle_dance",
            "tool": "Viggle AI",
            "title": f"Nhân vật bắt trend nhảy theo âm thanh {top_sound[:42]}",
            "concept": (
                f"Tải ảnh nhân vật hoặc linh vật dễ thương lên Viggle AI, ghép với chuyển động nhảy mẫu đang khớp hashtag {top_tag}. "
                "Độ dài lý tưởng 8–12 giây để kéo vòng lặp replay."
            ),
            "sound_suggestion": top_sound,
            "prompt": (
                "Full body vertical 9:16 shot, stylized 3D mascot character wearing streetwear sneakers dancing energetically "
                "under neon studio rim lighting, clean dark backdrop, smooth crisp motion, 30fps"
            ),
            "hook_suggestion": f"KHI BẠN BẮT TREND {top_tag.upper()} ĐÚNG NHỊP",
            "hashtags": tags_1,
        },
        {
            "id": "kling_cinematic",
            "tool": "Kling AI / Hailuo AI / Dreamina",
            "title": f"Biến hình / Tiểu phẩm nhanh ăn theo '{hot_topic[:45]}'",
            "concept": (
                f"Tạo cảnh ẩn dụ điện ảnh siêu ngắn về '{hot_topic}' (6–10 giây) kèm 1 dòng TopHook gây tò mò ngay khung đầu tiên."
            ),
            "sound_suggestion": "Nhạc nền kịch tính / lo-fi beat nhẹ",
            "prompt": (
                f"Vertical 9:16 cinematic realism, Vietnamese urban setting inspired by trending topic '{hot_topic}', "
                "dramatic golden hour rim light, smooth slow push-in camera, expressive reaction, clean upper & lower framing, high detail"
            ),
            "hook_suggestion": f"CHUYỆN GÌ ĐANG HOT VỚI {hot_topic[:32].upper()}?",
            "hashtags": tags_2,
        },
        {
            "id": "youth_quiz",
            "tool": "Dreamina / CapCut AI / Kling",
            "title": "Hài hước / Đố vui 3 giây giữ chân người xem trẻ",
            "concept": (
                "Video loop 7 giây tạo tình huống bất ngờ (mẹo phản xạ nhanh hoặc đố vui văn phòng/tiếng Việt) khiến người xem bình luận đáp án."
            ),
            "sound_suggestion": "Âm thanh hiệu ứng bất ngờ / pop vui nhộn",
            "prompt": (
                "Vertical 9:16 bright cozy modern cafe desk, playful orange cat staring intensely at a steaming Vietnamese iced coffee cup "
                "with humorous surprised expression, crisp 4k lighting, loopable framing"
            ),
            "hook_suggestion": "90% NGƯỜI XEM TRẢ LỜI NHẦM CÂU NÀY TRONG 3 GIÂY",
            "hashtags": tags_3,
        },
    ]


def finish_ai_clip(
    input_mp4: Path,
    hook_text: str = "",
    hashtags: list[str] | None = None,
    out_base_dir: Path = OUT_DIR,
    cfg: dict | None = None,
) -> dict[str, Any]:
    """Normalize a raw Viggle/Kling/Dreamina MP4 to 1080x1920 30fps, overlay 2-line TopHook, and preserve original audio."""
    if not input_mp4.exists() or input_mp4.stat().st_size < 5_000:
        raise FileNotFoundError(f"File clip AI không tồn tại hoặc quá nhỏ: {input_mp4}")

    config = cfg or load_config()
    check_ffmpeg_tools()

    video_cfg = config.get("video", {})
    width = int(video_cfg.get("width", 1080))
    height = int(video_cfg.get("height", 1920))
    fps = int(video_cfg.get("fps", 30))

    now_vn = _utc_now().astimezone(VN_TZ)
    day_dir = out_base_dir / now_vn.strftime("%Y-%m-%d") / f"{now_vn.strftime('%H%M')}_ai_trend"
    day_dir.mkdir(parents=True, exist_ok=True)
    output_mp4 = day_dir / "video.mp4"
    caption_path = day_dir / "caption.txt"

    clip_dur = get_media_duration(input_mp4)
    has_audio = _has_audio_stream(input_mp4)

    job_temp = TEMP_DIR / f"ai_clip_{int(time.time())}"
    job_temp.mkdir(parents=True, exist_ok=True)
    try:
        clean_hook = (hook_text or "").strip()
        ass_path = job_temp / "ai_hook.ass"
        v_filter = (
            f"[0:v]split=2[bg_raw][fg_raw];"
            f"[bg_raw]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},boxblur=20:5,eq=brightness=-0.12,fps={fps},setsar=1[bg];"
            f"[fg_raw]scale={width}:{height}:force_original_aspect_ratio=decrease,fps={fps},setsar=1[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[vscaled]"
        )

        if clean_hook:
            banner_title, font_sz = make_banner_title(clean_hook)
            header = (
                "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 2\n\n"
                "[V4+ Styles]\n"
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
                f"Style: TopHook,Be Vietnam Pro ExtraBold,{font_sz},&H00FFFFFF,&H00FFFFFF,&H101818B8,&H80000000,0,0,0,0,100,100,0,0,3,16,0,8,90,90,195,1\n\n"
                "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                f"Dialogue: 1,{_fmt_ass_time(0.0)},{_fmt_ass_time(clip_dur)},TopHook,,0,0,0,,{banner_title.replace('{', '').replace('}', '')}\n"
            )
            ass_path.write_text(header, encoding="utf-8-sig")
            ass_rel = _rel_posix(ass_path)
            fonts_rel = _rel_posix(FONTS_DIR)
            v_filter += f";[vscaled]ass=filename='{ass_rel}':fontsdir='{fonts_rel}'[vout]"
        else:
            v_filter += ";[vscaled]null[vout]"

        _, enc_args = detect_video_encoder()
        cmd = ["ffmpeg", "-y", "-i", str(input_mp4.resolve())]
        if not has_audio:
            cmd.extend(["-f", "lavfi", "-t", f"{clip_dur:.2f}", "-i", "anullsrc=r=48000:cl=stereo"])

        cmd.extend(["-filter_complex", v_filter, "-map", "[vout]"])
        if has_audio:
            cmd.extend(["-map", "0:a", "-c:a", "aac", "-ar", "48000", "-b:a", "192k"])
        else:
            cmd.extend(["-map", "1:a", "-c:a", "aac", "-ar", "48000", "-b:a", "128k"])

        cmd.extend(
            [
                *enc_args,
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                "-shortest",
                "-movflags",
                "+faststart",
                str(output_mp4.resolve()),
            ]
        )
        proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg hậu kỳ clip AI lỗi (code={proc.returncode}): {(proc.stderr or '')[-1000:]}")
    finally:
        shutil.rmtree(job_temp, ignore_errors=True)

    clean_tags = _clean_hashtags(hashtags or ["#aivideo", "#xuhuong", "#shorts"], {"track": "huong_b", "title": clean_hook or "clip ai"})
    caption_txt = (
        f"TIÊU ĐỀ:\n{clean_hook or 'Clip AI bắt trend hôm nay'}\n\n"
        f"HASHTAGS:\n{' '.join(clean_tags)}\n"
    )
    caption_path.write_text(caption_txt, encoding="utf-8")
    return {
        "out_dir": day_dir,
        "video_path": output_mp4,
        "caption_path": caption_path,
        "duration": clip_dur,
        "has_original_audio": has_audio,
    }

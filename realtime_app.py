"""Local Realtime Dashboard & 1-Click Video Production Server (FastAPI + Uvicorn at http://127.0.0.1:8765)."""

from __future__ import annotations

import copy
import json
import logging
import os
import shutil
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from modules import BASE_DIR, get_logger, load_config
from modules.ai_trend_helper import finish_ai_clip, generate_ai_trend_ideas
from modules.collector import VN_TZ, _utc_now, build_item_from_url
from modules.gold_realtime import build_gold_video_package, fetch_realtime_gold_prices
from modules.realtime_radar import get_realtime_snapshot
from modules.script_writer import (
    build_script_package_from_draft,
    generate_script_package,
    load_affiliate_catalog,
)
from modules.video_builder import OUT_DIR, TEMP_DIR, reset_edge_tts_circuit
from auto_shorts import build_article_from_draft_package, build_article_from_url

HOST = "127.0.0.1"
PORT = 8765

logger = get_logger("realtime_app")

_STATE_LOCK = threading.Lock()
_DASHBOARD_CACHE: dict[str, Any] = {
    "gold": None,
    "radar": None,
    "ai_ideas": [],
    "last_refresh_vn": "",
    "gold_error": "",
}

_JOB_LOCK = threading.Lock()
_JOBS: deque[dict[str, Any]] = deque(maxlen=30)
_LOG_LINES: deque[str] = deque(maxlen=120)

_DRAFT_LOCK = threading.Lock()
_DRAFTS: dict[str, dict[str, Any]] = {}
_DRAFT_DIR = TEMP_DIR / "drafts"


def _save_draft_record(draft_rec: dict[str, Any]) -> None:
    draft_id = draft_rec["draft_id"]
    with _DRAFT_LOCK:
        if len(_DRAFTS) >= 60:
            oldest_key = next(iter(_DRAFTS))
            _DRAFTS.pop(oldest_key, None)
        _DRAFTS[draft_id] = draft_rec
    try:
        _DRAFT_DIR.mkdir(parents=True, exist_ok=True)
        (_DRAFT_DIR / f"{draft_id}.json").write_text(
            json.dumps(draft_rec, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def _load_draft_record(draft_id: str) -> dict[str, Any]:
    clean_id = (draft_id or "").strip()
    if not clean_id:
        raise HTTPException(status_code=400, detail="Thiếu draft_id.")
    with _DRAFT_LOCK:
        found = _DRAFTS.get(clean_id)
    if found is not None:
        return found
    disk_path = _DRAFT_DIR / f"{clean_id}.json"
    if disk_path.exists():
        try:
            loaded = json.loads(disk_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("item"):
                with _DRAFT_LOCK:
                    _DRAFTS[clean_id] = loaded
                return loaded
        except Exception:
            pass
    raise HTTPException(status_code=404, detail=f"Không tìm thấy bản nháp '{clean_id}'. Hãy nhấn Soạn Nháp & Sửa lại.")


class _UiLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = f"[{_utc_now().astimezone(VN_TZ).strftime('%H:%M:%S')}] {record.getMessage()}"
            with _JOB_LOCK:
                _LOG_LINES.append(msg)
        except Exception:
            pass


_ui_handler = _UiLogHandler()
for _log_name in ("auto_shorts", "collector", "script_writer", "video_builder", "gold_realtime", "realtime_radar", "ai_trend_helper", "realtime_app"):
    logging.getLogger(_log_name).addHandler(_ui_handler)


def _append_ui_log(msg: str) -> None:
    line = f"[{_utc_now().astimezone(VN_TZ).strftime('%H:%M:%S')}] {msg}"
    with _JOB_LOCK:
        _LOG_LINES.append(line)


def refresh_dashboard_state(force: bool = False, min_traffic: int = 2000) -> dict[str, Any]:
    """Fetch realtime Gold prices, Google Trends / TikTok Radar, and 3 AI clip ideas."""
    gold_data: dict[str, Any] | None = None
    gold_error = ""
    try:
        gold_data = fetch_realtime_gold_prices(persist=True)
    except Exception as exc:
        gold_error = str(exc)
        logger.warning(f"[!] Refresh giá vàng lỗi: {exc}")

    radar_state = get_realtime_snapshot(force=force, min_traffic=min_traffic, include_tiktok=True)
    ai_ideas = generate_ai_trend_ideas(radar_state=radar_state, gold_data=gold_data)
    now_vn = _utc_now().astimezone(VN_TZ).strftime("%H:%M:%S %d/%m/%Y")

    with _STATE_LOCK:
        if gold_data is not None:
            _DASHBOARD_CACHE["gold"] = gold_data
        _DASHBOARD_CACHE["gold_error"] = gold_error
        _DASHBOARD_CACHE["radar"] = radar_state
        _DASHBOARD_CACHE["ai_ideas"] = ai_ideas
        _DASHBOARD_CACHE["last_refresh_vn"] = now_vn
        return dict(_DASHBOARD_CACHE)


def _enqueue_job(kind: str, label: str, worker_fn) -> dict[str, Any]:
    job_id = uuid.uuid4().hex[:8]
    now_str = _utc_now().astimezone(VN_TZ).strftime("%H:%M:%S")
    job_rec: dict[str, Any] = {
        "job_id": job_id,
        "kind": kind,
        "label": label,
        "status": "running",
        "created_at": now_str,
        "finished_at": "",
        "out_dir": "",
        "platforms": [],
        "video_path": "",
        "caption_path": "",
        "video_tiktok_path": "",
        "caption_tiktok_path": "",
        "video_fb_path": "",
        "caption_fb_path": "",
        "error": "",
    }
    with _JOB_LOCK:
        _JOBS.appendleft(job_rec)
    _append_ui_log(f"Bắt đầu job #{job_id}: {label}")

    def _runner() -> None:
        try:
            reset_edge_tts_circuit()
            res = worker_fn()
            with _JOB_LOCK:
                job_rec["status"] = "done"
                job_rec["finished_at"] = _utc_now().astimezone(VN_TZ).strftime("%H:%M:%S")
                job_rec["out_dir"] = str(res.get("out_dir") or "")
                job_rec["platforms"] = list(res.get("platforms") or [])
                job_rec["video_path"] = str(res.get("video_path") or "")
                job_rec["caption_path"] = str(res.get("caption_path") or "")
                job_rec["video_tiktok_path"] = str(res.get("video_tiktok_path") or "")
                job_rec["caption_tiktok_path"] = str(res.get("caption_tiktok_path") or "")
                job_rec["video_fb_path"] = str(res.get("video_fb_path") or "")
                job_rec["caption_fb_path"] = str(res.get("caption_fb_path") or "")
            done_outputs = [
                p
                for p in (job_rec["video_tiktok_path"], job_rec["video_fb_path"])
                if p
            ] or ([job_rec["video_path"]] if job_rec["video_path"] else [])
            _append_ui_log(f"Hoàn tất job #{job_id}: {' | '.join(done_outputs)}")
        except Exception as exc:
            with _JOB_LOCK:
                job_rec["status"] = "failed"
                job_rec["finished_at"] = _utc_now().astimezone(VN_TZ).strftime("%H:%M:%S")
                job_rec["error"] = str(exc)
            _append_ui_log(f"LỖI job #{job_id}: {exc}")

    threading.Thread(target=_runner, daemon=True, name=f"job-{job_id}").start()
    return dict(job_rec)


_VOICE_PRESET_MAP: dict[str, dict[str, str]] = {
    "edge_hoaimy": {"preferred": "edge", "voice": "vi-VN-HoaiMyNeural", "label": "Edge HoaiMy"},
    "edge_namminh": {"preferred": "edge", "voice": "vi-VN-NamMinhNeural", "label": "Edge NamMinh"},
    "viettel": {"preferred": "viettel", "voice": "vi-VN-HoaiMyNeural", "label": "Viettel AI"},
    "fpt": {"preferred": "fpt", "voice": "vi-VN-HoaiMyNeural", "label": "FPT.AI"},
}


def _apply_runtime_audio_options(
    cfg: dict[str, Any],
    voice_preset: str | None = None,
    tiktok_disable_music: bool | None = None,
) -> dict[str, Any]:
    """Return a runtime copy of cfg with Dashboard voice preset and TikTok music-mute options applied."""
    runtime_cfg = copy.deepcopy(cfg)
    tts_cfg = runtime_cfg.setdefault("tts_provider", {})
    voice_cfg = runtime_cfg.setdefault("voice", {})
    video_cfg = runtime_cfg.setdefault("video", {})

    preset_key = (voice_preset or "").strip().lower()
    preset = _VOICE_PRESET_MAP.get(preset_key)
    if preset:
        tts_cfg["preferred"] = preset["preferred"]
        if preset["preferred"] == "edge":
            voice_cfg["huong_a"] = preset["voice"]
            voice_cfg["huong_b"] = preset["voice"]
            voice_cfg["gold"] = preset["voice"]

    if tiktok_disable_music is not None:
        video_cfg["tiktok_disable_music"] = bool(tiktok_disable_music)
    return runtime_cfg


class RefreshRequest(BaseModel):
    force: bool = True
    min_traffic: int = 2000


class BuildGoldRequest(BaseModel):
    voice_preset: str = ""
    tiktok_disable_music: bool | None = None


class BuildArticleRequest(BaseModel):
    url: str
    trend_keyword: str = ""
    title: str = ""
    monetization_goal: str = ""
    product_hint: str = ""
    summary: str = ""
    voice_preset: str = ""
    tiktok_disable_music: bool | None = None


class DraftRequest(BaseModel):
    url: str
    trend_keyword: str = ""
    title: str = ""
    monetization_goal: str = ""
    product_hint: str = ""
    summary: str = ""


class BuildFromDraftRequest(BaseModel):
    draft_id: str
    title: str = ""
    narration_text: str = ""
    description_text: str = ""
    cta_question: str = ""
    hashtags_tiktok: list[str] | str = []
    hashtags_fb: list[str] | str = []
    voice_preset: str = ""
    tiktok_disable_music: bool | None = None


class OpenFolderRequest(BaseModel):
    path: str


app = FastAPI(title="Auto Shorts VN - Realtime Studio (0đ)")


@app.get("/", response_class=HTMLResponse)
def dashboard_home() -> HTMLResponse:
    return HTMLResponse(_DASHBOARD_HTML)


@app.get("/api/state")
def api_get_state(min_traffic: int = 2000) -> JSONResponse:
    with _STATE_LOCK:
        need_init = _DASHBOARD_CACHE["radar"] is None and _DASHBOARD_CACHE["gold"] is None
    if need_init:
        snap = refresh_dashboard_state(force=False, min_traffic=min_traffic)
    else:
        with _STATE_LOCK:
            snap = dict(_DASHBOARD_CACHE)

    with _JOB_LOCK:
        jobs = [dict(j) for j in _JOBS]
        logs = list(_LOG_LINES)

    return JSONResponse(
        {
            "now_vn": _utc_now().astimezone(VN_TZ).strftime("%H:%M:%S %d/%m/%Y"),
            "auto_refresh_minutes": 15,
            **snap,
            "jobs": jobs,
            "logs": logs,
        }
    )


@app.post("/api/refresh")
def api_refresh(req: RefreshRequest | None = None) -> JSONResponse:
    payload = req or RefreshRequest()
    _append_ui_log(f"Đang làm mới dữ liệu Realtime (min_traffic={payload.min_traffic})...")
    snap = refresh_dashboard_state(force=payload.force, min_traffic=payload.min_traffic)
    with _JOB_LOCK:
        jobs = [dict(j) for j in _JOBS]
        logs = list(_LOG_LINES)
    return JSONResponse(
        {
            "now_vn": _utc_now().astimezone(VN_TZ).strftime("%H:%M:%S %d/%m/%Y"),
            "auto_refresh_minutes": 15,
            **snap,
            "jobs": jobs,
            "logs": logs,
        }
    )


@app.post("/api/build-gold")
def api_build_gold(req: BuildGoldRequest | None = None) -> JSONResponse:
    with _STATE_LOCK:
        cached_gold = _DASHBOARD_CACHE.get("gold")
    payload = req or BuildGoldRequest()
    cfg = _apply_runtime_audio_options(
        load_config(),
        voice_preset=payload.voice_preset,
        tiktok_disable_music=payload.tiktok_disable_music,
    )
    voice_lbl = (_VOICE_PRESET_MAP.get((payload.voice_preset or "").strip().lower()) or {}).get("label", "mặc định")
    tt_mute = bool(cfg.get("video", {}).get("tiktok_disable_music", True))
    _append_ui_log(f"Cấu hình dựng Giá vàng: giọng={voice_lbl} | tiktok_disable_music={tt_mute}")
    job = _enqueue_job(
        kind="gold",
        label="Tạo Video Giá Vàng Realtime ngay lúc này",
        worker_fn=lambda: build_gold_video_package(cfg=cfg, gold_data=cached_gold),
    )
    return JSONResponse({"ok": True, "job": job})


@app.post("/api/draft")
def api_create_draft(req: DraftRequest) -> JSONResponse:
    clean_url = (req.url or "").strip()
    if not clean_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Vui lòng dán link bài báo bắt đầu bằng http:// hoặc https://")

    cfg = load_config()
    article_timeout = int(cfg.get("collector", {}).get("article_timeout", 15))
    item = build_item_from_url(
        url=clean_url,
        trend_keyword=req.trend_keyword,
        title=req.title,
        monetization_goal=req.monetization_goal,
        product_hint=req.product_hint,
        summary=req.summary,
        timeout=article_timeout,
    )
    catalog = load_affiliate_catalog()
    pkg = generate_script_package(item, cfg=cfg, catalog=catalog, persist_cta=False)

    q_stem = (pkg.get("question_stem") or "").strip()
    cta_question = (q_stem[0].upper() + q_stem[1:]) if q_stem else ""
    draft_id = uuid.uuid4().hex[:10]
    public_payload = {
        "ok": True,
        "draft_id": draft_id,
        "source_url": item.get("url", clean_url),
        "title": pkg.get("title") or item.get("title", ""),
        "sapo": item.get("sapo") or item.get("summary") or "",
        "full_article_text": item.get("full_text") or item.get("body_excerpt") or item.get("summary") or "",
        "narration_text": pkg.get("body_display_text") or "",
        "description_text": pkg.get("description") or item.get("summary") or "",
        "cta_question": cta_question,
        "hashtags_tiktok": pkg["platforms"]["tiktok"]["hashtags"],
        "hashtags_fb": pkg["platforms"]["facebook"]["hashtags"],
        "images": item.get("images", []),
    }
    _save_draft_record({**public_payload, "item": item})
    _append_ui_log(f"Đã tạo bản nháp #{draft_id}: {public_payload['title'][:65]}")
    return JSONResponse(public_payload)


@app.post("/api/build-from-draft")
def api_build_from_draft(req: BuildFromDraftRequest) -> JSONResponse:
    draft_rec = _load_draft_record(req.draft_id)
    item = dict(draft_rec["item"])
    final_title = (req.title or draft_rec.get("title") or item.get("title", "")).strip()
    final_narration = (req.narration_text or draft_rec.get("narration_text") or "").strip()
    if not final_narration:
        raise HTTPException(status_code=400, detail="Lời đọc kịch bản (TTS) không được để trống.")

    cfg = _apply_runtime_audio_options(
        load_config(),
        voice_preset=req.voice_preset,
        tiktok_disable_music=req.tiktok_disable_music,
    )
    voice_lbl = (_VOICE_PRESET_MAP.get((req.voice_preset or "").strip().lower()) or {}).get("label", "mặc định")
    tt_mute = bool(cfg.get("video", {}).get("tiktok_disable_music", True))
    _append_ui_log(f"Cấu hình dựng Bản nháp: giọng={voice_lbl} | tiktok_disable_music={tt_mute}")
    catalog = load_affiliate_catalog()
    script_pkg = build_script_package_from_draft(
        item=item,
        title=final_title,
        narration_text=final_narration,
        description_text=req.description_text if req.description_text.strip() else draft_rec.get("description_text", ""),
        cta_question=req.cta_question if req.cta_question.strip() else draft_rec.get("cta_question", ""),
        hashtags_tiktok=req.hashtags_tiktok if req.hashtags_tiktok else draft_rec.get("hashtags_tiktok", []),
        hashtags_fb=req.hashtags_fb if req.hashtags_fb else draft_rec.get("hashtags_fb", []),
        cfg=cfg,
        catalog=catalog,
    )
    item_for_build = {**item, "title": final_title}
    job = _enqueue_job(
        kind="article",
        label=f"Xuất từ bản nháp: {final_title[:60]}",
        worker_fn=lambda: build_article_from_draft_package(item_for_build, script_pkg, cfg=cfg),
    )
    return JSONResponse({"ok": True, "job": job})


@app.post("/api/build-article")
def api_build_article(req: BuildArticleRequest) -> JSONResponse:
    clean_url = (req.url or "").strip()
    if not clean_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Vui lòng dán link bài báo bắt đầu bằng http:// hoặc https://")
    label = req.title or req.trend_keyword or clean_url[:65]
    cfg = _apply_runtime_audio_options(
        load_config(),
        voice_preset=req.voice_preset,
        tiktok_disable_music=req.tiktok_disable_music,
    )
    voice_lbl = (_VOICE_PRESET_MAP.get((req.voice_preset or "").strip().lower()) or {}).get("label", "mặc định")
    tt_mute = bool(cfg.get("video", {}).get("tiktok_disable_music", True))
    _append_ui_log(f"Cấu hình dựng Bài báo: giọng={voice_lbl} | tiktok_disable_music={tt_mute}")
    job = _enqueue_job(
        kind="article",
        label=f"Dựng video: {label}",
        worker_fn=lambda: build_article_from_url(
            url=clean_url,
            trend_keyword=req.trend_keyword,
            title=req.title,
            monetization_goal=req.monetization_goal,
            product_hint=req.product_hint,
            summary=req.summary,
            cfg=cfg,
        ),
    )
    return JSONResponse({"ok": True, "job": job})


@app.post("/api/finish-ai-clip")
async def api_finish_ai_clip(
    hook_text: str = Form(default=""),
    local_path: str = Form(default=""),
    hashtags: str = Form(default=""),
    file: UploadFile | None = File(default=None),
) -> JSONResponse:
    cleanup_temp: Path | None = None
    if file is not None and file.filename:
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        cleanup_temp = TEMP_DIR / f"upload_{int(time.time())}_{Path(file.filename).name}"
        with open(cleanup_temp, "wb") as out_f:
            shutil.copyfileobj(file.file, out_f)
        src_path = cleanup_temp
    elif local_path.strip():
        src_path = Path(local_path.strip().strip('"'))
    else:
        raise HTTPException(status_code=400, detail="Hãy chọn file .mp4 hoặc nhập đường dẫn file clip AI.")

    if not src_path.exists():
        if cleanup_temp:
            cleanup_temp.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Không tìm thấy file: {src_path}")

    tag_list = [t.strip() for t in hashtags.replace(",", " ").split() if t.strip()]
    cfg = load_config()

    def _run_ai() -> dict[str, Any]:
        try:
            return finish_ai_clip(src_path, hook_text=hook_text, hashtags=tag_list, cfg=cfg)
        finally:
            if cleanup_temp:
                cleanup_temp.unlink(missing_ok=True)

    job = _enqueue_job(kind="ai_clip", label=f"Hậu kỳ 9:16 clip AI ({src_path.name})", worker_fn=_run_ai)
    return JSONResponse({"ok": True, "job": job})


@app.get("/api/jobs")
def api_jobs() -> JSONResponse:
    with _JOB_LOCK:
        return JSONResponse(
            {
                "now_vn": _utc_now().astimezone(VN_TZ).strftime("%H:%M:%S %d/%m/%Y"),
                "jobs": [dict(j) for j in _JOBS],
                "logs": list(_LOG_LINES),
            }
        )


@app.post("/api/open-folder")
def api_open_folder(req: OpenFolderRequest) -> JSONResponse:
    target = Path(req.path).resolve()
    out_root = OUT_DIR.resolve()
    if target != out_root and out_root not in target.parents:
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ mở thư mục trong output/.")
    if not target.exists():
        raise HTTPException(status_code=404, detail="Thư mục chưa tồn tại.")
    if os.name == "nt":
        os.startfile(str(target))
    return JSONResponse({"ok": True, "opened": str(target)})


_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Auto Shorts VN — Realtime Live-Radar & 1-Click Video (0đ)</title>
<style>
  :root {
    --bg: #070b14;
    --panel: #0f172a;
    --panel2: #111c33;
    --border: rgba(148, 163, 184, 0.2);
    --gold: #f5c542;
    --accent: #38bdf8;
    --red: #ef4444;
    --green: #22c55e;
    --text: #f1f5f9;
    --muted: #94a3b8;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
    background: radial-gradient(circle at top right, #172554 0%, var(--bg) 45%);
    color: var(--text);
    line-height: 1.45;
  }
  .container { max-width: 1360px; margin: 0 auto; padding: 18px 20px 40px; }
  .topbar {
    display: flex; flex-wrap: wrap; gap: 14px; align-items: center; justify-content: space-between;
    background: var(--panel); border: 1px solid var(--border); border-radius: 16px;
    padding: 14px 20px; margin-bottom: 18px;
  }
  .brand h1 { margin: 0; font-size: 20px; color: var(--gold); letter-spacing: 0.3px; }
  .brand .meta { font-size: 13px; color: var(--muted); margin-top: 2px; }
  .controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  .btn {
    border: 0; border-radius: 10px; padding: 10px 16px; font-weight: 600; cursor: pointer;
    font-size: 13px; transition: transform 0.08s ease, opacity 0.15s ease;
  }
  .btn:hover { opacity: 0.92; }
  .btn:active { transform: scale(0.98); }
  .btn-primary { background: var(--accent); color: #082f49; }
  .btn-gold { background: linear-gradient(135deg, #f5c542, #eab308); color: #1e1b4b; font-size: 14px; padding: 12px 18px; }
  .btn-green { background: #16a34a; color: #ffffff; }
  .btn-ghost { background: #1e293b; color: var(--text); border: 1px solid var(--border); }
  select, input[type="text"], input[type="url"] {
    background: #0b1220; color: var(--text); border: 1px solid var(--border);
    border-radius: 10px; padding: 9px 12px; font-size: 13px;
  }
  .grid-main { display: grid; grid-template-columns: 420px 1fr; gap: 18px; align-items: start; }
  @media (max-width: 1020px) { .grid-main { grid-template-columns: 1fr; } }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 16px;
    padding: 18px; margin-bottom: 18px;
  }
  .card-gold { border-color: rgba(245, 197, 66, 0.45); background: linear-gradient(180deg, rgba(245, 197, 66, 0.07), var(--panel)); }
  .card-title { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
  .card-title h2 { margin: 0; font-size: 16px; }
  .pill {
    display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 11px; font-weight: 700;
  }
  .pill-red { background: rgba(239, 68, 68, 0.18); color: #fca5a5; border: 1px solid rgba(239,68,68,0.45); }
  .pill-green { background: rgba(34, 197, 94, 0.18); color: #86efac; border: 1px solid rgba(34,197,94,0.4); }
  .pill-gold { background: rgba(245, 197, 66, 0.2); color: #fde68a; border: 1px solid rgba(245,197,66,0.45); }
  .pill-blue { background: rgba(56, 189, 248, 0.16); color: #bae6fd; border: 1px solid rgba(56,189,248,0.4); }
  .big-price { font-size: 38px; font-weight: 800; color: var(--gold); line-height: 1.1; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 10px; }
  th { text-align: left; color: var(--muted); padding: 8px 6px; border-bottom: 1px solid var(--border); font-weight: 600; }
  td { padding: 9px 6px; border-bottom: 1px solid rgba(148,163,184,0.1); }
  .num { text-align: right; font-variant-numeric: tabular-nums; }
  .tabs { display: flex; gap: 8px; margin-bottom: 14px; }
  .tab-btn { background: #1e293b; color: var(--muted); border: 1px solid var(--border); padding: 8px 14px; border-radius: 10px; cursor: pointer; font-weight: 600; }
  .tab-btn.active { background: var(--accent); color: #082f49; border-color: var(--accent); }
  .trend-row {
    background: var(--panel2); border: 1px solid var(--border); border-radius: 12px;
    padding: 12px 14px; margin-bottom: 10px; display: flex; justify-content: space-between; gap: 12px; align-items: center;
  }
  .trend-actions { display: flex; gap: 8px; flex-shrink: 0; align-items: center; flex-wrap: wrap; }
  .trend-meta { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 5px; font-size: 12px; align-items: center; }
  .url-bar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }
  .url-bar input[type="url"] { flex: 2 1 260px; }
  .url-bar input[type="text"] { flex: 1 1 160px; }
  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(2, 6, 23, 0.82); backdrop-filter: blur(4px);
    display: none; align-items: center; justify-content: center; padding: 18px; z-index: 999;
  }
  .modal-backdrop.open { display: flex; }
  .draft-modal {
    width: min(1240px, 96vw); max-height: 92vh; background: var(--panel); border: 1px solid rgba(56, 189, 248, 0.35);
    border-radius: 18px; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 24px 60px rgba(0, 0, 0, 0.65);
  }
  .draft-modal-header {
    display: flex; justify-content: space-between; align-items: center; gap: 12px;
    padding: 14px 20px; border-bottom: 1px solid var(--border); background: #0c1426;
  }
  .draft-modal-header h2 { margin: 0; font-size: 17px; color: var(--accent); }
  .draft-cols {
    display: grid; grid-template-columns: 1fr 1.08fr; gap: 18px; padding: 18px 20px; overflow-y: auto; flex: 1;
  }
  @media (max-width: 960px) { .draft-cols { grid-template-columns: 1fr; } }
  .draft-pane {
    background: var(--panel2); border: 1px solid var(--border); border-radius: 14px; padding: 14px 16px;
    display: flex; flex-direction: column; gap: 10px;
  }
  .draft-pane-title { font-size: 13px; font-weight: 700; color: var(--gold); text-transform: uppercase; letter-spacing: 0.4px; }
  .sapo-box {
    background: rgba(245, 197, 66, 0.1); border-left: 3px solid var(--gold); border-radius: 8px;
    padding: 10px 12px; font-weight: 700; font-size: 13.5px; color: #fef3c7; line-height: 1.5;
  }
  .article-scroll {
    background: #070b14; border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px;
    max-height: 48vh; overflow-y: auto; font-size: 13px; color: #e2e8f0; line-height: 1.6;
  }
  .article-scroll p { margin: 0 0 10px; }
  .article-scroll p:last-child { margin-bottom: 0; }
  .field-group { display: flex; flex-direction: column; gap: 5px; }
  .field-label-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12.5px; font-weight: 600; color: #cbd5e1; }
  .draft-pane textarea, .draft-pane input[type="text"] {
    width: 100%; background: #070b14; color: var(--text); border: 1px solid var(--border);
    border-radius: 10px; padding: 9px 11px; font-family: inherit; font-size: 13px; line-height: 1.48;
  }
  .draft-pane textarea { resize: vertical; }
  .draft-modal-footer {
    display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;
    padding: 12px 20px; border-top: 1px solid var(--border); background: #0c1426;
  }
  .idea-card { background: var(--panel2); border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px; margin-bottom: 10px; }
  .prompt-box { background: #070b14; border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 12px; color: #cbd5e1; margin: 8px 0; }
  .log-box {
    background: #050810; border: 1px solid var(--border); border-radius: 10px;
    padding: 10px; font-family: Consolas, monospace; font-size: 12px; color: #cbd5e1;
    max-height: 185px; overflow-y: auto; white-space: pre-wrap;
  }
  .job-item {
    display: flex; justify-content: space-between; gap: 8px; align-items: center;
    padding: 8px 10px; border-radius: 10px; background: var(--panel2); margin-bottom: 6px; font-size: 12px;
  }
</style>
</head>
<body>
<div class="container">
  <div class="topbar">
    <div class="brand">
      <h1>⚡ AUTO SHORTS VN — REALTIME STUDIO (0Đ)</h1>
      <div class="meta">Giờ hiện tại: <strong id="clockNow">--:--:--</strong> • Cập nhật gần nhất: <strong id="lastRefresh">chưa tải</strong></div>
    </div>
    <div class="controls">
      <label style="font-size:12px;color:var(--muted);">Giọng đọc:
        <select id="voicePreset" onchange="syncAudioControlsLabel()">
          <option value="edge_hoaimy" selected>Edge HoaiMy</option>
          <option value="edge_namminh">Edge NamMinh</option>
          <option value="viettel">Viettel AI</option>
          <option value="fpt">FPT.AI</option>
        </select>
      </label>
      <label style="font-size:12px;display:flex;align-items:center;gap:6px;cursor:pointer;color:#fde68a;" title="Tắt nhạc nền riêng cho video_tiktok.mp4 để tránh bị TikTok quét bản quyền hoặc xóa tiếng; video_fb.mp4 vẫn giữ nhạc nền.">
        <input type="checkbox" id="tiktokDisableMusic" checked> Xuất TikTok không nhạc nền (tránh bản quyền/xóa tiếng)
      </label>
      <label style="font-size:12px;color:var(--muted);">Ngưỡng Trends:
        <select id="minTraffic">
          <option value="2000" selected>≥ 2.000 lượt tìm</option>
          <option value="500">≥ 500 lượt tìm</option>
          <option value="100">≥ 100 lượt tìm (khung thấp điểm)</option>
        </select>
      </label>
      <label style="font-size:12px;display:flex;align-items:center;gap:6px;cursor:pointer;">
        <input type="checkbox" id="autoRefresh15" checked> Tự quét ngầm mỗi 15 phút
      </label>
      <button class="btn btn-primary" onclick="refreshAll(true)">🔄 Cập nhật Realtime ngay</button>
    </div>
  </div>

  <div class="card" style="padding:14px 18px;">
    <div class="card-title" style="margin-bottom:8px;">
      <h2>🎬 Tiến trình xuất video trực tiếp (<span id="activeVoiceLabel">Edge HoaiMy</span>)</h2>
      <span id="jobSummary" class="pill pill-blue">Sẵn sàng</span>
    </div>
    <div id="jobsList"></div>
    <div id="liveLogs" class="log-box">Đang kết nối Dashboard...</div>
  </div>

  <div class="grid-main">
    <div>
      <div class="card card-gold">
        <div class="card-title">
          <h2>🪙 GIÁ VÀNG REALTIME LÚC NÀY</h2>
          <span id="goldAlertBadge" class="pill pill-gold">--</span>
        </div>
        <div class="big-price" id="goldSellHero">--.-- <span style="font-size:15px;color:#cbd5e1;font-weight:600;">tr/lượng</span></div>
        <div id="goldMeta" style="font-size:12px;color:var(--muted);margin:6px 0 12px;">Mua vào: -- • Chênh lệch: -- • Mốc: --</div>
        <button class="btn btn-gold" style="width:100%;" onclick="buildGoldVideo()">⚡ Tạo Video Giá Vàng Ngay (22-28s)</button>
        <h3 style="font-size:13px;color:var(--gold);margin:14px 0 4px;">Vàng miếng SJC</h3>
        <table><thead><tr><th>Thương hiệu</th><th class="num">Mua</th><th class="num">Bán</th></tr></thead><tbody id="goldBarsBody"></tbody></table>
        <h3 style="font-size:13px;color:var(--gold);margin:14px 0 4px;">Vàng nhẫn 9999</h3>
        <table><thead><tr><th>Thương hiệu</th><th class="num">Mua</th><th class="num">Bán</th></tr></thead><tbody id="goldRingsBody"></tbody></table>
      </div>
    </div>

    <div>
      <div class="card">
        <div class="tabs">
          <button class="tab-btn active" id="tabBtnTrends" onclick="switchTab('trends')">🔥 Xu hướng đang nổ ngay lúc này</button>
          <button class="tab-btn" id="tabBtnAi" onclick="switchTab('ai')">🤖 Trend TikTok & Ý tưởng Clip AI</button>
        </div>

        <div id="tabTrends">
          <div class="url-bar">
            <input type="url" id="customUrl" placeholder="Dán bất kỳ link bài báo nào (VnExpress, Tuổi Trẻ, Dân Trí...) để dựng ngay">
            <input type="text" id="customTrend" placeholder="Từ khóa trend (tùy chọn)">
            <button id="btnDraftUrl" class="btn btn-primary" onclick="openDraftFromUrl()">📝 Soạn Nháp &amp; Sửa</button>
            <button class="btn btn-green" onclick="buildCustomUrl()">⚡ Dựng Nhanh</button>
          </div>
          <div id="trendsContainer"></div>
        </div>

        <div id="tabAi" style="display:none;">
          <div style="margin-bottom:14px;">
            <strong style="font-size:13px;color:var(--accent);">Top Hashtag TikTok Creative Center VN:</strong>
            <div id="tiktokTagsBox" style="margin-top:8px;display:flex;flex-wrap:wrap;gap:6px;"></div>
          </div>
          <div style="margin-bottom:14px;" id="tiktokSoundsBox"></div>
          <h3 style="font-size:14px;margin:10px 0;">3 Ý tưởng Clip AI ăn theo trend lúc này</h3>
          <div id="aiIdeasBox"></div>

          <div class="idea-card" style="border-color:rgba(56,189,248,0.4);margin-top:14px;">
            <h3 style="margin:0 0 8px;font-size:14px;color:var(--accent);">🎞️ Hậu kỳ 9:16 Ngay (Viggle / Kling / Dreamina .mp4)</h3>
            <div style="display:flex;flex-direction:column;gap:8px;">
              <input type="file" id="aiFile" accept="video/mp4,video/*">
              <input type="text" id="aiLocalPath" placeholder="Hoặc dán đường dẫn file .mp4 trên máy (tùy chọn)">
              <input type="text" id="aiHook" placeholder="Nhập dòng TopHook 2 dòng nổi bật (vd: KHI BẠN BẮT TREND ĐÚNG NHỊP)">
              <input type="text" id="aiTags" placeholder="Hashtags thêm (vd: #viggleai #aivideo)">
              <button class="btn btn-primary" onclick="finishAiClip()">⚡ Hậu kỳ 9:16 Ngay</button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>

<div id="draftModal" class="modal-backdrop" onclick="if(event.target===this) closeDraftModal()">
  <div class="draft-modal" role="dialog" aria-modal="true" aria-labelledby="draftModalHeading">
    <div class="draft-modal-header">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
        <h2 id="draftModalHeading">📝 Soạn Nháp &amp; Sửa Kịch Bản (2 Cột)</h2>
        <span id="draftImgBadge" class="pill pill-blue">0 ảnh</span>
      </div>
      <button class="btn btn-ghost" style="padding:6px 12px;" onclick="closeDraftModal()">✕ Đóng</button>
    </div>
    <div class="draft-cols">
      <div class="draft-pane">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <span class="draft-pane-title">Cột trái — Bài báo gốc đầy đủ</span>
          <a id="draftSrcLink" href="#" target="_blank" style="font-size:12px;color:var(--accent);">Mở bài gốc ↗</a>
        </div>
        <h3 id="draftSrcTitle" style="margin:0;font-size:15px;color:#fff;">--</h3>
        <div style="font-size:11px;font-weight:700;color:var(--gold);letter-spacing:0.3px;">SAPO BÀI BÁO</div>
        <div id="draftSrcSapo" class="sapo-box">--</div>
        <div style="font-size:11px;font-weight:700;color:var(--muted);letter-spacing:0.3px;">TOÀN BỘ THÂN BÀI (COPY SỐ LIỆU SANG CỘT PHẢI NẾU CẦN)</div>
        <div id="draftSrcBody" class="article-scroll">--</div>
      </div>

      <div class="draft-pane">
        <span class="draft-pane-title">Cột phải — Trình chỉnh sửa kịch bản</span>
        <div class="field-group">
          <div class="field-label-row"><label for="draftEditTitle">Tiêu đề bìa (TopHook &amp; Caption)</label></div>
          <input type="text" id="draftEditTitle" placeholder="Nhập tiêu đề bìa ngắn gọn, đúng trọng tâm">
        </div>
        <div class="field-group">
          <div class="field-label-row">
            <label for="draftEditNarration">Lời đọc kịch bản (TTS — mở đầu &amp; thân bài)</label>
            <span id="draftWordCounter" class="pill pill-blue">0 từ • Ước tính ~0 giây đọc</span>
          </div>
          <textarea id="draftEditNarration" rows="7" oninput="updateDraftWordCounter()" placeholder="Nội dung lời đọc TTS..."></textarea>
        </div>
        <div class="field-group">
          <div class="field-label-row"><label for="draftEditDesc">Mô tả Caption (Sapo + kết quả chính)</label></div>
          <textarea id="draftEditDesc" rows="3" placeholder="Mô tả cho caption_tiktok.txt và caption_fb.txt..."></textarea>
        </div>
        <div class="field-group">
          <div class="field-label-row"><label for="draftEditCta">Câu hỏi tương tác (CTA cuối video &amp; bình luận ghim)</label></div>
          <input type="text" id="draftEditCta" oninput="updateDraftWordCounter()" placeholder="Câu hỏi mở cho người xem bình luận">
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
          <div class="field-group">
            <div class="field-label-row"><label for="draftEditTagsTt">Hashtags TikTok</label></div>
            <input type="text" id="draftEditTagsTt">
          </div>
          <div class="field-group">
            <div class="field-label-row"><label for="draftEditTagsFb">Hashtags Facebook</label></div>
            <input type="text" id="draftEditTagsFb">
          </div>
        </div>
      </div>
    </div>
    <div class="draft-modal-footer">
      <div id="draftStatusMsg" style="font-size:12px;color:var(--muted);">Sẵn sàng chỉnh sửa và xuất 2 nền tảng.</div>
      <div style="display:flex;gap:10px;align-items:center;">
        <button class="btn btn-ghost" onclick="closeDraftModal()">Hủy</button>
        <button id="btnSubmitDraft" class="btn btn-gold" onclick="submitDraftBuild()">🎬 Xuất 2 Video (TikTok + FB)</button>
      </div>
    </div>
  </div>
</div>

<script>
let refreshTimer = null;
let jobPollTimer = null;

function updateClock() {
  const now = new Date();
  document.getElementById('clockNow').textContent = now.toLocaleTimeString('vi-VN') + ' ' + now.toLocaleDateString('vi-VN');
}
setInterval(updateClock, 1000);
updateClock();

function switchTab(name) {
  document.getElementById('tabTrends').style.display = name === 'trends' ? 'block' : 'none';
  document.getElementById('tabAi').style.display = name === 'ai' ? 'block' : 'none';
  document.getElementById('tabBtnTrends').classList.toggle('active', name === 'trends');
  document.getElementById('tabBtnAi').classList.toggle('active', name === 'ai');
}

function esc(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function renderState(data) {
  document.getElementById('lastRefresh').textContent = data.last_refresh_vn || data.now_vn || '--';
  const g = data.gold;
  if (g) {
    document.getElementById('goldSellHero').innerHTML = `${esc(g.sjc_sell_tr)} <span style="font-size:15px;color:#cbd5e1;font-weight:600;">tr/lượng</span>`;
    document.getElementById('goldMeta').textContent = `Mua vào: ${g.sjc_buy_tr} tr • Chênh lệch: ${g.sjc_spread_tr} tr • ${g.delta_text} (${g.timestamp_vn})`;
    const badge = document.getElementById('goldAlertBadge');
    badge.textContent = g.alert_badge || 'ỔN ĐỊNH';
    badge.className = 'pill ' + (g.is_volatile ? 'pill-red' : 'pill-gold');
    document.getElementById('goldBarsBody').innerHTML = (g.bars || []).map(r =>
      `<tr><td>${esc(r.brand)}</td><td class="num">${esc(r.buy_tr)}</td><td class="num" style="color:var(--gold);font-weight:700;">${esc(r.sell_tr)}</td></tr>`
    ).join('') || '<tr><td colspan="3">Đang cập nhật...</td></tr>';
    document.getElementById('goldRingsBody').innerHTML = (g.rings_9999 || []).map(r =>
      `<tr><td>${esc(r.brand)}</td><td class="num">${esc(r.buy_tr)}</td><td class="num" style="color:var(--gold);font-weight:700;">${esc(r.sell_tr)}</td></tr>`
    ).join('') || '<tr><td colspan="3">Đang cập nhật...</td></tr>';
  } else if (data.gold_error) {
    document.getElementById('goldMeta').textContent = 'Lỗi lấy giá vàng: ' + data.gold_error;
  }

  const radar = data.radar || {};
  const gt = radar.google_trends || [];
  const tBox = document.getElementById('trendsContainer');
  if (!gt.length) {
    tBox.innerHTML = `<div style="padding:18px;color:var(--muted);font-size:13px;">Chưa có từ khóa Google Trends VN đạt ngưỡng hiện tại. Bạn có thể chuyển ngưỡng xuống <b>≥ 100</b> ở góc trên hoặc dán trực tiếp link bài báo bất kỳ vào ô phía trên!</div>`;
  } else {
    tBox.innerHTML = gt.map((it, idx) => {
      const isAff = (it.monetization_goal || '').toLowerCase().includes('affiliate');
      const pillCls = isAff ? 'pill-green' : 'pill-blue';
      return `<div class="trend-row">
        <div style="flex:1;min-width:0;">
          <div class="trend-meta">
            <span class="pill pill-red">🔥 ${esc(it.age_label)}</span>
            <span class="pill pill-gold">${esc(it.traffic_label)}</span>
            <span class="pill ${pillCls}">${esc(it.monetization_goal)}</span>
            <span style="color:var(--muted);">${esc(it.news_source)}</span>
          </div>
          <div style="font-weight:700;font-size:14px;margin-bottom:3px;">#${idx+1} [${esc(it.trend_keyword)}] — ${esc(it.title)}</div>
          <div style="font-size:12px;color:var(--muted);">${esc(it.product_hint)} • <a href="${esc(it.url)}" target="_blank" style="color:var(--accent);">Mở bài gốc</a></div>
        </div>
        <div class="trend-actions">
          <button class="btn btn-primary" onclick='openDraftForItem(${JSON.stringify(it)}, this)'>📝 Soạn Nháp &amp; Sửa</button>
          <button class="btn btn-green" onclick='buildTrendItem(${JSON.stringify(it)})'>⚡ Dựng Nhanh</button>
        </div>
      </div>`;
    }).join('');
  }

  const tags = radar.tiktok_hashtags || [];
  document.getElementById('tiktokTagsBox').innerHTML = tags.length
    ? tags.map(t => `<span class="pill pill-blue">${esc(t.hashtag)} (${esc(t.views_label)})</span>`).join('')
    : `<span style="font-size:12px;color:var(--muted);">Trạng thái TikTok CC: ${esc(radar.tiktok_status || 'chưa có dữ liệu')}</span>`;

  const sounds = radar.tiktok_sounds || [];
  document.getElementById('tiktokSoundsBox').innerHTML = sounds.length
    ? `<strong style="font-size:12px;color:var(--gold);">Âm thanh đang lên:</strong> ` + sounds.map(s => `<span class="pill pill-gold">${esc(s.title)}</span>`).join(' ')
    : '';

  const ideas = data.ai_ideas || [];
  document.getElementById('aiIdeasBox').innerHTML = ideas.map((id, i) => `
    <div class="idea-card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <strong>${i+1}. [${esc(id.tool)}] ${esc(id.title)}</strong>
        <button class="btn btn-ghost" style="padding:5px 10px;font-size:12px;" onclick='copyText(${JSON.stringify(id.prompt + "\\n\\n" + (id.hashtags||[]).join(" "))})'>📋 Copy Prompt</button>
      </div>
      <div style="font-size:12px;color:var(--muted);margin-top:4px;">${esc(id.concept)}</div>
      <div class="prompt-box">${esc(id.prompt)}</div>
      <div style="font-size:12px;color:var(--gold);">Hook gợi ý: ${esc(id.hook_suggestion)} • Tags: ${esc((id.hashtags||[]).join(' '))}</div>
    </div>
  `).join('');

  renderJobs(data.jobs || [], data.logs || []);
}

function renderJobs(jobs, logs) {
  const anyRunning = jobs.some(j => j.status === 'running');
  const sumEl = document.getElementById('jobSummary');
  sumEl.textContent = anyRunning ? 'Đang xử lý video...' : 'Sẵn sàng';
  sumEl.className = 'pill ' + (anyRunning ? 'pill-gold' : 'pill-green');

  document.getElementById('jobsList').innerHTML = jobs.slice(0, 5).map(j => {
    const stBadge = j.status === 'done'
      ? '<span class="pill pill-green">XONG</span>'
      : (j.status === 'failed' ? '<span class="pill pill-red">LỖI</span>' : '<span class="pill pill-gold">ĐANG CHẠY</span>');
    const openBtn = j.out_dir
      ? `<button class="btn btn-ghost" style="padding:5px 10px;font-size:11px;" onclick='openFolder(${JSON.stringify(j.out_dir)})'>📂 Mở thư mục</button>`
      : '';
    const errTxt = j.error ? `<div style="color:#fca5a5;margin-top:3px;">${esc(j.error)}</div>` : '';
    const outFiles = [];
    if (j.video_tiktok_path) outFiles.push(`<div>🎵 TikTok: <code>${esc(j.video_tiktok_path)}</code></div>`);
    if (j.video_fb_path) outFiles.push(`<div>📘 Facebook: <code>${esc(j.video_fb_path)}</code></div>`);
    if (!outFiles.length && j.video_path) outFiles.push(`<div>🎬 Output: <code>${esc(j.video_path)}</code></div>`);
    const filesHtml = outFiles.length
      ? `<div style="color:#94a3b8;font-size:11px;margin-top:4px;line-height:1.5;">${outFiles.join('')}</div>`
      : '';
    return `<div class="job-item"><div>${stBadge} <strong>${esc(j.label)}</strong> (${esc(j.created_at)})${filesHtml}${errTxt}</div>${openBtn}</div>`;
  }).join('');

  const logEl = document.getElementById('liveLogs');
  logEl.textContent = (logs || []).slice(-30).join('\\n') || 'Chưa có log.';
  logEl.scrollTop = logEl.scrollHeight;

  if (anyRunning && !jobPollTimer) {
    jobPollTimer = setInterval(pollJobs, 2500);
  } else if (!anyRunning && jobPollTimer) {
    clearInterval(jobPollTimer);
    jobPollTimer = null;
  }
}

async function pollJobs() {
  const r = await fetch('/api/jobs');
  const d = await r.json();
  renderJobs(d.jobs || [], d.logs || []);
}

async function refreshAll(force) {
  const minTraffic = parseInt(document.getElementById('minTraffic').value || '2000', 10);
  const url = force ? '/api/refresh' : ('/api/state?min_traffic=' + minTraffic);
  const opts = force
    ? { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({force: true, min_traffic: minTraffic}) }
    : {};
  const r = await fetch(url, opts);
  const d = await r.json();
  renderState(d);
}

function getAudioRuntimeOptions() {
  const voiceEl = document.getElementById('voicePreset');
  const muteEl = document.getElementById('tiktokDisableMusic');
  return {
    voice_preset: voiceEl ? voiceEl.value : 'edge_hoaimy',
    tiktok_disable_music: muteEl ? Boolean(muteEl.checked) : true,
  };
}

function syncAudioControlsLabel() {
  const voiceEl = document.getElementById('voicePreset');
  const labelEl = document.getElementById('activeVoiceLabel');
  if (voiceEl && labelEl) {
    const opt = voiceEl.options[voiceEl.selectedIndex];
    labelEl.textContent = opt ? opt.textContent : 'Edge HoaiMy';
  }
}

async function buildGoldVideo() {
  const r = await fetch('/api/build-gold', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(getAudioRuntimeOptions())
  });
  if (!r.ok) { alert('Lỗi khởi tạo job giá vàng'); return; }
  await pollJobs();
}

async function fetchAndOpenDraft(payload, btnEl) {
  const prevText = btnEl ? btnEl.textContent : '';
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = '⏳ Đang bóc bài...';
  }
  try {
    const r = await fetch('/api/draft', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    const d = await r.json();
    if (!r.ok) { alert(d.detail || 'Lỗi bóc tách bài báo'); return; }
    openDraftModalWithData(d);
  } catch (err) {
    alert('Không thể tạo bản nháp: ' + err);
  } finally {
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.textContent = prevText;
    }
  }
}

function openDraftFromUrl() {
  const url = document.getElementById('customUrl').value.trim();
  const trend = document.getElementById('customTrend').value.trim();
  if (!url) { alert('Hãy dán link bài báo vào ô trước.'); return; }
  fetchAndOpenDraft({ url, trend_keyword: trend }, document.getElementById('btnDraftUrl'));
}

function openDraftForItem(item, btnEl) {
  fetchAndOpenDraft({
    url: item.url,
    trend_keyword: item.trend_keyword,
    title: item.title,
    monetization_goal: item.monetization_goal,
    product_hint: item.product_hint,
    summary: item.snippet || ''
  }, btnEl);
}

let activeDraftId = '';

function updateDraftWordCounter() {
  const narr = (document.getElementById('draftEditNarration').value || '').trim();
  const cta = (document.getElementById('draftEditCta').value || '').trim();
  const narrWords = narr ? narr.split(/\s+/).length : 0;
  const ctaWords = cta ? (cta.split(/\s+/).length + 11) : 0;
  const totalWords = narrWords + ctaWords;
  const estSec = totalWords > 0 ? Math.max(8, Math.round(totalWords / 3.3)) : 0;
  const badge = document.getElementById('draftWordCounter');
  badge.textContent = `${narrWords} từ (+CTA ~${totalWords} từ) • Ước tính ~${estSec} giây đọc`;
  badge.className = 'pill ' + (totalWords >= 85 && totalWords <= 135 ? 'pill-green' : 'pill-gold');
}

function openDraftModalWithData(d) {
  activeDraftId = d.draft_id || '';
  document.getElementById('draftSrcTitle').textContent = d.title || '';
  document.getElementById('draftSrcSapo').textContent = d.sapo || '(Bài báo không có Sapo riêng)';
  const srcLink = document.getElementById('draftSrcLink');
  srcLink.href = d.source_url || '#';
  srcLink.textContent = d.source_url ? 'Mở bài gốc ↗' : '';
  document.getElementById('draftImgBadge').textContent = `${(d.images || []).length} ảnh gốc`;

  const paras = String(d.full_article_text || '').split('\\n\\n').map(s => s.trim()).filter(Boolean);
  document.getElementById('draftSrcBody').innerHTML = paras.length
    ? paras.map(p => `<p>${esc(p)}</p>`).join('')
    : '<p>Không có nội dung thân bài bổ sung.</p>';

  document.getElementById('draftEditTitle').value = d.title || '';
  document.getElementById('draftEditNarration').value = d.narration_text || '';
  document.getElementById('draftEditDesc').value = d.description_text || '';
  document.getElementById('draftEditCta').value = d.cta_question || '';
  document.getElementById('draftEditTagsTt').value = (d.hashtags_tiktok || []).join(' ');
  document.getElementById('draftEditTagsFb').value = (d.hashtags_fb || []).join(' ');
  document.getElementById('draftStatusMsg').textContent = `Đã bóc đủ ${(paras || []).length} đoạn văn bản • Bạn có thể copy thêm số liệu từ cột trái sang phải.`;
  updateDraftWordCounter();
  document.getElementById('draftModal').classList.add('open');
}

function closeDraftModal() {
  document.getElementById('draftModal').classList.remove('open');
}

async function submitDraftBuild() {
  if (!activeDraftId) { alert('Thiếu mã bản nháp.'); return; }
  const narration = document.getElementById('draftEditNarration').value.trim();
  if (!narration) { alert('Lời đọc kịch bản (TTS) không được để trống.'); return; }
  const btn = document.getElementById('btnSubmitDraft');
  const prev = btn.textContent;
  btn.disabled = true;
  btn.textContent = '⏳ Đang khởi tạo build...';
  try {
    const r = await fetch('/api/build-from-draft', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        draft_id: activeDraftId,
        title: document.getElementById('draftEditTitle').value.trim(),
        narration_text: narration,
        description_text: document.getElementById('draftEditDesc').value.trim(),
        cta_question: document.getElementById('draftEditCta').value.trim(),
        hashtags_tiktok: document.getElementById('draftEditTagsTt').value.trim(),
        hashtags_fb: document.getElementById('draftEditTagsFb').value.trim(),
        ...getAudioRuntimeOptions(),
      })
    });
    const d = await r.json();
    if (!r.ok) { alert(d.detail || 'Lỗi xuất video từ bản nháp'); return; }
    closeDraftModal();
    await pollJobs();
  } finally {
    btn.disabled = false;
    btn.textContent = prev;
  }
}

document.addEventListener('keydown', e => { if (e.key === 'Escape') closeDraftModal(); });

async function buildTrendItem(item) {
  const r = await fetch('/api/build-article', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      url: item.url,
      trend_keyword: item.trend_keyword,
      title: item.title,
      monetization_goal: item.monetization_goal,
      product_hint: item.product_hint,
      summary: item.snippet || '',
      ...getAudioRuntimeOptions(),
    })
  });
  if (!r.ok) { const e = await r.json(); alert(e.detail || 'Lỗi'); return; }
  await pollJobs();
}

async function buildCustomUrl() {
  const url = document.getElementById('customUrl').value.trim();
  const trend = document.getElementById('customTrend').value.trim();
  if (!url) { alert('Hãy dán link bài báo vào ô trước.'); return; }
  const r = await fetch('/api/build-article', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ url, trend_keyword: trend, ...getAudioRuntimeOptions() })
  });
  if (!r.ok) { const e = await r.json(); alert(e.detail || 'Lỗi'); return; }
  await pollJobs();
}

async function finishAiClip() {
  const fd = new FormData();
  const fInput = document.getElementById('aiFile');
  if (fInput.files && fInput.files[0]) fd.append('file', fInput.files[0]);
  fd.append('local_path', document.getElementById('aiLocalPath').value.trim());
  fd.append('hook_text', document.getElementById('aiHook').value.trim());
  fd.append('hashtags', document.getElementById('aiTags').value.trim());
  const r = await fetch('/api/finish-ai-clip', { method: 'POST', body: fd });
  if (!r.ok) { const e = await r.json(); alert(e.detail || 'Lỗi hậu kỳ clip'); return; }
  await pollJobs();
}

async function openFolder(path) {
  await fetch('/api/open-folder', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ path })
  });
}

function copyText(txt) {
  navigator.clipboard.writeText(txt).then(() => alert('Đã copy Prompt & Hashtag!'));
}

function setupAutoRefresh() {
  if (refreshTimer) clearInterval(refreshTimer);
  if (document.getElementById('autoRefresh15').checked) {
    refreshTimer = setInterval(() => refreshAll(true), 15 * 60 * 1000);
  }
}
document.getElementById('autoRefresh15').addEventListener('change', setupAutoRefresh);
setupAutoRefresh();
refreshAll(false);
</script>
</body>
</html>
"""


def main() -> None:
    os.chdir(BASE_DIR)
    logger.info(f"[*] Khởi chạy Realtime Studio tại http://{HOST}:{PORT}")
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()

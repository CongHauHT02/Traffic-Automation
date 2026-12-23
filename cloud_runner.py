"""Cloud runner CLI orchestrating Hot Ranker -> Script/Video Builder -> SQLite history -> Telegram Notifier."""

from __future__ import annotations

import argparse
import copy
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from modules import BASE_DIR, PLATFORM_OUTPUT_FILES, get_logger, load_config, resolve_export_platforms
from modules.collector import (
    DEFAULT_DB_PATH,
    build_item_from_url,
    init_db,
    mark_done,
    mark_failed,
    mark_pending,
)
from modules.hot_ranker import (
    DEFAULT_QUERY_LABEL,
    LATEST_TOP5_PATH,
    SKIPPED_RECENT_PATH,
    append_skipped_recent,
    get_last_rank_state,
    load_latest_pool,
    rank_hot_articles,
    reset_skipped_recent,
    save_latest_pool,
    search_articles_by_keyword,
)
from modules.script_writer import generate_script_package, load_affiliate_catalog
from modules.telegram_notifier import send_alert, send_dual_video_package, send_top5_menu
from modules.video_builder import build_video_package, check_ffmpeg_tools, reset_edge_tts_circuit

logger = get_logger("cloud_runner")


def build_cloud_config(base_cfg: dict | None = None) -> dict[str, Any]:
    """Return a deep-copied config tuned for free cloud execution (edge-tts HoaiMy, TikTok no music)."""
    cfg = copy.deepcopy(base_cfg if base_cfg is not None else load_config())
    cfg.setdefault("tts_provider", {})["preferred"] = "edge"
    cfg.setdefault("voice", {})["huong_b"] = "vi-VN-HoaiMyNeural"
    cfg.setdefault("video", {})["tiktok_disable_music"] = True
    return cfg


def render_item_and_notify(
    item: dict[str, Any],
    cfg: dict[str, Any],
    db_path: Path = DEFAULT_DB_PATH,
    date_str: str | None = None,
) -> dict[str, Any]:
    """Build dual-platform videos for one article, persist SQLite status, and deliver via Telegram."""
    os.chdir(BASE_DIR)
    check_ffmpeg_tools()
    reset_edge_tts_circuit()

    today_str = date_str or datetime.now().strftime("%Y-%m-%d")
    conn = init_db(db_path)
    mark_pending(conn, item)
    try:
        catalog = load_affiliate_catalog()
        script_pkg = generate_script_package(item, cfg, catalog)
        out_dir = build_video_package(item, script_pkg, cfg, date_str=today_str)

        platforms = resolve_export_platforms(cfg)
        missing_or_corrupt: list[str] = []
        for plat in platforms:
            mp4_name, cap_name = PLATFORM_OUTPUT_FILES[plat]
            mp4_path = out_dir / mp4_name
            cap_path = out_dir / cap_name
            if not mp4_path.exists() or mp4_path.stat().st_size < 10_000 or not cap_path.exists():
                missing_or_corrupt.append(f"{mp4_name} / {cap_name}")
        if missing_or_corrupt:
            raise RuntimeError("Thiếu hoặc hỏng file đầu ra: " + ", ".join(missing_or_corrupt))

        mark_done(conn, item["item_id"], out_dir)
        tg_res = send_dual_video_package(out_dir, item, script_pkg, cfg=cfg)
        return {"out_dir": out_dir, "item": item, "script_pkg": script_pkg, "telegram": tg_res}
    except Exception as exc:
        mark_failed(conn, item["item_id"], str(exc))
        try:
            send_alert(f"⚠️ Lỗi dựng video '{item.get('title', '')[:80]}': {exc}", cfg=cfg)
        except Exception:
            pass
        raise
    finally:
        conn.close()


def run_auto_mode(
    cfg: dict | None = None,
    top_n: int = 25,
    db_path: Path = DEFAULT_DB_PATH,
    top5_path: Path = LATEST_TOP5_PATH,
) -> dict[str, Any]:
    cloud_cfg = build_cloud_config(cfg)
    top5 = rank_hot_articles(
        cloud_cfg,
        top_n=top_n,
        db_path=db_path,
        top5_path=top5_path,
        query_label=DEFAULT_QUERY_LABEL,
        built_rank=None,
    )
    state = get_last_rank_state()
    if state.get("session_expired"):
        send_alert(
            "⚠️ Cookie TikTok Creative Center đã hết hạn! Vui lòng chạy tools/save_tiktok_session.py "
            "trên Windows và cập nhật secret TIKTOK_STORAGE_STATE_B64 trên GitHub.",
            cfg=cloud_cfg,
        )

    if not top5:
        send_alert("ℹ️ Chưa tìm thấy bài hot mới đạt chuẩn (>= 1 ảnh, >= 120 ký tự) ở lượt quét này.", cfg=cloud_cfg)
        return {"mode": "auto", "built": False, "top_count": 0}

    top1 = dict(top5[0])
    res = render_item_and_notify(top1, cloud_cfg, db_path=db_path)
    save_latest_pool(
        top5_path,
        top5,
        query_label=DEFAULT_QUERY_LABEL,
        built_rank=1,
        extra=state,
    )
    send_top5_menu(top5, built_rank=1, cfg=cloud_cfg, page=1, query_label=DEFAULT_QUERY_LABEL)
    return {"mode": "auto", "built": True, "top_count": len(top5), "out_dir": str(res["out_dir"])}


def run_rank_mode(
    rank: int,
    cfg: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    top5_path: Path = LATEST_TOP5_PATH,
) -> dict[str, Any]:
    if not top5_path.exists():
        raise FileNotFoundError(f"Chưa có file {top5_path}. Hãy chạy --mode top hoặc --mode auto trước.")
    pool = load_latest_pool(top5_path)
    items = list(pool.get("items") or [])
    if not items:
        raise RuntimeError(f"Kho bài trong {top5_path} đang trống.")

    chosen: dict[str, Any] | None = None
    for idx, it in enumerate(items, start=1):
        if int(it.get("rank") or idx) == rank:
            chosen = dict(it)
            break
    if chosen is None:
        raise IndexError(f"Không tìm thấy bài hạng #{rank} trong kho {len(items)} bài.")

    if not chosen.get("body_excerpt") or not chosen.get("images"):
        refetched = build_item_from_url(
            chosen["url"],
            trend_keyword=str(chosen.get("trend_keyword") or ""),
            title=str(chosen.get("title") or ""),
            summary=str(chosen.get("summary") or ""),
        )
        for keep_key in ("matched_tiktok_hashtag", "viral_score", "rank", "signals"):
            if keep_key in chosen:
                refetched[keep_key] = chosen[keep_key]
        chosen = refetched

    cloud_cfg = build_cloud_config(cfg)
    res = render_item_and_notify(chosen, cloud_cfg, db_path=db_path)
    return {"mode": "rank", "rank": rank, "built": True, "out_dir": str(res["out_dir"])}


def run_url_mode(
    url: str,
    cfg: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    cloud_cfg = build_cloud_config(cfg)
    article_timeout = int(cloud_cfg.get("collector", {}).get("article_timeout", 10))
    item = build_item_from_url(url, timeout=article_timeout)
    res = render_item_and_notify(item, cloud_cfg, db_path=db_path)
    return {"mode": "url", "built": True, "out_dir": str(res["out_dir"])}


def run_top_mode(
    cfg: dict | None = None,
    top_n: int = 25,
    db_path: Path = DEFAULT_DB_PATH,
    top5_path: Path = LATEST_TOP5_PATH,
    skipped_path: Path = SKIPPED_RECENT_PATH,
) -> dict[str, Any]:
    cloud_cfg = build_cloud_config(cfg)
    reset_skipped_recent(skipped_path)
    top5 = rank_hot_articles(
        cloud_cfg,
        top_n=top_n,
        db_path=db_path,
        top5_path=top5_path,
        query_label=DEFAULT_QUERY_LABEL,
        built_rank=None,
    )
    if get_last_rank_state().get("session_expired"):
        send_alert(
            "⚠️ Cookie TikTok Creative Center đã hết hạn! Hãy cập nhật TIKTOK_STORAGE_STATE_B64.",
            cfg=cloud_cfg,
        )
    send_top5_menu(top5, built_rank=None, cfg=cloud_cfg, page=1, query_label=DEFAULT_QUERY_LABEL)
    return {"mode": "top", "top_count": len(top5)}


def run_rescan_mode(
    cfg: dict | None = None,
    top_n: int = 25,
    db_path: Path = DEFAULT_DB_PATH,
    top5_path: Path = LATEST_TOP5_PATH,
    skipped_path: Path = SKIPPED_RECENT_PATH,
) -> dict[str, Any]:
    """Scan a fresh batch excluding URLs seen in the current pool (rolling buffer in data/skipped_recent.json)."""
    cloud_cfg = build_cloud_config(cfg)
    current_pool = load_latest_pool(top5_path)
    current_urls = [str(it.get("url") or "").strip() for it in current_pool.get("items") or [] if it.get("url")]
    skipped_urls = append_skipped_recent(current_urls, path=skipped_path)

    fresh_label = "🔄 MẺ TIN MỚI HÔM NAY"
    fresh_items = rank_hot_articles(
        cloud_cfg,
        top_n=top_n,
        db_path=db_path,
        top5_path=top5_path,
        exclude_urls=set(skipped_urls),
        query_label=fresh_label,
        built_rank=None,
    )
    if get_last_rank_state().get("session_expired"):
        send_alert(
            "⚠️ Cookie TikTok Creative Center đã hết hạn! Hãy cập nhật TIKTOK_STORAGE_STATE_B64.",
            cfg=cloud_cfg,
        )

    if not fresh_items:
        reset_skipped_recent(skipped_path)
        send_alert(
            "ℹ️ Đã lướt hết các bài mới trong 24 giờ gần đây. Đã tự xóa danh sách bỏ qua tạm — hãy bấm /top hoặc Quét mẻ mới lại!",
            cfg=cloud_cfg,
        )
        return {"mode": "rescan", "top_count": 0, "reset_skipped": True}

    send_top5_menu(fresh_items, built_rank=None, cfg=cloud_cfg, page=1, query_label=fresh_label)
    return {"mode": "rescan", "top_count": len(fresh_items), "reset_skipped": False}


def run_search_mode(
    keyword: str,
    cfg: dict | None = None,
    top_n: int = 15,
    db_path: Path = DEFAULT_DB_PATH,
    top5_path: Path = LATEST_TOP5_PATH,
) -> dict[str, Any]:
    clean_kw = " ".join((keyword or "").split()).strip()
    if not clean_kw:
        raise ValueError("Chế độ --mode search yêu cầu --keyword '<từ khóa>'.")
    cloud_cfg = build_cloud_config(cfg)
    items = search_articles_by_keyword(
        cloud_cfg,
        clean_kw,
        top_n=top_n,
        db_path=db_path,
        top5_path=top5_path,
    )
    if not items:
        send_alert(f"Không tìm thấy bài báo đạt chuẩn cho từ khóa: {clean_kw}", cfg=cloud_cfg)
        return {"mode": "search", "keyword": clean_kw, "top_count": 0}

    label = f"🔍 KẾT QUẢ TÌM: {clean_kw}"
    send_top5_menu(items, built_rank=None, cfg=cloud_cfg, page=1, query_label=label)
    return {"mode": "search", "keyword": clean_kw, "top_count": len(items)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto Shorts VN - Cloud Runner")
    parser.add_argument(
        "--mode",
        choices=("auto", "rank", "url", "top", "rescan", "search"),
        default="auto",
        help="Chế độ chạy: auto | rank | url | top | rescan | search",
    )
    parser.add_argument("--rank", type=int, default=0, help="Thứ hạng bài trong data/latest_top5.json (mode=rank)")
    parser.add_argument("--url", type=str, default="", help="Link bài báo cụ thể (mode=url)")
    parser.add_argument("--keyword", type=str, default="", help="Từ khóa tìm kiếm (mode=search)")
    parser.add_argument("--top-n", type=int, default=0, help="Số bài xếp hạng tối đa (mặc định: 25, search: 15)")
    args = parser.parse_args()

    try:
        if args.mode == "auto":
            run_auto_mode(top_n=args.top_n or 25)
        elif args.mode == "rank":
            if args.rank <= 0:
                raise ValueError("Chế độ --mode rank yêu cầu --rank <N> (ví dụ --rank 2).")
            run_rank_mode(rank=args.rank)
        elif args.mode == "url":
            if not args.url.strip().startswith(("http://", "https://")):
                raise ValueError("Chế độ --mode url yêu cầu --url https://...")
            run_url_mode(url=args.url.strip())
        elif args.mode == "top":
            run_top_mode(top_n=args.top_n or 25)
        elif args.mode == "rescan":
            run_rescan_mode(top_n=args.top_n or 25)
        elif args.mode == "search":
            run_search_mode(keyword=args.keyword, top_n=args.top_n or 15)
    except Exception as exc:
        logger.exception(f"[CLOUD-RUNNER ERROR] {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()

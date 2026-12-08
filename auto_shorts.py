"""Module 4: 1-click daily orchestrator connecting collector -> script_writer -> video_builder with SQLite state tracking."""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from modules import BASE_DIR, PLATFORM_OUTPUT_FILES, get_logger, load_config, resolve_export_platforms
from modules.collector import (
    DEFAULT_DB_PATH,
    REVIEW_CSV_PATH,
    SCAN_CACHE_PATH,
    TRENDS_TODAY_CSV_PATH,
    build_item_from_url,
    collect_batch,
    init_db,
    load_selected_review_items,
    load_selected_trends_items,
    mark_done,
    mark_failed,
    mark_pending,
    scan_articles_for_review,
)
from modules.gold_realtime import build_gold_video_package, fetch_realtime_gold_prices
from modules.realtime_radar import get_realtime_snapshot
from modules.script_writer import (
    generate_script_package,
    load_affiliate_catalog,
    resolve_profile,
    resolve_script_mode,
)
from modules.video_builder import OUT_DIR, build_video_package, check_ffmpeg_tools

logger = get_logger("auto_shorts")


def _process_selected_items(
    items: list[dict],
    config: dict,
    db_path: Path,
    date_str: str | None = None,
) -> dict:
    """Shared rendering pipeline: write scripts, generate voice/subs, render videos, and track SQLite status."""
    catalog = load_affiliate_catalog()
    today_str = date_str or datetime.now().strftime("%Y-%m-%d")

    logger.info(f"[*] Đã chọn {len(items)} bài hợp lệ. Bắt đầu dựng batch...")
    conn = init_db(db_path)
    outputs: list[Path] = []
    failed_count = 0
    used_ctas: set[str] = set()

    try:
        for idx, item in enumerate(items, start=1):
            if idx > 1:
                time.sleep(1.5)
            logger.info(
                f"\n[{idx}/{len(items)}] [{item['track']}] ({item['source']}) {item['title']}"
            )
            mark_pending(conn, item)
            try:
                script_pkg = generate_script_package(item, config, catalog, used_ctas=used_ctas)
                aff_info = (
                    script_pkg["matched_product"]["id"]
                    if script_pkg["matched_product"]
                    else "none"
                )
                logger.info(
                    f"  -> Kịch bản ({script_pkg['generator']}): {script_pkg['tts_word_count']} từ | Affiliate={aff_info}"
                )

                out_dir = build_video_package(item, script_pkg, config, date_str=today_str)
                platforms = resolve_export_platforms(config)
                missing_or_corrupt: list[str] = []
                exported_files: list[str] = []
                for plat in platforms:
                    mp4_name, cap_name = PLATFORM_OUTPUT_FILES[plat]
                    mp4_path = out_dir / mp4_name
                    cap_path = out_dir / cap_name
                    if not mp4_path.exists() or mp4_path.stat().st_size < 10_000 or not cap_path.exists():
                        missing_or_corrupt.append(f"{mp4_name} / {cap_name}")
                    else:
                        exported_files.append(mp4_name)
                if missing_or_corrupt:
                    raise RuntimeError(
                        "Thiếu hoặc hỏng file đầu ra: " + ", ".join(missing_or_corrupt)
                    )

                mark_done(conn, item["item_id"], out_dir)
                outputs.append(out_dir)
                logger.info(f"  -> [DONE] {out_dir} ({', '.join(exported_files)})")
            except Exception as exc:
                failed_count += 1
                logger.exception(f"  -> [FAILED] Bài '{item['title']}': {exc}")
                mark_failed(conn, item["item_id"], str(exc))
    finally:
        conn.close()

    day_root = OUT_DIR / today_str
    logger.info("\n==========================================")
    logger.info(
        f"[HOÀN TẤT] Thành công {len(outputs)}/{len(items)} video (Lỗi: {failed_count})."
    )
    logger.info(f"[*] Thư mục thành phẩm hôm nay: {day_root}")
    logger.info("==========================================")

    return {
        "total": len(items),
        "success": len(outputs),
        "failed": failed_count,
        "outputs": outputs,
        "day_dir": day_root,
    }


def run_scan_mode(
    cfg: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    csv_path: Path = REVIEW_CSV_PATH,
    cache_path: Path = SCAN_CACHE_PATH,
) -> dict:
    """Step 1 (--scan): Crawl up to 30 today-only (UTC+7, <=10h) articles and export data/duyet_tin.csv without rendering."""
    os.chdir(BASE_DIR)
    config = cfg or load_config()
    collector_cfg = config.get("collector", {})
    max_age_h = collector_cfg.get("max_age_hours", 10)
    scan_limit = int(collector_cfg.get("scan_limit", 30))
    logger.info("==========================================")
    logger.info("  AUTO SHORTS VN - QUÉT TIN DUYỆT TRƯỚC (--scan)")
    logger.info("==========================================")

    items, out_csv = scan_articles_for_review(
        config=config,
        db_path=db_path,
        csv_path=csv_path,
        cache_path=cache_path,
    )
    cnt_a = sum(1 for it in items if it.get("track") == "huong_a")
    cnt_b = sum(1 for it in items if it.get("track") == "huong_b")
    age_label = f"{int(max_age_h)}h" if isinstance(max_age_h, (int, float)) else "10h"
    logger.info(
        f"[+] Đã xuất {len(items)} bài hôm nay (<= {age_label}, tối đa {scan_limit} bài): "
        f"Hướng A={cnt_a} | Hướng B={cnt_b}"
    )
    logger.info(f"[*] Mở file Excel: {out_csv}")
    logger.info("[*] Đánh dấu 'x' vào cột Chon ở 3-5 bài muốn làm, lưu file rồi chạy: python auto_shorts.py --build")
    return {"scanned": len(items), "csv_path": out_csv}


def run_build_selected(
    cfg: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    csv_path: Path = REVIEW_CSV_PATH,
    cache_path: Path = SCAN_CACHE_PATH,
    date_str: str | None = None,
) -> dict:
    """Step 2 (--build): Build scripts, voice, and videos ONLY for rows marked 'x' in data/duyet_tin.csv."""
    os.chdir(BASE_DIR)
    check_ffmpeg_tools()

    config = cfg or load_config()
    today_str = date_str or datetime.now().strftime("%Y-%m-%d")
    profile_mode = resolve_profile(config)
    script_mode = resolve_script_mode(config)

    logger.info("==========================================")
    logger.info(f"  AUTO SHORTS VN - DỰNG BÀI ĐÃ DUYỆT (--build | profile={profile_mode} | script={script_mode})")
    logger.info("==========================================")

    items = load_selected_review_items(csv_path=csv_path, cache_path=cache_path, config=config)
    if not items:
        logger.warning(
            f"[!] Chưa thấy dòng nào đánh dấu 'x' ở cột Chon trong {csv_path}. Không có video nào được dựng."
        )
        return {"total": 0, "success": 0, "failed": 0, "outputs": []}

    return _process_selected_items(items, config=config, db_path=db_path, date_str=today_str)


def _collect_platform_export_result(
    item: dict,
    out_dir: Path,
    config: dict,
    base_res: dict | None = None,
) -> dict:
    platforms = resolve_export_platforms(config)
    primary_mp4_name, primary_cap_name = PLATFORM_OUTPUT_FILES[platforms[0]]
    tiktok_mp4 = out_dir / PLATFORM_OUTPUT_FILES["tiktok"][0]
    tiktok_cap = out_dir / PLATFORM_OUTPUT_FILES["tiktok"][1]
    fb_mp4 = out_dir / PLATFORM_OUTPUT_FILES["facebook"][0]
    fb_cap = out_dir / PLATFORM_OUTPUT_FILES["facebook"][1]
    base = dict(base_res or {"total": 1, "success": 1, "failed": 0, "outputs": [out_dir]})
    return {
        **base,
        "item": item,
        "out_dir": out_dir,
        "platforms": platforms,
        "video_path": out_dir / primary_mp4_name,
        "caption_path": out_dir / primary_cap_name,
        "video_tiktok_path": tiktok_mp4 if "tiktok" in platforms and tiktok_mp4.exists() else None,
        "caption_tiktok_path": tiktok_cap if "tiktok" in platforms and tiktok_cap.exists() else None,
        "video_fb_path": fb_mp4 if "facebook" in platforms and fb_mp4.exists() else None,
        "caption_fb_path": fb_cap if "facebook" in platforms and fb_cap.exists() else None,
    }


def build_article_from_draft_package(
    item: dict,
    script_pkg: dict,
    cfg: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    date_str: str | None = None,
) -> dict:
    """Build dual-platform videos from a pre-edited Draft script_pkg, verify files, update DB, and return paths."""
    os.chdir(BASE_DIR)
    check_ffmpeg_tools()
    config = cfg or load_config()
    today_str = date_str or datetime.now().strftime("%Y-%m-%d")
    conn = init_db(db_path)
    mark_pending(conn, item)
    try:
        out_dir = build_video_package(item, script_pkg, config, date_str=today_str)
        platforms = resolve_export_platforms(config)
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
        return _collect_platform_export_result(item, out_dir, config)
    except Exception as exc:
        mark_failed(conn, item["item_id"], str(exc))
        raise
    finally:
        conn.close()


def build_article_from_url(
    url: str,
    trend_keyword: str = "",
    title: str = "",
    monetization_goal: str = "",
    product_hint: str = "",
    summary: str = "",
    cfg: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    date_str: str | None = None,
) -> dict:
    """Build 1 video immediately from any article URL + optional trend keyword."""
    os.chdir(BASE_DIR)
    check_ffmpeg_tools()

    config = cfg or load_config()
    article_timeout = int(config.get("collector", {}).get("article_timeout", 10))
    today_str = date_str or datetime.now().strftime("%Y-%m-%d")

    item = build_item_from_url(
        url=url,
        trend_keyword=trend_keyword,
        title=title,
        monetization_goal=monetization_goal,
        product_hint=product_hint,
        summary=summary,
        timeout=article_timeout,
    )
    res = _process_selected_items([item], config=config, db_path=db_path, date_str=today_str)
    if res["success"] == 0 or not res["outputs"]:
        raise RuntimeError(f"Không dựng được video cho URL '{url}'. Xem logs/run.log để biết chi tiết.")
    return _collect_platform_export_result(item, res["outputs"][0], config, base_res=res)


def run_radar_now_mode(min_traffic: int = 2000, include_tiktok: bool = True) -> dict:
    """Print realtime Gold price + Top 8 breaking Google Trends VN / TikTok hashtags to terminal."""
    os.chdir(BASE_DIR)
    gold = fetch_realtime_gold_prices()
    radar = get_realtime_snapshot(force=True, min_traffic=min_traffic, include_tiktok=include_tiktok)

    logger.info("==========================================")
    logger.info("  AUTO SHORTS VN - RADAR REALTIME NGAY LÚC NÀY")
    logger.info("==========================================")
    logger.info(
        f"[VÀNG SJC {gold['hh_mm']} {gold['dd_mm_yyyy']}] Mua: {gold['sjc_buy_tr']} tr | "
        f"Bán: {gold['sjc_sell_tr']} tr | {gold['delta_text']} | Cờ: {gold['alert_badge']}"
    )
    for ring in gold.get("rings_9999", [])[:3]:
        logger.info(f"  - Nhẫn {ring['brand']}: Mua {ring['buy_tr']} tr | Bán {ring['sell_tr']} tr")

    trends = radar.get("google_trends", [])
    logger.info(f"\n[TOP XU HƯỚNG ĐANG NỔ (min_traffic={min_traffic}, <=12h)]: {len(trends)} tin")
    if not trends:
        logger.info(
            "  (Chưa có từ khóa Google Trends >= ngưỡng ở phút này — có thể thử --min-traffic 100 hoặc xem trên Dashboard)"
        )
    for idx, t in enumerate(trends[:8], start=1):
        logger.info(
            f"  #{idx} [{t['age_label']}] {t['trend_keyword']} | {t['traffic_label']} | "
            f"{t['monetization_goal']} | {t['title'][:65]}"
        )

    tt_tags = radar.get("tiktok_hashtags", [])
    if tt_tags:
        logger.info(f"\n[TIKTOK CC TOP HASHTAG]: " + ", ".join(x["hashtag"] for x in tt_tags[:8]))
    return {"gold": gold, "radar": radar}


def run_gold_now_mode(cfg: dict | None = None) -> dict:
    """Render 1 Realtime Gold infographic video immediately into output/YYYY-MM-DD/HHMM_gia_vang/."""
    os.chdir(BASE_DIR)
    res = build_gold_video_package(cfg=cfg)
    logger.info("==========================================")
    if res.get("video_tiktok_path"):
        logger.info(f"[DONE GOLD TIKTOK]   {res['video_tiktok_path']}")
        logger.info(f"[CAPTION TIKTOK]     {res['caption_tiktok_path']}")
    if res.get("video_fb_path"):
        logger.info(f"[DONE GOLD FACEBOOK] {res['video_fb_path']}")
        logger.info(f"[CAPTION FACEBOOK]   {res['caption_fb_path']}")
    if not res.get("video_tiktok_path") and not res.get("video_fb_path"):
        logger.info(f"[DONE GOLD REALTIME] {res['video_path']}")
        logger.info(f"[CAPTION]            {res['caption_path']}")
    logger.info("==========================================")
    return res


def run_daily_batch(
    cfg: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    date_str: str | None = None,
) -> dict:
    """Run one complete 1-click batch and return summary counts and generated folder paths."""
    os.chdir(BASE_DIR)
    check_ffmpeg_tools()

    config = cfg or load_config()
    today_str = date_str or datetime.now().strftime("%Y-%m-%d")
    profile_mode = resolve_profile(config)
    script_mode = resolve_script_mode(config)

    logger.info("==========================================")
    logger.info(f"  AUTO SHORTS VN - BATCH {today_str} (profile={profile_mode} | script={script_mode})")
    logger.info("==========================================")

    items = collect_batch(config, db_path=db_path)
    if not items:
        logger.warning("[!] Không có bài viết mới hợp lệ để dựng video.")
        return {"total": 0, "success": 0, "failed": 0, "outputs": []}

    return _process_selected_items(items, config=config, db_path=db_path, date_str=today_str)


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto Shorts VN - Realtime 1-Click & CLI")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--radar-now",
        action="store_true",
        help="Quét và in Giá vàng + Top 8 xu hướng realtime ngay lúc này ra terminal",
    )
    group.add_argument(
        "--gold-now",
        action="store_true",
        help="Tạo ngay 1 video Giá vàng Realtime lúc này vào output/YYYY-MM-DD/HHMM_gia_vang/",
    )
    group.add_argument(
        "--url",
        type=str,
        default="",
        help="Dựng ngay 1 video từ link bài báo bất kỳ",
    )
    group.add_argument(
        "--scan",
        action="store_true",
        help="(Dự phòng) Quét RSS hôm nay (UTC+7, <= 10h) ra data/duyet_tin.csv",
    )
    group.add_argument(
        "--build",
        action="store_true",
        help="(Dự phòng) Dựng các bài đã chọn trong data/duyet_tin.csv",
    )
    group.add_argument(
        "--from-trends",
        action="store_true",
        help="(Tùy chọn) Dựng từ data/trends_today.csv nếu có",
    )
    parser.add_argument("--trend", type=str, default="", help="Từ khóa xu hướng đi kèm --url")
    parser.add_argument("--goal", type=str, default="", help="Mục tiêu đi kèm --url (vd: 'Gắn link Affiliate')")
    parser.add_argument("--min-traffic", type=int, default=2000, help="Ngưỡng tìm kiếm Google Trends cho --radar-now (mặc định: 2000)")
    args = parser.parse_args()

    try:
        if args.radar_now:
            run_radar_now_mode(min_traffic=args.min_traffic)
            return
        if args.gold_now:
            run_gold_now_mode()
            return
        if args.url:
            build_article_from_url(url=args.url, trend_keyword=args.trend, monetization_goal=args.goal)
            return
        if args.scan:
            run_scan_mode()
            return
        if args.from_trends:
            res = run_from_trends_mode()
        elif args.build:
            res = run_build_selected()
        else:
            res = run_daily_batch()
        if res["total"] > 0 and res["success"] == 0:
            sys.exit(1)
    except Exception as exc:
        logger.exception(f"[LỖI HỆ THỐNG] {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()

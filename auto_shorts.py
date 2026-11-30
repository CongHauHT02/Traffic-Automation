"""Module 4: 1-click daily orchestrator connecting collector -> script_writer -> video_builder with SQLite state tracking."""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime
from pathlib import Path

from modules import BASE_DIR, get_logger, load_config
from modules.collector import (
    DEFAULT_DB_PATH,
    collect_batch,
    init_db,
    mark_done,
    mark_failed,
    mark_pending,
)
from modules.script_writer import (
    generate_script_package,
    load_affiliate_catalog,
    resolve_profile,
)
from modules.video_builder import OUT_DIR, build_video_package, check_ffmpeg_tools

logger = get_logger("auto_shorts")


def run_daily_batch(
    cfg: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    date_str: str | None = None,
) -> dict:
    """Run one complete batch and return summary counts and generated folder paths."""
    os.chdir(BASE_DIR)
    check_ffmpeg_tools()

    config = cfg or load_config()
    catalog = load_affiliate_catalog()
    today_str = date_str or datetime.now().strftime("%Y-%m-%d")
    profile_mode = resolve_profile(config)

    logger.info("==========================================")
    logger.info(f"  AUTO SHORTS VN - BATCH {today_str} (AI={profile_mode})")
    logger.info("==========================================")

    items = collect_batch(config, db_path=db_path)
    if not items:
        logger.warning("[!] Không có bài viết mới hợp lệ để dựng video.")
        return {"total": 0, "success": 0, "failed": 0, "outputs": []}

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
                mp4_path = out_dir / "video.mp4"
                cap_path = out_dir / "caption.txt"
                if not mp4_path.exists() or mp4_path.stat().st_size < 10_000 or not cap_path.exists():
                    raise RuntimeError("Thiếu hoặc hỏng file đầu ra video.mp4 / caption.txt")

                mark_done(conn, item["item_id"], out_dir)
                outputs.append(out_dir)
                logger.info(f"  -> [DONE] {out_dir}")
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


def main() -> None:
    try:
        res = run_daily_batch()
        if res["total"] > 0 and res["success"] == 0:
            sys.exit(1)
    except Exception as exc:
        logger.exception(f"[LỖI HỆ THỐNG] {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()

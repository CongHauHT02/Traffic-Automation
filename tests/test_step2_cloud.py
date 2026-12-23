"""Unit tests for Step 2: Hot Ranker, TikTok CC Auth, Telegram Notifier, Cloud Runner, and Hashtag injection."""

from __future__ import annotations

import base64
import gzip
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import cloud_runner
from modules import BASE_DIR, hot_ranker, load_config, realtime_radar, script_writer, telegram_notifier
from modules.collector import VN_TZ, init_db, make_item_id, mark_done, mark_pending
from tools import save_tiktok_session


class TestStep2Cloud(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config()

    def test_save_tiktok_session_b64_and_gitignore(self) -> None:
        gitignore_txt = (BASE_DIR / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("config/tiktok_state.json", gitignore_txt)
        self.assertIn("temp/tiktok_state_b64.txt", gitignore_txt)

        sample_state = {
            "cookies": [
                {"name": "sessionid", "value": "abc", "domain": ".tiktok.com"},
                {"name": "tt_byte", "value": "ok", "domain": ".byteoversea.com"},
                {"name": "tt_v", "value": "ok", "domain": ".tiktokv.com"},
                {"name": "ga", "value": "drop", "domain": ".google.com"},
            ],
            "origins": [
                {
                    "origin": "https://ads.tiktok.com",
                    "localStorage": [
                        {"name": "small", "value": "keep_me"},
                        {"name": "huge_log", "value": "x" * 5000},
                    ],
                },
                {
                    "origin": "https://other.example.com",
                    "localStorage": [{"name": "a", "value": "b"}],
                },
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "tiktok_state.json"
            bp = Path(td) / "tiktok_state_b64.txt"
            sp.write_text(json.dumps(sample_state), encoding="utf-8")
            b64_str = save_tiktok_session.encode_state_to_b64(sp, bp)
            self.assertNotIn("\n", b64_str)
            self.assertNotIn("\r", b64_str)
            self.assertEqual(bp.read_text(encoding="ascii"), b64_str)
            raw_decoded = base64.b64decode(b64_str)
            self.assertTrue(raw_decoded.startswith(b"\x1f\x8b"))
            decoded = json.loads(gzip.decompress(raw_decoded).decode("utf-8"))
            self.assertEqual([c["name"] for c in decoded["cookies"]], ["sessionid", "tt_byte", "tt_v"])
            self.assertEqual(len(decoded["origins"]), 1)
            self.assertEqual(decoded["origins"][0]["origin"], "https://ads.tiktok.com")
            self.assertEqual([kv["name"] for kv in decoded["origins"][0]["localStorage"]], ["small"])

    def test_realtime_radar_auth_url_priority_and_session_expired(self) -> None:
        self.assertEqual(
            realtime_radar.TIKTOK_CC_HASHTAG_URL,
            "https://ads.tiktok.com/creative/creativeCenter/trends/hashtag?locale=vi&deviceType=pc&region=VN&period=7",
        )

        valid_state_json = json.dumps({"cookies": [{"name": "sid", "value": "123"}], "origins": []})
        b64_val = base64.b64encode(valid_state_json.encode("utf-8")).decode("ascii")

        with tempfile.TemporaryDirectory() as td:
            local_path = Path(td) / "tiktok_state.json"
            local_path.write_text(valid_state_json, encoding="utf-8")
            missing_path = Path(td) / "missing.json"

            # Priority 1a: env TIKTOK_STORAGE_STATE_B64 (plain uncompressed Base64)
            with patch.dict(os.environ, {"TIKTOK_STORAGE_STATE_B64": b64_val}, clear=False):
                resolved, tmp_p = realtime_radar._resolve_tiktok_storage_state(local_path)
                self.assertIsNotNone(resolved)
                self.assertIsNotNone(tmp_p)
                self.assertNotEqual(resolved, local_path)
                self.assertEqual(json.loads(tmp_p.read_text(encoding="utf-8")), json.loads(valid_state_json))
                tmp_p.unlink(missing_ok=True)

            # Priority 1b: env TIKTOK_STORAGE_STATE_B64 (gzip-compressed Base64)
            gz_b64_val = base64.b64encode(gzip.compress(valid_state_json.encode("utf-8"), compresslevel=9)).decode("ascii")
            with patch.dict(os.environ, {"TIKTOK_STORAGE_STATE_B64": gz_b64_val}, clear=False):
                resolved, tmp_p = realtime_radar._resolve_tiktok_storage_state(local_path)
                self.assertIsNotNone(resolved)
                self.assertIsNotNone(tmp_p)
                self.assertEqual(json.loads(tmp_p.read_text(encoding="utf-8")), json.loads(valid_state_json))
                tmp_p.unlink(missing_ok=True)

            # Priority 2: local file
            with patch.dict(os.environ, {"TIKTOK_STORAGE_STATE_B64": ""}, clear=False):
                resolved, tmp_p = realtime_radar._resolve_tiktok_storage_state(local_path)
                self.assertEqual(resolved, local_path)
                self.assertIsNone(tmp_p)

            # Priority 3: anonymous
            with patch.dict(os.environ, {"TIKTOK_STORAGE_STATE_B64": ""}, clear=False):
                resolved, tmp_p = realtime_radar._resolve_tiktok_storage_state(missing_path)
                self.assertIsNone(resolved)
                self.assertIsNone(tmp_p)

        # Verify session_expired=True when auth loaded and DOM shows login button OR <= 3 hashtags
        def _run_fake_pw(dom_tags: list[str], has_login_btn: bool) -> dict:
            fake_page = MagicMock()
            fake_page.evaluate.side_effect = [dom_tags, has_login_btn]
            fake_ctx = MagicMock()
            fake_ctx.new_page.return_value = fake_page
            fake_browser = MagicMock()
            fake_browser.new_context.return_value = fake_ctx
            fake_pw = MagicMock()
            fake_pw.chromium.launch.return_value = fake_browser
            fake_cm = MagicMock()
            fake_cm.__enter__.return_value = fake_pw
            fake_cm.__exit__.return_value = False

            import sys
            fake_mod = MagicMock()
            fake_mod.sync_playwright = MagicMock(return_value=fake_cm)
            with (
                patch.dict(sys.modules, {"playwright": MagicMock(), "playwright.sync_api": fake_mod}),
                patch.dict(os.environ, {"TIKTOK_STORAGE_STATE_B64": b64_val}, clear=False),
            ):
                res = realtime_radar.fetch_tiktok_realtime(top_n=10, blacklist_patterns=[])
                # Verify storage_state was forwarded to browser.new_context
                self.assertIn("storage_state", fake_browser.new_context.call_args.kwargs)
                return res

        exp_res = _run_fake_pw(["#tag1", "#tag2"], False)
        self.assertTrue(exp_res["session_expired"])

        exp_login_res = _run_fake_pw(["#tag1", "#tag2", "#tag3", "#tag4", "#tag5"], True)
        self.assertTrue(exp_login_res["session_expired"])

        import inspect
        self.assertEqual(inspect.signature(realtime_radar.fetch_tiktok_realtime).parameters["timeout_ms"].default, 45_000)

        ok_res = _run_fake_pw(["#tag1", "#tag2", "#tag3", "#tag4", "#tag5"], False)
        self.assertFalse(ok_res["session_expired"])
        self.assertEqual(ok_res["status"], "ok")

    def test_hot_ranker_windows_filtering_intersection_and_quality_gate(self) -> None:
        morning_sched = hot_ranker._resolve_window_schedule(
            self.cfg, max_age_hours=4.0, now_vn=datetime(2026, 12, 23, 7, 15, tzinfo=VN_TZ)
        )
        self.assertEqual(morning_sched[0], 9.0)

        day_sched = hot_ranker._resolve_window_schedule(
            self.cfg, max_age_hours=4.0, now_vn=datetime(2026, 12, 23, 14, 0, tzinfo=VN_TZ)
        )
        self.assertEqual(day_sched, [4.0, 6.0, 10.0])

        now_utc = datetime.now(timezone.utc)
        pub_recent = format_datetime(now_utc - timedelta(hours=1))
        mv_xml = f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
        <item>
          <title>Giá vàng SJC tăng mạnh sáng nay tại Hà Nội</title>
          <link>https://vnexpress.net/gia-vang-sjc-tang-manh.html</link>
          <description>Giá vàng miếng SJC tăng mạnh hơn 1 triệu đồng mỗi lượng sáng nay.</description>
          <pubDate>{pub_recent}</pubDate>
        </item>
        <item>
          <title>Trực tiếp bóng đá Premier League tỷ số mới nhất</title>
          <link>https://vnexpress.net/truc-tiep-bong-da.html</link>
          <description>Nhận định bóng đá và tỷ số trận đấu khuya nay.</description>
          <pubDate>{pub_recent}</pubDate>
        </item>
        <item>
          <title>Bài đã dựng trước đó không được lặp lại</title>
          <link>https://vnexpress.net/bai-da-dung.html</link>
          <description>Nội dung tiếng Việt bài đã dựng rồi trong history.db.</description>
          <pubDate>{pub_recent}</pubDate>
        </item>
        </channel></rss>""".encode("utf-8")

        gnews_xml = f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
        <item>
          <title>Bão số 5 tiến gần đất liền gây mưa lớn miền Trung</title>
          <link>https://tuoitre.vn/bao-so-5-tien-gan.htm</link>
          <description>Tin thời tiết nóng về bão số 5 và hướng di chuyển mới nhất.</description>
          <source url="https://tuoitre.vn">Tuổi Trẻ</source>
          <pubDate>{pub_recent}</pubDate>
        </item>
        </channel></rss>""".encode("utf-8")

        def _fake_requests_get(url: str, headers=None, timeout=15, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            if "news.google.com/rss/search" in url:
                resp.content = gnews_xml
            else:
                resp.content = mv_xml
            return resp

        fake_gt = [
            {
                "source": "google_trends_vn",
                "trend_keyword": "giá vàng sjc",
                "title": "Giá vàng SJC tăng mạnh sáng nay tại Hà Nội",
                "snippet": "Người dân xếp hàng mua vàng miếng sáng nay.",
                "url": "https://vnexpress.net/gia-vang-sjc-tang-manh.html",
                "age_minutes": 45.0,
                "age_label": "45 phút trước",
                "published_vn": "13:15 23/12",
                "published_ts": now_utc.timestamp() - 2700,
                "hot_score": 15000.0,
            },
            {
                "source": "google_trends_vn",
                "trend_keyword": "bài ít ảnh",
                "title": "Chính sách thuế mới năm nay cho người lao động",
                "snippet": "Thông tin thuế thu nhập cá nhân mới đang thu hút chú ý.",
                "url": "https://dantri.com.vn/chinh-sach-thue-it-anh.htm",
                "age_minutes": 60.0,
                "age_label": "1 giờ trước",
                "published_vn": "13:00 23/12",
                "published_ts": now_utc.timestamp() - 3600,
                "hot_score": 9000.0,
            },
        ]
        fake_tt = {
            "hashtags": [
                {"hashtag": "#GiaVangSJC", "is_rising": True, "video_views": 500000},
                {"hashtag": "#BaoSo5", "is_rising": True, "video_views": 400000},
            ],
            "sounds": [],
            "status": "ok",
            "session_expired": False,
        }

        def _fake_build_item(url: str, trend_keyword: str = "", title: str = "", summary: str = "", timeout: int = 10):
            return {
                "item_id": make_item_id("url", url, title),
                "track": "huong_b",
                "source": "vnexpress.net" if "vnexpress" in url else "tuoitre.vn",
                "title": title,
                "summary": summary,
                "body_excerpt": "Nội dung bài báo tiếng Việt rất đầy đủ và chi tiết hơn một trăm hai mươi ký tự để vượt qua chốt chặn chất lượng bài viết của hệ thống.",
                "url": url,
                "images": ["https://cdn.example.com/1.jpg", "https://cdn.example.com/2.jpg", "https://cdn.example.com/3.jpg"],
                "image_meta": [],
            }

        def _fake_prepare_imgs(urls, job_temp_dir, **kwargs):
            # Reject dantri low-image article with only 2 valid photos
            if "chinh-sach-thue" in str(kwargs.get("script_text", "")) or len(urls) < 3:
                return [(Path("a.jpg"), 900, 600), (Path("b.jpg"), 900, 600)]
            return [(Path("a.jpg"), 900, 600), (Path("b.jpg"), 900, 600), (Path("c.jpg"), 900, 600)]

        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "history.db"
            top5_p = Path(td) / "latest_top5.json"
            conn = init_db(db_p)
            done_item = {
                "item_id": make_item_id("url", "https://vnexpress.net/bai-da-dung.html", "Bài đã dựng trước đó không được lặp lại"),
                "track": "huong_b",
                "source": "vnexpress.net",
                "title": "Bài đã dựng trước đó không được lặp lại",
                "url": "https://vnexpress.net/bai-da-dung.html",
            }
            mark_pending(conn, done_item)
            mark_done(conn, done_item["item_id"], "out")
            conn.close()

            def _fake_build_item_check(url: str, trend_keyword: str = "", title: str = "", summary: str = "", timeout: int = 10):
                item = _fake_build_item(url, trend_keyword=trend_keyword, title=title, summary=summary, timeout=timeout)
                if "it-anh" in url:
                    item["images"] = ["https://cdn.example.com/1.jpg", "https://cdn.example.com/2.jpg"]
                return item

            with (
                patch.object(hot_ranker, "fetch_tiktok_realtime", return_value=fake_tt),
                patch.object(hot_ranker, "fetch_google_trends_realtime", return_value=fake_gt),
                patch.object(hot_ranker.requests, "get", side_effect=_fake_requests_get),
                patch.object(hot_ranker, "build_item_from_url", side_effect=_fake_build_item_check),
                patch.object(hot_ranker, "prepare_valid_images", side_effect=_fake_prepare_imgs),
            ):
                top = hot_ranker.rank_hot_articles(
                    self.cfg,
                    max_age_hours=4.0,
                    top_n=5,
                    db_path=db_p,
                    top5_path=top5_p,
                    now_vn=datetime(2026, 12, 23, 14, 0, tzinfo=VN_TZ),
                )

            self.assertTrue(top5_p.exists())
            saved = json.loads(top5_p.read_text(encoding="utf-8"))
            # With min_valid_images=1, 2-image article is KEPT (not dropped) with +8 bonus while 3-image gets +15
            self.assertEqual(len(saved["items"]), 3)
            # Top 1 must be the gold article matching all 3 signals (GT + most_viewed + TikTok) + 3-image bonus
            self.assertEqual(top[0]["rank"], 1)
            self.assertIn("giá vàng", top[0]["title"].lower())
            self.assertEqual(top[0]["matched_tiktok_hashtag"], "#GiaVangSJC")
            self.assertEqual(top[0]["image_bonus"], 15.0)
            # 2-image article receives +8 bonus and Google News bridge article receives +15 bonus
            by_tag = {x["matched_tiktok_hashtag"]: x for x in top}
            self.assertIn("#BaoSo5", by_tag)
            self.assertEqual(by_tag["#BaoSo5"]["image_bonus"], 15.0)
            two_img_art = [x for x in top if x["valid_image_count"] == 2][0]
            self.assertEqual(two_img_art["image_bonus"], 8.0)
            # Excluded football & done articles must not appear
            all_titles = " ".join(x["title"].lower() for x in top)
            self.assertNotIn("bóng đá", all_titles)
            self.assertNotIn("đã dựng", all_titles)

    def test_hot_ranker_gnews_429_stop_and_cache(self) -> None:
        gnews_urls_called: list[str] = []

        def _fake_get_429(url: str, headers=None, timeout=15, **kwargs):
            resp = MagicMock()
            if "news.google.com/rss/search" in url:
                gnews_urls_called.append(url)
                self.assertIn("Mozilla/5.0", (headers or {}).get("User-Agent", ""))
                resp.status_code = 429
                resp.content = b""
                return resp
            resp.status_code = 200
            resp.content = b"<rss><channel></channel></rss>"
            resp.raise_for_status.return_value = None
            return resp

        fake_tt = {
            "hashtags": [
                {"hashtag": "#ChuDeMot", "is_rising": True, "video_views": 300000},
                {"hashtag": "#ChuDeHai", "is_rising": True, "video_views": 200000},
                {"hashtag": "#ChuDeBa", "is_rising": True, "video_views": 100000},
            ],
            "sounds": [],
            "status": "ok",
            "session_expired": False,
        }

        with tempfile.TemporaryDirectory() as td:
            with (
                patch.object(hot_ranker, "fetch_tiktok_realtime", return_value=fake_tt),
                patch.object(hot_ranker, "fetch_google_trends_realtime", return_value=[]),
                patch.object(hot_ranker.requests, "get", side_effect=_fake_get_429),
                patch.object(hot_ranker.time, "sleep") as m_sleep,
            ):
                res = hot_ranker.rank_hot_articles(
                    self.cfg,
                    max_age_hours=4.0,
                    top_n=5,
                    db_path=Path(td) / "history.db",
                    top5_path=Path(td) / "top5.json",
                    now_vn=datetime(2026, 12, 23, 14, 0, tzinfo=VN_TZ),
                )
        self.assertEqual(res, [])
        # First 429 must immediately stop further hashtags AND prevent retries across 4h -> 6h -> 10h
        self.assertEqual(len(gnews_urls_called), 1)
        m_sleep.assert_not_called()

    def test_script_writer_injects_matched_tiktok_hashtag(self) -> None:
        item = {
            "item_id": "tttag01",
            "track": "huong_b",
            "source": "vnexpress.net",
            "title": "Giá vàng miếng sáng nay tăng bất ngờ",
            "summary": "Thị trường vàng trong nước ghi nhận nhịp tăng mới sáng nay.",
            "body_excerpt": "Sáng nay giá vàng miếng SJC tăng mạnh tại Hà Nội và TP HCM, nhiều người dân quan tâm diễn biến thị trường.",
            "url": "https://vnexpress.net/gia-vang-demo.html",
            "matched_tiktok_hashtag": "#GiaVangHomNay",
        }
        pkg = script_writer.generate_script_package(item, cfg=self.cfg, catalog={}, persist_cta=False)
        self.assertIn("#GiaVangHomNay", pkg["platforms"]["tiktok"]["hashtags"])
        self.assertIn("#GiaVangHomNay", pkg["platforms"]["tiktok"]["caption_txt"])

    def test_telegram_notifier_compress_dual_package_and_menu(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            small_mp4 = Path(td) / "small.mp4"
            small_mp4.write_bytes(b"0" * 1024)
            out_p, is_tmp = telegram_notifier._ensure_under_48mb(small_mp4)
            self.assertEqual(out_p, small_mp4)
            self.assertFalse(is_tmp)

            # Simulate >48MB file without allocating 48MB on disk by patching stat
            big_mp4 = Path(td) / "big.mp4"
            big_mp4.write_bytes(b"0" * 2048)

            def _fake_ffmpeg(cmd, cwd=None, capture_output=True, text=True, encoding="utf-8", errors="replace"):
                self.assertIn("-crf", cmd)
                self.assertIn("27", cmd)
                self.assertIn("veryfast", cmd)
                self.assertIn("copy", cmd)
                Path(cmd[-1]).write_bytes(b"compressed" * 2000)

                class _Proc:
                    returncode = 0
                    stderr = ""

                return _Proc()

            fake_stat = MagicMock()
            fake_stat.st_size = 50 * 1024 * 1024
            orig_stat = Path.stat

            def _stat_side_effect(self_path):
                if self_path == big_mp4:
                    return fake_stat
                return orig_stat(self_path)

            with (
                patch.object(Path, "stat", _stat_side_effect),
                patch.object(telegram_notifier.subprocess, "run", side_effect=_fake_ffmpeg),
            ):
                comp_p, comp_tmp = telegram_notifier._ensure_under_48mb(big_mp4)
                self.assertTrue(comp_tmp)
                comp_p.unlink(missing_ok=True)

            # Test send_dual_video_package HTML <pre> + CTA separation + escaping
            out_dir = Path(td) / "pkg"
            out_dir.mkdir()
            (out_dir / "video_tiktok.mp4").write_bytes(b"tt" * 6000)
            (out_dir / "video_fb.mp4").write_bytes(b"fb" * 6000)

            calls: list[tuple[str, dict]] = []

            def _fake_post(method, token, data, files=None, timeout=120):
                calls.append((method, dict(data)))
                return {"ok": True}

            item = {"title": "Tin A & B <Hot>", "source": "vnexpress.net", "viral_score": 88.5}
            spkg = {
                "title": "Tin A & B <Hot>",
                "description": "Mô tả có dấu & và <tag>.",
                "platforms": {
                    "tiktok": {"cta": "Bình luận ghim TT?", "hashtags": ["#GiaVang", "#TinNong"]},
                    "facebook": {"cta": "Câu hỏi thảo luận FB?", "hashtags": ["#GiaVang", "#TinMoi"]},
                },
            }

            with (
                patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}, clear=False),
                patch.object(telegram_notifier, "_tg_post", side_effect=_fake_post),
                patch.object(telegram_notifier, "get_media_duration", return_value=32.0),
            ):
                tg_res = telegram_notifier.send_dual_video_package(out_dir, item, spkg)
                self.assertEqual(
                    tg_res,
                    {"tiktok_video": True, "tiktok_caption": True, "fb_video": True, "fb_caption": True},
                )
                # Expect sendVideo, sendMessage(TT), sendVideo, sendMessage(FB)
                self.assertEqual([c[0] for c in calls], ["sendVideo", "sendMessage", "sendVideo", "sendMessage"])
                self.assertIn("KHÔNG NHẠC NỀN", calls[0][1]["caption"])
                self.assertIn("<pre>", calls[1][1]["text"])
                self.assertIn("&amp;", calls[1][1]["text"])
                self.assertIn("&lt;Hot&gt;", calls[1][1]["text"])
                self.assertIn("Bình luận ghim (CTA)", calls[1][1]["text"])
                self.assertIn("FACEBOOK REELS", calls[2][1]["caption"])
                self.assertIn("<pre>", calls[3][1]["text"])
                self.assertIn("Câu hỏi thảo luận (CTA)", calls[3][1]["text"])

                calls.clear()
                top_items = [
                    {
                        "rank": i,
                        "title": f"Bài {i}",
                        "source": "vnexpress.net",
                        "viral_score": 90 - i,
                        "age_label": "1 giờ trước",
                        "valid_image_count": 3,
                    }
                    for i in range(1, 6)
                ]
                telegram_notifier.send_top5_menu(top_items, built_rank=1)
                self.assertEqual(calls[0][0], "sendMessage")
                self.assertIn("✅", calls[0][1]["text"])
                kb = json.loads(calls[0][1]["reply_markup"])["inline_keyboard"]
                self.assertEqual([b["text"] for b in kb[0]], ["✅ #1", "⚡ #2", "⚡ #3", "⚡ #4", "⚡ #5"])
                self.assertEqual([b["callback_data"] for b in kb[0]], [f"build_rank:{i}" for i in range(1, 6)])
                self.assertEqual(kb[-1][0]["callback_data"], "rescan:fresh")

                calls.clear()
                telegram_notifier.send_top5_menu(top_items, built_rank=None)
                kb_all = json.loads(calls[0][1]["reply_markup"])["inline_keyboard"]
                self.assertEqual([b["text"] for b in kb_all[0]], [f"⚡ #{i}" for i in range(1, 6)])
                self.assertEqual(kb_all[-1][0]["callback_data"], "rescan:fresh")

                # Multi-page pagination check (12 items -> 3 pages)
                pool_12 = [
                    {"rank": i, "title": f"Tin {i}", "source": "tuoitre.vn", "viral_score": 80 - i, "valid_image_count": 2}
                    for i in range(1, 13)
                ]
                txt_p1, mk_p1 = telegram_notifier.format_pool_page(pool_12, page=1, page_size=5)
                self.assertIn("Trang 1/3 • 12 bài", txt_p1)
                self.assertEqual(mk_p1["inline_keyboard"][1][0]["callback_data"], "noop")
                self.assertEqual(mk_p1["inline_keyboard"][1][1]["text"], "📄 1/3")
                self.assertEqual(mk_p1["inline_keyboard"][1][2]["callback_data"], "page:2")

                txt_p2, mk_p2 = telegram_notifier.format_pool_page(pool_12, page=2, page_size=5)
                self.assertIn("Trang 2/3 • 12 bài", txt_p2)
                self.assertEqual([b["text"] for b in mk_p2["inline_keyboard"][0]], [f"⚡ #{i}" for i in range(6, 11)])
                self.assertEqual(mk_p2["inline_keyboard"][1][0]["callback_data"], "page:1")
                self.assertEqual(mk_p2["inline_keyboard"][1][2]["callback_data"], "page:3")

                _, mk_p3 = telegram_notifier.format_pool_page(pool_12, page=3, page_size=5)
                self.assertEqual(mk_p3["inline_keyboard"][1][2]["callback_data"], "noop")
                self.assertEqual(mk_p3["inline_keyboard"][2][0]["callback_data"], "rescan:fresh")

    def test_cloud_runner_config_and_modes(self) -> None:
        ccfg = cloud_runner.build_cloud_config(self.cfg)
        self.assertEqual(ccfg["tts_provider"]["preferred"], "edge")
        self.assertEqual(ccfg["voice"]["huong_b"], "vi-VN-HoaiMyNeural")
        self.assertTrue(ccfg["video"]["tiktok_disable_music"])

        fake_top = [
            {"rank": i, "item_id": f"id{i}", "title": f"Top {i}", "url": f"https://vnexpress.net/{i}.html", "body_excerpt": "x" * 150, "images": ["a"]}
            for i in range(1, 13)
        ]
        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "history.db"
            top5_p = Path(td) / "latest_top5.json"
            skip_p = Path(td) / "skipped_recent.json"
            top5_p.write_text(json.dumps({"items": fake_top}), encoding="utf-8")

            with (
                patch.object(cloud_runner, "rank_hot_articles", return_value=fake_top),
                patch.object(cloud_runner, "get_last_rank_state", return_value={"session_expired": True}),
                patch.object(cloud_runner, "send_alert") as m_alert,
                patch.object(cloud_runner, "render_item_and_notify", return_value={"out_dir": Path(td) / "out"}) as m_render,
                patch.object(cloud_runner, "send_top5_menu") as m_menu,
            ):
                res_auto = cloud_runner.run_auto_mode(cfg=self.cfg, db_path=db_p, top5_path=top5_p)
                self.assertTrue(res_auto["built"])
                m_alert.assert_called_once()
                self.assertEqual(m_render.call_args.args[0]["rank"], 1)
                self.assertEqual(m_menu.call_args.kwargs["built_rank"], 1)
                self.assertEqual(m_menu.call_args.kwargs["page"], 1)
                self.assertEqual(hot_ranker.load_latest_pool(top5_p)["built_rank"], 1)

                # Rank #12 works from the 25-article pool
                m_render.reset_mock()
                res_rank = cloud_runner.run_rank_mode(rank=12, cfg=self.cfg, db_path=db_p, top5_path=top5_p)
                self.assertTrue(res_rank["built"])
                self.assertEqual(m_render.call_args.args[0]["rank"], 12)

                m_render.reset_mock()
                with patch.object(cloud_runner, "build_item_from_url", return_value={"item_id": "u1", "title": "URL"}):
                    res_url = cloud_runner.run_url_mode("https://vnexpress.net/u.html", cfg=self.cfg, db_path=db_p)
                self.assertTrue(res_url["built"])

                m_menu.reset_mock()
                res_top = cloud_runner.run_top_mode(cfg=self.cfg, db_path=db_p, top5_path=top5_p, skipped_path=skip_p)
                self.assertEqual(res_top["top_count"], 12)
                self.assertIsNone(m_menu.call_args.kwargs["built_rank"])

                # Rescan records current pool URLs in skipped_recent and calls rank_hot_articles with exclude_urls
                with patch.object(cloud_runner, "rank_hot_articles", return_value=fake_top[:2]) as m_rank_rs:
                    res_rs = cloud_runner.run_rescan_mode(cfg=self.cfg, db_path=db_p, top5_path=top5_p, skipped_path=skip_p)
                    self.assertEqual(res_rs["top_count"], 2)
                    self.assertFalse(res_rs["reset_skipped"])
                    self.assertIn("https://vnexpress.net/1.html", m_rank_rs.call_args.kwargs["exclude_urls"])

                # Rescan exhausted -> resets skipped_recent and sends alert (cookie expired alert + exhausted alert)
                m_alert.reset_mock()
                with patch.object(cloud_runner, "rank_hot_articles", return_value=[]):
                    res_empty = cloud_runner.run_rescan_mode(cfg=self.cfg, db_path=db_p, top5_path=top5_p, skipped_path=skip_p)
                    self.assertTrue(res_empty["reset_skipped"])
                    self.assertEqual(hot_ranker.load_skipped_recent(skip_p), [])
                    self.assertEqual(m_alert.call_count, 2)
                    self.assertIn("Đã lướt hết", m_alert.call_args_list[-1].args[0])

                # Search mode
                m_menu.reset_mock()
                with patch.object(cloud_runner, "search_articles_by_keyword", return_value=fake_top[:3]):
                    res_s = cloud_runner.run_search_mode("giá vàng", cfg=self.cfg, db_path=db_p, top5_path=top5_p)
                    self.assertEqual(res_s["top_count"], 3)
                    self.assertIn("giá vàng", m_menu.call_args.kwargs["query_label"])

                m_alert.reset_mock()
                with patch.object(cloud_runner, "search_articles_by_keyword", return_value=[]):
                    res_s0 = cloud_runner.run_search_mode("không có tin", cfg=self.cfg, db_path=db_p, top5_path=top5_p)
                    self.assertEqual(res_s0["top_count"], 0)
                    m_alert.assert_called_once()

    def test_pool_schema_skipped_recent_and_keyword_search(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "latest_top5.json"
            # Legacy plain list compatibility
            p.write_text(json.dumps([{"rank": 1, "title": "Cũ", "url": "https://vnexpress.net/old.html"}]), encoding="utf-8")
            legacy = hot_ranker.load_latest_pool(p)
            self.assertEqual(legacy["total"], 1)
            self.assertIsNone(legacy["built_rank"])

            # Rolling skipped_recent capped at 60
            sp = Path(td) / "skipped.json"
            urls = [f"https://vnexpress.net/{i}.html" for i in range(1, 75)]
            kept = hot_ranker.append_skipped_recent(urls, path=sp, max_items=60)
            self.assertEqual(len(kept), 60)
            self.assertNotIn("https://vnexpress.net/1.html", kept)
            self.assertIn("https://vnexpress.net/74.html", kept)

            # 24h window enabled for rescan
            sched_24 = hot_ranker._resolve_window_schedule(
                self.cfg, max_age_hours=4.0, now_vn=datetime(2026, 12, 23, 14, 0, tzinfo=VN_TZ), allow_24h=True
            )
            self.assertIn(24.0, sched_24)

            # search_articles_by_keyword tolerates HTTP 429 on Google News and still filters RSS
            now_utc = datetime.now(timezone.utc)
            pub_recent = format_datetime(now_utc - timedelta(hours=1))
            rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
            <item>
              <title>Giá vàng nhẫn trơn tăng kỷ lục hôm nay</title>
              <link>https://vnexpress.net/gia-vang-nhan.html</link>
              <description>Thị trường vàng trong nước sôi động sáng nay.</description>
              <pubDate>{pub_recent}</pubDate>
            </item>
            <item>
              <title>Tin công nghệ điện thoại mới ra mắt</title>
              <link>https://vnexpress.net/dien-thoai-moi.html</link>
              <description>Sản phẩm mới tích hợp AI.</description>
              <pubDate>{pub_recent}</pubDate>
            </item>
            </channel></rss>""".encode("utf-8")

            def _fake_get(url: str, headers=None, timeout=15, **kwargs):
                resp = MagicMock()
                if "news.google.com/rss/search" in url:
                    resp.status_code = 429
                    resp.content = b""
                    return resp
                resp.status_code = 200
                resp.content = rss_xml
                resp.raise_for_status.return_value = None
                return resp

            def _fake_build(url: str, trend_keyword: str = "", title: str = "", summary: str = "", timeout: int = 10):
                return {
                    "item_id": make_item_id("url", url, title),
                    "track": "huong_b",
                    "source": "vnexpress.net",
                    "title": title,
                    "summary": summary,
                    "body_excerpt": "Nội dung bài viết về giá vàng nhẫn trơn tiếng Việt rất đầy đủ và chi tiết, dài hơn một trăm hai mươi ký tự để vượt qua bước kiểm tra chất lượng của hệ thống.",
                    "url": url,
                    "images": ["https://cdn.example.com/1.jpg", "https://cdn.example.com/2.jpg"],
                    "image_meta": [],
                }

            with (
                patch.object(hot_ranker.requests, "get", side_effect=_fake_get),
                patch.object(hot_ranker, "build_item_from_url", side_effect=_fake_build),
                patch.object(hot_ranker, "prepare_valid_images", return_value=[(Path("1.jpg"), 800, 600), (Path("2.jpg"), 800, 600)]),
            ):
                found = hot_ranker.search_articles_by_keyword(
                    self.cfg, "giá vàng", top_n=15, db_path=Path(td) / "h.db", top5_path=p
                )

            self.assertEqual(len(found), 1)
            self.assertIn("giá vàng", found[0]["title"].lower())
            saved_pool = hot_ranker.load_latest_pool(p)
            self.assertEqual(saved_pool["query_label"], "🔍 KẾT QUẢ TÌM: giá vàng")
            self.assertIsNone(saved_pool["built_rank"])

    def test_vercel_webhook_pagination_rescan_and_search(self) -> None:
        import importlib.util

        wh_path = BASE_DIR / "vercel_bot" / "api" / "telegram_webhook.py"
        spec = importlib.util.spec_from_file_location("telegram_webhook", wh_path)
        wh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wh)

        self.assertEqual(wh.WORKFLOW_FILE, "auto_shorts_cloud.yml")

        pool_data = {
            "query_label": "🔥 TOP TIN HOT HÔM NAY",
            "built_rank": 1,
            "total": 10,
            "items": [
                {"rank": i, "title": f"Tin {i}", "source": "vnexpress.net", "viral_score": 80 - i, "valid_image_count": 3}
                for i in range(1, 11)
            ],
        }
        gh_envelope = json.dumps(
            {"content": base64.b64encode(json.dumps(pool_data).encode("utf-8")).decode("ascii")}
        )

        tg_calls: list[tuple[str, dict]] = []
        wf_calls: list[dict] = []

        def _fake_tg(method: str, payload: dict):
            tg_calls.append((method, dict(payload)))
            return 200, '{"ok":true}'

        def _fake_wf(mode: str, rank_index: str = "", target_url: str = "", keyword: str = ""):
            wf_calls.append({"mode": mode, "rank_index": rank_index, "target_url": target_url, "keyword": keyword})
            return True, "OK"

        with (
            patch.object(wh, "GITHUB_PAT", "ghp_test"),
            patch.object(wh, "GITHUB_REPO", "CongHauHT02/Traffic-Automation"),
            patch.object(wh, "ALLOWED_CHAT_ID", "12345"),
            patch.object(wh, "_tg_call", side_effect=_fake_tg),
            patch.object(wh, "_trigger_github_workflow", side_effect=_fake_wf),
        ):
            # 1. noop callback
            wh.handle_telegram_update(
                {"callback_query": {"id": "c0", "data": "noop", "message": {"chat": {"id": 12345}, "message_id": 99}}}
            )
            self.assertEqual(tg_calls[0][0], "answerCallbackQuery")
            self.assertEqual(wf_calls, [])

            # 2. page:2 instant editMessageText (ZERO GitHub Actions calls)
            tg_calls.clear()
            with patch.object(wh, "_http_get_json", return_value=(200, gh_envelope)):
                wh.handle_telegram_update(
                    {"callback_query": {"id": "c1", "data": "page:2", "message": {"chat": {"id": 12345}, "message_id": 99}}}
                )
            self.assertEqual(wf_calls, [])
            self.assertEqual(tg_calls[0][0], "editMessageText")
            self.assertIn("Trang 2/2 • 10 bài", tg_calls[0][1]["text"])
            self.assertEqual(
                [b["text"] for b in tg_calls[0][1]["reply_markup"]["inline_keyboard"][0]],
                ["⚡ #6", "⚡ #7", "⚡ #8", "⚡ #9", "⚡ #10"],
            )

            # 3. page:2 with HTTP 403 -> clear Contents: Read-only error
            tg_calls.clear()
            with patch.object(wh, "_http_get_json", return_value=(403, '{"message":"Forbidden"}')):
                wh.handle_telegram_update(
                    {"callback_query": {"id": "c2", "data": "page:2", "message": {"chat": {"id": 12345}, "message_id": 99}}}
                )
            self.assertIn("Contents: Read-only", tg_calls[0][1]["text"])

            # 4. rescan:fresh triggers mode="rescan"
            tg_calls.clear()
            wf_calls.clear()
            wh.handle_telegram_update(
                {"callback_query": {"id": "c3", "data": "rescan:fresh", "message": {"chat": {"id": 12345}, "message_id": 99}}}
            )
            self.assertEqual(wf_calls[0]["mode"], "rescan")

            # 5. /tim empty -> usage hint
            tg_calls.clear()
            wf_calls.clear()
            wh.handle_telegram_update({"message": {"chat": {"id": 12345}, "text": "/tim"}})
            self.assertEqual(wf_calls, [])
            self.assertIn("Ví dụ: /tim giá vàng", tg_calls[0][1]["text"])

            # 6. /tim giá vàng -> triggers mode="search"
            tg_calls.clear()
            wf_calls.clear()
            wh.handle_telegram_update({"message": {"chat": {"id": 12345}, "text": "/tim giá vàng"}})
            self.assertEqual(wf_calls[0]["mode"], "search")
            self.assertEqual(wf_calls[0]["keyword"], "giá vàng")
            self.assertIn('giá vàng', tg_calls[0][1]["text"])

            # 7. /start lists all 4 commands
            tg_calls.clear()
            wh.handle_telegram_update({"message": {"chat": {"id": 12345}, "text": "/start"}})
            help_txt = tg_calls[0][1]["text"]
            for marker in ("/top", "/tim", "/auto", "http/https"):
                self.assertIn(marker, help_txt)


if __name__ == "__main__":
    unittest.main()

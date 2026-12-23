"""Unit tests for dual-platform TikTok & Facebook Reels export and Gold slide timing."""

import asyncio
import json
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from fastapi.testclient import TestClient

from modules import load_config, resolve_export_platforms
from modules import collector, gold_realtime, script_writer, video_builder
import realtime_app

BANNED_ENGAGEMENT_BAIT = ("follow ngay", "thả tim", "like share", "comment số 1")


def _write_silence_wav(path: Path, duration_sec: float, sample_rate: int = 24000) -> None:
    """Create a valid mono 16-bit PCM silent WAV file of exact duration_sec."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(round(duration_sec * sample_rate)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_frames)


def _fake_word_events(text: str, duration_sec: float) -> list[dict]:
    words = text.split()
    if not words:
        return []
    step = duration_sec / len(words)
    return [
        {"start": i * step, "end": (i + 1) * step, "text": w}
        for i, w in enumerate(words)
    ]


class TestDualPlatform(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config()
        self.sample_gold = {
            "timestamp_vn": "09:15 03/12/2026",
            "hh_mm": "09:15",
            "dd_mm": "03/12",
            "dd_mm_yyyy": "03/12/2026",
            "sjc_buy_tr": "83.5",
            "sjc_sell_tr": "86.0",
            "sjc_spread_tr": "2.5",
            "ref_delta_vnd": 300_000,
            "baseline_label": "so với cuối ngày hôm qua",
            "delta_text": "+300K so với cuối ngày hôm qua",
            "bars": [
                {"brand": "SJC 1L", "buy_tr": "83.5", "sell_tr": "86.0"},
                {"brand": "DOJI HN", "buy_tr": "83.4", "sell_tr": "85.9"},
            ],
            "rings_9999": [
                {"brand": "SJC 9999", "buy_tr": "83.0", "sell_tr": "85.2"},
                {"brand": "PNJ 9999", "buy_tr": "83.1", "sell_tr": "85.3"},
            ],
        }

    def test_config_export_platforms_and_voice(self) -> None:
        self.assertEqual(self.cfg.get("export_platforms"), ["tiktok", "facebook"])
        self.assertEqual(resolve_export_platforms(self.cfg), ["tiktok", "facebook"])
        self.assertEqual(resolve_export_platforms({"export_platforms": ["fb"]}), ["facebook"])

        voice = self.cfg["voice"]
        self.assertEqual(voice["huong_a"], "vi-VN-HoaiMyNeural")
        self.assertEqual(voice["huong_b"], "vi-VN-HoaiMyNeural")
        self.assertEqual(voice["gold"], "vi-VN-HoaiMyNeural")
        self.assertFalse(voice.get("allow_gtts_fallback", False))
        self.assertNotIn("piper", json.dumps(self.cfg).lower())

        cta_cfg = self.cfg["cta"]
        for plat in ("tiktok", "facebook"):
            block = cta_cfg[plat]
            all_lines = " ".join(
                block.get("gold_rotation", [])
                + block.get("news_prefixes", [])
                + [block.get("caption_footer", "")]
            ).lower()
            for banned in BANNED_ENGAGEMENT_BAIT:
                self.assertNotIn(banned, all_lines)

    def test_gold_cta_rotation_and_captions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "gold_state.json"
            with patch.object(
                gold_realtime._advance_gold_cta_index,
                "__defaults__",
                (state_path, True, None),
            ):
                pkgs = [
                    gold_realtime.build_gold_script_package(self.sample_gold, cfg=self.cfg, persist_cta=True)
                    for _ in range(3)
                ]

            tt_ctas = [p["platforms"]["tiktok"]["cta"] for p in pkgs]
            fb_ctas = [p["platforms"]["facebook"]["cta"] for p in pkgs]

            self.assertEqual(len(set(tt_ctas)), 3)
            self.assertEqual(len(set(fb_ctas)), 3)
            self.assertEqual(tt_ctas, self.cfg["cta"]["tiktok"]["gold_rotation"])
            self.assertEqual(fb_ctas, self.cfg["cta"]["facebook"]["gold_rotation"])

            for pkg in pkgs:
                self.assertEqual([b["name"] for b in pkg["body_parts"]], ["part1_sjc_hook", "part2_sjc_table", "part3_ring9999"])
                self.assertTrue(pkg["body_parts"][2]["display_text"].startswith("Ở nhóm vàng nhẫn 9999"))

                tt_cap = pkg["platforms"]["tiktok"]["caption_txt"]
                fb_cap = pkg["platforms"]["facebook"]["caption_txt"]
                self.assertEqual(len(pkg["platforms"]["tiktok"]["hashtags"]), 5)
                self.assertEqual(len(pkg["platforms"]["facebook"]["hashtags"]), 4)
                self.assertIn("BÌNH LUẬN GHIM", tt_cap)
                self.assertIn("GỢI Ý THẢO LUẬN", fb_cap)
                self.assertIn(self.cfg["cta"]["tiktok"]["caption_footer"], tt_cap)
                self.assertIn(self.cfg["cta"]["facebook"]["caption_footer"], fb_cap)

                for txt in (pkg["platforms"]["tiktok"]["display_text"], pkg["platforms"]["facebook"]["display_text"], tt_cap, fb_cap):
                    lowered = txt.lower()
                    for banned in BANNED_ENGAGEMENT_BAIT:
                        self.assertNotIn(banned, lowered)

    def test_news_cta_rotation_and_captions(self) -> None:
        news_cfg = {**self.cfg, "script_mode": "extractive"}
        sample_item = {
            "item_id": "abc12345",
            "track": "huong_b",
            "title": "Giá cước vận tải biển tăng mạnh đầu tuần khiến nhiều doanh nghiệp lo ngại",
            "summary": "Nhiều tuyến tàu container đi châu Âu tăng phụ phí 15 phần trăm trong tuần này. Các doanh nghiệp xuất khẩu đang tính phương án giao hàng sớm hơn dự kiến.",
            "url": "https://example.com/tin-tuc-van-tai",
            "category": "Kinh doanh",
            "images": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            news_state = Path(tmp) / "news_cta_state.json"
            with patch.object(
                script_writer._advance_news_prefix_index,
                "__defaults__",
                (news_state, True),
            ):
                pkgs = [
                    script_writer.generate_script_package(sample_item, cfg=news_cfg, catalog={})
                    for _ in range(3)
                ]

            tt_ctas = [p["platforms"]["tiktok"]["cta"] for p in pkgs]
            fb_ctas = [p["platforms"]["facebook"]["cta"] for p in pkgs]

            # Prefix swaps cleanly on consecutive runs even for the same article
            self.assertNotEqual(tt_ctas[0], tt_ctas[1])
            self.assertNotEqual(fb_ctas[0], fb_ctas[1])
            self.assertNotEqual(tt_ctas[0], fb_ctas[0])

            for p in pkgs:
                tt = p["platforms"]["tiktok"]
                fb = p["platforms"]["facebook"]
                self.assertGreaterEqual(len(tt["hashtags"]), 4)
                self.assertLessEqual(len(tt["hashtags"]), 5)
                self.assertGreaterEqual(len(fb["hashtags"]), 3)
                self.assertLessEqual(len(fb["hashtags"]), 4)
                self.assertIn(self.cfg["cta"]["tiktok"]["caption_footer"], tt["caption_txt"])
                self.assertIn(self.cfg["cta"]["facebook"]["caption_footer"], fb["caption_txt"])
                self.assertIn("GỢI Ý THẢO LUẬN", fb["caption_txt"])

                for txt in (tt["display_text"], fb["display_text"], tt["caption_txt"], fb["caption_txt"]):
                    lowered = txt.lower()
                    for banned in BANNED_ENGAGEMENT_BAIT:
                        self.assertNotIn(banned, lowered)

    def test_shared_body_synthesized_once_and_slide_timing(self) -> None:
        clip_durations = {
            "shared_body_1.wav": 1.20,
            "shared_body_2.wav": 1.60,
            "shared_body_3.wav": 1.40,
            "cta_tiktok.wav": 0.90,
            "cta_facebook.wav": 1.15,
        }
        calls: list[str] = []

        async def fake_synth(safe_text: str, voice: str, rate: str, audio_path: Path, **kwargs):
            calls.append(audio_path.name)
            dur = clip_durations[audio_path.name]
            _write_silence_wav(audio_path, dur)
            return _fake_word_events(safe_text, dur)

        body_parts = [
            {"name": "part1_sjc_hook", "display_text": "Mở bài giá vàng hôm nay.", "tts_text": "Mở bài giá vàng hôm nay.", "pause_after": 0.28},
            {"name": "part2_sjc_table", "display_text": "Bảng so sánh SJC hôm nay.", "tts_text": "Bảng so sánh SJC hôm nay.", "pause_after": 0.32},
            {"name": "part3_ring9999", "display_text": "Ở nhóm vàng nhẫn 9999 giá tăng nhẹ.", "tts_text": "Ở nhóm vàng nhẫn 9999 giá tăng nhẹ.", "pause_after": 0.45},
        ]
        platform_ctas = {
            "tiktok": {"display_text": "Bấm dấu cộng xem tiếp.", "tts_text": "Bấm dấu cộng xem tiếp."},
            "facebook": {"display_text": "Theo dõi trang mỗi ngày.", "tts_text": "Theo dõi trang mỗi ngày."},
        }

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            with patch.object(video_builder, "_synthesize_audio_clip", side_effect=fake_synth):
                bundle = asyncio.run(
                    video_builder.synthesize_shared_body_and_platform_ctas(
                        body_parts=body_parts,
                        platform_ctas=platform_ctas,
                        voice="vi-VN-HoaiMyNeural",
                        rate="+0%",
                        work_dir=work_dir,
                        cfg=self.cfg,
                        apply_platform_badge=True,
                    )
                )

            # Shared body (3 parts) synthesized ONCE + 2 CTAs = 5 calls total (never 8)
            self.assertEqual(len(calls), 5)
            self.assertEqual(calls[:3], ["shared_body_1.wav", "shared_body_2.wav", "shared_body_3.wav"])
            self.assertEqual(sorted(calls[3:]), ["cta_facebook.wav", "cta_tiktok.wav"])

            for plat in ("tiktok", "facebook"):
                p = bundle["platforms"][plat]
                self.assertTrue(p["voice_path"].exists())
                self.assertTrue(p["ass_path"].exists())
                # Slide 1 & Slide 2 match body_part + pause within 40ms
                self.assertAlmostEqual(p["slide_durations"][0], 1.20 + 0.28, delta=0.04)
                self.assertAlmostEqual(p["slide_durations"][1], 1.60 + 0.32, delta=0.04)
                self.assertAlmostEqual(sum(p["slide_durations"]), p["total_dur"], delta=0.02)

            tt_ass = bundle["platforms"]["tiktok"]["ass_path"].read_text(encoding="utf-8")
            fb_ass = bundle["platforms"]["facebook"]["ass_path"].read_text(encoding="utf-8")
            self.assertIn("Đón tin mới mỗi ngày ➔", tt_ass)
            self.assertIn("↙ Theo dõi trang đón tin mỗi ngày", fb_ass)

    def test_build_gold_and_news_export_both_platform_files(self) -> None:
        async def fake_synth(safe_text: str, voice: str, rate: str, audio_path: Path, **kwargs):
            dur = 1.0
            _write_silence_wav(audio_path, dur)
            return _fake_word_events(safe_text, dur)

        def fake_render_gold_slides(gold_data: dict, work_dir: Path, platform_ctas=None, export_platforms=None):
            s1 = work_dir / "gold_slide_1.png"
            s2 = work_dir / "gold_slide_2.png"
            s3_tt = work_dir / "slide3_tiktok.png"
            s3_fb = work_dir / "slide3_fb.png"
            for p in (s1, s2, s3_tt, s3_fb):
                p.write_bytes(b"PNG_FAKE")
            return {"slide1": s1, "slide2": s2, "slide3": {"tiktok": s3_tt, "facebook": s3_fb}}

        def fake_render_gold_mp4(slide_paths, voice_path, ass_path, output_mp4, voice_dur, cfg, slide_durations=None):
            output_mp4.write_bytes(f"MP4:{slide_paths[2].name}".encode("utf-8") + b"\x00" * 12000)

        def fake_render_news_mp4(voice_path, ass_path, output_mp4, track, valid_images, cfg, voice_dur=None):
            output_mp4.write_bytes(f"MP4:{voice_path.name}:{ass_path.name}".encode("utf-8") + b"\x00" * 12000)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_out = Path(tmp) / "output"
            tmp_state = Path(tmp) / "gold_state.json"
            with (
                patch.object(gold_realtime._advance_gold_cta_index, "__defaults__", (tmp_state, True, None)),
                patch.object(video_builder, "_synthesize_audio_clip", side_effect=fake_synth),
                patch.object(gold_realtime, "render_gold_slides", side_effect=fake_render_gold_slides),
                patch.object(gold_realtime, "_render_gold_mp4", side_effect=fake_render_gold_mp4),
            ):
                gold_res = gold_realtime.build_gold_video_package(
                    cfg=self.cfg,
                    gold_data=self.sample_gold,
                    out_base_dir=tmp_out,
                )

            self.assertTrue(Path(gold_res["video_tiktok_path"]).exists())
            self.assertTrue(Path(gold_res["caption_tiktok_path"]).exists())
            self.assertTrue(Path(gold_res["video_fb_path"]).exists())
            self.assertTrue(Path(gold_res["caption_fb_path"]).exists())
            self.assertEqual(Path(gold_res["video_tiktok_path"]).name, "video_tiktok.mp4")
            self.assertEqual(Path(gold_res["video_fb_path"]).name, "video_fb.mp4")

            sample_item = {
                "item_id": "testdual1",
                "track": "huong_b",
                "title": "Thị trường tài chính ghi nhận diễn biến mới",
                "summary": "Nhiều chuyên gia nhận định thanh khoản thị trường đang cải thiện tích cực trong tuần giao dịch mới.",
                "url": "https://example.com/news",
                "category": "Tài chính",
                "images": [],
            }
            news_cfg = {**self.cfg, "script_mode": "extractive"}
            sp = script_writer.generate_script_package(sample_item, cfg=news_cfg, catalog={})
            with (
                patch.object(video_builder, "OUT_DIR", tmp_out),
                patch.object(video_builder, "_synthesize_audio_clip", side_effect=fake_synth),
                patch.object(video_builder, "prepare_valid_images", return_value=[]),
                patch.object(video_builder, "render_video", side_effect=fake_render_news_mp4),
            ):
                news_out = video_builder.build_video_package(sample_item, sp, cfg=news_cfg, date_str="2026-12-03")

            for fn in ("video_tiktok.mp4", "caption_tiktok.txt", "video_fb.mp4", "caption_fb.txt"):
                self.assertTrue((news_out / fn).exists(), f"Missing {fn}")

    def test_realtime_app_dual_paths_and_fallback(self) -> None:
        with realtime_app._JOB_LOCK:
            realtime_app._JOBS.clear()

        j_dual = realtime_app._enqueue_job(
            "gold_now",
            "Gold dual test",
            lambda: {
                "out_dir": r"D:\out\gia_vang",
                "platforms": ["tiktok", "facebook"],
                "video_path": r"D:\out\gia_vang\video_tiktok.mp4",
                "caption_path": r"D:\out\gia_vang\caption_tiktok.txt",
                "video_tiktok_path": r"D:\out\gia_vang\video_tiktok.mp4",
                "caption_tiktok_path": r"D:\out\gia_vang\caption_tiktok.txt",
                "video_fb_path": r"D:\out\gia_vang\video_fb.mp4",
                "caption_fb_path": r"D:\out\gia_vang\caption_fb.txt",
            },
        )
        j_single = realtime_app._enqueue_job(
            "ai_clip",
            "AI clip legacy",
            lambda: {
                "out_dir": r"D:\out\ai_clip",
                "video_path": r"D:\out\ai_clip\video.mp4",
                "caption_path": r"D:\out\ai_clip\caption.txt",
            },
        )

        deadline = time.time() + 5.0
        while time.time() < deadline:
            payload = json.loads(realtime_app.api_jobs().body.decode("utf-8"))
            jobs = {j["job_id"]: j for j in payload["jobs"]}
            if jobs[j_dual["job_id"]]["status"] == "done" and jobs[j_single["job_id"]]["status"] == "done":
                break
            time.sleep(0.05)

        payload = json.loads(realtime_app.api_jobs().body.decode("utf-8"))
        jobs = {j["job_id"]: j for j in payload["jobs"]}
        self.assertEqual(jobs[j_dual["job_id"]]["video_tiktok_path"], r"D:\out\gia_vang\video_tiktok.mp4")
        self.assertEqual(jobs[j_dual["job_id"]]["video_fb_path"], r"D:\out\gia_vang\video_fb.mp4")
        self.assertEqual(jobs[j_single["job_id"]]["video_path"], r"D:\out\ai_clip\video.mp4")
        self.assertEqual(jobs[j_single["job_id"]]["video_tiktok_path"], "")

        html_resp = realtime_app.dashboard_home()
        html_body = html_resp.body.decode("utf-8")
        self.assertIn("video_tiktok_path", html_body)
        self.assertIn("video_fb_path", html_body)

    def test_normalize_for_tts_currency_units_and_session_dates(self) -> None:
        core = script_writer.normalize_for_tts("lên mức 95,33 USD/thùng trong phiên giao dịch 2/12")
        self.assertIn("đô la Mỹ mỗi thùng", core)
        self.assertIn("phiên giao dịch ngày 2 tháng 12", core)
        self.assertNotIn("hoặc", core)
        self.assertNotIn("/", core)

        unit_samples = [
            ("2.650 USD/ounce và 2.650 USD/oz", ("đô la Mỹ mỗi ao",), ("hoặc", "oz")),
            ("20.500đ/lít và 500 đồng/lít", ("20.500 đồng mỗi lít", "500 đồng mỗi lít"), ("hoặc",)),
            ("1.200 đồng/kg và 300đ/kg", ("1.200 đồng mỗi ki lô gam", "300 đồng mỗi ki lô gam"), ("hoặc",)),
            ("85 triệu đồng/lượng và 500 đồng/lượng", ("triệu đồng mỗi lượng", "500 đồng mỗi lượng"), ("hoặc",)),
            (
                "100 đồng/chỉ, 15.000đ/cổ phiếu, 50 triệu/m2, 60 triệu đồng/m², "
                "300 nghìn/người, 5 triệu/tháng, 100 triệu/năm, 500 nghìn/ngày, 200 nghìn/giờ",
                (
                    "đồng mỗi chỉ",
                    "đồng mỗi cổ phiếu",
                    "triệu mỗi mét vuông",
                    "đồng mỗi mét vuông",
                    "nghìn mỗi người",
                    "triệu mỗi tháng",
                    "triệu mỗi năm",
                    "nghìn mỗi ngày",
                    "nghìn mỗi giờ",
                ),
                ("hoặc",),
            ),
        ]
        for raw_txt, must_have, must_not in unit_samples:
            norm = script_writer.normalize_for_tts(raw_txt)
            for snippet in must_have:
                self.assertIn(snippet, norm, f"Expected '{snippet}' in '{norm}'")
            for bad in must_not:
                self.assertNotIn(bad, norm.lower(), f"Unexpected '{bad}' in '{norm}'")

        date_txt = script_writer.normalize_for_tts(
            "đầu phiên giao dịch hôm nay (3/12), giao dịch 2/12, phiên 3/12, chốt phiên 4/12, từ 5/12 đến 8/12, từ 6/12 - 9/12, tới 10/12, vào 15/12"
        )
        for expected_date in (
            "hôm nay ngày 3 tháng 12",
            "giao dịch ngày 2 tháng 12",
            "phiên ngày 3 tháng 12",
            "chốt phiên ngày 4 tháng 12",
            "từ ngày 5 tháng 12",
            "đến ngày 8 tháng 12",
            "từ ngày 6 tháng 12",
            "đến ngày 9 tháng 12",
            "tới ngày 10 tháng 12",
            "vào ngày 15 tháng 12",
        ):
            self.assertIn(expected_date, date_txt, f"Missing '{expected_date}' in '{date_txt}'")
        self.assertNotIn("/", date_txt)

    def test_fuel_price_cta_hashtags_captions_and_badge_alignment(self) -> None:
        self.assertEqual(
            script_writer._phrase_to_hashtag("Giá xăng dầu hôm nay 3/12: Thế giới tăng, trong nước điều chỉnh"),
            "#giaxangdau",
        )
        fuel_item = {
            "item_id": "fuel_test_1",
            "track": "huong_b",
            "title": "Giá xăng dầu hôm nay 3/12: Thế giới tăng, trong nước điều chỉnh",
            "summary": (
                "Giá dầu Brent lên mức 95,33 USD/thùng trong phiên giao dịch 2/12. "
                "Trong nước, kỳ điều chỉnh giá xăng dầu tuần này thu hút nhiều sự chú ý của người tiêu dùng."
            ),
            "body_excerpt": (
                "Giá dầu thế giới tăng mạnh lên mức 95,33 USD/thùng trong phiên giao dịch 2/12 do nguồn cung thắt chặt. "
                "Tại thị trường trong nước, liên Bộ đang tính toán phương án điều chỉnh giá xăng dầu phù hợp diễn biến thế giới. "
                "Nhiều doanh nghiệp vận tải cho biết chi phí nhiên liệu chiếm tỷ trọng lớn trong giá thành."
            ),
            "url": "https://vietnamnet.vn/gia-xang-dau-hom-nay-3-12-the-gioi-tang-trong-nuoc-dieu-chinh-2581245.html",
            "category": "Kinh doanh",
            "images": [],
        }
        pkg = script_writer.generate_script_package(
            fuel_item, cfg={**self.cfg, "script_mode": "extractive"}, catalog={}
        )
        for plat in ("tiktok", "facebook"):
            pdata = pkg["platforms"][plat]
            self.assertNotIn("bạn nghĩ sao về câu chuyện này", pdata["cta"].lower())
            self.assertTrue(
                any(k in pdata["cta"].lower() for k in ("đợt điều chỉnh này giá tăng hay hạ", "giá cả thế này ảnh hưởng")),
                f"Expected fuel CTA, got: {pdata['cta']}",
            )
            self.assertNotIn("#shorts", [t.lower() for t in pdata["hashtags"]])
            self.assertNotIn("#giaxangdauhom", [t.lower() for t in pdata["hashtags"]])
            for expected_tag in ("#giaxangdau", "#giadau", "#xangdau"):
                self.assertIn(expected_tag, pdata["hashtags"])

        yt_tags = script_writer._clean_hashtags(["#giaxangdau", "#shorts"], fuel_item, platform="youtube")
        self.assertIn("#shorts", [t.lower() for t in yt_tags])

        tt_cap = pkg["platforms"]["tiktok"]["caption_txt"]
        fb_cap = pkg["platforms"]["facebook"]["caption_txt"]
        self.assertNotIn("#shorts", tt_cap.lower())
        self.assertNotIn("#shorts", fb_cap.lower())
        self.assertNotIn("Câu hỏi tương tác:", tt_cap)
        self.assertNotIn("Gợi ý thảo luận:", fb_cap)
        self.assertNotIn("Bấm dấu cộng", tt_cap.split("BÌNH LUẬN GHIM:")[1].split("NGUỒN THAM KHẢO:")[0])
        self.assertNotIn("Lưu kênh để cập nhật nhanh", tt_cap.split("BÌNH LUẬN GHIM:")[1].split("NGUỒN THAM KHẢO:")[0])
        self.assertNotIn("theo dõi trang", fb_cap.split("GỢI Ý THẢO LUẬN:")[1].split("NGUỒN THAM KHẢO:")[0].lower())

        with tempfile.TemporaryDirectory() as tmp:
            tt_ass = Path(tmp) / "tt.ass"
            fb_ass = Path(tmp) / "fb.ass"
            for plat, ass_p in (("tiktok", tt_ass), ("facebook", fb_ass)):
                video_builder.build_ass_subtitles(
                    tts_text="Giá xăng dầu hôm nay.",
                    events=[{"start": 0.0, "end": 1.2, "text": "Giá xăng dầu hôm nay"}],
                    ass_path=ass_p,
                    voice_dur=5.0,
                    total_dur=5.4,
                    show_follow_badge=True,
                    badge_platform=plat,
                )
            tt_badge = [ln for ln in tt_ass.read_text(encoding="utf-8-sig").splitlines() if ln.startswith("Style: FollowBadge")][0]
            fb_badge = [ln for ln in fb_ass.read_text(encoding="utf-8-sig").splitlines() if ln.startswith("Style: FollowBadge")][0]
            tt_fields = tt_badge.split(",")
            fb_fields = fb_badge.split(",")
            self.assertEqual(tt_fields[18], "3")   # Alignment=3 (bottom-right)
            self.assertEqual(fb_fields[18], "1")   # Alignment=1 (bottom-left)
            self.assertEqual(tt_fields[21], "485") # Horizontal level synced with Facebook
            self.assertEqual(fb_fields[21], "485")

    def test_opec_plus_tts_and_settled_vs_pending_fuel_ctas(self) -> None:
        opec_norm = script_writer.normalize_for_tts("chính sách của OPEC+, 5G+ và 5 + 3 với 96,1 USD/thùng từ 26/11 đến 3/12")
        self.assertIn("ô péc cộng", opec_norm)
        self.assertIn("5G cộng", opec_norm)
        self.assertIn("5 + 3", opec_norm)
        self.assertIn("đô la Mỹ mỗi thùng", opec_norm)
        self.assertIn("từ ngày 26 tháng 11 đến ngày 3 tháng 12", opec_norm)

        settled_titles_and_sapos = [
            ("Giá xăng, dầu cùng giảm", "Từ 15h hôm nay, giá xăng dầu các loại cùng giảm 180-540 đồng một lít."),
            ("Giá xăng đồng loạt giảm mạnh từ chiều nay", "Mỗi lít xăng E5 giảm mạnh 550 đồng, xuống còn 17.840 đồng."),
            ("Giá xăng chính thức tăng", "Kỳ điều hành chiều nay giá xăng hạ 300 đồng rồi giữ ổn định một phần."),
        ]
        for title, sapo in settled_titles_and_sapos:
            item = {
                "item_id": "settled_cta_test",
                "track": "huong_b",
                "title": title,
                "sapo": sapo,
                "summary": sapo,
                "body_excerpt": f"{sapo} Giá dầu thế giới biến động mạnh trong tuần qua.",
                "url": "https://vnexpress.net/gia-xang-dau-cung-giam-123.html",
                "images": [],
            }
            pkg = script_writer.generate_script_package(
                item, cfg={**self.cfg, "script_mode": "extractive"}, catalog={}, persist_cta=False
            )
            for plat in ("tiktok", "facebook"):
                cta_low = pkg["platforms"][plat]["cta"].lower()
                self.assertNotIn("tăng hay hạ", cta_low, f"Must not ask tăng hay hạ for settled news: {cta_low}")
                self.assertTrue(
                    any(k in cta_low for k in ("nhẹ ví", "hợp lý chưa", "ảnh hưởng")),
                    f"Unexpected settled CTA: {cta_low}",
                )

        for pending_title in (
            "Giá xăng dầu chiều nay điều chỉnh ra sao?",
            "Dự báo giá xăng sắp điều chỉnh tăng mạnh vào ngày mai",
        ):
            pending_item = {
                "item_id": "pending_cta_test",
                "track": "huong_b",
                "title": pending_title,
                "sapo": "Thị trường năng lượng thế giới tăng trước giờ điều hành trong nước.",
                "summary": "Dự báo kỳ điều chỉnh sắp tới có nhiều biến động.",
                "body_excerpt": "Chuyên gia dự báo giá xăng dầu có thể biến động tại kỳ điều hành sắp tới.",
                "url": "https://example.com/du-bao-gia-xang",
                "images": [],
            }
            p_pkg = script_writer.generate_script_package(
                pending_item, cfg={**self.cfg, "script_mode": "extractive"}, catalog={}, persist_cta=False
            )
            self.assertIn("tăng hay hạ", p_pkg["platforms"]["tiktok"]["cta"].lower())

    def test_collector_sapo_and_extractive_preserves_domestic_prices(self) -> None:
        sample_html = """<!doctype html><html><head>
        <meta name="description" content="Từ 15h hôm nay, giá xăng dầu các loại cùng giảm 180-540 đồng một lít. - VnExpress">
        <meta property="og:title" content="Giá xăng, dầu cùng giảm">
        <meta property="og:image" content="https://example.com/fuel-main.jpg">
        </head><body>
        <h1>Giá xăng, dầu cùng giảm</h1>
        <p class="description">Từ 15h hôm nay, giá xăng dầu các loại (trừ mazut) cùng giảm 180-540 đồng một lít, theo diễn biến thị trường năng lượng thế giới.</p>
        <p class="Normal">Giá xăng dầu thế giới kỳ này chịu tác động từ căng thẳng tại Trung Đông, chính sách sản lượng dầu năm 2027 chưa rõ ràng của OPEC+ và xung đột kéo dài gây gián đoạn chuỗi cung ứng toàn cầu.</p>
        <p class="Normal">Bình quân từ 26/11 đến 3/12, giá xăng thế giới lên 96,1 USD một thùng và dầu mazut tăng lên 568,8 USD một tấn trước các diễn biến địa chính trị.</p>
        <p class="Normal">Do đó, chiều 3/12, theo điều hành của liên Bộ Công Thương - Tài chính, mỗi lít xăng E10 RON 95-III giảm 470 đồng, xuống 18.580 đồng; E5 RON 92 hạ 550 đồng, ở 17.840 đồng.</p>
        <p class="Normal">Tương tự, các mặt hàng dầu diesel cũng giảm 180 đồng, còn 24.780 đồng một lít.</p>
        </body></html>"""

        class _FakeResp:
            status_code = 200
            apparent_encoding = "utf-8"
            encoding = "utf-8"
            text = sample_html

            def raise_for_status(self) -> None:
                return None

        with patch.object(collector.requests, "get", return_value=_FakeResp()):
            item = collector.build_item_from_url("https://vnexpress.net/gia-xang-dau-5151895.html", timeout=10)

        self.assertTrue(item["sapo"].startswith("Từ 15h hôm nay"))
        self.assertEqual(item["paragraphs"][0], item["sapo"])
        self.assertEqual(item["full_text"].count(item["sapo"]), 1)
        self.assertIn("18.580 đồng", item["body_excerpt"])
        self.assertIn("dầu diesel", item["body_excerpt"])

        # Also verify <h2 class="sapo"> / .singular-sapo / .content-detail-sapo selectors
        h2_html = '<html><body><h1>Tiêu đề báo</h1><h2 class="singular-sapo">Đây là đoạn sapo riêng từ Dân Trí cần tách chuẩn xác.</h2><p>Đoạn thân bài tiếp theo đầy đủ thông tin chi tiết cho người đọc.</p></body></html>'

        class _FakeRespH2(_FakeResp):
            text = h2_html

        with patch.object(collector.requests, "get", return_value=_FakeRespH2()):
            det_h2 = collector.fetch_article_details("https://dantri.com.vn/test.htm", timeout=10)
        self.assertEqual(det_h2["sapo"], "Đây là đoạn sapo riêng từ Dân Trí cần tách chuẩn xác.")

        pkg = script_writer.generate_script_package(
            item, cfg={**self.cfg, "script_mode": "extractive"}, catalog={}, persist_cta=False
        )
        self.assertGreaterEqual(pkg["tts_word_count"], script_writer.MIN_WORDS)
        self.assertLessEqual(pkg["tts_word_count"], script_writer.MAX_WORDS)
        self.assertIn("180-540 đồng", pkg["body"])
        self.assertIn("RON 95", pkg["body"])
        self.assertIn("E5 RON 92", pkg["body"])
        self.assertIn("diesel", pkg["body"])
        self.assertNotIn("tăng hay hạ", pkg["question_stem"].lower())
        self.assertIn("Từ 15h hôm nay", pkg["description"])
        self.assertIn("18.580 đồng", pkg["description"])

    def test_draft_and_build_from_draft_endpoints(self) -> None:
        sample_html = """<!doctype html><html><head>
        <meta property="og:title" content="Giá xăng, dầu cùng giảm">
        </head><body>
        <h1>Giá xăng, dầu cùng giảm</h1>
        <p class="description">Từ 15h hôm nay, giá xăng dầu các loại cùng giảm 180-540 đồng một lít theo thị trường năng lượng.</p>
        <p class="Normal">Chính sách sản lượng của OPEC+ tiếp tục tác động mạnh tới nguồn cung dầu thô thế giới kỳ này.</p>
        <p class="Normal">Chiều 3/12, mỗi lít xăng E10 RON 95-III giảm 470 đồng xuống 18.580 đồng; E5 RON 92 hạ 550 đồng ở 17.840 đồng.</p>
        <p class="Normal">Ngoài ra, các mặt hàng dầu diesel giảm 180 đồng còn 24.780 đồng một lít trong kỳ điều hành hôm nay.</p>
        </body></html>"""

        class _FakeResp:
            status_code = 200
            apparent_encoding = "utf-8"
            encoding = "utf-8"
            text = sample_html

            def raise_for_status(self) -> None:
                return None

        async def fake_synth(safe_text: str, voice: str, rate: str, audio_path: Path, **kwargs):
            dur = 1.0
            _write_silence_wav(audio_path, dur)
            return _fake_word_events(safe_text, dur)

        def fake_render_news_mp4(voice_path, ass_path, output_mp4, track, valid_images, cfg, voice_dur=None):
            output_mp4.write_bytes(f"MP4:{voice_path.name}:{ass_path.name}".encode("utf-8") + b"\x00" * 12000)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_out = Path(tmp) / "output"
            tmp_draft_dir = Path(tmp) / "drafts"
            tmp_db = Path(tmp) / "history.db"
            tmp_cta_state = Path(tmp) / "cta_state.json"

            with realtime_app._JOB_LOCK:
                realtime_app._JOBS.clear()
            with realtime_app._DRAFT_LOCK:
                realtime_app._DRAFTS.clear()

            client = TestClient(realtime_app.app)
            with (
                patch.object(realtime_app, "_DRAFT_DIR", tmp_draft_dir),
                patch.object(collector.requests, "get", return_value=_FakeResp()),
            ):
                draft_resp = client.post(
                    "/api/draft",
                    json={"url": "https://vnexpress.net/gia-xang-dau-draft-test.html"},
                )
            self.assertEqual(draft_resp.status_code, 200)
            d = draft_resp.json()
            for required_key in (
                "draft_id",
                "source_url",
                "title",
                "sapo",
                "full_article_text",
                "narration_text",
                "description_text",
                "cta_question",
                "hashtags_tiktok",
                "hashtags_fb",
                "images",
            ):
                self.assertIn(required_key, d)
            self.assertTrue(d["sapo"].startswith("Từ 15h hôm nay"))
            self.assertIn("OPEC+", d["full_article_text"])
            self.assertIn("RON 95", d["narration_text"])

            edited_narr = d["narration_text"] + " Dầu mazut tăng nhẹ lên 17.580 đồng một kg."
            edited_cta = "Mức giá mới này có hợp lý với chi phí đi lại của bạn không?"
            edited_desc = d["sapo"] + " Đã cập nhật số liệu chi tiết từ người biên tập."

            orig_draft_build = realtime_app.build_article_from_draft_package

            def _wrapped_build(item, script_pkg, cfg=None, date_str=None):
                return orig_draft_build(
                    item, script_pkg, cfg=cfg, db_path=tmp_db, date_str=date_str or "2026-12-03"
                )

            with (
                patch.object(realtime_app, "_DRAFT_DIR", tmp_draft_dir),
                patch.object(video_builder, "OUT_DIR", tmp_out),
                patch.object(video_builder, "_synthesize_audio_clip", side_effect=fake_synth),
                patch.object(video_builder, "prepare_valid_images", return_value=[]),
                patch.object(video_builder, "render_video", side_effect=fake_render_news_mp4),
                patch.object(script_writer._advance_news_prefix_index, "__defaults__", (tmp_cta_state, True)),
                patch.object(realtime_app, "build_article_from_draft_package", side_effect=_wrapped_build),
            ):
                build_resp = client.post(
                    "/api/build-from-draft",
                    json={
                        "draft_id": d["draft_id"],
                        "title": "Giá xăng dầu 3/12 giảm sâu",
                        "narration_text": edited_narr,
                        "description_text": edited_desc,
                        "cta_question": edited_cta,
                        "hashtags_tiktok": ["#giaxangdau", "#xangdau", "#tintuc", "#xuhuong"],
                        "hashtags_fb": ["#giaxangdau", "#xangdau", "#tintuc"],
                    },
                )
                self.assertEqual(build_resp.status_code, 200)
                job_id = build_resp.json()["job"]["job_id"]

                deadline = time.time() + 5.0
                final_job = None
                while time.time() < deadline:
                    jobs_data = client.get("/api/jobs").json()["jobs"]
                    matched = [j for j in jobs_data if j["job_id"] == job_id]
                    if matched and matched[0]["status"] in ("done", "failed"):
                        final_job = matched[0]
                        break
                    time.sleep(0.05)

            self.assertIsNotNone(final_job)
            self.assertEqual(final_job["status"], "done", final_job.get("error"))
            self.assertTrue(Path(final_job["video_tiktok_path"]).exists())
            self.assertTrue(Path(final_job["video_fb_path"]).exists())
            tt_cap_txt = Path(final_job["caption_tiktok_path"]).read_text(encoding="utf-8")
            fb_cap_txt = Path(final_job["caption_fb_path"]).read_text(encoding="utf-8")
            self.assertIn("Giá xăng dầu 3/12 giảm sâu", tt_cap_txt)
            self.assertIn(edited_cta, tt_cap_txt)
            self.assertIn(edited_cta, fb_cap_txt)
            self.assertIn("Đã cập nhật số liệu chi tiết từ người biên tập.", fb_cap_txt)

        dash_html = realtime_app.dashboard_home().body.decode("utf-8")
        for ui_marker in ("Soạn Nháp &amp; Sửa", "Dựng Nhanh", "Cột trái", "Cột phải", "Ước tính", "Xuất 2 Video (TikTok + FB)"):
            self.assertIn(ui_marker, dash_html)

    def test_music_toggle_tiktok_and_alimiter_in_render_commands(self) -> None:
        captured_cmds: list[list[str]] = []

        class _FakeProc:
            returncode = 0
            stderr = ""

        def _capture_run(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            return _FakeProc()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            voice_p = tmp_p / "voice.mp3"
            ass_p = tmp_p / "subs.ass"
            slide_p = tmp_p / "slide.png"
            music_p = tmp_p / "bgm.mp3"
            for p in (voice_p, ass_p, slide_p, music_p):
                p.write_bytes(b"FAKE")

            with (
                patch.object(video_builder, "_rel_posix", side_effect=lambda p: Path(p).as_posix()),
                patch.object(gold_realtime, "_rel_posix", side_effect=lambda p: Path(p).as_posix()),
                patch.object(video_builder, "_find_music_tracks", return_value=[music_p]),
                patch.object(gold_realtime, "_find_music_tracks", return_value=[music_p]),
                patch.object(video_builder, "_find_background_clips", return_value=[]),
                patch.object(video_builder, "detect_video_encoder", return_value=("libx264", ["-c:v", "libx264"])),
                patch.object(gold_realtime, "detect_video_encoder", return_value=("libx264", ["-c:v", "libx264"])),
                patch.object(video_builder.subprocess, "run", side_effect=_capture_run),
                patch.object(gold_realtime.subprocess, "run", side_effect=_capture_run),
            ):
                base_cfg = {
                    "video": {
                        "width": 1080,
                        "height": 1920,
                        "fps": 30,
                        "enable_music": True,
                        "tiktok_disable_music": True,
                        "music_volume": 0.11,
                    }
                }
                # 1) TikTok muted by default, FB keeps music + alimiter
                video_builder.render_video(voice_p, ass_p, tmp_p / "video_tiktok.mp4", "huong_b", [], base_cfg, 5.0)
                video_builder.render_video(voice_p, ass_p, tmp_p / "video_fb.mp4", "huong_b", [], base_cfg, 5.0)
                # 2) TikTok with tiktok_disable_music=False gets music + alimiter
                cfg_tt_on = {"video": {**base_cfg["video"], "tiktok_disable_music": False}}
                video_builder.render_video(voice_p, ass_p, tmp_p / "video_tiktok.mp4", "huong_b", [], cfg_tt_on, 5.0)
                # 3) enable_music=False disables music for FB too
                cfg_off = {"video": {**base_cfg["video"], "enable_music": False}}
                video_builder.render_video(voice_p, ass_p, tmp_p / "video_fb.mp4", "huong_b", [], cfg_off, 5.0)
                # 4) Gold renderer: TikTok muted, FB gets music + alimiter
                gold_realtime._render_gold_mp4([slide_p], voice_p, ass_p, tmp_p / "video_tiktok.mp4", 5.0, base_cfg)
                gold_realtime._render_gold_mp4([slide_p], voice_p, ass_p, tmp_p / "video_fb.mp4", 5.0, base_cfg)

        def _fc(cmd: list[str]) -> str:
            return cmd[cmd.index("-filter_complex") + 1]

        self.assertNotIn("amix=", _fc(captured_cmds[0]))
        self.assertIn("amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]", _fc(captured_cmds[1]))
        self.assertIn("amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]", _fc(captured_cmds[2]))
        self.assertNotIn("amix=", _fc(captured_cmds[3]))
        self.assertNotIn("amix=", _fc(captured_cmds[4]))
        self.assertIn("amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]", _fc(captured_cmds[5]))

    def test_viettel_and_fpt_audio_normalized_to_48k_mono_pcm_wav(self) -> None:
        import shutil
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

            if has_ffmpeg:
                sample_mp3 = tmp_p / "source.mp3"
                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=440:duration=1.2",
                        "-ar",
                        "22050",
                        "-ac",
                        "2",
                        "-b:a",
                        "128k",
                        str(sample_mp3),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=20,
                )
                mp3_bytes = sample_mp3.read_bytes()
            else:
                mp3_bytes = b"ID3" + b"\x00" * 2048

            class _FakeAudioResp:
                status_code = 200
                headers = {"content-type": "audio/mpeg"}
                content = mp3_bytes
                text = ""

                def raise_for_status(self) -> None:
                    return None

            class _FakeFptPostResp:
                status_code = 200

                def raise_for_status(self) -> None:
                    return None

                def json(self) -> dict:
                    return {"async": "https://fake.fpt.ai/audio.mp3"}

            viettel_wav = tmp_p / "viettel_out.wav"
            fpt_wav = tmp_p / "fpt_out.wav"

            if has_ffmpeg:
                with patch.object(video_builder.requests, "post", return_value=_FakeAudioResp()):
                    v_events = video_builder._synthesize_viettel_ai("Xin chào Việt Nam.", viettel_wav, token="tok", voice="hn-quynhanh")
                with (
                    patch.object(video_builder.requests, "post", return_value=_FakeFptPostResp()),
                    patch.object(video_builder.requests, "get", return_value=_FakeAudioResp()),
                    patch.object(video_builder.time, "sleep", return_value=None),
                ):
                    f_events = video_builder._synthesize_fpt_ai("Xin chào Việt Nam.", fpt_wav, api_key="key", voice="banmai")

                self.assertTrue(v_events)
                self.assertTrue(f_events)
                for out_wav in (viettel_wav, fpt_wav):
                    self.assertTrue(out_wav.exists())
                    with wave.open(str(out_wav), "rb") as wf:
                        self.assertEqual(wf.getnchannels(), 1)
                        self.assertEqual(wf.getframerate(), 48000)
                        self.assertEqual(wf.getsampwidth(), 2)
                    self.assertEqual(list(tmp_p.glob("*_raw.mp3")), [])
            else:
                trim_calls: list[tuple[str, float]] = []
                ffmpeg_cmds: list[list[str]] = []

                def _fake_trim(src_path: Path, dst_wav: Path, tempo: float = 1.0, review_pitch_tempo: bool = False) -> None:
                    self.assertTrue(src_path.name.endswith("_raw.mp3"))
                    self.assertEqual(src_path.read_bytes(), mp3_bytes)
                    trim_calls.append((src_path.name, tempo))
                    _write_silence_wav(dst_wav, 1.0, sample_rate=48000)

                def _fake_ffmpeg(cmd, **kwargs):
                    ffmpeg_cmds.append(list(cmd))
                    _write_silence_wav(Path(cmd[-1]), 1.0, sample_rate=48000)

                with (
                    patch.object(video_builder.requests, "post", return_value=_FakeAudioResp()),
                    patch.object(video_builder, "_trim_wav_silence", side_effect=_fake_trim),
                    patch.object(video_builder.subprocess, "run", side_effect=_fake_ffmpeg),
                    patch.object(video_builder, "_build_sentence_events_from_audio", return_value=[{"start": 0.0, "end": 1.0, "text": "Xin chào Việt Nam."}]),
                ):
                    v_events = video_builder._synthesize_viettel_ai("Xin chào Việt Nam.", viettel_wav, token="tok", voice="hn-quynhanh")

                with (
                    patch.object(video_builder.requests, "post", return_value=_FakeFptPostResp()),
                    patch.object(video_builder.requests, "get", return_value=_FakeAudioResp()),
                    patch.object(video_builder.time, "sleep", return_value=None),
                    patch.object(video_builder, "_trim_wav_silence", side_effect=_fake_trim),
                    patch.object(video_builder.subprocess, "run", side_effect=_fake_ffmpeg),
                    patch.object(video_builder, "_build_sentence_events_from_audio", return_value=[{"start": 0.0, "end": 1.0, "text": "Xin chào Việt Nam."}]),
                ):
                    f_events = video_builder._synthesize_fpt_ai("Xin chào Việt Nam.", fpt_wav, api_key="key", voice="banmai")

                self.assertTrue(v_events)
                self.assertTrue(f_events)
                self.assertEqual(len(trim_calls), 2)
                self.assertTrue(all(t == 1.0 for _, t in trim_calls))
                self.assertEqual(len(ffmpeg_cmds), 2)
                for cmd in ffmpeg_cmds:
                    self.assertIn(video_builder._SOFT_COMP_AF, cmd)
                    self.assertIn("48000", cmd)
                    self.assertIn("1", cmd)
                    self.assertIn("pcm_s16le", cmd)
                self.assertEqual(list(tmp_p.glob("*_raw.mp3")), [])
                self.assertEqual(list(tmp_p.glob("*_trimmed.wav")), [])

    def test_tts_provider_selection_and_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            audio_p = tmp_p / "clip.wav"

            def _fake_viettel(safe_text, audio_path, token, voice="hn-quynhanh"):
                _write_silence_wav(audio_path, 0.5, sample_rate=48000)
                return [{"start": 0.0, "end": 0.5, "text": safe_text}]

            def _fake_fpt(safe_text, audio_path, api_key, voice="banmai"):
                _write_silence_wav(audio_path, 0.5, sample_rate=48000)
                return [{"start": 0.0, "end": 0.5, "text": safe_text}]

            # 1) preferred='viettel' logs provider=viettel
            cfg_vt = {"tts_provider": {"preferred": "viettel", "viettel_token": "tok_v", "fpt_api_key": "key_f"}}
            with (
                patch.object(video_builder, "_synthesize_viettel_ai", side_effect=_fake_viettel),
                patch.object(video_builder, "_synthesize_fpt_ai", side_effect=_fake_fpt),
                self.assertLogs(video_builder.logger, level="INFO") as cm_vt,
            ):
                asyncio.run(video_builder._synthesize_audio_clip("Xin chào.", "vi-VN-HoaiMyNeural", "+0%", audio_p, cfg_vt))
            self.assertTrue(any("TTS provider=viettel" in msg for msg in cm_vt.output))

            # 2) preferred='fpt' logs provider=fpt
            cfg_fpt = {"tts_provider": {"preferred": "fpt", "viettel_token": "tok_v", "fpt_api_key": "key_f"}}
            with (
                patch.object(video_builder, "_synthesize_viettel_ai", side_effect=_fake_viettel),
                patch.object(video_builder, "_synthesize_fpt_ai", side_effect=_fake_fpt),
                self.assertLogs(video_builder.logger, level="INFO") as cm_fpt,
            ):
                asyncio.run(video_builder._synthesize_audio_clip("Xin chào.", "vi-VN-HoaiMyNeural", "+0%", audio_p, cfg_fpt))
            self.assertTrue(any("TTS provider=fpt" in msg for msg in cm_fpt.output))

            # 3) preferred='edge' skips Viettel/FPT even when keys exist, and logs provider=edge
            class _FakeComm:
                def __init__(self, text, voice, **kwargs):
                    self.text = text

                async def stream(self):
                    yield {"type": "audio", "data": b"MP3" * 600}
                    yield {"type": "WordBoundary", "offset": 0, "duration": 5_000_000, "text": "Xin"}

            def _fake_expand(raw_mp3, events, sentences, out_mp3, **kwargs):
                _write_silence_wav(out_mp3, 0.5, sample_rate=48000)
                raw_mp3.unlink(missing_ok=True)
                return events

            cfg_edge = {"tts_provider": {"preferred": "edge", "viettel_token": "tok_v", "fpt_api_key": "key_f"}}
            video_builder.reset_edge_tts_circuit()
            with (
                patch.object(video_builder, "_synthesize_viettel_ai", side_effect=AssertionError("Must not call Viettel when edge selected")),
                patch.object(video_builder, "_synthesize_fpt_ai", side_effect=AssertionError("Must not call FPT when edge selected")),
                patch.object(video_builder.edge_tts, "Communicate", side_effect=_FakeComm),
                patch.object(video_builder, "_expand_edge_audio_pauses", side_effect=_fake_expand),
                self.assertLogs(video_builder.logger, level="INFO") as cm_edge,
            ):
                asyncio.run(video_builder._synthesize_audio_clip("Xin chào.", "vi-VN-NamMinhNeural", "+0%", audio_p, cfg_edge))
            self.assertTrue(any("TTS provider=edge" in msg and "vi-VN-NamMinhNeural" in msg for msg in cm_edge.output))

    def test_soft_tiktok_cta_and_empty_prefix_support(self) -> None:
        tt_prefixes = script_writer._DEFAULT_PLATFORM_NEWS_CTA["tiktok"]["news_prefixes"]
        for p in tt_prefixes:
            self.assertNotIn("bấm dấu cộng", p.lower())
        for p in self.cfg["cta"]["tiktok"]["news_prefixes"]:
            self.assertNotIn("bấm dấu cộng", p.lower())

        empty_cfg = {"cta": {"tiktok": {"news_prefixes": []}}}
        cta_only_q = script_writer._compose_platform_cta(
            "bạn nghĩ sao về thông tin này?",
            platform="tiktok",
            prefix_idx=0,
            cfg=empty_cfg,
        )
        self.assertEqual(cta_only_q, "Bạn nghĩ sao về thông tin này?")

    def test_dashboard_audio_controls_and_runtime_override(self) -> None:
        base_cfg = load_config()
        edge_nm = realtime_app._apply_runtime_audio_options(base_cfg, voice_preset="edge_namminh", tiktok_disable_music=False)
        self.assertEqual(edge_nm["tts_provider"]["preferred"], "edge")
        self.assertEqual(edge_nm["voice"]["huong_b"], "vi-VN-NamMinhNeural")
        self.assertEqual(edge_nm["voice"]["gold"], "vi-VN-NamMinhNeural")
        self.assertFalse(edge_nm["video"]["tiktok_disable_music"])

        # Explicit preferred='edge' overrides TTS_PREFERRED env var
        with patch.dict("os.environ", {"TTS_PREFERRED": "viettel"}):
            keys = video_builder._resolve_runtime_keys(edge_nm)
            self.assertEqual(keys["preferred_tts"], "edge")

        vt_cfg = realtime_app._apply_runtime_audio_options(base_cfg, voice_preset="viettel", tiktok_disable_music=True)
        self.assertEqual(vt_cfg["tts_provider"]["preferred"], "viettel")
        self.assertTrue(vt_cfg["video"]["tiktok_disable_music"])

        fpt_cfg = realtime_app._apply_runtime_audio_options(base_cfg, voice_preset="fpt", tiktok_disable_music=True)
        self.assertEqual(fpt_cfg["tts_provider"]["preferred"], "fpt")

        # Verify /api/build-gold forwards runtime config to build_gold_video_package
        received_cfgs: list[dict] = []

        def _fake_gold_build(cfg=None, gold_data=None):
            received_cfgs.append(cfg)
            return {"out_dir": "D:\\out\\gold", "video_path": "D:\\out\\gold\\video_tiktok.mp4"}

        client = TestClient(realtime_app.app)
        with patch.object(realtime_app, "build_gold_video_package", side_effect=_fake_gold_build):
            resp = client.post("/api/build-gold", json={"voice_preset": "edge_namminh", "tiktok_disable_music": True})
            self.assertEqual(resp.status_code, 200)
            deadline = time.time() + 5.0
            while time.time() < deadline and not received_cfgs:
                time.sleep(0.05)

        self.assertEqual(len(received_cfgs), 1)
        self.assertEqual(received_cfgs[0]["tts_provider"]["preferred"], "edge")
        self.assertEqual(received_cfgs[0]["voice"]["gold"], "vi-VN-NamMinhNeural")
        self.assertTrue(received_cfgs[0]["video"]["tiktok_disable_music"])

        dash_html = realtime_app.dashboard_home().body.decode("utf-8")
        for marker in (
            'id="voicePreset"',
            "Edge HoaiMy",
            "Edge NamMinh",
            "Viettel AI",
            "FPT.AI",
            'id="tiktokDisableMusic"',
            "Xuất TikTok không nhạc nền",
        ):
            self.assertIn(marker, dash_html)


    def test_article_body_locked_images_captions_and_og_fallback(self) -> None:
        html_three_body = """<!doctype html><html><head>
        <meta property="og:title" content="Tin mẫu kiểm tra ảnh">
        <meta property="og:image" content="https://cdn.example.com/og-cover.jpg">
        </head><body>
        <h1>Tin mẫu kiểm tra ảnh</h1>
        <div class="sidebar-2"><img src="https://cdn.example.com/sidebar.jpg" alt="Sidebar"></div>
        <div class="box-tin-lien-quan"><img src="https://cdn.example.com/related.jpg" alt="Related"></div>
        <div class="ads"><img src="https://cdn.example.com/ad.jpg" alt="Ads"></div>
        <article class="item-news"><img src="https://cdn.example.com/list-item.jpg" alt="Item"></article>
        <div class="sidebar-1">
          <article class="fck_detail">
            <div class="inner-wrap">
              <p class="description">Đây là đoạn sapo bài viết tiếng Việt đầy đủ thông tin quan trọng.</p>
            </div>
            <img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" alt="Pixel">
            <figure>
              <picture>
                <source data-srcset="https://i1-vnexpress.vnecdn.net/2026/12/a.jpg?w=680&amp;q=80&amp;s=sig1 680w, https://i1-vnexpress.vnecdn.net/2026/12/a.jpg?w=1020&amp;q=90&amp;s=sig2 1020w">
                <img src="https://i1-vnexpress.vnecdn.net/2026/12/a.jpg?w=680&amp;s=sig1" alt="Alt fallback A">
              </picture>
              <figcaption><p class="Image">Chú thích hình ảnh một về sân bay Long Thành.</p></figcaption>
            </figure>
            <div><figure>
              <img src="https://dantricdn.com/thumb_w/680/photo-b.jpg" alt="Nhân vật B phát biểu">
            </figure></div>
            <figure>
              <img data-lazy-src="https://cdn.example.com/photo-c.jpg" alt="Alt C">
              <figcaption>Toàn cảnh nhà ga T3 Tân Sơn Nhất sáng nay.</figcaption>
            </figure>
            <p>Đoạn thân bài đầy đủ thông tin để kiểm tra không bị lẫn chú thích ảnh vào paragraphs.</p>
          </article>
        </div>
        </body></html>"""

        class _FakeResp:
            status_code = 200
            apparent_encoding = "utf-8"
            encoding = "utf-8"
            text = html_three_body

            def raise_for_status(self) -> None:
                return None

        with patch.object(collector.requests, "get", return_value=_FakeResp()):
            det = collector.fetch_article_details("https://vnexpress.net/test-anh-123.html", timeout=10)

        self.assertEqual(len(det["images"]), 3)
        self.assertIn("w=1020", det["images"][0])
        self.assertNotIn("https://cdn.example.com/sidebar.jpg", det["images"])
        self.assertNotIn("https://cdn.example.com/related.jpg", det["images"])
        self.assertNotIn("https://cdn.example.com/ad.jpg", det["images"])
        self.assertNotIn("https://cdn.example.com/list-item.jpg", det["images"])
        self.assertNotIn("https://cdn.example.com/og-cover.jpg", det["images"])
        self.assertFalse(any(u.startswith("data:image/") for u in det["images"]))
        self.assertEqual(det["image_meta"][0]["caption"], "Chú thích hình ảnh một về sân bay Long Thành.")
        self.assertEqual(det["image_meta"][1]["caption"], "Nhân vật B phát biểu")
        self.assertEqual(det["image_meta"][2]["caption"], "Toàn cảnh nhà ga T3 Tân Sơn Nhất sáng nay.")
        joined_paras = " ".join(det["paragraphs"])
        self.assertNotIn("Chú thích hình ảnh một", joined_paras)
        self.assertNotIn("Toàn cảnh nhà ga T3", joined_paras)

        # < 2 body images -> auto-expand to >= 400px non-sidebar page images, then og:image at the END
        html_one_body = """<html><head>
        <meta property="og:image" content="https://cdn.example.com/og-last.jpg">
        </head><body>
        <h1>Tiêu đề bài báo</h1>
        <div class="sidebar-2"><img src="https://cdn.example.com/side-blocked.jpg" width="800"></div>
        <div><img src="https://cdn.example.com/tiny-thumb.jpg" width="250"></div>
        <div><img src="https://cdn.example.com/extra-valid.jpg" width="720" alt="Ảnh mở rộng"></div>
        <div class="detail-content">
          <img src="https://cdn.example.com/body-only.jpg" alt="Ảnh trong thân bài">
          <p>Nội dung tiếng Việt đủ dài để kiểm tra fallback ảnh đại diện ở cuối danh sách.</p>
        </div>
        </body></html>"""

        class _FakeRespOne(_FakeResp):
            text = html_one_body

        with patch.object(collector.requests, "get", return_value=_FakeRespOne()):
            det_one = collector.fetch_article_details("https://dantri.com.vn/test-1.htm", timeout=10)

        self.assertEqual(
            det_one["images"],
            [
                "https://cdn.example.com/body-only.jpg",
                "https://cdn.example.com/extra-valid.jpg",
                "https://cdn.example.com/og-last.jpg",
            ],
        )

        # No article body container -> fallback to page images (still blocking sidebar/ads)
        html_no_body = """<html><body>
        <div class="sidebar"><img src="https://cdn.example.com/side.jpg"></div>
        <div class="ads-top"><img src="https://cdn.example.com/banner-ad.jpg"></div>
        <div><img src="https://cdn.example.com/page-img.jpg" alt="Ảnh fallback trang"></div>
        <p>Nội dung tiếng Việt thông thường khi trang không có container thân bài.</p>
        </body></html>"""

        class _FakeRespNoBody(_FakeResp):
            text = html_no_body

        with patch.object(collector.requests, "get", return_value=_FakeRespNoBody()):
            det_nb = collector.fetch_article_details("https://example.com/no-body", timeout=10)

        self.assertEqual(det_nb["images"], ["https://cdn.example.com/page-img.jpg"])

    def test_upgrade_cdn_url_and_download_fallback(self) -> None:
        # Signed vnecdn.net URLs MUST remain untouched (prevent HTTP 401)
        signed_vne = "https://i1-vnexpress.vnecdn.net/2026/a.jpg?w=680&q=85&dpr=1&s=abcXYZ"
        self.assertEqual(collector._upgrade_cdn_image_url(signed_vne), signed_vne)
        signed_q = "https://i1-vnexpress.vnecdn.net/2026/b.jpg?s=onlysig&w=680"
        self.assertEqual(collector._upgrade_cdn_image_url(signed_q), signed_q)

        # Unsigned CDNs strip /thumb_w/ and /resize_w/
        self.assertEqual(
            collector._upgrade_cdn_image_url("https://icdn.dantricdn.com/thumb_w/680/abc/photo.jpg"),
            "https://icdn.dantricdn.com/abc/photo.jpg",
        )
        self.assertEqual(
            collector._upgrade_cdn_image_url("https://kenh14cdn.com/resize_w/640/abc/photo.jpg"),
            "https://kenh14cdn.com/abc/photo.jpg",
        )
        self.assertEqual(
            collector._upgrade_cdn_image_url("https://cafefcdn.com/thumb_w/680/abc/photo.jpg"),
            "https://cafefcdn.com/abc/photo.jpg",
        )

        # Download falls back to original URL when upgraded unsigned CDN URL returns 404
        orig_url = "https://icdn.dantricdn.com/thumb_w/680/2026/test.jpg"
        called_urls: list[str] = []
        fake_bytes = b"\xff\xd8\xff" + b"x" * 5000

        class _Resp:
            def __init__(self, status_code: int, url: str, content: bytes = b"") -> None:
                self.status_code = status_code
                self.url = url
                self.content = content
                self.headers = {"content-type": "image/jpeg"}

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

        def _fake_get(url: str, headers=None, timeout=10):
            called_urls.append(url)
            if "/thumb_w/680/" not in url:
                return _Resp(404, url, b"")
            return _Resp(200, url, fake_bytes)

        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(video_builder.requests, "get", side_effect=_fake_get),
            patch.object(video_builder, "get_image_dimensions", return_value=(900, 600)),
            patch.object(video_builder, "_is_text_table_image", return_value=False),
        ):
            res = video_builder._download_validated_url(
                url=orig_url,
                target_stem=Path(td) / "img_0",
                seen_hashes=set(),
                min_width=600,
                min_height=300,
                max_portrait_aspect=1.65,
            )

        self.assertIsNotNone(res)
        self.assertEqual(len(called_urls), 2)
        self.assertEqual(called_urls[0], "https://icdn.dantricdn.com/2026/test.jpg")
        self.assertEqual(called_urls[1], orig_url)

    def test_prepare_valid_images_adaptive_width_resolution_and_caption_order(self) -> None:
        meta_dims = {
            "https://cdn.example.com/a.jpg": (800, 600),
            "https://cdn.example.com/b.jpg": (1200, 800),
            "https://cdn.example.com/c.jpg": (1000, 700),
            "https://cdn.example.com/d.jpg": (650, 450),
        }

        def _fake_dl(url, target_stem, seen_hashes, min_width, min_height, max_portrait_aspect, timeout=10):
            w, h = meta_dims[url]
            if w < min_width:
                return None
            p = target_stem.with_suffix(".jpg")
            p.write_bytes(url.encode("utf-8"))
            seen_hashes.add(url)
            return p, w, h

        with tempfile.TemporaryDirectory() as td, patch.object(video_builder, "_download_validated_url", side_effect=_fake_dl):
            # Case 1: >= 3 images at >= 750px -> drops 650px image; orders by caption match to script sentences
            imgs = video_builder.prepare_valid_images(
                image_urls=list(meta_dims.keys()),
                job_temp_dir=Path(td),
                min_width=750,
                max_images=6,
                max_portrait_aspect=1.65,
                image_meta=[
                    {"url": "https://cdn.example.com/a.jpg", "caption": "Đoàn tàu metro Bến Thành chạy thử"},
                    {"url": "https://cdn.example.com/b.jpg", "caption": "Khung cảnh khác không liên quan"},
                    {"url": "https://cdn.example.com/c.jpg", "caption": "Hành khách ga Suối Tiên đông đúc"},
                    {"url": "https://cdn.example.com/d.jpg", "caption": "Ảnh nhỏ 650px"},
                ],
                script_text="Sáng nay tàu metro Bến Thành vận hành thử nghiệm. Sau đó hành khách ga Suối Tiên trải nghiệm thực tế.",
                fallback_min_width=600,
            )
            self.assertEqual([w for _, w, _ in imgs], [800, 1000, 1200])

            # Case 2: < 3 images at >= 750px -> lowers threshold to 600px
            fb_dir = Path(td) / "fb"
            fb_dir.mkdir(exist_ok=True)
            two_urls = ["https://cdn.example.com/b.jpg", "https://cdn.example.com/d.jpg"]
            imgs_fb = video_builder.prepare_valid_images(
                image_urls=two_urls,
                job_temp_dir=fb_dir,
                min_width=750,
                max_images=6,
                max_portrait_aspect=1.65,
                fallback_min_width=600,
            )
            self.assertEqual([w for _, w, _ in imgs_fb], [1200, 650])

            # Case 3: high-res pruning keeps largest width*height when exceeding max_images
            prune_dir = Path(td) / "prune"
            prune_dir.mkdir(exist_ok=True)
            imgs_pruned = video_builder.prepare_valid_images(
                image_urls=["https://cdn.example.com/a.jpg", "https://cdn.example.com/b.jpg", "https://cdn.example.com/c.jpg"],
                job_temp_dir=prune_dir,
                min_width=750,
                max_images=2,
                max_portrait_aspect=1.65,
            )
            self.assertEqual([w for _, w, _ in imgs_pruned], [1200, 1000])

    def test_render_video_sharpness_anti_head_chop_and_overlay(self) -> None:
        captured_cmds: list[list[str]] = []

        def _fake_run(cmd, cwd=None, capture_output=True, text=True, encoding="utf-8", errors="replace"):
            captured_cmds.append(list(cmd))

            class _Proc:
                returncode = 0
                stderr = ""

            return _Proc()

        with tempfile.TemporaryDirectory(dir=video_builder.TEMP_DIR) as td:
            tmp_p = Path(td)
            voice_p = tmp_p / "voice.wav"
            ass_p = tmp_p / "sub.ass"
            img_land = tmp_p / "land.jpg"
            img_port = tmp_p / "port.jpg"
            voice_p.write_bytes(b"RIFF")
            ass_p.write_text("[Script Info]\n", encoding="utf-8")
            img_land.write_bytes(b"img")
            img_port.write_bytes(b"img")

            with (
                patch.object(video_builder, "_find_background_clips", return_value=[]),
                patch.object(video_builder, "_find_music_tracks", return_value=[]),
                patch.object(video_builder, "detect_video_encoder", return_value=("libx264", ["-c:v", "libx264"])),
                patch.object(video_builder.subprocess, "run", side_effect=_fake_run),
            ):
                video_builder.render_video(
                    voice_path=voice_p,
                    ass_path=ass_p,
                    output_mp4=tmp_p / "video_fb.mp4",
                    track="huong_b",
                    valid_images=[(img_land, 1200, 800), (img_port, 800, 1100)],
                    cfg=self.cfg,
                    voice_dur=10.0,
                )

        self.assertEqual(len(captured_cmds), 1)
        cmd = captured_cmds[0]
        fc = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("crop=iw*0.96:ih*0.96:iw*0.02:ih*0.02", fc)
        self.assertIn("unsharp=5:5:0.45:3:3:0.0", fc)
        self.assertIn("overlay=(W-w)/2:(H-h)/2-35:shortest=1", fc)
        # Portrait segment (index 1, 800x1100 -> ratio 1.375 >= 0.85) must pin pan_y to 0.25
        self.assertIn(";[fg_raw1]crop=", fc)
        seg1 = fc.split(";[fg_raw1]crop=")[1].split("[vseg1]")[0]
        self.assertIn("y='(ih-ih/zoom)*0.25'", seg1)
        # Landscape segment (index 0, 1200x800 -> ratio 0.667 < 0.85) keeps centered pan_y
        seg0 = fc.split(";[fg_raw0]crop=")[1].split("[vseg0]")[0]
        self.assertNotIn("y='(ih-ih/zoom)*0.25'", seg0)

        # Single valid image still renders Ken Burns loop even when background clips exist
        captured_cmds.clear()
        with tempfile.TemporaryDirectory(dir=video_builder.TEMP_DIR) as td:
            tmp_p = Path(td)
            voice_p = tmp_p / "voice.wav"
            ass_p = tmp_p / "sub.ass"
            img_one = tmp_p / "single.jpg"
            bg_mp4 = tmp_p / "bg.mp4"
            voice_p.write_bytes(b"RIFF")
            ass_p.write_text("[Script Info]\n", encoding="utf-8")
            img_one.write_bytes(b"img")
            bg_mp4.write_bytes(b"bg")
            with (
                patch.object(video_builder, "_find_background_clips", return_value=[bg_mp4]),
                patch.object(video_builder, "_find_music_tracks", return_value=[]),
                patch.object(video_builder, "detect_video_encoder", return_value=("libx264", ["-c:v", "libx264"])),
                patch.object(video_builder.subprocess, "run", side_effect=_fake_run),
            ):
                video_builder.render_video(
                    voice_path=voice_p,
                    ass_path=ass_p,
                    output_mp4=tmp_p / "video_single.mp4",
                    track="huong_b",
                    valid_images=[(img_one, 680, 450)],
                    cfg=self.cfg,
                    voice_dur=10.0,
                )
        self.assertEqual(len(captured_cmds), 1)
        fc_single = captured_cmds[0][captured_cmds[0].index("-filter_complex") + 1]
        self.assertIn("zoompan=", fc_single)
        self.assertIn("concat=n=2:v=1:a=0[vbase]", fc_single)


if __name__ == "__main__":
    unittest.main()

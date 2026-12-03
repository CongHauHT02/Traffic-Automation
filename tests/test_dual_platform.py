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

from modules import load_config, resolve_export_platforms
from modules import gold_realtime, script_writer, video_builder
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


if __name__ == "__main__":
    unittest.main()

# Auto Shorts Tool — Realtime Live-Radar & 1-Click Video (Chi phí 0đ)

Hệ thống sản xuất video ngắn dọc `9:16` (`1080x1920`) theo kiến trúc **Realtime (thời gian thực)** chạy cục bộ tại `http://127.0.0.1:8765`, chi phí **0đ** (KHÔNG dùng API key trả phí):

- **Không khung giờ cứng, không Task Scheduler, không mở Excel đánh dấu `x`**: Mở dashboard bất cứ lúc nào rảnh để xem **Giá vàng ngay phút này** + **Tin/Hashtag vừa bùng nổ** và bấm **1 nút** xuất video ngay.
- **Thẻ Giá vàng Realtime (`modules/gold_realtime.py`)**:
  - Lấy trực tiếp giá vàng miếng **SJC** (`sjc.com.vn` JSON) + vàng nhẫn **9999** (`SJC`, `PNJ`, `DOJI`, `Bảo Tín Minh Châu` với fallback **24h / Webgia / CafeF**), đối chiếu biến động trong `data/gold_snapshots.json` và gắn cảnh báo **`BIẾN ĐỘNG MẠNH`** khi tăng/giảm `>= 300.000đ/lượng`.
  - Render **3 slide 1080x1920** sắc nét bằng HTML/CSS + Playwright (nền navy `#0B1120`, chữ vàng `#F5C542`, tôn trọng safe-zone `180px` trên / `420px` dưới) kèm kịch bản súc tích `22–28s` (`60–80` từ) xuất thẳng vào `output/YYYY-MM-DD/HHMM_gia_vang/`.
- **Radar Xu hướng Realtime (`modules/realtime_radar.py`)**:
  - **Google Trends VN**: tính chính xác tuổi theo phút (`"18 phút trước"`, `"2 giờ trước"`), ưu tiên tin nóng trong `1–6` giờ (tối đa `12h`, `approx_traffic >= 2000`), lọc `config/blacklist.txt` và phân loại **`Gắn link Affiliate`** / **`Kéo view / Follow`**.
  - **TikTok Creative Center VN (Playwright 0đ)**: bắt Top Hashtag đang tăng (`is_promoted` bị loại bỏ) + âm thanh thịnh hành.
- **Trợ lý Clip AI & Hậu kỳ 1-Click (`modules/ai_trend_helper.py`)**:
  - Gợi ý **3 ý tưởng clip AI ngay lúc này** (Viggle AI, Kling/Hailuo/Dreamina, Hài/Đố vui) kèm prompt tiếng Anh 1-click Copy.
  - Chuẩn hóa clip `.mp4` từ Viggle/Kling/Dreamina về `1080x1920` 30fps, giữ nguyên âm thanh gốc và gắn thanh `TopHook` 2 dòng -> `output/YYYY-MM-DD/HHMM_ai_trend/video.mp4`.
- **Giọng nữ tự nhiên khóa cứng & Kịch bản chuẩn sự thật**:
  - Khóa mặc định **`vi-VN-HoaiMyNeural`** (`edge-tts`, `rate="+0%"`, không `pitch`, không hạ tông bass, nghỉ `0.28s`/`0.45s`, `acompressor threshold=-18dB:ratio=2.5`). Xóa hẳn Piper TTS và đặt `"allow_gtts_fallback": false`.
  - Mặc định `"script_mode": "extractive"` chống AI bịa đặt; tự chuẩn hóa thuật ngữ vàng (`SJC -> ét gi xi`, `PNJ -> pi en gi`, `DOJI -> đô gi`, `9999 -> bốn số chín`, `triệu đồng/lượng -> triệu đồng mỗi lượng`), giờ `HH:MM`, ngày tháng `1/12`, `30/4`, `1/5`, `2/9`, `10/3 âm lịch`...
  - Bài báo có `>= 2` ảnh thật đạt chuẩn sẽ chỉ xoay vòng bộ ảnh thật (Ken Burns xen kẽ), không gọi stock ngoại lai từ Openverse/Wikimedia.

---

## 1. Cấu trúc chính

```text
auto_shorts_tool/
├── realtime_app.py             # Dashboard cục bộ FastAPI + Uvicorn (http://127.0.0.1:8765)
├── run_realtime.bat            # Bấm đúp để khởi chạy Dashboard & mở trình duyệt
├── auto_shorts.py              # CLI nhanh (--radar-now, --gold-now, --url ... --trend ...)
├── config/
│   ├── config.json             # Cấu hình voice HoaiMyNeural, extractive, video 1080x1920
│   ├── blacklist.txt           # Lọc chính trị, chiến sự, y tế nặng, PR bất động sản
│   └── affiliate_catalog.json  # Danh mục sản phẩm & link Affiliate
├── modules/
│   ├── gold_realtime.py        # Giá vàng Realtime SJC/9999 + 3 slide Playwright + MP4 builder
│   ├── realtime_radar.py       # Radar Google Trends VN (tính phút/giờ) + TikTok CC
│   ├── ai_trend_helper.py      # 3 prompt clip AI + Hậu kỳ 9:16 cho clip Viggle/Kling
│   ├── collector.py            # Bóc nội dung sạch & ảnh từ URL + RSS dự phòng
│   ├── script_writer.py        # Kịch bản extractive + chuẩn hóa TTS vàng/giờ/ngày
│   └── video_builder.py        # edge-tts HoaiMyNeural + ASS subtitles + FFmpeg
├── assets/fonts/               # Font BeVietnamPro-ExtraBold.ttf đóng gói sẵn
├── data/                       # history.db, gold_snapshots.json, realtime_state.json
├── output/                     # Thành phẩm: output/YYYY-MM-DD/<folder>/video.mp4 & caption.txt
└── temp/                       # Tự dọn sạch sau mỗi video
```

---

## 2. Cài đặt lần đầu (Windows `.venv`)

1. Cài **Python 3.10+** và **FFmpeg (`winget install Gyan.FFmpeg`)**.
2. Cài thư viện & trình duyệt Playwright vào `.venv`:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip install -r requirements.txt
   .\.venv\Scripts\playwright install chromium
   ```
3. *(Tùy chọn)* Thêm nhạc nền `.mp3` không bản quyền vào `music/`, video nền `.mp4` dự phòng vào `backgrounds/`, và cập nhật link Affiliate trong `config/affiliate_catalog.json`.

---

## 3. Cách sử dụng hằng ngày

### Cách 1 (Khuyên dùng): Dashboard Realtime 1-Click
- Nhấp đúp **`run_realtime.bat`** (hoặc chạy `.\.venv\Scripts\python.exe realtime_app.py`).
- Trình duyệt mở **`http://127.0.0.1:8765`**:
  - Bấm **`Tạo Video Giá Vàng Ngay`** khi thấy vàng biến động -> xuất `output/YYYY-MM-DD/HHMM_gia_vang/video.mp4`.
  - Bấm **`Dựng Video Ngay`** cạnh xu hướng đang nổ (hoặc dán link bất kỳ bài báo nào) -> xuất video kèm `caption.txt`.
  - Vào tab **Trend TikTok & Ý tưởng Clip AI** để copy prompt Viggle/Kling và upload file `.mp4` thô để **`Hậu kỳ 9:16 Ngay`**.

### Cách 2: Lệnh CLI nhanh
```powershell
.\.venv\Scripts\python.exe auto_shorts.py --radar-now
.\.venv\Scripts\python.exe auto_shorts.py --gold-now
.\.venv\Scripts\python.exe auto_shorts.py --url "https://vnexpress.net/..." --trend "từ khóa"
```

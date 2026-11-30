# Auto Shorts Tool (Traffic Automation - Chi phí 0đ)

Hệ thống tự động sản xuất video ngắn dọc `9:16` (`1080x1920`) tối ưu cho **TikTok, Facebook Reels và YouTube Shorts** với chi phí vận hành **0đ**:
- Thu thập tin/mẹo tiếng Việt từ RSS công khai & Google Trends VN, tự lọc từ khóa rủi ro (`blacklist.txt`) và chống trùng bài bằng SQLite (`data/history.db`).
- Viết lại kịch bản `85–125` từ theo 2 hướng (**Hướng A**: Mẹo vặt/Đời sống/Công nghệ gắn Affiliate; **Hướng B**: Tin hot/Giải trí kéo reach & follow), tự chuẩn hóa cách đọc tiếng Việt cho TTS (`TP.HCM`, `VNeID`, `CCCD`, `BHXH`, `PGS`, `BS`, `3.000W`, `29-11`, `5 triệu đồng/lượng`...) và tách riêng `caption.txt`.
- Hỗ trợ chạy **Hybrid 2 máy**:
  - **PC có GPU (ví dụ GTX 1060 + 16GB RAM):** Tự dùng `Ollama` (`qwen2.5:3b`, `keep_alive: 0` để xả VRAM) và render GPU `h264_nvenc` (nếu khả dụng).
  - **Laptop 8GB RAM không GPU:** Tự dùng chế độ `template` siêu nhẹ và render CPU `libx264 -preset veryfast`.
- Tự động lấy ảnh bài gốc (`>= 600px`, cắt viền bỏ logo), chạy hiệu ứng **Ken Burns** đổi ảnh mỗi `5.5` giây trên nền mờ `9:16`, gắn hộp tiêu đề `TopHook`, phụ đề tiếng Việt chuẩn font `Be Vietnam Pro ExtraBold` theo từng cụm `2–4` từ tách theo dấu câu, chuẩn hóa giọng đọc (`loudnorm`) và trộn nhạc nền (`normalize=0`, `fade-out` cuối video).

---

## 1. Cấu trúc thư mục

```text
auto_shorts_tool/
├── auto_shorts.py              # Script điều phối chạy 1-click chính
├── config/
│   ├── config.json             # Cấu hình profile (auto/pc/laptop), RSS URLs, tỷ lệ mix, video
│   ├── blacklist.txt           # Từ khóa nhạy cảm/rủi ro/hành chính để lọc bỏ
│   └── affiliate_catalog.json  # Danh mục sản phẩm & link Affiliate tự khớp cho Hướng A
├── assets/
│   └── fonts/                  # Đóng gói sẵn BeVietnamPro-ExtraBold.ttf cho FFmpeg
├── modules/
│   ├── collector.py            # Module 1: Cào RSS/Trends + lọc blacklist + ảnh + SQLite history
│   ├── script_writer.py        # Module 2: Chuẩn hóa TTS + Ollama/Template + caption.txt
│   └── video_builder.py        # Module 3: edge-tts/gTTS + ASS subtitles + Ken Burns + FFmpeg
├── backgrounds/
│   ├── meo_vat/                # (Tùy chọn) Video nền .mp4 cho Hướng A
│   └── tin_hot/                # (Tùy chọn) Video nền .mp4 cho Hướng B
├── music/                      # Thả 3–5 file nhạc nền .mp3 không bản quyền vào đây
├── data/                       # Lưu history.db (trạng thái pending/done/failed)
├── temp/                       # File tạm trong lúc render (tự xóa sau mỗi video)
├── logs/                       # Nhật ký chạy run.log
└── output/                     # Thành phẩm theo ngày: output/YYYY-MM-DD/<ten_video>/ (video.mp4 + caption.txt)
```

---

## 2. Yêu cầu cài đặt (chỉ làm 1 lần trên mỗi máy)

1. **Python 3.10+**
2. **FFmpeg & FFprobe** đã có trong `PATH`:
   - **Windows (PowerShell):**
     ```powershell
     winget install Gyan.FFmpeg
     ```
     *(Sau khi cài, mở lại cửa sổ PowerShell/Terminal mới để nhận `PATH`.)*
   - **macOS (Terminal):**
     ```bash
     brew install ffmpeg
     ```
3. *(Tùy chọn cho PC có GPU)* **Ollama local:** Cài [Ollama](https://ollama.com/) và kéo model nhẹ `qwen2.5:3b`:
   ```powershell
   ollama pull qwen2.5:3b
   ```
   Khi chạy `auto_shorts.py` với `"profile": "auto"` trong `config/config.json`, tool tự nhận diện Ollama nếu đang chạy trên PC; nếu không có Ollama (như trên Laptop 8GB), tool tự chuyển sang chế độ `template` siêu nhẹ.

---

## 3. Tải mã nguồn & Chuẩn bị trước khi chạy

```bash
git clone https://github.com/CongHauHT02/Traffic-Automation.git
cd Traffic-Automation
```

1. **Thêm nhạc nền (khuyên dùng):** Tải `3–5` file `.mp3` không bản quyền (từ YouTube Audio Library hoặc Pixabay Music) thả vào thư mục `music/`.
2. **Thêm video nền dự phòng (tùy chọn):** Thả clip `.mp4` dọc/ngang không bản quyền vào `backgrounds/meo_vat/` và `backgrounds/tin_hot/` (dùng khi bài báo không có ảnh đạt chuẩn `>= 600px`).
3. **Điền link Affiliate thật:** Mở `config/affiliate_catalog.json` và thay các link mẫu `THAY_LINK_...` bằng link Affiliate của bạn (nếu bài Hướng A không khớp rõ nhóm sản phẩm nào, tool sẽ giữ CTA hỏi tương tác chung và ghi chú `[Chưa khớp sản phẩm...]` trong `caption.txt`).
4. **Tùy chỉnh thông số (nếu cần):** Mở `config/config.json` để chỉnh `video_count`, `mix_ratio` (`huong_a` / `huong_b`), danh sách `rss_sources` hoặc `profile` (`"auto"`, `"pc"`, `"laptop"`).

---

## 4. Cách chạy

### Chạy 1-click hằng ngày
- **Trên Windows:** Nhấp đúp **`run_windows.bat`** (tự tạo `.venv`, cài thư viện trong `requirements.txt` và chạy `auto_shorts.py`).
  Hoặc chạy trực tiếp bằng PowerShell:
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\pip install -r requirements.txt
  .\.venv\Scripts\python.exe auto_shorts.py
  ```
- **Trên macOS:**
  ```bash
  chmod +x run_macos.sh
  ./run_macos.sh
  ```

Thành phẩm mỗi ngày nằm gọn trong **`output/YYYY-MM-DD/<ten_video>/`**, mỗi thư mục gồm **`video.mp4`** và **`caption.txt`**.

### Chạy kiểm tra riêng từng module
```powershell
.\.venv\Scripts\python.exe -m modules.collector
.\.venv\Scripts\python.exe -m modules.script_writer
.\.venv\Scripts\python.exe -m modules.video_builder
```

---

## 5. Lưu ý vận hành 15 phút/ngày & Đồng bộ 2 máy

- **Chính sách link Affiliate theo nền tảng:**
  - **TikTok:** Gắn **Giỏ hàng vàng** (khi đủ điều kiện) hoặc điều hướng về **Link Bio**.
  - **Facebook Reels:** Ghim link Affiliate rút gọn + tên sản phẩm ở **bình luận đầu tiên**.
  - **YouTube Shorts:** Không hỗ trợ link bấm được trong bình luận/mô tả Shorts — dùng bình luận ghim để kéo thảo luận và điều hướng sang **Link Bio của kênh** hoặc **Video liên quan (Related Video)**.
- **Đồng bộ giữa PC ở nhà và Laptop đi xa:** Vì `data/history.db` không đẩy lên Git (đã đưa vào `.gitignore`), nếu bạn chạy xen kẽ cả PC và Laptop cho cùng 1 kênh, hãy copy/đồng bộ thư mục `data/` (qua Google Drive/OneDrive) để 2 máy không dựng trùng bài cũ.

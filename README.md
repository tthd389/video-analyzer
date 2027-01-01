# 🎬 Video Analyzer — Phân tích video để sản xuất nội dung

Ném vào một file video → nhận báo cáo **Research Video** (giữ nguyên 12 cột theo mẫu: sản phẩm · bối cảnh · nhóm chính/phụ · hook 3 giây · vấn đề nội dung · cách thể hiện · điểm thu hút · sản phẩm xuất hiện (cách thức + giây) · yếu tố chốt đơn · nhận định) + **Key Win · gợi ý hook thay thế · đề xuất áp dụng vào sản xuất**.

## Cài đặt (cho người mới / máy sạch)

Yêu cầu: **Python 3.10–3.12** (có `pip`), **FFmpeg + ffprobe** trong PATH, và **Chrome/Edge** nếu muốn xuất PDF.

```powershell
git clone https://github.com/tthd389/video-analyzer.git
cd video-analyzer
python -m venv .venv
.venv\Scripts\Activate.ps1        # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python web.py                      # mở http://127.0.0.1:8765/
```

**Không cần điền API key nếu máy đã có sẵn AI agent / gateway local.** Tool tự dò theo thứ tự:
1. Biến môi trường đã export sẵn trong terminal (`GEMINI_API_KEY` / `GOOGLE_GEMINI_BASE_URL` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `AI_API_KEY`).
2. Gateway local đang chạy: `agy-byom` (`127.0.0.1:24180`, dùng chung model với Antigravity) → `Ollama` (`11434`) → `LM Studio` (`1234`).
3. Nếu không thấy gì, vẫn chạy được chế độ `--dry-run` (trích khung hình + OCR + ASR).

Muốn dùng key riêng (Gemini / OpenAI / OpenRouter): `copy .env.example .env` rồi điền một dòng vào `.env`, xem [Cấu hình AI](#cấu-hình-ai-tuỳ-chọn).

## Chạy nhanh

### Cách 1 — Giao diện web (dễ nhất, khuyến nghị)

```powershell
python web.py            # tự mở http://127.0.0.1:8765/
# hoặc: chạy run.bat
python web.py --port 8765 --no-browser   # không tự mở trình duyệt
```

Kéo thả video vào ô giữa màn hình → điền mục tiêu / tệp khách hàng / sản phẩm / nền tảng (hoặc bấm chip gợi ý nhanh) → bấm **Phân tích video**. Theo dõi tiến trình, xem kết quả ngay trên trang (video, bảng Research Video, key win, hook thay thế, đề xuất, timeline khung hình + OCR), tải báo cáo hoặc mở lại lịch sử các lần phân tích trước. Server chỉ nghe trên `127.0.0.1` (nội bộ máy).

**Dán link TikTok / Facebook:** dán link video công khai (vd `https://www.tiktok.com/@taikhoan/video/7568095963349388565`, `https://www.facebook.com/watch?v=...`, `https://www.facebook.com/reel/...`, `https://fb.watch/...`) vào ô *“hoặc dán link TikTok / Facebook”* ở bước 1 rồi bấm **Phân tích video** — server tự tải video về rồi chạy phân tích như bình thường.

- TikTok: `yt-dlp` → API công khai `TikWM` → (chỉ khi vẫn không có video) dựng video từ ảnh bìa + giọng gốc + phụ đề ASR.
- Facebook: `yt-dlp` tải trực tiếp video công khai (không dùng cookie/đăng nhập), hỗ trợ dạng `facebook.com/watch?v=`, `/reel/`, `/videos/`, `fb.watch`. Link cần đăng nhập, nhóm riêng tư hoặc bị chặn vùng sẽ báo lỗi kèm hướng dẫn tải video về máy rồi upload ở bước 1 — tool không vượt đăng nhập hay CAPTCHA.
- Với link TikTok ẩn luồng video với khách chưa đăng nhập (như video mẫu), `TikWM` vẫn trả **video gốc** (bản HD 1080×1920 hoặc h264 576×1024) nên tool phân tích được khung hình thật mà không cần đăng nhập.
- Chỉ rơi vào bản dựng **⚠️ Video giới hạn** khi cả yt-dlp lẫn TikWM đều không lấy được video; giao diện và báo cáo ghi rõ để ê biết kết quả hình ảnh chỉ mang tính tham khảo.
- Link cần đăng nhập / bị chặn vùng: tool báo lỗi kèm hướng dẫn tải thủ công, không vượt CAPTCHA hay đăng nhập.

> Cần cài thư viện tải TikTok: `pip install -r requirements.txt` (gồm `yt-dlp` và `curl-cffi`).

**Phân tích hàng loạt (Google Sheet / file Excel / danh sách link):**

- Ở khối *“📋 Phân tích hàng loạt”* trên trang, có 3 cách đưa danh sách vào:
  1. **Dán link Google Sheet công khai** (Sheet → Chia sẻ → *“Bất kỳ ai có liên kết đều xem được”*) — tool tải bản xuất XLSX công khai nên đọc được **tất cả sheet** trong file, không cần đăng nhập và không vượt quyền riêng tư.
  2. **Kéo-thả / chọn file** `.xlsx`, `.xls`, `.csv`, `.tsv`, `.txt` (file Excel nhiều sheet, nhiều cột cũng được). File `.xls` (Excel cũ) cần `xlrd` — đã có trong `requirements.txt` (`pip install xlrd`); nếu chưa cài, lưu lại thành `.xlsx` hoặc `.csv`.
  3. **Dán trực tiếp danh sách link TikTok / Facebook** vào ô soạn thảo (mỗi dòng 1 link, có thể trộn cả hai nền tảng).
- Sau khi dán link Sheet hoặc chọn file → bấm **“Đọc cấu trúc”** → tool hiện ra:
  - **Dropdown chọn Sheet** (kèm số dòng) — file nhiều sheet thì chọn đúng tab cần lấy.
  - **Dropdown chọn cột chứa link** + các **thẻ cột** (tên cột, chữ cái A/B/C…, số link, vài link mẫu) để bấm chọn nhanh. Tool tự dò dòng tiêu đề trong 10 dòng đầu và tự gợi ý sẵn cột có nhiều link nhất; cột không có tiêu đề vẫn hiện là `Cột A`, `Cột B`… kèm số link.
  - Nút **“Xem link trong cột này”** để xem trước tối đa 100 link sẽ phân tích (đã bỏ link trùng).
- Bấm **“Phân tích hàng loạt”** → tool chỉ lấy link trong **đúng Sheet + cột đã chọn** (bỏ qua link ở cột khác), chạy **tự động số luồng song song theo số link và phần cứng máy** (mỗi video là 1 tiến trình riêng biệt, tải TikTok → phân tích như chạy lẻ), vẫn có thể chọn thủ công 1–8 luồng nếu muốn; hiển thị trạng thái từng link ngay trên trang. Link bị chặn / không phải TikTok / phân tích hỏng sẽ hiện ❌ kèm lý do ngay trên giao diện và trong báo cáo Excel của đợt. Tối đa 100 link / đợt.

**Tự động chọn số luồng khi chạy hàng loạt (mặc định “Tự động”):**

- **1 link → 1 luồng** (không chạy thừa tiến trình). Từ 2 link trở lên, số luồng tăng dần tới ngưỡng tối ưu của máy rồi giữ nguyên: máy 4 nhân / 8 luồng CPU + 8 GB RAM như máy hiện tại → 1 link = 1 luồng, 2 link = 2, 3 link = 3, **từ 4 link trở lên (kể cả 100 link) = 4 luồng**.
- Ngưỡng máy = `min(số_nhân_CPU_logic // 2, ngưỡng_RAM)` (RAM ≤ 8.5 GB → 4 luồng; ≤ 16.5 GB → 6; lớn hơn → 8), tối đa 8 luồng. Mỗi tiến trình `analyze.py` tốn ~1 nhân CPU cho OCR/Whisper và chỉ ~280 MB RAM, nên giới hạn chính là CPU và hạn mức gateway AI. Công thức nằm ở `suggest_workers()` / `_machine_workers_cap()` trong `web.py`; `GET /api/workers` trả ngưỡng của máy đang chạy để giao diện hiển thị gợi ý.
- Số đo thực tế trên máy này (4 video TikTok thật, dry-run 16 khung hình/video): 1 luồng **170.5s** → 2 luồng **141.7s** → 4 luồng **119.1s** (nhanh hơn ~1.43× so với tuần tự; 6–8 luồng không lợi thêm vì chỉ có 4 nhân vật lý và dễ nghẽn gateway/quota AI). Với 100 video có AI, ước tính ~5 triệu token đi qua gateway — nếu bị 429/rate-limit thì giảm xuống 1–2 luồng hoặc rút ngắn số link.
- Giao diện hiển thị ngay dưới ô chọn luồng: *“Sẽ chạy N luồng cho M link (tự động)”* khi dán link / xem trước Sheet, và *“Đang chạy N luồng (tự động) cho M link”* sau khi bấm Phân tích hàng loạt. Muốn ép số luồng khác thì chọn 1–8 ở dropdown (chế độ thủ công).
- ✅ **Kèm Excel Research Video** (mặc định bật — bỏ tick nếu không cần): xuất thêm `bao_cao_<batch_id>.xlsx` **chỉ 1 sheet “Research Video”**, cấu trúc đúng mẫu (dòng 1 tiêu đề khung chung, dòng 3–5 nhóm cột/gợi ý, dropdown nhóm chính/phụ + hình thức, tô lỗi trùng link/quá nhóm phụ). Cột **A → N** giữ nguyên mẫu; tiếp theo là **O Key Win · P gợi ý hook thay thế · Q đề xuất áp dụng cho sản xuất**, rồi **R Tên KOC** (lấy sau `@`) · **S ID video** (lấy sau `/video/`) · **T trạng thái** · **U chi tiết lỗi** (ghi rõ lỗi, không để trống nếu lỗi) · **V token** · **W file báo cáo** · **X thư mục ảnh**.
- Mỗi đợt hàng loạt xong đều tự tạo file Excel ngay cả khi có link lỗi, và có nút tải trực tiếp **📊 Excel đợt** trên thẻ kết quả và trong Lịch sử. File nằm tại `outputs/_batches/<batch_id>/bao_cao_<batch_id>.xlsx`.
- Khi xong, mỗi video được xuất thành 1 file **`.txt`** (đặt tên `001_<id>.txt`, …) trong thư mục `reports/`; đầu mỗi báo cáo có **Bảng Research Video** (12 mục theo mẫu, ghi “(trống — không quan sát được)” khi không thấy được trong video) rồi đến Key Win / hook thay thế / đề xuất áp dụng, cuối mỗi file `.txt` có mục **“Danh sách khung hình”** (mốc thời gian · tên ảnh · chữ OCR); **ảnh khung hình thật** nằm trong `outputs/<job_id>/frames/*.jpg`, xem trực tiếp trên giao diện.
- Phiên đọc cấu trúc file lưu tạm tại `outputs/_batches/_sessions/`; mỗi báo cáo lẻ trong lịch sử vẫn có thêm **`.txt`** là `report.txt`.

**Lịch sử phân tích (gom theo từng đợt bấm):**

- Khối *“Lịch sử phân tích”* gom theo **từng lần bấm phân tích**: 1 lần phân tích lẻ = 1 đợt (nhãn `1 video`), 1 lần chạy hàng loạt = 1 đợt (nhãn `Hàng loạt`, kèm nút **📊 Excel đợt** để tải file Excel Research Video của đợt đó). Các đợt hàng loạt cũ (trước khi có Excel) sẽ được **tự bổ sung file Excel** từ kết quả đã lưu sẵn khi ê bấm tải, không tốn thêm token AI.
- Bấm vào đầu mỗi đợt để **xổ danh sách video** bên trong (trạng thái, điểm, thời gian, số token, lỗi nếu có).
- Mỗi video trong đợt có nút **👁️ Xem báo cáo** (mở lại kết quả đầy đủ ngay trên trang) và các nút **tải phân tích**: `📄 PDF`, `📝 .md`, `📃 .txt`, `🧾 .json` (tuỳ file đã tạo).
- Đợt mới nhất nằm trên cùng; các đợt cũ (kể cả đợt hàng loạt đã chạy trước đây) vẫn hiện và tải lại được.

### Cách 2 — Dòng lệnh (CLI)

```powershell
# 1) Cài thư viện (FFmpeg đã có sẵn trên máy này)
pip install -r requirements.txt

# 2) Chạy với video của bạn (kéo thả file vào dấu ngoặc kép)
python analyze.py "đường\dẫn\video.mp4"

# Hoặc phân tích thẳng từ link TikTok / Facebook công khai
python analyze.py "https://www.tiktok.com/@taikhoan/video/7568095963349388565"
python analyze.py "https://www.facebook.com/watch?v=..."

# 3) Thêm bối cảnh để đề xuất sát mục tiêu hơn
python analyze.py "video.mp4" --goal "tăng conversion" --audience "chị em 25-40" --product "serum vitamin C" --platform "TikTok"
```

Hoặc chạy `run_cli.bat`, rồi kéo video vào cửa sổ terminal.

Kết quả xuất ra `outputs\<tên_video>\`:
| File | Nội dung |
|---|---|
| `report.md` | Báo cáo đầy đủ (key win, hook, nội dung, nhận xét, đề xuất, checklist, storyboard) |
| `report.html` | Trang tương tác: đọc báo cáo + xem timeline khung hình |
| `report.pdf` | Bản PDF A4 (gửi khách hàng): xuất tự động bằng Chrome/Edge, gồm báo cáo + timeline khung hình |
| `report.json` | Dữ liệu có cấu trúc để đưa vào quy trình khác |
| `frames\*.jpg` | Các khung hình đã trích (kèm mốc thời gian) |
| `report.txt` | Bản txt thuần (khi nằm trong đợt hàng loạt) |

## Lời thoại & chống số kỹ thuật trong báo cáo

- **ASR offline (mặc định):** trước khi gọi AI, tool dùng `faster-whisper` (`small`, tiếng Việt, chạy CPU hoàn toàn offline với model đã cache tại `~/.cache/huggingface/hub/models--Systran--faster-whisper-small`) để trích **lời thoại có mốc thời gian** từ video. AI vì thế đọc được người nói gì (sản phẩm, nỗi đau, lợi ích, CTA...) thay vì chỉ đoán từ ảnh. Lời thoại hiển thị trong giao diện mục **🎙️ Lời thoại nghe được (ASR)** và trong `report.md` / `report.txt`.
- Có thể đổi thư mục model bằng biến môi trường `ASR_MODEL_DIR`, hoặc tắt bước này bằng `--no-asr` (khi đó phân tích nhanh hơn nhưng AI không nghe được lời nói). Video không có tiếng nói / thiếu model ASR thì vẫn chạy bình thường từ khung hình + OCR.
- **Các số đo nội bộ** (độ thay đổi giữa 2 khung 0–255, độ sáng, độ tương phản, âm lượng dB, `peak_moments`, `quiet_windows`, mảnh OCR rác) **không còn đưa vào prompt và không xuất hiện trong 12 cột Research Video / Key Win / hook thay thế / đề xuất**. Chúng chỉ phục vụ tín hiệu kỹ thuật; báo cáo dùng ngôn ngữ nội dung ("cắt cảnh nhanh", "âm lượng ổn định", "chữ trên màn hình") và trích dẫn lời thoại thực tế.
- Báo cáo cũ đã lưu trước khi nâng cấp được **tự lọc khi mở lại trên web, xuất Excel**, không cần chạy lại AI.

## Các tuỳ chọn

| Tham số | Ý nghĩa |
|---|---|
| `--goal "..."` | Mục tiêu (giữ chân / conversion / nhận diện / đăng lại...) |
| `--audience "..."` | Tệp khách hàng mục tiêu |
| `--product "..."` | Sản phẩm / dịch vụ / thương hiệu của bạn |
| `--platform "..."` | Nền tảng đích (TikTok, Reels, YouTube, ads...) |
| `--model <name>` | Ghi đè model AI |
| `--frames 30` | Số khung hình tối đa (mặc định 24; video dài tăng lên) |
| `--dry-run` | Chỉ trích xuất metadata / frame / âm thanh, không gọi AI |

## Cấu hình AI (tuỳ chọn)

Mặc định tool **tự dò** theo thứ tự: biến môi trường đã export sẵn (`GEMINI_API_KEY`, `GOOGLE_GEMINI_BASE_URL`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `AI_API_KEY`) → gateway local đang chạy (`agy-byom` 127.0.0.1:24180, `Ollama` 11434, `LM Studio` 1234) → không có thì vẫn chạy `--dry-run`.
Và tự thử lần lượt các model dự phòng nếu model trước lỗi / hết quota. Lưu ý: chế độ dùng gateway local / key sẵn có chỉ là tiện lợi cho máy đã cài sẵn; muốn ổn định lâu dài vẫn nên điền key riêng.

Nếu muốn dùng API trực tiếp, copy [.env.example](.env.example) thành `.env` và điền một trong các phương án:

- **Google Gemini API**: `GEMINI_API_KEY=AIza...`, `VIDEO_MODEL=gemini-2.5-flash`
- **OpenAI / OpenRouter**: `VIDEO_PROVIDER=openai`, `OPENAI_API_KEY=sk-...`, `OPENAI_BASE_URL=https://api.openai.com/v1`
- **Không dùng AI**: `python analyze.py video.mp4 --dry-run`

> Tool đọc lời thoại từ **phụ đề nhúng** (SRT / soft subtitle) nếu có. Với video không có phụ đề,
> tool phân tích dựa trên khung hình + tín hiệu âm thanh (cường độ, cao trào, khoảng lặng).
> Nếu cần chính xác 100% lời thoại cho video không phụ đề, nên bật ASR (Whisper) — có thể thêm sau.

## Cách tool hoạt động

1. `ffprobe` đọc thông số kỹ thuật (thời lượng, độ phân giải, dọc/ngang, fps, audio).
2. `ffmpeg` trích khung hình đều + khung tại điểm **chuyển cảnh** (scene change), ưu tiên dày ở 3 giây đầu để bắt hook.
3. Tách audio, đo cường độ theo cửa sổ 2s → xác định điểm cao trào và khoảng lặng.
4. Trích phụ đề nhúng nếu có.
5. **OCR đọc chữ trên từng khung hình** (RapidOCR) + tín hiệu hình ảnh bằng OpenCV — đây là bằng chứng cứng cho hook / thông điệp / CTA khi xem video kiểu TikTok (nhiều chữ trên màn hình).
6. Gửi toàn bộ bối cảnh (metadata + ảnh + phụ đề + OCR + âm thanh) tới model đa phương thức theo prompt chuẩn hoá, tự động fallback qua nhiều model.
7. Xuất Markdown + JSON + HTML + **PDF** (giao diện web có nút 📄 Tải báo cáo PDF; bản PDF cũ tự sinh khi mở lại).

## Cấu trúc báo cáo

- **Tóm tắt**: mô tả, thể loại, nhịp, điểm mạnh/yếu tổng quan
- **Key Win**: từng điểm thắng kèm *mốc thời gian · bằng chứng · vì sao thắng · công thức copy*
- **Hook**: loại hook, điểm 0–10, mạnh/yếu + 3 phương án hook thay thế viết sẵn
- **Nội dung**: thông điệp, cấu trúc, nhịp, cảm xúc, CTA, giọng văn
- **Nhận xét**: tốt / chưa tốt / cơ hội / rủi ro + điểm tổng
- **Đề xuất áp dụng**: cách làm cụ thể + script mẫu + ưu tiên + độ khó + chỉ số kỳ vọng
- **Kế hoạch sản xuất**: checklist trước quay, storyboard, công thức nhân bản series, KPI cần đo

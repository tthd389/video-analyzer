# Video Analyzer — Hướng dẫn cài đặt nhờ AI agent

Bạn (AI agent: Antigravity / Claude Code / Cursor / ChatGPT...) hãy làm theo từng bước dưới đây để cài tool này trên máy của người dùng. **Không đoán**: kiểm tra lệnh nào có sẵn trước khi chạy, báo rõ lỗi nếu thiếu, không vượt CAPTCHA/đăng nhập.

Repo: https://github.com/tthd389/video-analyzer

## 0. Tải mã nguồn

```bash
git clone https://github.com/tthd389/video-analyzer.git
cd video-analyzer
```

Không có `git` thì tải ZIP từ GitHub → *Code → Download ZIP* rồi giải nén. Hoặc chạy nhanh script tự động có sẵn trong repo:
Windows: `powershell -ExecutionPolicy Bypass -File setup.ps1` — macOS/Linux: `chmod +x setup.sh && ./setup.sh` (script tự kiểm tra Python/FFmpeg, tạo `.venv`, cài `requirements.txt`).

## 1. Kiểm tra môi trường

```bash
python --version        # cần 3.10–3.12 (3.13+ có thể lỗi wheel của faster-whisper/rapidocr)
pip --version
ffmpeg -version         # cần có ffmpeg + ffprobe trong PATH
ffprobe -version
```

- Thiếu Python → hướng dẫn người dùng cài từ https://www.python.org (Windows nhớ tick *"Add python.exe to PATH"*), hoặc `winget install Python.Python.3.12`.
- Thiếu FFmpeg → Windows: `winget install Gyan.FFmpeg` rồi mở terminal mới; macOS: `brew install ffmpeg`; Linux: `sudo apt install ffmpeg`.
- Muốn xuất PDF cần Chrome/Edge (tool tự dò đường dẫn phổ biến, không có thì bỏ qua PDF, không lỗi).

## 2. Tạo môi trường ảo + cài thư viện

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
source .venv/bin/activate

pip install -U pip
pip install -r requirements.txt
```

Lần đầu `faster-whisper` sẽ tải model `Systran/faster-whisper-small` (~500MB) vào `~/.cache/huggingface/` khi chạy phân tích ASR đầu tiên — báo trước cho người dùng để họ không tưởng bị treo. Có thể tắt ASR bằng `--no-asr`.

## 3. Cấu hình AI — thường thì KHÔNG CẦN làm gì cả

Tool **tự dò** nguồn AI có sẵn trên máy, theo thứ tự:
1. Biến môi trường đang export sẵn trong terminal (`GEMINI_API_KEY`, `GOOGLE_GEMINI_BASE_URL`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `AI_API_KEY`) — chính là key mà AI agent đang dùng nếu bạn chạy tool từ terminal của agent đó.
2. Gateway local đang chạy: **agy-byom** (`127.0.0.1:24180`, dùng chung subscription/model với Antigravity) → **Ollama** (`127.0.0.1:11434/v1`) → **LM Studio** (`127.0.0.1:1234/v1`).

→ Nếu người dùng đang dùng Antigravity/agy-byom, hoặc đã cài Ollama/LM Studio, **bỏ qua bước này**, chạy thẳng bước 4. Không cần copy `.env`, không cần điền key.

Chỉ khi tool báo `Chưa có API key/gateway local` thì mới chọn 1 phương án:
- **Gemini trực tiếp**: `copy .env.example .env` (`cp` trên macOS/Linux), rồi điền `GEMINI_API_KEY=AIza...` (lấy tại https://aistudio.google.com/apikey) và `VIDEO_MODEL=gemini-2.5-flash`.
- **OpenAI / OpenRouter**: điền `VIDEO_PROVIDER=openai`, `OPENAI_API_KEY=sk-...`, `OPENAI_BASE_URL=https://api.openai.com/v1`.
- **Không có key**: vẫn chạy được chế độ trích xuất (`python analyze.py video.mp4 --dry-run`), hoặc nhờ AI agent đang mở trên máy phân tích giúp phần AI.

> Không commit `.env` (đã nằm trong `.gitignore`). Không in API key ra log hay báo cáo.

## 4. Chạy thử

```bash
python web.py --port 8765 --no-browser
# hoặc chạy nền giao diện mặc định:  python web.py
```

Mở http://127.0.0.1:8765/ → kéo 1 video ngắn vào, bấm **Phân tích video**, chờ báo cáo hiện ra. Kiểm tra nhanh bằng CLI không cần key:

```bash
python analyze.py <video.mp4> --dry-run
```

## 5. Lỗi thường gặp

| Triệu chứng | Cách xử lý |
|---|---|
| `Không tìm thấy 'ffmpeg'` | Cài FFmpeg + mở terminal mới (PATH chưa nạp) |
| `ModuleNotFoundError: requests/openpyxl` | `pip install -r requirements.txt` trong `.venv` đã activate |
| ASR tải model rất lâu lần đầu | Bình thường (~500MB); chạy lại sẽ dùng cache |
| Báo `Chưa có API key/gateway local` | Cài `agy-byom`/Ollama/LM Studio, hoặc copy `.env.example` thành `.env` và điền key; hoặc chạy `--dry-run` |
| Cổng 8765 bị chiếm | `python web.py --port 8766` |
| PDF không được tạo | Cài Chrome/Edge (Windows thường đã có Edge); phần còn lại vẫn hoạt động |

## Ghi chú cho AI agent

- Chỉ nghe trên `127.0.0.1` — không mở ra mạng ngoài.
- Dữ liệu chạy nằm ở `outputs/` và `uploads/` (đã gitignore) — không cần commit.
- Đừng in API key ra log/báo cáo.

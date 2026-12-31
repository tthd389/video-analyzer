#!/usr/bin/env bash
# Video Analyzer — cài đặt tự động cho macOS/Linux
# Chạy:  chmod +x setup.sh && ./setup.sh
set -e
cd "$(dirname "$0")"

echo "=== Kiểm tra Python 3.10-3.12 ==="
PY=""
for c in python3.12 python3.11 python3.10 python3 python; do
  if command -v "$c" >/dev/null 2>&1; then
    v=$("$c" --version 2>&1)
    case "$v" in
      *"Python 3.10."*|*"Python 3.11."*|*"Python 3.12."*) PY="$c"; break ;;
    esac
  fi
done
if [ -z "$PY" ]; then
  echo "Chưa thấy Python 3.10-3.12. Hãy cài từ https://www.python.org rồi chạy lại."
  exit 1
fi
"$PY" --version

echo "=== Kiểm tra ffmpeg/ffprobe ==="
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "Chưa có FFmpeg. macOS: brew install ffmpeg | Debian/Ubuntu: sudo apt install ffmpeg"
  exit 1
fi
ffmpeg -version | head -n 1

echo "=== Tạo .venv + cài requirements.txt ==="
[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/python -m pip install -r requirements.txt

echo "=== Kiểm tra nguồn AI có sẵn (không cần điền key) ==="
.venv/bin/python -c "import analyze; c=analyze.resolve_ai_config(); print('AI:', ('tu do thay ' + str(c.get('base_url'))) if c.get('enabled') else c.get('reason'))"
echo "Nếu chưa thấy AI, copy .env.example thành .env và điền key (xem INSTALL_WITH_AI.md)." 

echo ""
echo "OK! Chạy:  .venv/bin/python web.py   rồi mở http://127.0.0.1:8765/"

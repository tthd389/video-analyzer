"""Video Analyzer — phân tích video thành báo cáo sản xuất nội dung.

Luồng:
  1) ffprobe: metadata (thời lượng, fps, độ phân giải, audio, bitrate)
  2) ffmpeg: trích khung hình theo mốc thời gian + lọc scene change + tách audio + phụ đề
  3) Phân tích âm thanh bằng numpy (hoặc ffmpeg volumedetect): nhịp, điểm cao/trầm, khoảng lặng
  4) Gọi model đa phương thức (Gemini native / OpenAI-compatible) với ảnh + bối cảnh
  5) Xuất báo cáo Markdown + JSON + HTML tương tác (kèm timeline khung hình)

Dùng:
  python analyze.py path/to/video.mp4
  python analyze.py video.mp4 --goal "tăng conversion" --audience "chị em 25-40" --product "mỹ phẩm"
  python analyze.py video.mp4 --dry-run       # chỉ trích xuất, không gọi AI
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

SUPPORTED_EXT = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv", ".wmv", ".ts", ".mpeg", ".mpg",
    ".3gp", ".ogg",
}


# ---------------------------------------------------------------------------
# Tiện ích chạy ffmpeg / ffprobe
# ---------------------------------------------------------------------------

def run_cmd(cmd: list[str], *, timeout: int = 600, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def require_bin(name: str) -> str:
    exe = shutil.which(name)
    if not exe:
        raise RuntimeError(f"Không tìm thấy '{name}'. Cần cài FFmpeg và thêm vào PATH.")
    return exe


def probe_video(path: Path) -> dict[str, Any]:
    ffprobe = require_bin("ffprobe")
    p = run_cmd([
        ffprobe, "-v", "error", "-show_format", "-show_streams",
        "-of", "json", str(path),
    ])
    if p.returncode != 0:
        raise RuntimeError(f"ffprobe lỗi: {p.stderr[:600]}")
    data = json.loads(p.stdout or "{}")
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})

    def fps_of(s: dict) -> float | None:
        r = s.get("avg_frame_rate") or s.get("r_frame_rate") or ""
        if "/" in r:
            n, d = r.split("/", 1)
            try:
                return round(float(n) / float(d), 2) if float(d) else None
            except ValueError:
                return None
        try:
            return round(float(r), 2) if r else None
        except ValueError:
            return None

    duration = float(fmt.get("duration") or v.get("duration") or 0)
    return {
        "file": path.name,
        "size_mb": round(int(fmt.get("size") or 0) / (1024 * 1024), 2),
        "duration_sec": round(duration, 2),
        "duration_str": fmt_time(duration),
        "format": fmt.get("format_name", ""),
        "bitrate_kbps": round(int(fmt.get("bit_rate") or 0) / 1000, 1),
        "video": {
            "codec": v.get("codec_name", ""),
            "width": v.get("width"),
            "height": v.get("height"),
            "fps": fps_of(v),
            "orientation": "dọc" if (v.get("width") or 0) < (v.get("height") or 0) else "ngang",
        },
        "audio": {
            "codec": a.get("codec_name", ""),
            "sample_rate": a.get("sample_rate", ""),
            "channels": a.get("channels"),
        },
        "has_audio": bool(a),
    }


def fmt_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:05.2f}" if h else f"{int(m):02d}:{s:05.2f}"


def parse_timestamp(ts: str) -> float:
    parts = [float(x) for x in ts.split(":")]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[0] if parts else 0.0


# ---------------------------------------------------------------------------
# Trích xuất frame / phụ đề / âm thanh
# ---------------------------------------------------------------------------

def extract_frames(
    video: Path, out_dir: Path, duration: float, *, max_frames: int = 24,
    jpeg_quality: int = 3,
) -> list[dict[str, Any]]:
    """Lấy frame đều + frame tại điểm chuyển cảnh (scene change), loại trùng."""
    ffmpeg = require_bin("ffmpeg")
    out_dir.mkdir(parents=True, exist_ok=True)
    if duration <= 0:
        return []

    # Số mốc đều, ưu tiên mở đầu (hook) dày hơn
    n_even = max(6, min(max_frames - 4, int(math.ceil(duration / 4)) + 4))
    n_even = min(n_even, max_frames - 4)
    times = [round(duration * (i / max(1, n_even - 1)), 2) for i in range(n_even)]
    # Thêm các mốc sớm để bắt hook / opening
    for early in [0.2, 0.8, 1.5, 3.0]:
        if early < duration and all(abs(early - t) > 0.65 for t in times):
            times.append(early)
    times = sorted(set(t for t in times if 0 <= t <= max(0.0, duration - 0.1)))[:max_frames]

    frames: list[dict[str, Any]] = []
    for idx, t in enumerate(times):
        fp = out_dir / f"f{idx:03d}_{t:07.2f}s.jpg"
        p = run_cmd([
            ffmpeg, "-y", "-loglevel", "error", "-ss", f"{t:.2f}",
            "-i", str(video), "-frames:v", "1",
            "-vf", "scale='min(960,iw)':-2", "-q:v", str(jpeg_quality), str(fp),
        ])
        if p.returncode == 0 and fp.exists() and fp.stat().st_size > 0:
            frames.append({"time": round(t, 2), "time_str": fmt_time(t), "path": str(fp),
                           "kind": "even"})

    # Phát hiện chuyển cảnh để không bỏ sót cú cắt nhanh
    sc_times: list[float] = []
    p = run_cmd([
        ffmpeg, "-hide_banner", "-i", str(video), "-vf",
        "select='gt(scene,0.35)',showinfo", "-f", "null", "-an", "-",
    ], timeout=900)
    for m in re.finditer(r"pts_time:([0-9.]+)", p.stderr or ""):
        try:
            sc_times.append(float(m.group(1)))
        except ValueError:
            pass

    # Lọc scene change đủ xa nhau và không trùng frame có sẵn
    added = 0
    for t in sc_times:
        if added >= 6 or len(frames) >= max_frames + 6:
            break
        if any(abs(t - f["time"]) < 1.0 for f in frames):
            continue
        idx = len(frames)
        fp = out_dir / f"f{idx:03d}_{t:07.2f}s.jpg"
        p = run_cmd([
            ffmpeg, "-y", "-loglevel", "error", "-ss", f"{t:.2f}",
            "-i", str(video), "-frames:v", "1",
            "-vf", "scale='min(960,iw)':-2", "-q:v", str(jpeg_quality), str(fp),
        ])
        if p.returncode == 0 and fp.exists() and fp.stat().st_size > 0:
            frames.append({"time": round(t, 2), "time_str": fmt_time(t), "path": str(fp),
                           "kind": "scene_change"})
            added += 1

    frames.sort(key=lambda x: x["time"])
    return frames


def extract_audio(video: Path, out_dir: Path) -> Path | None:
    ffmpeg = require_bin("ffmpeg")
    wav = out_dir / "audio.wav"
    p = run_cmd([
        ffmpeg, "-y", "-loglevel", "error", "-i", str(video),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav),
    ], timeout=900)
    return wav if p.returncode == 0 and wav.exists() and wav.stat().st_size > 0 else None


def extract_subtitles(video: Path, out_dir: Path) -> list[str]:
    """Trích phụ đề có sẵn (embedded / soft subtitle). Không tự ASR."""
    ffprobe = require_bin("ffprobe")
    ffmpeg = require_bin("ffmpeg")
    p = run_cmd([ffprobe, "-v", "error", "-select_streams", "s",
                 "-show_entries", "stream=index,codec_name", "-of", "json", str(video)])
    try:
        streams = json.loads(p.stdout or "{}").get("streams", [])
    except json.JSONDecodeError:
        return []
    found: list[str] = []
    for i, s in enumerate(streams[:2]):
        out = out_dir / f"sub_{i}.srt"
        r = run_cmd([ffmpeg, "-y", "-loglevel", "error", "-i", str(video),
                     "-map", f"0:s:{i}", "-c:s", "srt", str(out)])
        if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
            text = out.read_text(encoding="utf-8", errors="replace")
            if len(streams) > 1 and not re.search(r"[^\x00-\x7F]", text):
                # có thể là phụ đề tiếng Anh; vẫn lưu lại, nhưng ưu tiên stream có Unicode
                found.insert(0, text[:20000])
            else:
                found.insert(0, text[:20000])
    return found


def analyze_audio_energy(wav: Path | None, duration: float, *, window: float = 2.0) -> dict[str, Any]:
    """Đo cường độ âm thanh theo từng cửa sổ để phát hiện cao trào / khoảng lặng."""
    if not wav or duration <= 0:
        return {"available": False, "windows": []}
    try:
        import wave
        import numpy as np

        with wave.open(str(wav), "rb") as wf:
            rate = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        step = max(1, int(rate * window))
        windows = []
        for i in range(0, len(samples), step):
            chunk = samples[i:i + step]
            if len(chunk) < step * 0.2:
                continue
            rms = float(np.sqrt(np.mean(chunk ** 2)))
            db = 20 * math.log10(max(rms, 1e-6))
            windows.append({
                "start": round(i / rate, 1),
                "start_str": fmt_time(i / rate),
                "db": round(db, 1),
                "level": "cao" if db > -18 else ("vừa" if db > -30 else "thấp/lặng"),
            })
        if not windows:
            return {"available": False, "windows": []}
        vals = [w["db"] for w in windows]
        avg = sum(vals) / len(vals)
        peaks = sorted(windows, key=lambda w: w["db"], reverse=True)[:5]
        quiet = [w for w in windows if w["db"] < -38]
        return {
            "available": True,
            "window_sec": window,
            "avg_db": round(avg, 1),
            "max_db": round(max(vals), 1),
            "peak_moments": sorted(peaks, key=lambda w: w["start"]),
            "quiet_windows": quiet[:8],
            "windows": windows,
        }
    except Exception:
        # Fallback bằng ffmpeg volumedetect
        ffmpeg = require_bin("ffmpeg")
        p = run_cmd([ffmpeg, "-i", str(wav), "-af", "volumedetect", "-f", "null", "-"])
        m_mean = re.search(r"mean_volume:\s*([-\d.]+)", p.stderr or "")
        m_max = re.search(r"max_volume:\s*([-\d.]+)", p.stderr or "")
        return {
            "available": True,
            "avg_db": float(m_mean.group(1)) if m_mean else None,
            "max_db": float(m_max.group(1)) if m_max else None,
            "windows": [],
        }


def srt_to_text(srt: str) -> str:
    lines = []
    for block in re.split(r"\n\s*\n", srt):
        clean = [ln.strip() for ln in block.splitlines()
                 if ln.strip() and not ln.strip().isdigit() and "-->" not in ln]
        if clean:
            lines.append(" ".join(clean))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Lời thoại tự động (ASR offline bằng faster-whisper small, model đã cache sẵn)
# ---------------------------------------------------------------------------

_ASR_MODEL = None
_ASR_MODEL_KEY = None


def _fmt_mmss(sec: float) -> str:
    sec = max(0.0, float(sec or 0))
    return f"{int(sec // 60):02d}:{int(sec % 60):02d}"


def _asr_snapshot_dir() -> Path | None:
    env = (os.getenv("ASR_MODEL_DIR") or os.getenv("ASR_MODEL") or "").strip()
    if env and Path(env).is_dir():
        return Path(env)
    hf_home = os.getenv("HF_HOME") or str(Path.home() / ".cache" / "huggingface")
    base = Path(hf_home) / "hub" / "models--Systran--faster-whisper-small" / "snapshots"
    if base.is_dir():
        cands = [p for p in base.iterdir() if p.is_dir() and (p / "model.bin").exists()]
        if cands:
            return max(cands, key=lambda p: p.stat().st_mtime)
    return None


def transcribe_audio(wav: Path | None, duration: float = 0) -> dict[str, Any]:
    """Chuyển lời thoại trong wav (16k mono) thành text có mốc thời gian, offline.

    Thất bại (thiếu thư viện/model, không có tiếng nói) -> available=False,
    không bao giờ làm hỏng luồng phân tích chính.
    """
    empty: dict[str, Any] = {"available": False, "segments": [], "text": "", "text_timestamped": "", "reason": ""}
    if not wav or not Path(wav).exists():
        empty["reason"] = "không có file âm thanh"
        return empty
    try:
        import wave

        import numpy as np

        with wave.open(str(wav), "rb") as wf:
            channels = wf.getnchannels()
            raw = wf.readframes(wf.getnframes())
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if channels and channels > 1 and len(samples) >= channels:
            samples = samples[: (len(samples) // channels) * channels].reshape(-1, channels).mean(axis=1).astype(np.float32)
        if len(samples) == 0:
            empty["reason"] = "file âm thanh rỗng"
            return empty
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        from faster_whisper import WhisperModel

        global _ASR_MODEL, _ASR_MODEL_KEY
        model_dir = _asr_snapshot_dir()
        key = str(model_dir) if model_dir else "small"
        if _ASR_MODEL is None or _ASR_MODEL_KEY != key:
            _ASR_MODEL = WhisperModel(key, device="cpu", compute_type="int8", local_files_only=True)
            _ASR_MODEL_KEY = key
        seg_iter, info = _ASR_MODEL.transcribe(
            samples, language="vi", vad_filter=True, beam_size=3,
            condition_on_previous_text=False,
        )
        segs: list[dict[str, Any]] = []
        for s in seg_iter:
            text = re.sub(r"\s+", " ", (s.text or "")).strip()
            if not text:
                continue
            segs.append({
                "start": round(float(s.start), 2), "end": round(float(s.end), 2),
                "start_str": _fmt_mmss(float(s.start)), "end_str": _fmt_mmss(float(s.end)),
                "text": text,
            })
        plain = " ".join(x["text"] for x in segs)
        stamped = "\n".join(f"[{x['start_str']}-{x['end_str']}] {x['text']}" for x in segs)
        return {
            "available": bool(segs), "segments": segs, "text": plain,
            "text_timestamped": stamped,
            "language": getattr(info, "language", None),
            "reason": "" if segs else "không nhận diện được lời thoại (video có thể không có tiếng nói)",
        }
    except Exception as e:  # noqa: BLE001
        empty["reason"] = f"{type(e).__name__}: {str(e)[:180]}"
        return empty


def transcript_timestamped(transcript: dict | None) -> str:
    if not isinstance(transcript, dict):
        return ""
    segs = transcript.get("segments") or []
    if segs:
        return "\n".join(
            f"[{s.get('start_str', _fmt_mmss(s.get('start', 0)))}-{s.get('end_str', _fmt_mmss(s.get('end', 0)))}] {s.get('text', '')}"
            for s in segs if str(s.get("text") or "").strip()
        )
    return str(transcript.get("text_timestamped") or transcript.get("text") or "")


def audio_summary_words(audio: dict | None) -> str:
    """Mô tả âm thanh bằng lời thường — KHÔNG số dB/kỹ thuật (chỉ để đưa vào prompt/báo cáo)."""
    if not isinstance(audio, dict) or not audio.get("available"):
        return "không đo được âm thanh"
    quiet = audio.get("quiet_windows") or []
    txt = "có âm thanh, âm lượng liền mạch, không có đoạn lặng dài" if not quiet else "có âm thanh, có vài đoạn trầm/lặng ngắn"
    return txt


def _compact_ocr_lines(evidence: dict | None, max_frames: int = 30) -> str:
    frames = (evidence or {}).get("frames") or [] if isinstance(evidence, dict) else []
    lines: list[str] = []
    for item in frames[:max_frames]:
        chu = [str(c).strip() for c in (item.get("chu_tren_khung") or []) if len(str(c).strip()) >= 2]
        if chu:
            lines.append(f"[{item.get('moc', '?')}] {' | '.join(chu)[:220]}")
    return "\n".join(lines) if lines else "(không đọc được chữ nào trên màn hình)"


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# OCR chữ trong khung hình (bằng chứng cứng cho hook / CTA / thông điệp)
# ---------------------------------------------------------------------------

_OCR_ENGINE = None


def ocr_frames(frames):
    """Đọc chữ trong từng khung hình bằng RapidOCR (nếu đã cài). Gắn vào f['ocr']."""
    global _OCR_ENGINE
    if not frames:
        return
    try:
        if _OCR_ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR
            _OCR_ENGINE = RapidOCR()
    except Exception as e:
        print(f"   (bỏ qua OCR: {type(e).__name__})", flush=True)
        for f in frames:
            f["ocr"] = []
        return
    for f in frames:
        try:
            res, _ = _OCR_ENGINE(f["path"])
            f["ocr"] = [str(r[1]) for r in res] if res else []
        except Exception:
            f["ocr"] = []


def frame_evidence(frames):
    """Bằng chứng thị giác bằng CV: chữ OCR, độ sáng, thay đổi cảnh."""
    import numpy as np
    import cv2

    out = []
    prev = None
    for f in frames[:30]:
        item = {"moc": f["time_str"], "loai": f["kind"], "chu_tren_khung": f.get("ocr") or []}
        try:
            im = cv2.imread(f["path"])
            if im is not None:
                small = cv2.resize(im, (160, 90))
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                item["do_sang_tb"] = round(float(gray.mean()), 1)
                item["do_tuong_phan"] = round(float(gray.std()), 1)
                if prev is not None:
                    item["thay_doi_so_khung_truoc"] = round(float(np.abs(small.astype(np.int16) - prev).mean()), 1)
                prev = small
        except Exception:
            pass
        out.append(item)
    return {"frames": out}


# Gọi AI đa phương thức (nhiều provider / fallback)
# ---------------------------------------------------------------------------

RESEARCH_GROUPS = [
    "Seasonal", "Trend", "Evergreen", "Educational", "Pain Point",
    "Product-focused", "Review/Testimonial", "Routine", "Storytelling/POV", "Conversion",
]

RESEARCH_FORMS = [
    "Creator review", "Kể chuyện", "Hướng dẫn", "Test sản phẩm", "So sánh", "POV", "Khác",
]

RESEARCH_FIELDS = [
    ("san_pham", "Sản phẩm", "Tên sản phẩm xuất hiện trong video"),
    ("boi_canh_video", "Bối cảnh video", "Mùa vụ, thời điểm, trend…"),
    ("nhom_chinh", "Nhóm chính", "Chọn 1 nhóm"),
    ("nhom_phu", "Nhóm phụ", "Tối đa 1–2 nhóm, nếu cần"),
    ("hook_3s", "3 giây đầu nói gì, hình ảnh gì?", "Câu nói mở đầu, hình ảnh, hành động gây chú ý"),
    ("goc_noi_dung", "Video đang khai thác vấn đề/góc nội dung nào?", "Kiến thức, nỗi đau, trải nghiệm, giải pháp, ưu đãi…"),
    ("cach_the_hien", "Video được triển khai theo hình thức nào?", "Chọn 1 hình thức"),
    ("diem_thu_hut", "Chi tiết nào khiến video đáng chú ý?", "Visual, biểu cảm, cách diễn đạt, tình huống, demo…"),
    ("san_pham_xuat_hien", "Sản phẩm xuất hiện như thế nào?", "Cầm sản phẩm, thoa thử, test kết cấu, before-after…"),
    ("san_pham_giay", "Sản phẩm xuất hiện ở giây thứ mấy?", "Lần đầu THẤY vật thể sản phẩm thật, chỉ ghi số giây"),
    ("chot_don", "Có yếu tố thúc đẩy mua hàng không?", "CTA, giá, ưu đãi, voucher, combo, dẫn link…"),
    ("nhan_dinh", "Yếu tố nổi bật nhất của video", "Ghi ngắn gọn 1 điểm đáng chú ý nhất"),
]

RESEARCH_KEYS = tuple(k for k, _l, _h in RESEARCH_FIELDS)


def _clean_text(v: Any) -> str:
    """Chuẩn hoá giá trị ngắn gọn: None/'không có'/... -> ''."""
    s = "" if v is None else str(v).strip()
    s = re.sub(r"\s+", " ", s)
    if s.lower() in ("", "none", "null", "n/a", "na", "không có", "khong co",
                     "không quan sát được", "khong quan sat duoc", "-", "—", "?"):
        return ""
    return s


def _clean_list(v: Any) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    out = []
    for x in v:
        s = _clean_text(x)
        if s:
            out.append(s)
    return out


def _clean_dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _match_enum(s: str, choices: list[str]) -> str:
    """Khớp chính xác / gần đúng với danh mục dropdown; không đoán nếu không khớp."""
    s = _clean_text(s)
    if not s:
        return ""
    low = s.lower().strip()
    for c in choices:
        if low == c.lower():
            return c
    for c in choices:
        cl = c.lower()
        if cl in low or low in cl:
            return c
    aliases = {
        "review": "Creator review", "tutorial": "Hướng dẫn", "how-to": "Hướng dẫn",
        "story": "Kể chuyện", "test": "Test sản phẩm", "so sánh": "So sánh",
        "pov": "POV", "demonstration": "Test sản phẩm",
    }
    return aliases.get(low, "")


def _seconds(v: Any) -> float | None:
    """Chuyển mốc xuất hiện sản phẩm sang số giây; trả None nếu không quan sát được."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        x = float(v)
        return round(x, 1) if x >= 0 else None
    s = _clean_text(v)
    m = re.search(r"(?:(\d+):)?(\d+(?:[.,]\d+)?)", s)
    if not m:
        return None
    try:
        if m.group(1):
            x = int(m.group(1)) * 60 + float(m.group(2).replace(",", "."))
        else:
            x = float(m.group(2).replace(",", "."))
    except ValueError:
        return None
    return round(x, 1) if x >= 0 else None


# Số đo kỹ thuật nội bộ (điểm ảnh/dB/OCR rác) — cấm lọt vào cột research/Key Win.
_METRIC_RE = re.compile(
    r"(thay_doi_so_khung|thay đổi so với khung|độ thay đổi|do_sang_tb|độ sáng|"
    r"do_tuong_phan|tương phản|quiet_windows?|peak_moments?|\bpeaks?\b|"
    r"\bdB\b|decibel|\bRMS\b|fragment|scene_change|pixel|dao động\s*[\d]|"
    r"chuyển cảnh/hình ảnh thay đổi|nhịp thay đổi hình ảnh|thay đổi liên tục)",
    re.I,
)
_OCR_NOISE_RE = re.compile(
    r"(?i)(nudngroiou|mlemai|asean\s*mai|asea\s*(?:mai|m)?\b(?![a-z]))",
)


def _scrub_text(v: Any) -> str:
    """Loại câu/mệnh chứa số đo kỹ thuật khỏi nội dung research (giữ số liệu nội dung thật)."""
    s = "" if v is None else str(v).strip()
    if not s:
        return ""
    s = re.sub(r"\([^)]*(?:\bdB\b|quiet_windows?|thay_doi|độ sáng|tương phản)[^)]*\)", "", s, flags=re.I)
    kept: list[str] = []
    for seg in re.split(r"(?<=[.!?])\s+|;\s*|\n+", s):
        seg = seg.strip().strip("•-").strip()
        if not seg or _METRIC_RE.search(seg):
            continue
        if seg.lower().startswith(("ở hầu hết các mốc", "ở hầu hết mốc", "kèm dấu")):
            continue
        if re.fullmatch(r"[\d:.,\-–—\s]+", seg):
            continue
        if re.search(r"OCR\s+ghi", seg, re.I):
            continue
        if re.search(r"tại\s*\d{2}:\d{2}(?:\.\d+)?", seg, re.I) and re.search(r"\d\d?\.\d", seg):
            continue
        kept.append(seg.rstrip(" ."))
    s2 = re.sub(r"\s+", " ", ". ".join(kept)).strip(" .")
    # Mảnh OCR vô nghĩa / tên bị ASR nghe sai dạng chuỗi ký tự không có khoảng trắng dài & không dấu
    toks = []
    for tok in s2.split(" "):
        core = tok.strip("‘’'\"“”()[]:;,.!?·|-")
        if _OCR_NOISE_RE.fullmatch(core):
            continue
        if len(core) >= 9 and not re.search(r"[àáâãèéêìíòóôõùúýăđĩũơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ\W]", core) and (
            sum(1 for ch in core if ch.isalpha()) / max(1, len(core)) > 0.85
            and re.fullmatch(r"[a-z]+", core.lower())
            and not any(v in core.lower() for v in ("tion", "ight", "king", "ting", "over", "under", "ation", "ness"))
        ):
            continue
        toks.append(tok)
    s2 = " ".join(toks)
    if _METRIC_RE.search(s2):
        # cụm còn sót dạng "([số] tại MM:SS, ...)" kiểu liệt kê số đo
        s2 = re.sub(r"[^.]*\btại\s*\d{2}:\d{2}(?:\.\d+)?[^.]*", "", s2, flags=re.I)
        s2 = re.sub(r"\s+", " ", s2).strip(" .;")
        if _METRIC_RE.search(s2):
            return ""
    return s2


def _scrub_key_win(kw: dict) -> dict:
    out: dict[str, Any] = {}
    for k in ("ten", "bang_chung", "vi_sao_thang", "copy_duoc", "moc_thoi_gian", "muc_do"):
        out[k] = _clean_text(kw.get(k))
    for k in ("ten", "bang_chung", "vi_sao_thang", "copy_duoc"):
        out[k] = _scrub_text(out[k])
    return out


def normalize_analysis(raw: Any) -> dict:
    """Chuẩn hoá JSON AI về schema Research Video v2 (tương thích cả report cũ).

    Trả về dict có đủ 12 trường research + key_win / goi_y_hook_thay_the /
    de_xuat_ap_dung + nhan_xet.diem_tong (chỉ để lưu lịch sử).
    """
    d = _clean_dict(raw)
    old = not any(k in d for k in RESEARCH_KEYS)
    out: dict[str, Any] = {}
    for k, _label, _hint in RESEARCH_FIELDS:
        out[k] = ""

    if not old:
        for k, _label, _hint in RESEARCH_FIELDS:
            out[k] = _clean_text(d.get(k))
        out["nhom_chinh"] = _match_enum(out["nhom_chinh"], RESEARCH_GROUPS)
        parts = [p.strip() for p in re.split(r"[,;|]+", out["nhom_phu"]) if p.strip()]
        seen, groups = set(), []
        for p in parts:
            g = _match_enum(p, RESEARCH_GROUPS)
            if g and g.lower() != out["nhom_chinh"].lower() and g.lower() not in seen:
                seen.add(g.lower())
                groups.append(g)
            if len(groups) >= 2:
                break
        out["nhom_phu"] = ", ".join(groups)
        out["cach_the_hien"] = _match_enum(out["cach_the_hien"], RESEARCH_FORMS)
        out["san_pham_giay"] = _seconds(d.get("san_pham_giay"))
    else:
        # Report cũ (schema v1): ánh xạ tốt nhất có thể, không bịa trường không quan sát được
        t = _clean_dict(d.get("tom_tat"))
        h = _clean_dict(d.get("hook"))
        c = _clean_dict(d.get("noi_dung"))
        kws = [x for x in (_clean_dict(z) for z in (d.get("key_win") or [])) if x]
        out["goc_noi_dung"] = _clean_text(c.get("thong_dip_chinh") or t.get("mo_ta"))
        out["hook_3s"] = _clean_text(h.get("noi_dung_hook"))
        if h.get("loai_hook"):
            out["nhan_dinh"] = _clean_text(h.get("loai_hook"))
        elif kws:
            out["nhan_dinh"] = _clean_text(kws[0].get("ten"))
        out["cach_the_hien"] = _match_enum(t.get("the_loai"), RESEARCH_FORMS)
        cta = _clean_text(c.get("CTA"))
        out["chot_don"] = "" if cta.lower() in ("không có", "khong co", "none") else cta
        out["diem_thu_hut"] = _clean_text(t.get("diem_manh_tong_quan"))
        if kws:
            out["san_pham_xuat_hien"] = _clean_text(kws[0].get("bang_chung"))

    kws = [x for x in (_clean_dict(z) for z in (d.get("key_win") or [])) if x]
    cleaned_kws: list[dict] = []
    for kw in kws:
        c = _scrub_key_win(kw)
        if c.get("ten") and c.get("bang_chung"):
            cleaned_kws.append(c)
        if len(cleaned_kws) >= 6:
            break
    out["key_win"] = cleaned_kws
    hooks = d.get("goi_y_hook_thay_the")
    if not hooks:
        hooks = _clean_dict(d.get("hook")).get("goi_y_hook_thay_the")
    out["goi_y_hook_thay_the"] = [x for x in (_scrub_text(h) for h in _clean_list(hooks)) if x]
    props: list[dict] = []
    for p in (_clean_dict(z) for z in (d.get("de_xuat_ap_dung") or [])):
        if not p:
            continue
        q = dict(p)
        for k in ("y_tuong", "lay_tu_key_win", "cach_lam", "vi_du_script", "ky_vong"):
            if k in q:
                q[k] = _scrub_text(_clean_text(q.get(k)))
        props.append(q)
    out["de_xuat_ap_dung"] = props
    out["ke_hoach_san_xuat"] = _clean_dict(d.get("ke_hoach_san_xuat"))
    nx = _clean_dict(d.get("nhan_xet"))
    score = nx.get("diem_tong")
    try:
        score = float(score) if score not in (None, "") else None
    except (TypeError, ValueError):
        score = None
    # Lọc số đo kỹ thuật còn sót trong mọi cột research (chữa cả report cũ khi hiển thị/xuất Excel).
    out["san_pham"] = re.sub(r"\s*\(chat:.*$", "", out.get("san_pham") or "", flags=re.I).strip()
    for k, _l, _h in RESEARCH_FIELDS:
        if k in ("nhom_chinh", "nhom_phu", "cach_the_hien", "san_pham_giay"):
            continue
        out[k] = _scrub_text(out.get(k))
    plan = out.get("ke_hoach_san_xuat")
    if isinstance(plan, dict):
        for pk, pv in list(plan.items()):
            if isinstance(pv, list):
                plan[pk] = [x for x in (_scrub_text(i) for i in pv) if x]
            elif isinstance(pv, str):
                plan[pk] = _scrub_text(pv)
        out["ke_hoach_san_xuat"] = plan
    out["nhan_xet"] = {"diem_tong": score, "ly_do_diem": _scrub_text(nx.get("ly_do_diem"))}
    return out


def build_prompt(
    meta: dict, context: dict, audio: dict, subtitle_text: str, evidence: dict | None = None,
    transcript: dict | None = None,
) -> str:
    asr_text = transcript_timestamped(transcript) if transcript else ""
    speech_parts: list[str] = []
    if asr_text:
        speech_parts.append("LỜI THOẠI NGHE ĐƯỢC (ASR tự động, có mốc thời gian — nguồn chính để hiểu nội dung):\n" + asr_text[:7000])
    if subtitle_text:
        speech_parts.append("PHỤ ĐỀ NHÚNG TRONG VIDEO:\n" + subtitle_text[:4000])
    if not speech_parts:
        speech_parts.append("(Video không có lời thoại nhận dạng được và không có phụ đề — chỉ mô tả những gì THẤY trên khung hình, không bịa lời nói.)")
    speech_block = "\n\n".join(speech_parts)
    ocr_block = _compact_ocr_lines(evidence)
    safe_meta = {
        "thoi_luong_giay": meta.get("duration_sec"),
        "do_phan_giai": f"{meta.get('video', {}).get('width')}x{meta.get('video', {}).get('height')}",
        "huong_khung_hinh": meta.get("video", {}).get("orientation"),
        "co_am_thanh": meta.get("has_audio"),
    }
    frames_note = (
        "Các khung hình dưới đây được trích theo thứ tự thời gian, kèm mốc thời gian. "
        "Hãy liên kết nhận xét với mốc thời gian cụ thể (MM:SS)."
    )
    return f"""Bạn là chuyên gia research nội dung video ngắn (TikTok / Reels / YouTube Shorts / video ads).

NHIỆM VỤ: Điền bảng research cho MỘT video bất kỳ, bằng tiếng Việt, dạng JSON thuần hợp lệ
theo đúng schema bên dưới (không code fence, không giải thích ngoài JSON).

THÔNG TIN VIDEO:
{json.dumps(safe_meta, ensure_ascii=False, indent=2)}

BỐI CẢNH SẢN XUẤT (do người dùng cung cấp):
{json.dumps(context, ensure_ascii=False, indent=2)}

ÂM THANH (mô tả bằng lời): {audio_summary_words(audio)}

{speech_block}

CHỮ HIỆN TRÊN MÀN HÌNH (OCR tự động, có thể sai chính tả/thiếu dấu — chỉ dùng như gợi ý, đừng chép nguyên văn nếu vô nghĩa):
{ocr_block}

{frames_note}

BỐI CẢNH SẢN XUẤT ở trên CHỈ dùng cho phần 'de_xuat_ap_dung' — KHÔNG dùng để điền cột sản phẩm của video.

CẤU TRÚC JSON BẮT BUỘC:
{{
  "san_pham": "Tên sản phẩm THẤT xuất hiện trong video (đọc từ lời thoại / thấy trên màn hình; không phải sản phẩm của người dùng); không có thì ''",
  "boi_canh_video": "Mùa vụ / thời điểm / bối cảnh / trend… (VD: Mùa đông, đang treatment)",
  "nhom_chinh": "CHỌN ĐÚNG 1 trong 10 nhóm: {', '.join(RESEARCH_GROUPS)}",
  "nhom_phu": "TỐI ĐA 2 nhóm trong danh sách trên, cách nhau bởi dấu phẩy; không lặp nhóm chính; không có thì ''",
  "hook_3s": "3 giây đầu nói gì, hình ảnh gì? (câu nói mở đầu, hình ảnh, hành động gây chú ý — ngắn gọn)",
  "goc_noi_dung": "Video đang khai thác vấn đề / góc nội dung nào? (kiến thức, nỗi đau, trải nghiệm, giải pháp, ưu đãi…)",
  "cach_the_hien": "CHỌN ĐÚNG 1 trong 7 hình thức: {', '.join(RESEARCH_FORMS)}",
  "diem_thu_hut": "Chi tiết nào khiến video đáng chú ý? (visual, biểu cảm, cách diễn đạt, tình huống, demo… — và quy đổi số đo kỹ thuật thành lời thường ví dụ 'hình thay đổi liên tục, ít gây nhàm mắt', KHÔNG ghi số)",
  "san_pham_xuat_hien": "Sản phẩm xuất hiện như thế nào? (cầm/hiện bao bì thật, thoa thử khi có bao bì, test kết cấu, before-after…; phân biệt rõ nếu chỉ nhắc tên bằng lời thoại, chỉ có chữ phủ màn hình, hoặc chỉ thoa kem không thấy bao bì)",
  "san_pham_giay": "Số giây LẦN ĐẦU THẤY VẬT THỂ sản phẩm thật (tuýp/hộp/lọ/bao bì) trong khung hình (1 phút 05 ghi 65); không thấy thì null",
  "chot_don": "Có yếu tố thúc đẩy mua hàng không? (CTA, giá, ưu đãi, voucher, combo, dẫn link…); không có thì ''",
  "nhan_dinh": "Yếu tố nổi bật nhất của video — ghi ngắn gọn 1 điểm đáng chú ý nhất",
  "key_win": [
    {{
      "ten": "tên điểm thắng / yếu tố khiến video hiệu quả",
      "moc_thoi_gian": "MM:SS hoặc khoảng MM:SS-MM:SS",
      "bang_chung": "cụ thể điều gì được NÓI (trích lời thoại) hoặc NHÌN THẤY trên khung hình, kèm mốc MM:SS — không dùng số đo kỹ thuật",
      "vi_sao_thang": "giải thích tác động tới người xem (retention / tin cậy / cảm xúc / conversion)",
      "muc_do": "cao|trung_binh|thap",
      "copy_duoc": "công thức có thể sao chép lại (1 câu ngắn gọn)"
    }}
  ],
  "goi_y_hook_thay_the": ["đúng 3 phương án hook mới, cụ thể, viết sẵn bằng tiếng Việt"],
  "de_xuat_ap_dung": [
    {{
      "y_tuong": "tên ý tưởng áp dụng vào sản xuất",
      "lay_tu_key_win": "tên key_win tương ứng (hoặc hook / cấu trúc)",
      "cach_lam": "hướng dẫn cụ thể từng bước: bối cảnh, lời thoại, góc máy, cắt dựng, hiệu ứng",
      "vi_du_script": "mẫu script/kịch bản ngắn bằng tiếng Việt, có thể đọc ngay",
      "uu_tien": "cao|trung_binh|thap",
      "do_kho": "de|trung_binh|kho"
    }}
  ],
  "nhan_xet": {{"diem_tong": 0-10, "ly_do_diem": "1 câu ngắn"}}
}}

QUY TẮC (BẮT BUỘC):
- Nguồn sự thật chính là LỜI THOẠI (ASR) + những gì THẤY trên khung hình + chữ trên màn hình. Đọc kỹ lời thoại để biết video nói về cái gì, sản phẩm gì, lợi ích gì, kêu gọi gì.
- TUYỆT ĐỐI KHÔNG dùng số đo kỹ thuật trong bất kỳ trường nào: không viết độ thay đổi giữa các khung, độ sáng, độ tương phản, dB, peak, quiet_windows, điểm ảnh, "dao động 31.7-71.7"... Người đọc bảng research không hiểu và không cần các số đó.
- KHÔNG chép các mảnh OCR vô nghĩa (chuỗi rời rạc, sai dấu, kiểu "nudngroiou", "MLEMAI", số lẻ). Nếu chữ trên màn hình không đọc được thành từ/câu có nghĩa thì bỏ qua.
- Mỗi trường research: viết TỪ KHÓA / CỤM NGẮN (1 dòng), cụ thể, có nội dung (VD: "Kem dưỡng phục hồi da khô, bong chóc" chứ không phải "sản phẩm chăm sóc da").
- Chỉ để trống ("") khi thật sự KHÔNG có thông tin cho trường đó trong cả lời thoại lẫn hình ảnh; không được bỏ qua trường chỉ vì khó. Riêng san_pham_giay để null nếu không thấy sản phẩm.
- san_pham: tên sản phẩm/thương hiệu đọc được trong lời thoại hoặc thấy trên màn hình; nếu ASR nghe gần đúng tên (sai chính tả nhẹ) thì ghi tên đã đọc, không thêm suy đoán.
- san_pham_giay: số giây LẦN ĐẦU THẤY VẬT THỂ sản phẩm thật (tuýp/hộp/lọ/bao bì cầm tay, đặt trong cảnh hoặc thẻ chèn). KHÔNG tính: tên sản phẩm nhắc trong lời thoại, chữ/tên thương hiệu phủ trên màn hình, watermark/logo nền tảng, hay thoa kem mà không thấy bao bì. Không thấy vật thể sản phẩm trong các khung đã kiểm tra thì null. 1 phút 05 ghi 65.
- san_pham_xuat_hien: mô tả đúng cách sản phẩm thật xuất hiện (cầm bao bì lúc nào, thoa cùng bao bì hay không, có lúc biến mất không); nếu chỉ có chữ phủ/lời thoại thì nói rõ là KHÔNG thấy bao bì.
- Nhóm chính/phụ và cách thể hiện phải khớp bằng chứng: có trải nghiệm cá nhân + giới thiệu sản phẩm -> Review/Testimonial; hướng dẫn/mẹo -> Educational; đau điểm da -> Pain Point; bán hàng/ưu đãi -> Conversion...
- key_win: mỗi mục phải có bằng chứng cụ thể bằng LỜI (trích câu nói trong lời thoại hoặc mô tả hành động/hình ảnh nhìn thấy, kèm mốc MM:SS). Chỉ giữ key_win có bằng chứng thật; nếu bằng chứng chỉ là số đo kỹ thuật hoặc OCR vô nghĩa thì BỎ, không bịa. Nên có 2-5 key_win chất lượng, ưu tiên hook, cách kể trải nghiệm, lợi ích sản phẩm, CTA.
- "vi_sao_thang" giải thích tác động tới người xem bằng ngôn ngữ đời thường; "copy_duoc" là công thức 1 câu có thể làm lại ngay.
- "nhom_chinh" và "nhom_phu" chỉ chọn trong 10 nhóm ở trên; "cach_the_hien" chỉ chọn trong 7 hình thức ở trên.
- goi_y_hook_thay_the: đúng 3 phương án hook mới, cụ thể, viết sẵn bằng tiếng Việt, bám đúng nội dung/sản phẩm của video.
- de_xuat_ap_dung: đề xuất cụ thể, hành động được; khi bối cảnh có "product" của người dùng thì bám sát sản phẩm đó (không đưa vào cột "san_pham").
- Trả về JSON thuần, tiếng Việt, không comment, không code fence.
"""


def _extract_json(raw: str) -> Any:
    raw = (raw or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        candidate = raw[start:end + 1]
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            # sửa lỗi escape thường gặp
            candidate = re.sub(r"(?<!\\)\n", " ", candidate)
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                pass
    raise ValueError("Model không trả về JSON hợp lệ")


def _encode_image(path: Path, *, max_width: int | None = None) -> tuple[str, str]:
    """Mã hoá ảnh sang base64; có thể thu nhỏ chiều ngang để tiết kiệm token vision."""
    mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    data = path.read_bytes()
    if max_width and mime.startswith("image/") and mime != "image/svg+xml":
        try:
            from io import BytesIO
            from PIL import Image
            with Image.open(BytesIO(data)) as im:
                if im.width > max_width:
                    h = max(1, round(im.height * max_width / im.width))
                    im2 = im.convert("RGB") if im.mode not in ("RGB", "L") else im
                    im2 = im2.resize((max_width, h), Image.Resampling.LANCZOS)
                    buf = BytesIO()
                    im2.save(buf, format="JPEG", quality=80)
                    data = buf.getvalue()
                    mime = "image/jpeg"
        except Exception:
            pass
    return base64.b64encode(data).decode("ascii"), mime


def _usage_of(resp) -> dict[str, int]:
    """Đọc UsageMetadata của google-genai response (nếu có)."""
    u = getattr(resp, "usage_metadata", None)
    if not u:
        return {}
    def g(*names):
        for n in names:
            v = getattr(u, n, None)
            if v is not None:
                return int(v)
        return 0
    prompt = g("prompt_token_count", "input_token_count")
    out = g("candidates_token_count", "output_token_count")
    thoughts = g("thoughts_token_count")
    cached = g("cached_content_token_count")
    total = g("total_token_count") or (prompt + out + thoughts)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": out + thoughts,
        "cached_tokens": cached,
        "total_tokens": total,
        "output_thought_tokens": thoughts,
    }


def call_gemini_native(
    prompt: str, frames: list[dict], *, model: str, api_key: str, base_url: str,
) -> tuple[str, dict[str, int]]:
    from google import genai
    from google.genai import types

    is_local_gw = "127.0.0.1" in base_url or "localhost" in base_url

    # Gateway local chi nhan anh when goi REST camelCase (inlineData/mimeType);
    # SDK serialize snake_case (inline_data/mime_type) nen gateway am tham bo anh.
    if is_local_gw:
        try:
            return _call_rest_generate(prompt, frames, model=model, api_key=api_key, base_url=base_url)
        except Exception as e:
            print(f"  [gw] REST {model} lỗi ({type(e).__name__}), thử SDK...", flush=True)

    opts = types.HttpOptions(base_url=base_url.rstrip("/"))
    client = genai.Client(api_key=api_key, http_options=opts)

    # Thử gửi ảnh thật trước ( Gemini native ); nếu gateway không chuyển ảnh, fallback sang mô tả ảnh
    parts: list[Any] = []
    for f in frames[:30]:
        b64, mime = _encode_image(Path(f["path"]))
        parts.append(types.Part(inline_data=types.Blob(data=b64, mime_type=mime)))
        parts.append(types.Part(text=f"[KHUNG {f['time_str']}]"))
    parts.append(types.Part(text=prompt))
    cfg = types.GenerateContentConfig(
        temperature=0.2,
        max_output_tokens=8192,
        response_mime_type="application/json",
    )
    try:
        resp = client.models.generate_content(model=model, contents=parts, config=cfg)
        text = resp.text or ""
        if text.strip():
            return text, _usage_of(resp)
    except Exception as e:
        if not is_local_gw:
            raise
        print(f"  [gw] {model} không nhận inline image ({type(e).__name__}), thử dạng text...", flush=True)

    text_prompt = build_text_only_prompt(prompt, frames)
    resp = client.models.generate_content(model=model, contents=text_prompt, config=cfg)
    return resp.text or "", _usage_of(resp)


def _usage_rest(u: dict) -> dict[str, int]:
    """Đổi usageMetadata (REST) sang cùng dạng với _usage_of."""
    if not isinstance(u, dict) or not u:
        return {}
    prompt = int(u.get("promptTokenCount") or 0)
    out = int(u.get("candidatesTokenCount") or 0)
    thoughts = int(u.get("thoughtsTokenCount") or 0)
    cached = int(u.get("cachedContentTokenCount") or 0)
    total = int(u.get("totalTokenCount") or 0) or (prompt + out + thoughts)
    return {
        "prompt_tokens": prompt, "completion_tokens": out + thoughts,
        "cached_tokens": cached, "total_tokens": total, "output_thought_tokens": thoughts,
    }


def _call_rest_generate(
    prompt: str, frames: list[dict], *, model: str, api_key: str, base_url: str,
    max_output_tokens: int = 8192, temperature: float = 0.2,
    response_json: bool = True, frame_width: int = 960,
) -> tuple[str, dict[str, int]]:
    """Gọi REST /v1beta/models/<model>:generateContent với part camelCase inlineData."""
    import urllib.request

    parts: list[dict[str, Any]] = []
    for f in frames[:30]:
        b64, mime = _encode_image(Path(f["path"]), max_width=frame_width)
        parts.append({"inlineData": {"mimeType": mime, "data": b64}})
        parts.append({"text": f"[KHUNG {f['time_str']}]"})
    parts.append({"text": prompt})
    gen_cfg: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": max_output_tokens}
    if response_json:
        gen_cfg["responseMimeType"] = "application/json"
    payload = {"contents": [{"parts": parts}], "generationConfig": gen_cfg}
    req = urllib.request.Request(
        base_url.rstrip("/") + f"/v1beta/models/{model}:generateContent",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}", "x-goog-api-key": api_key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    cand = (data.get("candidates") or [{}])[0]
    text = ""
    for p in ((cand.get("content") or {}).get("parts") or []):
        if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought"):
            text += p["text"]
    if not text.strip() or cand.get("finishReason") in ("SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT"):
        raise RuntimeError(f"Gateway trả rỗng ({cand.get('finishReason') or 'empty'})")
    return text, _usage_rest(data.get("usageMetadata") or {})


def call_openai_compatible(
    prompt: str, frames: list[dict], *, model: str, api_key: str, base_url: str,
) -> tuple[str, dict[str, int]]:
    import urllib.error
    import urllib.request

    content: list[dict[str, Any]] = [{"type": "text", "text": "Dưới đây là các khung hình trích từ video theo thứ tự thời gian:"}]
    for f in frames[:30]:
        b64, mime = _encode_image(Path(f["path"]))
        content.append({"type": "text", "text": f"[KHUNG {f['time_str']}]"})
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}", "detail": "low"}})
    content.append({"type": "text", "text": prompt})

    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.2,
        "max_tokens": 8192,
        "response_format": {"type": "json_object"},
    }).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as r:
        resp = json.loads(r.read().decode("utf-8"))
    u = resp.get("usage") or {}
    usage = {
        "prompt_tokens": int(u.get("prompt_tokens") or 0),
        "completion_tokens": int(u.get("completion_tokens") or 0),
        "cached_tokens": int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0),
        "total_tokens": int(u.get("total_tokens") or 0),
    } if u else {}
    return resp["choices"][0]["message"]["content"] or "", usage


def build_text_only_prompt(base_prompt: str, frames: list[dict]) -> str:
    """Dự phòng khi gateway không truyền được ảnh: chỉ gửi chữ OCR đọc được (không gửi số đo kỹ thuật)."""
    lines = ["CHỮ OCR ĐỌC ĐƯỢC TRÊN TỪNG KHUNG HÌNH (có thể sai chính tả, bỏ qua chuỗi vô nghĩa):"]
    for f in frames[:30]:
        chu = " | ".join(str(c).strip() for c in (f.get("ocr") or []) if len(str(c).strip()) >= 2)
        lines.append(f"- {f['time_str']}: {chu or '(không đọc được chữ)'}")
    return "\n".join(lines) + "\n\n" + base_prompt


# ---------------------------------------------------------------------------
# Nhận diện vật thể sản phẩm thật (vision-check độc lập, pin model nhìn được ảnh)
# ---------------------------------------------------------------------------

_DETECT_PROMPT = (
    "Mỗi ảnh sau là một khung hình của cùng một video ngắn, kèm nhãn mốc thời gian. "
    "Câu hỏi duy nhất: khung nào THẤY vật thể sản phẩm thật "
    "(tuýp/hộp/lọ/chai/bao bì sản phẩm) cầm trên tay, đặt trong cảnh hoặc hiện rõ trong khung? "
    "Dòng chữ chú thích/tên thương hiệu phủ trên màn hình và logo/watermark nền tảng KHÔNG tính. "
    "Người thoa kem/chất lên mặt mà không thấy bao bì thì là PRODUCT_NO. "
    "Mỗi khung trả đúng một dòng: <nhãn>=PRODUCT_YES <mô tả ngắn thứ nhìn thấy> "
    "hoặc <nhãn>=PRODUCT_NO <mô tả ngắn cảnh>. "
    "Nếu không nhìn thấy ảnh, trả IMAGE_NOT_VISIBLE. Chỉ trả các dòng kết quả."
)


def _parse_product_lines(text: str, valid: dict[float, float]) -> dict[float, tuple[bool, str]]:
    """Parse các dòng PRODUCT_YES/NO; chỉ nhận mốc khớp với valid {đã_làm_tròn: giây_gốc}."""
    out: dict[float, tuple[bool, str]] = {}
    for line in (text or "").splitlines():
        m = re.search(r"(?:\[?KHUNG\s*)?t\s*=\s*(\d+(?:[.,]\d+)?)\s*s\s*\]?\s*[=:]\s*PRODUCT_(YES|NO)\b[:\s-]*(.*)", line, re.I)
        if not m:
            continue
        key = round(float(m.group(1).replace(",", ".")), 1)
        if key not in valid:
            continue
        out[valid[key]] = (m.group(2).upper() == "YES", (m.group(3) or "").strip()[:160])
    return out


def _detect_batch(
    times_paths: list[tuple[float, Path]], *, model: str, api_key: str, base_url: str,
) -> tuple[dict[float, bool], dict[float, str], dict[str, int]]:
    """Gửi 1 mẻ khung hình đã gán nhãn tới vision model; trả (kết quả, mô tả, usage)."""
    valid = {round(t, 1): t for t, _p in times_paths}
    frames = [{"path": str(p), "time_str": fmt_time(t), "_t": t} for t, p in times_paths]
    parts: list[dict[str, Any]] = []
    for f in frames:
        b64, mime = _encode_image(Path(f["path"]), max_width=480)
        parts.append({"text": f"[KHUNG t={round(float(f['_t']), 1):.1f}s]"})
        parts.append({"inlineData": {"mimeType": mime, "data": b64}})
    parts.append({"text": _DETECT_PROMPT})
    import urllib.request
    payload = {"contents": [{"parts": parts}], "generationConfig": {"temperature": 0.0, "maxOutputTokens": 1200}}
    req = urllib.request.Request(
        base_url.rstrip("/") + f"/v1beta/models/{model}:generateContent",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}", "x-goog-api-key": api_key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    texts = []
    for p in ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []:
        if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought"):
            texts.append(p["text"])
    text = "\n".join(texts).strip()
    if "IMAGE_NOT_VISIBLE" in text.upper():
        raise RuntimeError("vision model khong thay anh (IMAGE_NOT_VISIBLE)")
    parsed = _parse_product_lines(text, valid)
    if not parsed:
        raise RuntimeError("vision model khong tra PRODUCT_YES/NO hop le")
    results = {t: v[0] for t, v in parsed.items()}
    descs = {t: v[1] for t, v in parsed.items()}
    return results, descs, _usage_rest(data.get("usageMetadata") or {})


def _extract_at_times(video: Path, times: list[float], out_dir: Path, *, width: int = 480) -> list[tuple[float, Path]]:
    """Trích frame tại các mốc giây cho trước (phục vụ bước tinh chỉnh mốc)."""
    ffmpeg = shutil.which("ffmpeg") or require_bin("ffmpeg")
    out_dir.mkdir(parents=True, exist_ok=True)
    out: list[tuple[float, Path]] = []
    for t in times:
        fp = out_dir / f"d{t:07.2f}s.jpg"
        p = run_cmd([ffmpeg, "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(video),
                     "-frames:v", "1", "-vf", f"scale='min({width},iw)':-2", "-q:v", "3", str(fp)])
        if p.returncode == 0 and fp.exists() and fp.stat().st_size > 0:
            out.append((round(t, 2), fp))
    return out


def detect_product_first_seen(
    video: Path, frames: list[dict], *, duration: float, out_dir: Path,
    cfg: dict[str, Any], batch_size: int = 8,
) -> dict[str, Any]:
    """Vision-check: mốc đầu tiên THẤY vật thể sản phẩm thật trong khung hình.

    Pin claude-opus-5 (model duy nhất qua gateway local nhìn thấy ảnh khi gửi
    camelCase). Mọi lỗi -> available=False để caller giữ giá trị AI, không crash.
    """
    result: dict[str, Any] = {
        "available": False, "second": None, "interval": None, "model": None,
        "method": "opus_vision_detector", "checked_times": [], "descriptions": {},
        "reason": "", "usage": {},
    }
    try:
        model = (os.getenv("VIDEO_VISION_MODEL") or "").strip() or "claude-opus-5"
        base_url = str(cfg.get("base_url") or "")
        if cfg.get("provider") != "gemini" or ("127.0.0.1" not in base_url and "localhost" not in base_url):
            result["reason"] = "vision detector chi chay qua gateway local (camelCase REST)"
            return result
        api_key = str(cfg.get("api_key") or "")
        pairs = sorted({(float(f["time"]), Path(f["path"])) for f in frames if f.get("path") and Path(str(f["path"])).exists()})
        if not pairs:
            result["reason"] = "khong co frame de kiem tra"
            return result
        usage_total: dict[str, int] = {}
        seen: dict[float, bool] = {}
        descs: dict[float, str] = {}
        for i in range(0, len(pairs), batch_size):
            chunk = [list(x) for x in pairs[i:i + batch_size]]
            try:
                res, d, u = _detect_batch([(t, p) for t, p in chunk], model=model, api_key=api_key, base_url=base_url)
            except Exception:
                # Thử lại từng lẻ 1-2 frame nếu mẻ lỗi
                res, d, u = {}, {}, {}
                for t, p in chunk:
                    try:
                        r1, d1, u1 = _detect_batch([(t, p)], model=model, api_key=api_key, base_url=base_url)
                        res.update(r1); d.update(d1); u = _merge_usage(u, u1)
                    except Exception:
                        continue
            if u:
                usage_total = _merge_usage(usage_total, u)
            seen.update(res); descs.update(d)
        result["usage"] = usage_total
        result["model"] = model
        checked = sorted(seen)
        result["checked_times"] = checked
        result["descriptions"] = {f"{t:.1f}": descs.get(t, "") for t in checked}
        if not checked:
            result["reason"] = "vision model khong tra ket qua hop le"
            return result
        yes_times = sorted(t for t, v in seen.items() if v)
        first_yes = yes_times[0] if yes_times else None
        if first_yes is None:
            result.update({"available": True, "second": None, "basis": "never_in_checked_frames", "interval": None})
            return result
        prev_no = max([t for t, v in seen.items() if not v and t < first_yes], default=None)
        second = first_yes
        basis = "first_yes_frame"
        interval = None if prev_no is None else [round(prev_no, 1), round(first_yes, 1)]
        # Tinh chinh: neu khoang NO truoc -> YES dau tien rong, trich them frame ben trong.
        if prev_no is not None and first_yes - prev_no > 0.45 and video and Path(video).exists():
            try:
                step = 0.2 if first_yes - prev_no <= 2.0 else 0.5
                extra_times = []
                t = round(prev_no + step, 1)
                while t < first_yes and len(extra_times) < 8:
                    extra_times.append(t)
                    t = round(t + step, 1)
                if extra_times:
                    det_dir = Path(out_dir) / "_detect"
                    extra = _extract_at_times(Path(video), extra_times, det_dir)
                    if extra:
                        res2, desc2, u2 = _detect_batch(extra, model=model, api_key=api_key, base_url=base_url)
                        if u2:
                            usage_total = _merge_usage(usage_total, u2)
                            result["usage"] = usage_total
                        seen.update(res2); descs.update(desc2)
                        result["checked_times"] = sorted(seen)
                        result["descriptions"] = {f"{t:.1f}": descs.get(t, "") for t in sorted(seen)}
                        yes2 = sorted(t for t, v in seen.items() if v and t <= first_yes)
                        if yes2:
                            second = yes2[0]
                            basis = "refined_first_yes_frame"
                            prevs = [t for t, v in seen.items() if not v and t < second]
                            interval = [round(max(prevs), 1), round(second, 1)] if prevs else interval
            except Exception as e:
                result["refine_error"] = f"{type(e).__name__}: {str(e)[:160]}"
        result.update({"available": True, "second": round(float(second), 1), "basis": basis, "interval": interval})
        return result
    except Exception as e:  # noqa: BLE001
        result["reason"] = f"{type(e).__name__}: {str(e)[:200]}"
        return result


def _merge_usage(total: dict[str, int], u: dict[str, int]) -> dict[str, int]:
    out = dict(total)
    for k in ("prompt_tokens", "completion_tokens", "cached_tokens", "total_tokens", "output_thought_tokens"):
        v = int(u.get(k) or 0)
        if v:
            out[k] = int(out.get(k) or 0) + v
    out.setdefault("prompt_tokens", 0)
    out.setdefault("completion_tokens", 0)
    out.setdefault("cached_tokens", 0)
    out.setdefault("total_tokens", 0)
    out["calls"] = int(out.get("calls") or 0) + 1
    return out


def analyze_with_ai(
    prompt: str, frames: list[dict], *, models: list[str], provider: str,
    api_key: str, base_url: str,
) -> tuple[dict[str, Any] | None, str, dict[str, int]]:
    """Thử lần lượt các model, trả về (parsed_json, model_dùng, usage_tổng)."""
    errors: list[str] = []
    usage_total: dict[str, int] = {}
    for model in models:
        for attempt in range(2):
            try:
                print(f"  -> Gọi {model} (lần {attempt + 1})...", flush=True)
                if provider == "openai":
                    raw, usage = call_openai_compatible(prompt, frames, model=model, api_key=api_key, base_url=base_url)
                else:
                    raw, usage = call_gemini_native(prompt, frames, model=model, api_key=api_key, base_url=base_url)
                if usage:
                    usage_total = _merge_usage(usage_total, usage)
                data = _extract_json(raw)
                if isinstance(data, dict):
                    return normalize_analysis(data), model, usage_total
                errors.append(f"{model}: JSON không phải object")
            except Exception as e:
                errors.append(f"{model}: {type(e).__name__}: {str(e)[:180]}")
                print(f"     lỗi: {errors[-1][:160]}", flush=True)
                if "429" in str(e) or "timeout" in str(e).lower():
                    time.sleep(2)
    return None, " | ".join(errors[-6:]), usage_total


def _auto_local_gateway() -> tuple[str, str]:
    """Tự dò gateway AI local đang chạy sẵn (agy-byom / Ollama / LM Studio...).

    Trả về (base_url, api_key) hoặc ("", "") nếu không thấy. Không gọi mạng ngoài,
    chỉ thăm dò localhost với timeout ngắn; không đọc file cấu hình chứa key của app khác.
    """
    import urllib.error
    import urllib.request

    candidates = [
        ("http://127.0.0.1:24180", "agy-byom-local"),   # agy-byom (Antigravity)
        ("http://127.0.0.1:11434/v1", "ollama"),        # Ollama OpenAI-compatible
        ("http://127.0.0.1:1234/v1", "lm-studio"),      # LM Studio
    ]
    for base, key in candidates:
        try:
            req = urllib.request.Request(base + "/models", headers={"Authorization": f"Bearer {key}"})
            with urllib.request.urlopen(req, timeout=0.8):
                return base, key
        except urllib.error.HTTPError:
            # Gateway trả 401 nghĩa là có service chạy nhưng cần key riêng -> không đoán key
            continue
        except Exception:
            continue
    return "", ""


def discover_gateways() -> list[dict[str, Any]]:
    """Quét nhanh các nguồn AI có sẵn trên máy: biến môi trường + gateway local.

    Chỉ thăm dò localhost (timeout ngắn), không đọc file chứa key của app khác,
    không trả API key về giao diện. Trả về danh sách gateway kèm model tìm được.
    """
    import urllib.request

    cfg = resolve_ai_config()
    env_sources = []
    for label, base_key, key_key in (
        ("Environment (Gemini)", "GOOGLE_GEMINI_BASE_URL", "GEMINI_API_KEY"),
        ("Environment (OpenAI)", "OPENAI_BASE_URL", "OPENAI_API_KEY"),
    ):
        base = (os.getenv(base_key) or "").strip()
        if base:
            env_sources.append({"name": label, "base_url": base,
                                "key": (os.getenv(key_key) or "").strip()})
    base, key = _auto_local_gateway()
    if base:
        label = "agy-byom (Antigravity)" if "24180" in base else (
            "Ollama" if "11434" in base else "LM Studio")
        env_sources.append({"name": label, "base_url": base, "key": key})

    results = []
    seen = set()
    for src in env_sources:
        base = src["base_url"].rstrip("/")
        if base in seen:
            continue
        seen.add(base)
        models = []
        candidates = [base + "/models", base + "/v1/models", base + "/v1beta/models"]
        for u in dict.fromkeys(candidates):
            try:
                req = urllib.request.Request(u, headers={"Authorization": f"Bearer {src['key']}"})
                with urllib.request.urlopen(req, timeout=1.0) as r:
                    d = json.loads(r.read().decode("utf-8", "replace"))
                arr = d.get("models") or d.get("data") or []
                if isinstance(arr, list):
                    for it in arr:
                        mid = (it.get("id") or it.get("name") or "") if isinstance(it, dict) else str(it)
                        if "/" in mid:
                            mid = mid.split("/")[-1]
                        if mid and mid not in models:
                            models.append(mid)
                    if models:
                        break
            except Exception:
                continue
        results.append({"name": src["name"], "base_url": base, "models": models[:40]})
    return results

def resolve_ai_config() -> dict[str, Any]:
    """Ưu tiên cấu hình người dùng đặt, rồi tự dò gateway/env đang có sẵn.

    Không cần điền .env nếu trên máy đã có agy-byom / Ollama / LM Studio,
    hoặc đã export sẵn biến môi trường (kiểu `key` / `model` mà AI agent đang dùng).
    """
    provider = (os.getenv("VIDEO_PROVIDER") or "").strip().lower()
    base = (os.getenv("GEMINI_BASE_URL") or os.getenv("GOOGLE_GEMINI_BASE_URL") or "").strip()
    key = (os.getenv("GEMINI_API_KEY") or "").strip()
    fallback = [m.strip() for m in (os.getenv("VIDEO_FALLBACK_MODELS") or "").split(",") if m.strip()]

    # Tự dò gateway local / key đã export sẵn trong phiên terminal này
    auto_note = " (tự phát hiện gateway local)"
    if not (key or os.getenv("OPENAI_API_KEY") or provider == "openai"):
        for env_key in ("GOOGLE_GEMINI_BASE_URL", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"):
            v = (os.getenv(env_key) or "").strip()
            if v and ("127.0.0.1" in v or "localhost" in v):
                base = base or v
                break
        if not base:
            guessed_base, guessed_key = _auto_local_gateway()
            if guessed_base:
                base, key = guessed_base, guessed_key
        if not key and base and ("127.0.0.1" in base or "localhost" in base):
            key = "agy-byom-local"
    if not key and not os.getenv("OPENAI_API_KEY"):
        key = (os.getenv("ANTHROPIC_API_KEY") or os.getenv("AI_API_KEY") or "").strip()

    if provider == "openai":
        base = (os.getenv("OPENAI_BASE_URL") or base or "https://api.openai.com/v1").strip()
        key = (os.getenv("OPENAI_API_KEY") or key).strip()
    elif not provider:
        if key and "127.0.0.1" not in base and "localhost" not in base:
            provider = "gemini"
        elif os.getenv("OPENAI_API_KEY"):
            provider = "openai"
            key = (os.getenv("OPENAI_API_KEY") or "").strip()
            base = (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip()
        elif key:
            provider = "gemini"
        else:
            return {"enabled": False,
                    "reason": "Chưa có API key/gateway local. Chạy --dry-run, hoặc nhờ AI agent cài theo INSTALL_WITH_AI.md"}

    if not key:
        key = "agy-byom-local" if ("127.0.0.1" in base or "localhost" in base) else ""
    if not key:
        return {"enabled": False, "reason": "Thiếu API key"}

    primary = (os.getenv("VIDEO_MODEL") or "").strip()
    if not primary:
        if "127.0.0.1" in base or "localhost" in base:
            # Qua gateway local: SDK snake_case lam gateway bo/an anh; fable chi nhan text.
            # claude-opus-5 nhin duoc anh khi gui REST camelCase inlineData (xem _call_rest_vision).
            primary = "claude-opus-5"
            fallback = fallback or ["claude-fable-5", "claude-sonnet-5-5", "deepseek-v4.1-flash-2"]
        else:
            primary = "gemini-2.5-flash" if provider == "gemini" else "gpt-4o-mini"

    models = list(dict.fromkeys([primary] + fallback))
    return {"enabled": True, "provider": provider, "api_key": key,
            "base_url": base or "https://generativelanguage.googleapis.com",
            "models": models, "auto_detected": bool(auto_note)}


# ---------------------------------------------------------------------------
# Xuất báo cáo
# ---------------------------------------------------------------------------

def render_markdown(report: dict[str, Any]) -> str:
    meta = report["meta"]
    ctx = report.get("context", {})
    raw_ai = report.get("analysis")
    ai = normalize_analysis(raw_ai) if raw_ai else None
    frames = report.get("frames", [])
    audio = report.get("audio", {})
    lines: list[str] = []

    lines += [
        f"# Phân tích video: {meta['file']}",
        "",
        f"*Tạo lúc: {report['generated_at']} | Thời lượng: {meta['duration_str']} | "
        f"{meta['video'].get('width', '?')}x{meta['video'].get('height', '?')} "
        f"({meta['video'].get('orientation', '?')}) | {meta['size_mb']} MB*",
        "",
    ]
    u = report.get("token_usage") or {}
    if u.get("total_tokens"):
        bits = [f"vào {int(u.get('prompt_tokens') or 0):,}", f"ra {int(u.get('completion_tokens') or 0):,}"]
        if u.get("cached_tokens"):
            bits.append(f"cache {int(u['cached_tokens']):,}")
        if int(u.get("calls") or 1) > 1:
            bits.append(f"{u['calls']} lần gọi")
        lines += [f"*Token phân tích: **{int(u['total_tokens']):,}** ({', '.join(bits)})*", ""]

    src = report.get("source") if isinstance(report.get("source"), dict) else None
    if src and src.get("url"):
        tinfo = src.get("info") or {}
        who = " · ".join(x for x in [tinfo.get("author"), tinfo.get("uploader")] if x)
        lines += [f"*Nguồn: {src['url']}" + (f" — {who}" if who else "") + "*"]
        if src.get("limited"):
            lines += ["", f"> [!WARNING] **Video giới hạn (không có luồng gốc):** {src.get('note') or ''}"]
        lines += [""]

    if ctx:
        lines += ["## Bối cảnh sản xuất", ""]
        for k, v in ctx.items():
            if v:
                lines.append(f"- **{k}**: {v}")
        lines.append("")

    if not ai:
        lines += [
            "> [!WARNING] Chưa có kết quả phân tích AI.",
            "",
            f"Lý do: `{report.get('ai_error') or 'chạy chế độ --dry-run'}`",
            "",
            "Bạn đã vẫn có sẵn metadata, danh sách khung hình và phân tích âm thanh bên dưới.",
            "",
        ]
    else:
        lines += ["## Bảng Research Video", ""]
        groups = [
            ("Nhận diện", [RESEARCH_FIELDS[0], RESEARCH_FIELDS[1]]),
            ("Nhóm Content", [RESEARCH_FIELDS[2], RESEARCH_FIELDS[3]]),
            ("Hook", [RESEARCH_FIELDS[4]]),
            ("Nội dung", [RESEARCH_FIELDS[5]]),
            ("Cách thể hiện", [RESEARCH_FIELDS[6]]),
            ("Điểm thu hút", [RESEARCH_FIELDS[7]]),
            ("Sản phẩm", [RESEARCH_FIELDS[8], RESEARCH_FIELDS[9]]),
            ("Chốt đơn", [RESEARCH_FIELDS[10]]),
            ("Nhận định", [RESEARCH_FIELDS[11]]),
        ]
        for gname, fields in groups:
            lines.append(f"**{gname}**")
            for key, label, _hint in fields:
                val = ai.get(key)
                if key == "san_pham_giay":
                    disp = f"{val:g}s" if isinstance(val, (int, float)) else "(trống — không quan sát được)"
                else:
                    disp = str(val) if val else "(trống — không quan sát được)"
                lines.append(f"- **{label}**: {disp}")
            lines.append("")

        lines += ["## 🏆 Key Win (điểm thắng đáng học)", ""]
        for i, kw in enumerate(ai.get("key_win", []), 1):
            lines += [
                f"### {i}. {kw.get('ten', '')} — `{kw.get('moc_thoi_gian', '')}` ({kw.get('muc_do', '')})",
                f"- **Bằng chứng**: {kw.get('bang_chung', '')}",
                f"- **Vì sao thắng**: {kw.get('vi_sao_thang', '')}",
                f"- **Công thức copy**: {kw.get('copy_duoc', '')}",
                "",
            ]
        if not ai.get("key_win"):
            lines += ["(Không có Key Win nào được ghi nhận.)", ""]

        lines += ["## 💡 Gợi ý hook thay thế", ""]
        for j, alt in enumerate(ai.get("goi_y_hook_thay_the", []), 1):
            lines.append(f"{j}. {alt}")
        if not ai.get("goi_y_hook_thay_the"):
            lines.append("(Không có gợi ý hook thay thế.)")
        lines.append("")

        lines += ["## 🚀 Đề xuất áp dụng vào sản xuất", ""]
        for i, p in enumerate(ai.get("de_xuat_ap_dung", []), 1):
            lines += [
                f"### {i}. {p.get('y_tuong', '')}",
                f"- **Kế thừa từ**: {p.get('lay_tu_key_win', '')} | **Ưu tiên**: {p.get('uu_tien', '')} | **Độ khó**: {p.get('do_kho', '')}",
                f"- **Cách làm**: {p.get('cach_lam', '')}",
                f"- **Script mẫu**: {p.get('vi_du_script', '')}",
                "",
            ]
        if not ai.get("de_xuat_ap_dung"):
            lines += ["(Không có đề xuất áp dụng nào.)", ""]

        plan = ai.get("ke_hoach_san_xuat", {})
        if plan:
            lines += ["## 📋 Kế hoạch sản xuất", ""]
            for title, key in [("Checklist trước quay", "checklist_truoc_quay"),
                               ("Storyboard gợi ý", "storyboard_goi_y"),
                               ("Chỉ số cần đo", "chi_so_can_do")]:
                items = plan.get(key, [])
                if items:
                    lines.append(f"**{title}**")
                    for it in items:
                        lines.append(f"- {it}")
                    lines.append("")
            if plan.get("cong_thuc_nhan_ban"):
                lines.append(f"**Công thức nhân bản**: {plan['cong_thuc_nhan_ban']}")
                lines.append("")

    # Phần phụ lục kỹ thuật
    lines += ["---", "", "## Phụ lục: dữ liệu trích xuất", ""]
    asr_text = transcript_timestamped(report.get("transcript"))
    if asr_text:
        lines += ["## 🎙️ Lời thoại nghe được (ASR)", ""]
        lines += [f"> {ln}" for ln in asr_text.splitlines()]
        lines += [""]
    if report.get("subtitle"):
        lines += ["## 📝 Phụ đề nhúng", "", "> " + str(report["subtitle"]).replace("\n", "\n> "), ""]
    if audio.get("available"):
        lines += [f"Âm thanh: {audio_summary_words(audio)}.", ""]
    if frames:
        lines += ["### Timeline khung hình", "", "| Mốc | Loại | Ảnh |", "|---|---|---|"]
        for f in frames:
            rel = os.path.basename(f["path"])
            lines.append(f"| {f['time_str']} | {f['kind']} | `{rel}` |")
        lines.append("")

    return "\n".join(lines) + "\n"


def render_html(report: dict[str, Any], frames_dir: Path) -> str:
    """Trang HTML tương tác: xem frame theo timeline + báo cáo Markdown."""
    try:
        import markdown as md
        body = md.markdown(render_markdown(report), extensions=["tables", "fenced_code"])
    except Exception:
        import html as _html
        body = "<pre>" + _html.escape(render_markdown(report)) + "</pre>"

    gallery = []
    for f in report.get("frames", []):
        name = os.path.basename(f["path"])
        gallery.append(
            f'<figure><img src="frames/{name}" loading="lazy" alt="{f["time_str"]}">'
            f'<figcaption>{f["time_str"]} · {f["kind"]}</figcaption></figure>'
        )
    return f"""<!doctype html>
<html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Video Analysis — {report['meta']['file']}</title>
<style>
:root{{--bg:#0f1117;--card:#181b24;--txt:#e8eaf0;--mut:#9aa3b2;--acc:#7c9cff}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--txt);
font:15px/1.7 system-ui,-apple-system,"Segoe UI",sans-serif}}
.wrap{{max-width:980px;margin:0 auto;padding:28px 20px 80px}}
h1,h2,h3{{line-height:1.3}}h1{{font-size:26px}}h2{{margin-top:36px;border-bottom:1px solid #2c3140;padding-bottom:8px}}
a{{color:var(--acc)}}code{{background:#232838;padding:2px 6px;border-radius:4px;font-size:13px}}
blockquote{{margin:16px 0;padding:10px 16px;background:#2a2118;border-left:3px solid #e0a458;border-radius:4px}}
table{{border-collapse:collapse;width:100%;font-size:13px}}th,td{{border:1px solid #2c3140;padding:6px 10px;text-align:left}}
.report{{background:var(--card);padding:22px 28px;border-radius:12px}}
.gallery{{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:12px;margin-top:16px}}
figure{{margin:0;background:var(--card);border-radius:8px;overflow:hidden;border:1px solid #2c3140}}
figure img{{width:100%;display:block;aspect-ratio:16/9;object-fit:contain;background:#000}}
figcaption{{padding:6px 8px;font-size:12px;color:var(--mut)}}
.tabs{{display:flex;gap:8px;margin:20px 0}}
button{{background:#232838;color:var(--txt);border:1px solid #32394c;padding:8px 16px;border-radius:8px;cursor:pointer;font-size:14px}}
button.active{{background:var(--acc);color:#0b0e16;border-color:var(--acc);font-weight:600}}
.hidden{{display:none}}
</style></head><body><div class="wrap">
<div class="tabs"><button id="b-report" class="active" onclick="show('report')">📄 Báo cáo</button>
<button id="b-frames" onclick="show('frames')">🖼️ Timeline khung hình ({len(gallery)})</button></div>
<div id="report" class="report">{body}</div>
<div id="frames" class="hidden"><h2>Timeline khung hình</h2><div class="gallery">{''.join(gallery)}</div></div>
</div><script>
function show(k){{document.getElementById('report').classList.toggle('hidden',k!=='report');
document.getElementById('frames').classList.toggle('hidden',k!=='frames');
document.getElementById('b-report').classList.toggle('active',k==='report');
document.getElementById('b-frames').classList.toggle('active',k==='frames');}}
</script></body></html>"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Phân tích video theo khung Research Video: sản phẩm, bối cảnh, nhóm content, hook, nội dung, cách thể hiện, điểm thu hút, chốt đơn, nhận định + Key Win / gợi ý hook / đề xuất áp dụng.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("video", help="Đường dẫn tới file video (hoặc link TikTok / Facebook công khai)")
    ap.add_argument("--out", default=None, help="Thư mục xuất kết quả (mặc định: outputs/<tên video>)")
    ap.add_argument("--goal", default="", help="Mục tiêu video (VD: tăng conversion, giữ chân, nhận diện thương hiệu)")
    ap.add_argument("--audience", default="", help="Đối tượng mục tiêu")
    ap.add_argument("--product", default="", help="Sản phẩm / dịch vụ / thương hiệu của bạn")
    ap.add_argument("--platform", default="", help="Nền tảng đích (TikTok, Reels, YouTube, ads...)")
    ap.add_argument("--model", default="", help="Model AI cụ thể (ghi đè VIDEO_MODEL)")
    ap.add_argument("--frames", type=int, default=24, help="Số khung hình tối đa (mặc định 24)")
    ap.add_argument("--dry-run", action="store_true", help="Chỉ trích xuất metadata/frame/âm thanh, không gọi AI")
    ap.add_argument("--no-asr", action="store_true", help="Bỏ qua bước nhận dạng lời thoại (ASR) — nhanh hơn nhưng AI sẽ không nghe được lời nói")
    ap.add_argument("--no-product-detect", action="store_true", help="Bỏ qua bước vision-check mốc xuất hiện sản phẩm thật")
    args = ap.parse_args()

    video = Path(args.video).expanduser().resolve()
    tiktok_info: dict[str, Any] | None = None
    raw_arg = (args.video or "").strip()
    if raw_arg.lower().startswith(("http://", "https://")):
        import tiktok_download
        dl_dir = ROOT / "uploads" / "cli-link"
        plat = tiktok_download.platform_of(raw_arg) or "tiktok"
        plat_label = "Facebook" if plat == "facebook" else "TikTok"
        print(f"🔗 Tải video từ {plat_label}: {raw_arg}", flush=True)
        try:
            video, tiktok_info = tiktok_download.download_link(raw_arg, dl_dir)
        except tiktok_download.TikTokError as e:
            print(f"❌ {e}", file=sys.stderr)
            return 2
        tiktok_info.setdefault("platform", plat)
        print(f"   Đã tải: {video.name} ({video.stat().st_size / (1024 * 1024):.1f} MB)"
              + ("  [giới hạn: ảnh bìa + giọng gốc + phụ đề ASR]" if tiktok_info.get("limited") else ""), flush=True)
    else:
        video = Path(args.video).expanduser().resolve()
    if not video.exists():
        print(f"❌ Không tìm thấy file: {video}", file=sys.stderr)
        return 2
    if video.suffix.lower() not in SUPPORTED_EXT:
        print(f"⚠️  Đuôi file '{video.suffix}' không nằm trong danh sách hỗ trợ, vẫn thử tiếp...", file=sys.stderr)

    out_dir = Path(args.out).expanduser().resolve() if args.out else ROOT / "outputs" / video.stem
    frames_dir = out_dir / "frames"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"🎬 Phân tích: {video.name}", flush=True)
    meta = probe_video(video)
    print(f"   {meta['duration_str']} | {meta['video'].get('width')}x{meta['video'].get('height')} "
          f"({meta['video'].get('orientation')}) | {meta['size_mb']} MB | audio={meta['has_audio']}", flush=True)

    print("🖼️  Trích khung hình...", flush=True)
    frames = extract_frames(video, frames_dir, meta["duration_sec"], max_frames=args.frames)
    print(f"   {len(frames)} khung hình", flush=True)

    print("🔊 Trích & đo âm thanh...", flush=True)
    wav = extract_audio(video, out_dir) if meta["has_audio"] else None
    audio = analyze_audio_energy(wav, meta["duration_sec"])

    # ASR chạy trên wav gốc TRƯỚC khi xoá — để AI biết video thực sự NÓI gì.
    transcript: dict[str, Any] = {"available": False, "segments": [], "text": "", "text_timestamped": "", "reason": ""}
    if args.no_asr:
        transcript["reason"] = "đã tắt bằng --no-asr"
    elif wav and wav.exists() and not args.dry_run:
        print("🎙️  Nhận dạng lời thoại (ASR offline)...", flush=True)
        t_asr = time.time()
        transcript = transcribe_audio(wav, meta["duration_sec"])
        if transcript.get("available"):
            n_seg = len(transcript.get("segments") or [])
            print(f"   {n_seg} đoạn lời thoại ({time.time() - t_asr:.0f}s)", flush=True)
        else:
            print(f"   (không có lời thoại: {str(transcript.get('reason') or '')[:160]})", flush=True)
    if wav and wav.exists():
        wav.unlink()  # không giữ wav thô cho nhẹ

    print("📝 Kiểm tra phụ đề nhúng...", flush=True)
    subs = extract_subtitles(video, out_dir)
    subtitle_text = srt_to_text(subs[0]) if subs else ""

    print("🔤 OCR chữ trong khung hình...", flush=True)
    ocr_frames(frames)
    evidence = frame_evidence(frames)

    context = {k: getattr(args, k) for k in ["goal", "audience", "product", "platform"] if getattr(args, k)}
    report: dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "video_path": str(video),
        "meta": meta,
        "context": context,
        "frames": frames,
        "audio": audio,
        "subtitle": subtitle_text[:6000],
        "transcript": transcript,
        "asr": {k: transcript.get(k) for k in ("available", "reason", "language")},
        "evidence": evidence,
        "analysis": None,
        "ai_model": None,
        "ai_error": None,
        "product_first_seen": None,
        "token_usage": None,
    }
    if tiktok_info:
        report["source"] = {
            "type": tiktok_info.get("platform") or "tiktok", "url": tiktok_info.get("source_url"),
            "limited": bool(tiktok_info.get("limited")), "note": tiktok_info.get("note") or "",
            "info": {k: tiktok_info.get(k) for k in (
                "id", "title", "desc", "author", "uploader", "duration",
                "view_count", "like_count", "stats", "resolution") if tiktok_info.get(k)},
        }

    if not args.dry_run:
        cfg = resolve_ai_config()
        if not cfg["enabled"]:
            report["ai_error"] = cfg["reason"]
            print(f"⚠️  Bỏ qua AI: {cfg['reason']}", flush=True)
        else:
            models = [args.model] + [m for m in cfg["models"] if m != args.model] if args.model else cfg["models"]
            prompt = build_prompt(meta, context, audio, subtitle_text, evidence, transcript=transcript)
            print(f"🤖 Phân tích bằng AI ({cfg['provider']})...", flush=True)
            analysis, used, usage = analyze_with_ai(
                prompt, frames, models=models, provider=cfg["provider"],
                api_key=cfg["api_key"], base_url=cfg["base_url"],
            )
            if usage:
                usage["model"] = used if analysis else None
                report["token_usage"] = usage
            if analysis:
                report["analysis"] = analysis
                report["ai_model"] = used
                print(f"   ✅ Xong với model: {used}", flush=True)
                if usage:
                    print(f"   🔢 Token: {usage.get('total_tokens', 0):,} tổng "
                          f"({usage.get('prompt_tokens', 0):,} vào + {usage.get('completion_tokens', 0):,} ra"
                          + (f", {usage.get('cached_tokens', 0):,} cache" if usage.get('cached_tokens') else "")
                          + f", {usage.get('calls', 1)} lần gọi)", flush=True)
            else:
                report["ai_error"] = used
                print(f"   ⚠️  AI không trả kết quả: {used[:300]}", flush=True)

        if not args.no_product_detect and os.getenv("VIDEO_NO_PRODUCT_DETECT") != "1":
            print("🍼 Kiểm tra mốc xuất hiện sản phẩm thật (vision)...", flush=True)
            det = detect_product_first_seen(
                video, frames, duration=meta["duration_sec"], out_dir=out_dir, cfg=cfg,
            )
            report["product_first_seen"] = {k: v for k, v in det.items() if k != "usage"}
            if det["usage"]:
                report["token_usage"] = _merge_usage(report.get("token_usage") or {}, det["usage"])
            if det["available"] and analysis:
                analysis["san_pham_giay"] = det["second"]
                if det.get("descriptions"):
                    print(f"   ✅ Sản phẩm thật đầu tiên: "
                          + (f"{det['second']:g}s" if det["second"] is not None else "không thấy")
                          + f" (vision {det['model']})", flush=True)
            elif det["available"]:
                print(f"   ✅ Sản phẩm thật đầu tiên: "
                      + (f"{det['second']:g}s" if det["second"] is not None else "không thấy")
                      + " (chưa có phân tích AI)", flush=True)
            else:
                print(f"   ⚠️  Bỏ qua vision-check sản phẩm: {str(det.get('reason') or '')[:160]}", flush=True)

    md_path = out_dir / "report.md"
    json_path = out_dir / "report.json"
    html_path = out_dir / "report.html"
    md_text = render_markdown(report)
    if frames:
        md_text += "\n\n---\n\n## Phụ lục: OCR chữ trong khung hình\n\n"
        for f in frames:
            md_text += f"- `{f['time_str']}`: {' · '.join(f.get('ocr') or []) or '(không đọc được chữ)'}\n"
    md_path.write_text(md_text, encoding="utf-8")
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        html_path.write_text(render_html(report, frames_dir), encoding="utf-8")
    except Exception as e:
        print(f"   (bỏ qua HTML: {e})", flush=True)

    pdf_path = out_dir / "report.pdf"
    pdf_ok = False
    try:
        from pdf_export import export_pdf
        pdf_ok = export_pdf(out_dir)
        if not pdf_ok:
            print("   (bỏ qua PDF: không tìm thấy Chrome/Edge)", flush=True)
    except Exception as e:
        print(f"   (bỏ qua PDF: {e})", flush=True)

    print(f"\n✅ Xong! Kết quả tại: {out_dir}", flush=True)
    print(f"   - {md_path.name}\n   - {json_path.name}\n   - {html_path.name}", flush=True)
    if pdf_ok:
        print(f"   - {pdf_path.name}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nĐã hủy.", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:
        print(f"\n❌ Lỗi: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)

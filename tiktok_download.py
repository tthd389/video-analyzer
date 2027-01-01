"""Tải video công khai từ link TikTok hoặc Facebook để đưa vào Video Analyzer.

Chỉ chấp nhận host chính thức của TikTok / Facebook, chỉ dùng cho video công khai.
Không vượt CAPTCHA / đăng nhập / giới hạn vùng hoặc đọc cookie của trình duyệt.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import requests

TIKTOK_HOSTS = {
    "tiktok.com", "www.tiktok.com", "www.tiktokv.com",
    "vm.tiktok.com", "vt.tiktok.com", "m.tiktok.com",
}
FACEBOOK_HOSTS = {
    "facebook.com", "www.facebook.com", "m.facebook.com", "mbasic.facebook.com",
    "web.facebook.com", "touch.facebook.com", "fb.watch", "www.fb.watch",
}
ALLOWED_HOSTS = TIKTOK_HOSTS | FACEBOOK_HOSTS
VIDEO_ID_RE = re.compile(r"/video/(\d+)")
EMBED_ID_RE = re.compile(r"/(?:embed|share/video)/(\d+)")
FB_ID_RE = re.compile(r"(?:[?&]v=(\d+)|/videos/(?:[^/?#]+/)?(\d+)|/reel/(\d+)|/share/[vr]/([A-Za-z0-9_\-]+))")
FB_WATCH_RE = re.compile(r"fb\.watch/([A-Za-z0-9_\-]+)")
MAX_BYTES = 4 * 1024 * 1024 * 1024

UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")


class TikTokError(Exception):
    """Lỗi tải link (giữ tên cũ để tương thích với mã gọi sẵn)."""


def platform_of(url: str) -> str:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    if host in FACEBOOK_HOSTS:
        return "facebook"
    if host in TIKTOK_HOSTS:
        return "tiktok"
    return ""


def validate_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise TikTokError("Chưa có link TikTok / Facebook.")
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        raise TikTokError("Link TikTok / Facebook phải bắt đầu bằng https://")
    host = (p.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise TikTokError(
            f"Chỉ hỗ trợ link công khai từ tiktok.com hoặc facebook.com / fb.watch "
            f"(nhận được: {host or '(không rõ)'})."
        )
    return url


def extract_video_id(url: str) -> str | None:
    m = VIDEO_ID_RE.search(url) or EMBED_ID_RE.search(url)
    if m:
        return m.group(1)
    m = FB_ID_RE.search(url or "") or FB_WATCH_RE.search(url or "")
    if m:
        return next((g for g in m.groups() if g), None)
    return None


def _facebook_error(exc: Exception) -> TikTokError:
    msg = str(exc).strip()
    low = msg.lower()
    if any(k in low for k in ("login", "sign in", "log in", "private", "captcha",
                              "blocked", "geo", "unavailable", "checkpoint", "consent")):
        return TikTokError(
            "Facebook yêu cầu đăng nhập / video riêng tư hoặc đang chặn link này từ máy hiện tại. "
            "Tool không vượt đăng nhập hay CAPTCHA — hãy mở Facebook tải video về máy, "
            "rồi dùng nút chọn file ở bước 1. Chi tiết: " + msg[:220]
        )
    return TikTokError(f"Không tải được video Facebook ({type(exc).__name__}): {msg[:220]}")


def download_facebook(url: str, dest_dir: Path) -> tuple[Path, dict]:
    """Tải video Facebook công khai qua yt-dlp (không dùng cookie/đăng nhập)."""
    validate_url(url)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        from yt_dlp import YoutubeDL
    except ImportError as e:
        raise TikTokError("Chưa cài yt-dlp. Chạy: pip install -r requirements.txt") from e

    vid = extract_video_id(url) or "video"
    # Không truyền cookies / username / password: chỉ lấy nội dung công khai.
    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30,
        "noprogress": True, "overwrites": True,
        "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
                  "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
        "outtmpl": str(dest_dir / f"facebook_{vid}.%(ext)s"),
    }
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True) or {}
    except Exception as e:  # noqa: BLE001
        raise _facebook_error(e) from e

    got: Path | None = None
    for rd in (info.get("requested_downloads") or []):
        fp = rd.get("filepath") or rd.get("_filename")
        if fp and Path(fp).exists() and Path(fp).stat().st_size > 1024:
            got = Path(fp)
            break
    if got is None:
        for cand in sorted(dest_dir.glob(f"facebook_{vid}.*"), key=lambda p: p.stat().st_mtime, reverse=True):
            if cand.suffix.lower() in (".mp4", ".webm", ".mov", ".mkv") and cand.stat().st_size > 1024:
                got = cand
                break
    if got is None or got.stat().st_size > MAX_BYTES:
        raise TikTokError(
            "Facebook không trả file video công khai cho link này (có thể cần đăng nhập). "
            "Hãy tải video về máy rồi dùng nút chọn file ở bước 1."
        )

    meta: dict = {
        "source": "facebook", "source_url": url, "id": str(info.get("id") or vid),
        "platform": "facebook", "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "duration": info.get("duration"),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "limited": False, "note": "",
        "file_name": got.name,
        "resolution": f"{info.get('width') or '?'}x{info.get('height') or '?'}",
    }
    return got, meta


def download_link(url: str, dest_dir: Path) -> tuple[Path, dict]:
    """Điều phối tải theo nền tảng: TikTok hoặc Facebook."""
    url = validate_url(url)
    if platform_of(url) == "facebook":
        return download_facebook(url, dest_dir)
    return download_tiktok(url, dest_dir)


# ---------------------------------------------------------------------------
# Tải file
# ---------------------------------------------------------------------------

def _download(url: str, dest: Path, referer: str = "https://www.tiktok.com/", timeout: int = 120) -> int:
    headers = {"User-Agent": UA_MOBILE, "Referer": referer, "Accept": "*/*"}
    with requests.get(url, headers=headers, stream=True, timeout=timeout) as r:
        r.raise_for_status()
        total = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1024 * 256):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_BYTES:
                    raise TikTokError("File video quá lớn (> 4 GB).")
                f.write(chunk)
    if total < 1024:
        raise TikTokError("File tải về quá nhỏ.")
    return total


# ---------------------------------------------------------------------------
# yt-dlp (TikTok)
# ---------------------------------------------------------------------------

def _ydl_opts(**extra) -> dict:
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30,
            "noprogress": True, "overwrites": True,
            "extractor_args": {"tiktok": {"app_info": [""]}}}
    opts.update(extra)
    return opts


def _extract_ytdlp(url: str) -> dict:
    try:
        from yt_dlp import YoutubeDL
    except ImportError as e:
        raise TikTokError("Chưa cài yt-dlp. Chạy: pip install -r requirements.txt") from e
    try:
        with YoutubeDL(_ydl_opts()) as ydl:
            return ydl.extract_info(url, download=False) or {}
    except Exception as e:  # noqa: BLE001
        msg = str(e).strip()
        low = msg.lower()
        if "blocked" in low or "captcha" in low or "login" in low:
            raise TikTokError(
                "TikTok đang chặn link này từ máy hiện tại (cần đăng nhập / giới hạn vùng). "
                "Hãy mở TikTok tải video về máy rồi dùng nút chọn file ở bước 1."
            ) from e
        raise TikTokError(f"Không đọc được link TikTok ({type(e).__name__}): {msg[:180]}") from e


def _ytdlp_download(url: str, vid: str, dest_dir: Path, format_id: str) -> Path | None:
    """Để yt-dlp tự tải (nó giả lập trình duyệt nên CDN TikTok không chặn 403)."""
    try:
        from yt_dlp import YoutubeDL
        opts = _ydl_opts(format=str(format_id), outtmpl=str(dest_dir / f"tiktok_{vid}.%(ext)s"))
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True) or {}
    except Exception:
        return None
    for rd in (info.get("requested_downloads") or []):
        fp = rd.get("filepath") or rd.get("_filename")
        if fp and Path(fp).exists() and Path(fp).stat().st_size > 1024:
            return Path(fp)
    for cand in sorted(dest_dir.glob(f"tiktok_{vid}.*")):
        if cand.suffix.lower() in (".mp4", ".webm", ".mov", ".mkv") and cand.stat().st_size > 1024:
            return cand
    return None


# ---------------------------------------------------------------------------
# Đọc trang video (api-data) để lấy playAddr / ảnh bìa / phụ đề / mô tả
# ---------------------------------------------------------------------------

def _fetch_page_info(url: str, vid: str) -> dict:
    out: dict = {}
    candidates = [url]
    for c in (f"https://www.tiktok.com/@_/video/{vid}",):
        if c not in candidates:
            candidates.append(c)
    html = ""
    for u in candidates:
        try:
            r = requests.get(u, headers={"User-Agent": UA_MOBILE, "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8"},
                             timeout=30)
        except Exception:
            continue
        if r.status_code == 200 and len(r.text) > 5000:
            html = r.text
            if "api-data" in html:
                break
    if not html:
        return out

    item = None
    m = re.search(r'<script id="api-data"[^>]*>(.*?)</script>', html, re.S)
    if m:
        try:
            d = json.loads(m.group(1))
            item = (((d.get("videoDetail") or {}).get("itemInfo") or {}).get("itemStruct"))
        except Exception:
            item = None
    if not item:
        m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', html, re.S)
        if m:
            try:
                d = json.loads(m.group(1))
                scope = d.get("__DEFAULT_SCOPE__") or {}
                vd = scope.get("webapp.video-detail") or {}
                item = ((vd.get("itemInfo") or {}).get("itemStruct"))
            except Exception:
                item = None
    if not item:
        return out

    v = item.get("video") or {}
    author = item.get("author") or {}
    stats = item.get("stats") or {}
    out.update({
        "desc": item.get("desc") or "",
        "author": author.get("nickname") or author.get("uniqueId") or "",
        "uploader": author.get("uniqueId") or "",
        "stats": {
            "play": stats.get("playCount"), "like": stats.get("diggCount"),
            "comment": stats.get("commentCount"), "share": stats.get("shareCount"),
            "save": stats.get("collectCount"),
        },
        "duration": v.get("duration") or out.get("duration"),
        "cover": v.get("originCover") or v.get("cover") or "",
    })
    play = (v.get("playAddr") or v.get("downloadAddr") or "").strip()
    if play.startswith("http"):
        out["play_url"] = play.replace("\\u002F", "/")

    # phụ đề ASR / phụ đề có sẵn: ưu tiên tiếng Việt
    subs = v.get("subtitleInfos") or []
    ranked = sorted(subs, key=lambda s: (0 if "vie" in (s.get("LanguageCodeName") or "").lower() else 1,
                                         0 if s.get("Format") == "webvtt" else 1))
    for s in ranked:
        su = s.get("Url")
        if not su:
            continue
        try:
            rr = requests.get(su, headers={"User-Agent": UA_MOBILE, "Referer": "https://www.tiktok.com/"}, timeout=25)
            if rr.status_code == 200 and 20 < len(rr.text) < 200_000 and "WEBVTT" in rr.text.upper():
                out["vtt"] = rr.text
                out["vtt_lang"] = s.get("LanguageCodeName") or ""
                break
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Nguồn dự phòng công khai: TikWM API (trả luồng video gốc khi trang ẩn playAddr)
# ---------------------------------------------------------------------------

TIKWM_API = "https://www.tikwm.com/api/"


def _fetch_tikwm(url: str) -> dict:
    """Gọi API công khai TikWM để lấy play/hdplay của video công khai."""
    try:
        r = requests.get(TIKWM_API, params={"url": url, "hd": "1"},
                         headers={"User-Agent": UA_MOBILE, "Accept": "application/json"}, timeout=30)
        d = (r.json() or {}).get("data") or {}
        if int((r.json() or {}).get("code") or 0) != 0:
            return {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _download_tikwm(url: str, vid: str, dest_dir: Path, tw: dict) -> tuple[Path, dict] | None:
    """Ưu tiên bản HD (1080p), fallback bản thường (h264). Trả (file, info nạp thêm)."""
    for key, prefer_hd in (("hdplay", True), ("play", False), ("wmplay", False)):
        u = tw.get(key)
        if not isinstance(u, str) or not u.startswith("http"):
            continue
        ext = "mp4"
        dest = dest_dir / f"tiktok_{vid}.{ext}"
        try:
            _download(u, dest, url, timeout=180)
        except Exception:
            continue
        if dest.exists() and dest.stat().st_size > 1024:
            return dest, {
                "file_name": dest.name,
                "source_method": "tikwm_hd" if prefer_hd else "tikwm",
                "resolution": "1080x1920" if prefer_hd else "576x1024",
                "duration": tw.get("duration") or None,
            }
    return None


# ---------------------------------------------------------------------------
# Dựng video dạng thẻ: ảnh bìa + audio + phụ đề cháy
# ---------------------------------------------------------------------------

def _build_limited_video(audio: Path, info: dict, dest: Path) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    work = dest.parent / ".tiktok_work"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    try:
        cover = work / "cover.jpg"
        has_cover = False
        if info.get("cover"):
            try:
                _download(info["cover"], cover, "https://www.tiktok.com/", timeout=30)
                has_cover = cover.exists() and cover.stat().st_size > 2000
            except Exception:
                has_cover = False

        a_ext = audio.suffix.lstrip(".") or "mp3"
        a_file = work / f"audio.{a_ext}"
        shutil.copyfile(audio, a_file)

        has_sub = False
        if info.get("vtt"):
            (work / "subs.vtt").write_text(info["vtt"], encoding="utf-8")
            r = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", "subs.vtt", "subs.srt"],
                               cwd=str(work), capture_output=True, text=True, encoding="utf-8", errors="replace")
            has_sub = r.returncode == 0 and (work / "subs.srt").exists() and (work / "subs.srt").stat().st_size > 20

        dur = 0.0
        fp = shutil.which("ffprobe")
        if fp:
            p = subprocess.run([fp, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(a_file)],
                               capture_output=True, text=True)
            try:
                dur = float((p.stdout or "0").strip() or 0)
            except ValueError:
                dur = 0.0

        out_name = dest.name
        cmd = [ffmpeg, "-y", "-loglevel", "error"]
        if has_cover:
            cmd += ["-loop", "1", "-framerate", "2", "-i", "cover.jpg"]
        else:
            cmd += ["-f", "lavfi", "-i", "color=c=0x101820:s=540x960:r=2"]
        cmd += ["-i", a_file.name]
        if has_sub:
            cmd += ["-i", "subs.srt"]
        cmd += ["-map", "0:v:0", "-map", "1:a:0"]
        if has_sub:
            cmd += ["-map", "2:s:0"]
        if has_sub:
            cmd += ["-vf", "subtitles=subs.srt:force_style='Fontsize=20,Alignment=2,MarginV=36,Outline=2'"]
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-tune", "stillimage",
                "-g", "4", "-c:a", "aac", "-b:a", "128k"]
        if has_sub:
            cmd += ["-c:s", "mov_text", "-metadata:s:s:0", "language=vie"]
        if dur > 0:
            cmd += ["-t", f"{dur:.2f}"]
        cmd += ["-shortest", str(dest)]
        r = subprocess.run(cmd, cwd=str(work), capture_output=True, text=True, encoding="utf-8", errors="replace")
        return r.returncode == 0 and dest.exists() and dest.stat().st_size > 5000
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# API TikTok (giữ nguyên luồng cũ)
# ---------------------------------------------------------------------------

def download_tiktok(url: str, dest_dir: Path) -> tuple[Path, dict]:
    """Tải video từ link TikTok vào dest_dir. Trả (đường dẫn file, info)."""
    url = validate_url(url)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    data = _extract_ytdlp(url)
    vid = str(data.get("id") or extract_video_id(url) or "video")
    info: dict = {
        "source": "tiktok", "platform": "tiktok", "source_url": url, "id": vid,
        "title": data.get("title"),
        "uploader": data.get("uploader") or data.get("channel"),
        "duration": data.get("duration"),
        "view_count": data.get("view_count"),
        "like_count": data.get("like_count"),
        "limited": False, "note": "",
    }

    fmts = [f for f in (data.get("formats") or []) if f.get("url")]
    video_fmts = [f for f in fmts if f.get("vcodec") not in (None, "none")]
    audio_fmts = [f for f in fmts if f.get("acodec") not in (None, "none")]

    # 1) có video -> tải bản đẹp nhất (ưu tiên yt-dlp tự tải, fallback requests)
    if video_fmts:
        best = max(video_fmts, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
        ext = (best.get("ext") or "mp4").lstrip(".")
        if ext not in ("mp4", "webm", "mov", "mkv"):
            ext = "mp4"
        fname = f"tiktok_{vid}.{ext}"
        dest = dest_dir / fname
        got: Path | None = None
        if best.get("format_id"):
            got = _ytdlp_download(url, vid, dest_dir, best["format_id"])
        if got is None:
            try:
                _download(best["url"], dest, url)
                got = dest
            except Exception:
                got = None
        if got is not None:
            info.update({"file_name": got.name, "format": best.get("format_id"),
                         "resolution": f"{best.get('width') or '?'}x{best.get('height') or '?'}"})
            return got, info

    # 2) thử đọc trang video
    page = _fetch_page_info(url, vid)
    for k in ("desc", "author", "stats"):
        if page.get(k):
            info[k] = page[k]

    if page.get("play_url"):
        fname = f"tiktok_{vid}.mp4"
        dest = dest_dir / fname
        try:
            _download(page["play_url"], dest, url)
            info.update({"file_name": fname, "resolution": "playAddr"})
            return dest, info
        except Exception:
            pass

    # 3) API công khai TikWM -> lấy luồng video gốc (ưu tiên HD 1080p)
    tw = _fetch_tikwm(url)
    if tw:
        for k in ("title", "author", "duration", "play_count", "digg_count",
                  "comment_count", "share_count", "collect_count"):
            if tw.get(k) and not info.get(k):
                info[k] = tw[k]
        got_tw = _download_tikwm(url, vid, dest_dir, tw)
        if got_tw:
            dest, extra = got_tw
            info.update(extra)
            return dest, info

    # 4) fallback: audio + bìa + phụ đề
    if audio_fmts:
        best_a = max(audio_fmts, key=lambda f: f.get("tbr") or 0)
        ext = (best_a.get("ext") or "mp3").lstrip(".")
        if ext not in ("mp3", "m4a", "aac", "wav", "ogg", "webm"):
            ext = "mp3"
        audio_path = dest_dir / f"tiktok_{vid}_audio.{ext}"
        _download(best_a["url"], audio_path, url)
        fname = f"tiktok_{vid}.mp4"
        dest = dest_dir / fname
        if _build_limited_video(audio_path, page, dest):
            try:
                audio_path.unlink()
            except OSError:
                pass
            info.update({
                "file_name": fname, "limited": True,
                "note": ("TikTok không trả luồng video gốc cho link này khi chưa đăng nhập — "
                         "đã dựng video từ ảnh bìa + giọng nói gốc + phụ đề ASR của TikTok. "
                         "Kết quả phân tích hình ảnh chỉ mang tính tham khảo; muốn phân tích khung hình gốc, "
                         "hãy tải video về máy rồi chọn file ở bước 1."),
            })
            return dest, info
        if audio_path.exists():
            info.update({"file_name": audio_path.name, "limited": True})
            return audio_path, info

    raise TikTokError(
        "Link này không có video/âm thanh công khai để tải tự động. "
        "Hãy mở TikTok tải video về máy, rồi dùng nút chọn file ở bước 1."
    )


if __name__ == "__main__":
    import sys
    d = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("test_assets/link/out")
    p, inf = download_link(sys.argv[1], d)
    print("OK", p, p.stat().st_size)
    print(json.dumps(inf, ensure_ascii=False, indent=1))

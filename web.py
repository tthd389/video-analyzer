"""Video Analyzer — giao diện web local (Flask).

Chạy:  python web.py            -> tự mở trình duyệt tại http://127.0.0.1:8765
       python web.py --port 9000 --no-browser

Server chỉ nghe trên 127.0.0.1 (máy của bạn). Mỗi lần phân tích được chạy
bằng cách gọi analyze.py trong tiến trình con, nhật ký tiến độ được stream
về giao diện theo kiểu polling.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from flask import Flask, abort, jsonify, request, send_from_directory

import analyze  # nạp .env + cung cấp resolve_ai_config()
import batch
import excel_export
import pdf_export
import tiktok_download
import workbook

BASE = Path(__file__).resolve().parent
UPLOADS = BASE / "uploads"
OUTPUTS = BASE / "outputs"
WEBAPP = BASE / "webapp"

JOB_ID_RE = re.compile(r"^[0-9a-zA-Z_\-]{6,48}$")
VIDEO_EXT = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv", ".wmv", ".ts", ".mpeg", ".mpg",
    ".3gp", ".ogg",
}

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024 * 1024  # 4 GB

JOBS: dict[str, dict] = {}
BATCHES: dict[str, dict] = {}
LOCK = threading.Lock()
BATCH_LOCK = threading.Lock()
BATCHES_DIR = OUTPUTS / "_batches"
SESSIONS_DIR = BATCHES_DIR / "_sessions"


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------

def safe_name(name: str) -> str:
    name = os.path.basename((name or "").strip())
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.lstrip(". ") or "video"
    if len(name) > 120:
        stem, ext = os.path.splitext(name)
        name = stem[:110] + ext
    return name


def new_job_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + os.urandom(2).hex()


def _write_meta(out_dir: Path, meta: dict) -> None:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "job.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _read_meta(out_dir: Path) -> dict:
    p = out_dir / "job.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _prepare_uploaded_job(url: str, ctx: dict, model: str, frames: str, dry: bool) -> tuple[str, Path, dict]:
    """Tải video công khai từ link (TikTok/Facebook), tạo thư mục job + job.json. Dùng chung cho 1 link & batch."""
    jid = new_job_id()
    up_dir = UPLOADS / jid
    out_dir = OUTPUTS / jid
    up_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        tiktok_download.validate_url(url)
        vpath, tinfo = tiktok_download.download_link(url, up_dir)
    except tiktok_download.TikTokError:
        raise
    except Exception as e:  # noqa: BLE001
        raise tiktok_download.TikTokError(f"Tải video từ link thất bại ({type(e).__name__}): {str(e)[:180]}")
    plat = tinfo.get("platform") or tiktok_download.platform_of(url) or "tiktok"
    fname = vpath.name
    meta = {
        "id": jid, "file_name": fname,
        "size_mb": round(vpath.stat().st_size / (1024 * 1024), 2),
        "context": ctx, "model": model, "frames": int(frames), "dry_run": dry,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": plat, "source_url": url,
        "limited": bool(tinfo.get("limited")), "note": tinfo.get("note") or "",
        "link_info": {k: tinfo.get(k) for k in (
            "id", "title", "desc", "author", "uploader", "duration",
            "view_count", "like_count", "stats", "resolution",
        ) if tinfo.get(k)},
    }
    # Tương thích ngược với các chỗ còn đọc khóa "tiktok".
    meta["tiktok"] = dict(meta["link_info"])
    if plat == "facebook":
        meta["facebook"] = dict(meta["link_info"])
    _write_meta(out_dir, meta)
    return jid, vpath, meta


def build_result(jid: str) -> dict | None:
    """Đọc report.json từ đĩa, bổ sung URL ảnh/video để giao diện hiển thị."""
    out = OUTPUTS / jid
    rj = out / "report.json"
    if not rj.exists():
        return None
    try:
        rep = json.loads(rj.read_text(encoding="utf-8"))
    except Exception:
        return None

    frames = rep.get("frames") or []
    for f in frames:
        f["url"] = f"/outputs/{jid}/frames/{os.path.basename(f.get('path', ''))}"

    meta = _read_meta(out)
    fname = meta.get("file_name") or (rep.get("meta") or {}).get("file")
    video_url = None
    if fname and (UPLOADS / jid / fname).exists():
        video_url = f"/media/{jid}/{quote(fname)}"

    if not (out / "report.pdf").exists() and (out / "report.html").exists():
        try:
            pdf_export.export_pdf(out)
        except Exception:
            pass

    files = {}
    for k in ("md", "txt", "json", "html", "pdf"):
        if (out / f"report.{k}").exists():
            files[k] = f"/outputs/{jid}/report.{k}"

    rep["_job_id"] = jid
    rep["_video_url"] = video_url
    rep["_files"] = files
    rep["_file_name"] = fname
    if rep.get("analysis"):
        rep["analysis"] = analyze.normalize_analysis(rep["analysis"])
    return {"job_id": jid, "report": rep, "video_url": video_url, "files": files, "meta": meta}


# ---------------------------------------------------------------------------
# Chạy analyze.py trong tiến trình con + theo dõi log
# ---------------------------------------------------------------------------

def _run_analyze_cmd(jid: str, cmd: list[str], cancel_fn=None, on_line=None) -> tuple[int, list[str]]:
    """Chạy analyze.py trong tiến trình con, gom log. Dùng chung cho chạy lẻ và hàng loạt."""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.Popen(
        cmd, cwd=str(BASE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
    )
    job = {"id": jid, "status": "running", "log": [], "t0": time.time(),
           "meta": {}, "result": None, "proc": proc, "cancel": False, "error": None}
    with LOCK:
        JOBS[jid] = job
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\r\n")
        if line:
            lines.append(line)
            job["log"].append(line)
            if on_line:
                on_line(line)
    rc = proc.wait()
    with LOCK:
        if JOBS.get(jid) is job:
            JOBS.pop(jid, None)
    if cancel_fn and cancel_fn():
        return rc, lines
    return rc, lines


def _worker(job: dict, cmd: list[str]) -> None:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(BASE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
        )
    except Exception as e:
        job["status"] = "error"
        job["error"] = f"Không khởi chạy được analyze.py: {e}"
        job["log"].append("❌ " + job["error"])
        return

    job["proc"] = proc
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\r\n")
        if line:
            job["log"].append(line)
    rc = proc.wait()
    job["elapsed"] = round(time.time() - job["t0"], 1)

    if job.get("cancel"):
        job["status"] = "cancelled"
        return

    res = build_result(job["id"])
    if rc == 0 and res is not None:
        job["result"] = res
        job["status"] = "done"
    else:
        job["status"] = "error"
        tail = [ln for ln in job["log"][-6:] if ln.strip()]
        job["error"] = " | ".join(tail) or f"analyze.py thoát với mã {rc}"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory(WEBAPP, "index.html")


@app.route("/api/config")
def api_config():
    try:
        cfg = analyze.resolve_ai_config()
    except Exception as e:  # pragma: no cover
        cfg = {"enabled": False, "reason": str(e)}
    return jsonify({
        "ai_enabled": bool(cfg.get("enabled")),
        "provider": cfg.get("provider"),
        "base_url": cfg.get("base_url"),
        "models": cfg.get("models", []),
        "auto_detected": bool(cfg.get("auto_detected")),
        "reason": cfg.get("reason"),
    })


@app.route("/api/gateway", methods=["GET", "POST"])
def api_gateway():
    """Quét gateway/model AI đang có sẵn trên máy (không trả API key)."""
    try:
        return jsonify({"gateways": analyze.discover_gateways()})
    except Exception as e:  # noqa: BLE001
        return jsonify({"gateways": [], "error": f"{type(e).__name__}: {str(e)[:200]}"})


def _cleanup_paths(*dirs: Path) -> None:
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)


@app.route("/api/analyze", methods=["POST"])
def api_analyze():
    url = (request.form.get("url") or "").strip()
    f = None if url else request.files.get("video")
    if not url and (f is None or not f.filename):
        return jsonify({"error": "Chưa có file video hoặc link TikTok / Facebook."}), 400

    ext = "" if url else os.path.splitext(f.filename)[1].lower()
    if not url and ext not in VIDEO_EXT:
        return jsonify({"error": f"Định dạng '{ext or '(không rõ)'}' chưa hỗ trợ. "
                                 f"Hỗ trợ: {', '.join(sorted(VIDEO_EXT))}"}), 400

    jid = new_job_id()
    up_dir = UPLOADS / jid
    out_dir = OUTPUTS / jid
    up_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    tinfo: dict = {}
    if url:
        # Kiểm tra định dạng link trước khi tạo thư mục job
        try:
            tiktok_download.validate_url(url)
        except tiktok_download.TikTokError as e:
            shutil.rmtree(up_dir, ignore_errors=True)
            shutil.rmtree(out_dir, ignore_errors=True)
            return jsonify({"error": str(e)}), 400
        try:
            jid, vpath, _meta0 = _prepare_uploaded_job(url, {}, "", "24", False)
            up_dir = UPLOADS / jid
            out_dir = OUTPUTS / jid
        except tiktok_download.TikTokError as e:
            _cleanup_paths(up_dir, out_dir)
            return jsonify({"error": str(e)}), 400
        fname = vpath.name
    else:
        fname = safe_name(f.filename)
        vpath = up_dir / fname
        f.save(str(vpath))
        if not vpath.exists() or vpath.stat().st_size == 0:
            _cleanup_paths(up_dir, out_dir)
            return jsonify({"error": "File tải lên rỗng hoặc lỗi khi lưu."}), 400

    ctx = {}
    for k in ("goal", "audience", "product", "platform"):
        v = (request.form.get(k) or "").strip()
        if v:
            ctx[k] = v[:600]

    model = (request.form.get("model") or "").strip()[:120]
    try:
        frames = str(max(6, min(60, int(request.form.get("frames") or 24))))
    except ValueError:
        frames = "24"
    dry = request.form.get("dry_run") in ("1", "true", "on", "yes")

    cmd = [sys.executable, "-u", str(BASE / "analyze.py"), str(vpath),
           "--out", str(out_dir), "--frames", frames]
    for flag, key in (("--goal", "goal"), ("--audience", "audience"),
                      ("--product", "product"), ("--platform", "platform")):
        if key in ctx:
            cmd += [flag, ctx[key]]
    if model:
        cmd += ["--model", model]
    if dry:
        cmd.append("--dry-run")

    meta = _read_meta(out_dir) if url else {
        "id": jid, "file_name": fname, "size_mb": round(vpath.stat().st_size / (1024 * 1024), 2),
        "context": ctx, "model": model, "frames": int(frames), "dry_run": dry,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if not meta:
        meta = {"id": jid, "file_name": fname}
    meta.update({"context": ctx, "model": model, "frames": int(frames), "dry_run": dry})
    _write_meta(out_dir, meta)

    job = {"id": jid, "status": "running", "log": [], "t0": time.time(),
           "meta": meta, "result": None, "proc": None, "cancel": False, "error": None}
    with LOCK:
        JOBS[jid] = job
    threading.Thread(target=_worker, args=(job, cmd), daemon=True).start()
    return jsonify({"job_id": jid})


def _run_one_batch_item(item: dict, b: dict, ctx: dict, model: str, frames: str, dry: bool) -> None:
    """Chạy 1 link: tải video (TikTok/Facebook) -> analyze.py -> report.txt. Ghi kết quả vào item."""
    url = item["url"]
    item["status"] = "running"
    _save_batch(b)
    jid = None
    up_dir = out_dir = None
    try:
        try:
            tiktok_download.validate_url(url)
        except tiktok_download.TikTokError as e:
            item["error"] = f"[dòng {item['row']}] {e}"
            item["status"] = "error"
            _save_batch(b)
            return
        jid, vpath, _meta = _prepare_uploaded_job(url, ctx, model, frames, dry)
        item["job_id"] = jid
        up_dir, out_dir = UPLOADS / jid, OUTPUTS / jid
        _save_batch(b)

        cmd = [sys.executable, "-u", str(BASE / "analyze.py"), str(vpath),
               "--out", str(out_dir), "--frames", frames]
        for flag, key in (("--goal", "goal"), ("--audience", "audience"),
                          ("--product", "product"), ("--platform", "platform")):
            if key in ctx:
                cmd += [flag, ctx[key]]
        if model:
            cmd += ["--model", model]
        if dry:
            cmd.append("--dry-run")

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        log_lines: list[str] = []
        def _log(line: str) -> None:
            log_lines.append(line)
            item["log_tail"] = log_lines[-12:]
        rc, log_lines = _run_analyze_cmd(jid, cmd, cancel_fn=lambda: bool(b.get("cancel")), on_line=_log)
        if b.get("cancel"):
            item["status"] = "error"
            item["error"] = "Đã huỷ bởi người dùng"
            return
        res = build_result(jid)
        if rc != 0 or not res:
            tail = " | ".join(x for x in log_lines[-4:] if x.strip())
            raise RuntimeError(tail or f"analyze.py thoát với mã {rc}")

        rep = res["report"]
        txt_path = batch.write_report_txt(out_dir, rep, url)
        txt_name = batch.item_label(url, item["index"])
        item["txt_name"] = txt_name
        item["frame_dir"] = str(out_dir)
        b["report_files"].append((txt_name, txt_path, out_dir))
        an = rep.get("analysis") or {}
        item["score"] = (an.get("nhan_xet") or {}).get("diem_tong")
        item["tokens"] = int((rep.get("token_usage") or {}).get("total_tokens") or 0)
        item["has_ai"] = bool(an)
        item["ai_error"] = "" if an else (rep.get("ai_error") or "")
        item["limited"] = bool((_read_meta(out_dir)).get("limited"))
        item["status"] = "done"
    except Exception as e:  # noqa: BLE001
        item["status"] = "error"
        msg = str(e).strip()
        item["error"] = (msg[:400] if msg else type(e).__name__)
        if up_dir and out_dir:
            # Dọn thư mục tạm nếu chưa có báo cáo nào
            if not (out_dir / "report.json").exists():
                _cleanup_paths(up_dir, out_dir)
    finally:
        _save_batch(b)


_SAVE_LOCK = threading.Lock()


def _save_batch(b: dict) -> None:
    """Ghi batch.json an toàn khi nhiều luồng chạy song song (dùng lock + ghi file tạm rồi thay)."""
    try:
        d = BATCHES_DIR / b["id"]
        d.mkdir(parents=True, exist_ok=True)
        with _SAVE_LOCK:
            state = {k: v for k, v in b.items() if k != "report_files"}
            data = json.dumps(state, ensure_ascii=False, indent=2)
            tmp = d / "batch.json.tmp"
            tmp.write_text(data, encoding="utf-8")
            os.replace(tmp, d / "batch.json")
    except Exception:
        pass


def _batch_view(b: dict) -> dict:
    return {
        "id": b["id"], "status": b["status"], "source": b.get("source"),
        "total": len(b["items"]),
        "done": sum(i["status"] == "done" for i in b["items"]),
        "errors": sum(i["status"] == "error" for i in b["items"]),
        "items": b["items"],
        "log": b.get("log", [])[-200:],
        "elapsed": round(time.time() - b["t0"], 1) if b["status"] == "running" else b.get("elapsed"),
        "zip_url": None,
        "excel_url": f"/api/batch/{b['id']}/excel" if b.get("excel_path") else None,
        "error": b.get("error"),
        "workers": b.get("workers"),
        "workers_mode": b.get("workers_mode", "manual"),
    }


WORKERS_MIN, WORKERS_MAX = 1, 8


def _machine_workers_cap() -> tuple[int, int, float]:
    """Ngưỡng số luồng tối ưu theo phần cứng máy. Trả (cap, số nhân logic, RAM GB)."""
    try:
        logical = os.cpu_count() or 4
    except Exception:  # noqa: BLE001
        logical = 4
    # Mỗi tiến trình analyze.py ngốn ~1 nhân CPU khi OCR/whisper; chừa nhân cho HĐH + UI.
    cpu_cap = max(1, min(WORKERS_MAX, logical // 2))
    ram_gb = 0.0
    try:
        import psutil  # type: ignore
        ram_gb = psutil.virtual_memory().total / (1024 ** 3)
    except Exception:  # noqa: BLE001
        try:
            ram_gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024 ** 3)
        except Exception:  # noqa: BLE001
            ram_gb = 0.0
    if ram_gb <= 0:
        ram_cap = 4
    elif ram_gb <= 8.5:
        ram_cap = 4      # ~280 MB/tiến trình, 4 luồng ~1.1 GB + gap
    elif ram_gb <= 16.5:
        ram_cap = 6
    else:
        ram_cap = 8
    return max(1, min(cpu_cap, ram_cap)), logical, round(ram_gb, 1)


def suggest_workers(n_links: int) -> int:
    """1 link -> 1 luồng. Nhiều link -> tăng dần tới ngưỡng tối ưu của máy (tối đa 8)."""
    n = max(0, int(n_links or 0))
    if n <= 1:
        return 1
    cap, _logical, _ram = _machine_workers_cap()
    return max(1, min(n, cap))


def _batch_worker(b: dict, ctx: dict, model: str, frames: str, dry: bool) -> None:
    try:
        # Chạy song song: mỗi video là 1 tiến trình analyze.py riêng biệt.
        workers = max(1, min(8, int(b.get("workers") or 1)))
        mode = "tự động" if b.get("workers_mode") == "auto" else "thủ công"
        b["log"].append(f"⚙️ Chạy {workers} luồng song song ({len(b['items'])} link, {mode}).")
        with BATCH_LOCK:
            _save_batch(b)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = []
            for item in b["items"]:
                if b.get("cancel"):
                    item["status"] = "error"
                    item["error"] = "Đã huỷ bởi người dùng"
                    with BATCH_LOCK:
                        _save_batch(b)
                    continue
                b["log"].append(f"[{item['index']}/{len(b['items'])}] {item['url']}")
                futures.append(pool.submit(_run_one_batch_item, item, b, ctx, model, frames, dry))
            for fut in concurrent.futures.as_completed(futures):
                try:
                    fut.result()
                except Exception as e:  # noqa: BLE001
                    b["log"].append("❌ Lỗi luồng: " + f"{type(e).__name__}: {str(e)[:180]}")

        if b.get("cancel"):
            b["status"] = "error"
            b["error"] = "Đã huỷ bởi người dùng"
            b["log"].append("⏹ Đã huỷ đợt phân tích.")
            return

        b["excel_path"] = None
        try:
            if b.get("want_excel", True):
                try:
                    xp = excel_export.build_batch_excel(BATCHES_DIR / b["id"], b["id"], OUTPUTS, b)
                    b["excel_path"] = str(xp)
                except Exception as xe:  # noqa: BLE001
                    b["excel_error"] = f"{type(xe).__name__}: {str(xe)[:200]}"
                    b["log"].append("⚠️ Không tạo được Excel: " + b["excel_error"])
        except Exception:
            pass
        b["status"] = "done"
        b["log"].append("✅ Hoàn thành! Báo cáo đã sẵn sàng để tải.")
    except Exception as e:  # noqa: BLE001
        b["status"] = "error"
        b["error"] = f"{type(e).__name__}: {str(e)[:300]}"
        b["log"].append("❌ " + b["error"])
    finally:
        b["elapsed"] = round(time.time() - b["t0"], 1)
        _save_batch(b)


@app.route("/api/workers")
def api_workers():
    """Ngưỡng luồng tự động của máy này để giao diện hiển thị gợi ý."""
    cap, logical, ram_gb = _machine_workers_cap()
    return jsonify({
        "cap": cap, "cpu_logical": logical, "ram_gb": ram_gb,
        "examples": {"1": suggest_workers(1), "3": suggest_workers(3),
                      "10": suggest_workers(10), "100": suggest_workers(100)},
    })


@app.route("/api/batch/inspect", methods=["POST"])
def api_batch_inspect():
    """Đọc cấu trúc file/Sheet -> danh sách tên sheet + tên cột + số link mẫu."""
    sheet_url = (request.form.get("sheet_url") or "").strip()
    file = request.files.get("file")
    if not sheet_url and (file is None or not file.filename):
        return jsonify({"error": "Hãy dán link Google Sheet hoặc chọn file .xlsx / .xls / .csv."}), 400
    try:
        if sheet_url:
            raw = workbook.download_workbook(sheet_url)
            fname = sheet_url
        else:
            raw = file.read()
            fname = safe_name(file.filename)
            ext = os.path.splitext(fname)[1].lower()
            if ext not in workbook.XLSX_EXT:
                return jsonify({"error": f"Định dạng '{ext or '(không rõ)'}' chưa hỗ trợ. Hỗ trợ: .xlsx, .xls, .csv, .txt"}), 400
        sheets = workbook.load_workbook(raw, fname)
        info = workbook.inspect_workbook(sheets)
        sid = new_job_id()
        workbook.save_session(sid, sheets, {"name": fname}, SESSIONS_DIR / f"{sid}.json")
        info["session_id"] = sid
        info["name"] = fname
        # Gợi ý cột có nhiều link nhất
        best = max(
            ((c["links"], str(si), c["key"]) for si, s in enumerate(info["sheets"]) for c in s["columns"]),
            default=(0, "0", "0"),
        )
        info["suggest"] = {"sheet_key": best[1], "col_key": best[2], "links": best[0]}
        return jsonify(info)
    except workbook.WorkbookError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Đọc cấu trúc thất bại: {type(e).__name__}: {str(e)[:200]}"}), 400


@app.route("/api/batch/preview", methods=["POST"])
def api_batch_preview():
    """Xem thử danh sách link trong (sheet, cột) đã chọn trước khi chạy."""
    sid = (request.form.get("session_id") or "").strip()
    sheet_key = (request.form.get("sheet_key") or "").strip()
    col_key = (request.form.get("col_key") or "").strip()
    if not JOB_ID_RE.match(sid):
        return jsonify({"error": "Mã phiên đọc file không hợp lệ."}), 400
    sess = workbook.load_session(SESSIONS_DIR / f"{sid}.json")
    if not sess:
        return jsonify({"error": "Phiên đọc file đã hết hạn. Hãy bấm “Đọc cấu trúc” lại."}), 400
    try:
        rows, chosen = workbook.extract_column(sess["sheets"], sheet_key, col_key)
    except workbook.WorkbookError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"sheet": chosen["sheet"], "column": chosen["column"],
                    "letter": chosen["column_letter"], "count": len(rows),
                    "links": [r["url"] for r in rows[:100]]})


@app.route("/api/batch", methods=["POST"])
def api_batch():
    sheet_url = (request.form.get("sheet_url") or "").strip()
    links_text = (request.form.get("links") or "").strip()
    file = request.files.get("file")
    session_id = (request.form.get("session_id") or "").strip()
    sheet_key = (request.form.get("sheet_key") or "").strip()
    col_key = (request.form.get("col_key") or "").strip()
    if not sheet_url and not links_text and (file is None or not file.filename) and not session_id:
        return jsonify({"error": "Hãy chọn file / dán link Google Sheet, hoặc dán danh sách link vào ô nhập liệu."}), 400

    chosen = None
    try:
        if session_id:
            if not JOB_ID_RE.match(session_id):
                return jsonify({"error": "Mã phiên đọc file không hợp lệ."}), 400
            sess = workbook.load_session(SESSIONS_DIR / f"{session_id}.json")
            if not sess:
                return jsonify({"error": "Phiên đọc file đã hết hạn. Hãy bấm “Đọc cấu trúc” lại."}), 400
            rows, chosen = workbook.extract_column(sess["sheets"], sheet_key, col_key)
            source = "workbook"
            src_desc = f"{sess['meta'].get('name', 'file')} · {chosen['sheet']} · cột {chosen['column']}"
        elif sheet_url or (file is not None and file.filename):
            if sheet_url:
                raw = workbook.download_workbook(sheet_url)
                fname = sheet_url
            else:
                raw = file.read()
                fname = safe_name(file.filename)
                ext = os.path.splitext(fname)[1].lower()
                if ext not in workbook.XLSX_EXT:
                    return jsonify({"error": f"Định dạng '{ext or '(không rõ)'}' chưa hỗ trợ. Hỗ trợ: .xlsx, .xls, .csv, .txt"}), 400
            sheets = workbook.load_workbook(raw, fname)
            if sheet_key and col_key:
                rows, chosen = workbook.extract_column(sheets, sheet_key, col_key)
            else:
                # Chưa chọn cột: tự lấy cột có nhiều link nhất (tương thích cách cũ)
                info = workbook.inspect_workbook(sheets)
                best = max(
                    ((c["links"], str(si), c["key"], s["name"], c["label"])
                     for si, s in enumerate(info["sheets"]) for c in s["columns"]),
                    default=(0, "0", "0", "", ""),
                )
                rows, chosen = workbook.extract_column(sheets, best[1], best[2])
            source = "workbook"
            src_desc = f"{fname} · {chosen['sheet']} · cột {chosen['column']}"
        else:
            rows, source = batch.parse_rows(links_text), "text"
            src_desc = "danh sách dán"
            chosen = None
    except workbook.WorkbookError as e:
        return jsonify({"error": str(e)}), 400
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Đọc danh sách thất bại: {type(e).__name__}: {str(e)[:200]}"}), 400

    if not rows:
        msg = "Không tìm thấy link nào trong cột / danh sách đã chọn."
        if chosen:
            msg = f"Cột “{chosen['column']}” ({chosen['column_letter']}) trong sheet “{chosen['sheet']}” không có link TikTok / Facebook nào."
        return jsonify({"error": msg}), 400
    if len(rows) > 100:
        return jsonify({"error": f"Danh sách có {len(rows)} link; giới hạn 100 link mỗi đợt để tránh quá tải."}), 400

    ctx = {}
    for k in ("goal", "audience", "product", "platform"):
        v = (request.form.get(k) or "").strip()
        if v:
            ctx[k] = v[:600]
    model = (request.form.get("model") or "").strip()[:120]
    try:
        frames = str(max(6, min(60, int(request.form.get("frames") or 24))))
    except ValueError:
        frames = "24"
    dry = request.form.get("dry_run") in ("1", "true", "on", "yes")
    want_excel = request.form.get("excel", "1") not in ("0", "false", "off", "no")
    raw_workers = (request.form.get("workers") or "auto").strip().lower()
    if raw_workers in ("", "auto", "0"):
        workers = suggest_workers(len(rows))
        workers_mode = "auto"
    else:
        try:
            workers = max(WORKERS_MIN, min(WORKERS_MAX, int(raw_workers)))
            workers_mode = "manual"
        except ValueError:
            workers = suggest_workers(len(rows))
            workers_mode = "auto"

    bid = new_job_id()
    items = [
        {"index": i, "row": r["row"], "url": r["url"], "raw": r["raw"],
         "status": "queued", "job_id": None, "error": None, "score": None,
         "tokens": 0, "txt_name": None, "limited": False, "has_ai": None, "ai_error": None, "log_tail": []}
        for i, r in enumerate(rows, 1)
    ]
    b = {
        "id": bid, "status": "running", "source": source, "items": items,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "log": [f"Đã đọc {len(items)} link từ {src_desc}"],
        "t0": time.time(), "elapsed": None, "zip_path": None, "error": None,
        "report_files": [], "cancel": False, "want_excel": want_excel,
        "workers": workers, "workers_mode": workers_mode,
    }
    with LOCK:
        BATCHES[bid] = b
    _save_batch(b)
    threading.Thread(target=_batch_worker, args=(b, ctx, model, frames, dry), daemon=True).start()
    return jsonify({"batch_id": bid, "total": len(items), "workers": workers, "workers_mode": workers_mode})


@app.route("/api/batch/<bid>")
def api_batch_status(bid: str):
    if not JOB_ID_RE.match(bid):
        return jsonify({"error": "id không hợp lệ"}), 400
    b = BATCHES.get(bid)
    if b is not None:
        return jsonify(_batch_view(b))
    p = BATCHES_DIR / bid / "batch.json"
    if p.exists():
        try:
            return jsonify(_batch_view(json.loads(p.read_text(encoding="utf-8"))))
        except Exception:
            pass
    return jsonify({"error": "Không tìm thấy đợt phân tích này."}), 404


@app.route("/api/batch/<bid>/excel")
def api_batch_excel(bid: str):
    """Tải báo cáo Excel 1 sheet Research Video của cả đợt (tự tạo lại nếu batch cũ chưa có)."""
    if not JOB_ID_RE.match(bid):
        abort(404)
    d = BATCHES_DIR / bid
    xp = d / f"bao_cao_{bid}.xlsx"
    if not xp.exists() and (d / "batch.json").exists():
        try:
            excel_export.build_batch_excel(d, bid, OUTPUTS)
        except Exception:
            pass
    if not xp.exists():
        return jsonify({"error": "Báo cáo Excel chưa sẵn sàng."}), 404
    return send_from_directory(d, xp.name, as_attachment=True, download_name=xp.name)


@app.route("/api/jobs/<jid>")
def api_job(jid: str):
    if not JOB_ID_RE.match(jid):
        return jsonify({"error": "id không hợp lệ"}), 400
    job = JOBS.get(jid)
    if job is not None:
        running = job["status"] == "running"
        return jsonify({
            "id": jid,
            "status": job["status"],
            "log": job["log"][-400:],
            "elapsed": round(time.time() - job["t0"], 1) if running else job.get("elapsed"),
            "result": job.get("result"),
            "error": job.get("error"),
        })
    res = build_result(jid)
    if res is not None:
        return jsonify({"id": jid, "status": "done", "log": [], "elapsed": 0,
                        "result": res, "error": None})
    return jsonify({"error": "Không tìm thấy phân tích này."}), 404


@app.route("/api/batch/<bid>/cancel", methods=["POST"])
def api_batch_cancel(bid: str):
    """Huỷ toàn bộ đợt hàng loạt: dừng các tiến trình analyze.py đang chạy."""
    if not JOB_ID_RE.match(bid):
        return jsonify({"error": "id không hợp lệ"}), 400
    b = BATCHES.get(bid)
    if b is None or b["status"] != "running":
        return jsonify({"ok": False, "error": "Đợt này không còn chạy."}), 400
    b["cancel"] = True
    stopped = 0
    for it in b["items"]:
        jid = it.get("job_id")
        job = JOBS.get(jid) if jid else None
        if job and job.get("proc") is not None and job["status"] == "running":
            try:
                job["proc"].terminate()
                stopped += 1
            except Exception:
                pass
    b["log"].append(f"⏹ Đang huỷ đợt… đã dừng {stopped} tiến trình.")
    return jsonify({"ok": True, "stopped": stopped})


@app.route("/api/jobs/<jid>/cancel", methods=["POST"])
def api_cancel(jid: str):
    job = JOBS.get(jid)
    if job and job["status"] == "running" and job.get("proc") is not None:
        job["cancel"] = True
        try:
            job["proc"].terminate()
        except Exception:
            pass
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "Tiến trình không còn chạy."}), 400


def _history_job_item(jid: str, out_dir: Path) -> dict | None:
    rj = out_dir / "report.json"
    if not rj.exists():
        return None
    try:
        rep = json.loads(rj.read_text(encoding="utf-8"))
    except Exception:
        return None
    meta = _read_meta(out_dir)
    an = rep.get("analysis") or {}
    nx = an.get("nhan_xet") or {}
    files = {}
    if JOB_ID_RE.match(jid):
        for k in ("pdf", "md", "txt", "json", "html"):
            if (out_dir / f"report.{k}").exists():
                files[k] = f"/outputs/{jid}/report.{k}"
        if (out_dir / "frames").is_dir() and any((out_dir / "frames").glob("*.jpg")):
            files["frames"] = f"/outputs/{jid}/frames"
    src = rep.get("source") if isinstance(rep.get("source"), dict) else {}
    return {
        "job_id": jid,
        "file": meta.get("file_name") or (rep.get("meta") or {}).get("file") or "(không rõ)",
        "url": meta.get("source_url") or src.get("url") or "",
        "created_at": meta.get("created_at") or rep.get("generated_at") or "",
        "score": nx.get("diem_tong"),
        "has_analysis": bool(an),
        "model": rep.get("ai_model"),
        "dry_run": bool(meta.get("dry_run")),
        "tokens": int((rep.get("token_usage") or {}).get("total_tokens") or 0),
        "n_frames": len(rep.get("frames") or []),
        "status": "done",
        "files": files,
    }


def _history_batch_run(d: Path) -> dict:
    """Đọc batch.json trên đĩa thành 1 đợt lịch sử, có danh sách video + link tải."""
    try:
        b = json.loads((d / "batch.json").read_text(encoding="utf-8"))
    except Exception:
        b = {}
    bid = b.get("id") or d.name
    items = []
    for it in b.get("items") or []:
        jid = it.get("job_id")
        entry = {
            "job_id": jid,
            "file": "",
            "url": it.get("url") or "",
            "row": it.get("row"),
            "created_at": "",
            "score": it.get("score"),
            "has_analysis": it.get("has_ai"),
            "tokens": int(it.get("tokens") or 0),
            "txt_name": it.get("txt_name"),
            "limited": bool(it.get("limited")),
            "status": it.get("status") or "queued",
            "error": it.get("error"),
            "files": {},
            "txt_url": None,
        }
        if jid:
            jout = OUTPUTS / jid
            full = _history_job_item(jid, jout)
            if full:
                entry.update({
                    "file": full["file"], "url": entry["url"] or full["url"],
                    "created_at": full["created_at"],
                    "has_analysis": full["has_analysis"] if entry["has_analysis"] is None else entry["has_analysis"],
                    "model": full["model"], "n_frames": full["n_frames"],
                    "files": full["files"],
                })
            report_txt = jout / "report.txt"
            if report_txt.exists():
                entry["files"]["txt"] = f"/outputs/{jid}/report.txt"
            if entry["txt_name"]:
                has_txt = bool(jid and (OUTPUTS / jid / "report.txt").exists()) or (d / "reports" / entry["txt_name"]).exists()
                if has_txt:
                    entry["txt_url"] = f"/api/batch/{bid}/item?name={quote(entry['txt_name'])}"
        items.append(entry)
    return {
        "kind": "batch", "id": bid, "status": b.get("status") or "done",
        "source": b.get("source"), "log": (b.get("log") or [])[:4],
        "created_at": (b.get("created_at") or
                       datetime.fromtimestamp(d.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")),
        "elapsed": b.get("elapsed"),
        "total": len(items),
        "done": sum(i["status"] == "done" for i in items),
        "errors": sum(i["status"] == "error" for i in items),
        "zip_url": None,
        "excel_url": f"/api/batch/{bid}/excel" if (d / f"bao_cao_{bid}.xlsx").exists() else None,
        "items": items,
    }


@app.route("/api/history")
def api_history():
    """Gom lịch sử theo từng đợt bấm phân tích (lẻ / hàng loạt), mỗi đợt xổ ra danh sách video."""
    runs: list[dict] = []
    if OUTPUTS.exists():
        # 1) Đợt hàng loạt
        if BATCHES_DIR.exists():
            for d in BATCHES_DIR.iterdir():
                if d.is_dir() and (d / "batch.json").exists():
                    runs.append(_history_batch_run(d))
        # 2) Các job lẻ đã có report.json nhưng không thuộc batch nào
        batch_jids = {it.get("job_id") for r in runs for it in r["items"] if it.get("job_id")}
        for d in OUTPUTS.iterdir():
            if not d.is_dir() or d.name in batch_jids or not JOB_ID_RE.match(d.name):
                continue
            if not (d / "report.json").exists():
                continue
            item = _history_job_item(d.name, d)
            if not item:
                continue
            runs.append({
                "kind": "single", "id": d.name, "status": "done", "source": "single",
                "created_at": item["created_at"],
                "total": 1, "done": 1, "errors": 0,
                "zip_url": None, "items": [item],
            })
    runs.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    for r in runs[:30]:
        r["items"].sort(key=lambda i: i.get("row") or 0)
    return jsonify({"runs": runs[:30]})


@app.route("/api/batch/<bid>/item")
def api_batch_item_download(bid: str):
    """Tải riêng 1 báo cáo .txt (kèm tên ảnh khung hình) từ một đợt hàng loạt."""
    if not JOB_ID_RE.match(bid):
        abort(404)
    name = (request.args.get("name") or "").strip()
    if not re.fullmatch(r"[0-9A-Za-z_\-]+\.txt", name):
        abort(404)
    p = BATCHES_DIR / bid / "reports" / name
    if not p.exists():
        # Batch cũ chưa lưu sẵn reports/ trong thư mục đợt -> tìm theo batch.json
        state = BATCHES_DIR / bid / "batch.json"
        if state.exists():
            try:
                b = json.loads(state.read_text(encoding="utf-8"))
                for it in b.get("items") or []:
                    if it.get("txt_name") == name and it.get("job_id"):
                        alt = OUTPUTS / it["job_id"] / "report.txt"
                        if alt.exists():
                            p = alt
                            break
            except Exception:
                pass
    if not p.exists():
        return jsonify({"error": "Không tìm thấy báo cáo này."}), 404
    return send_from_directory(p.parent, p.name, as_attachment=True, download_name=name)


@app.route("/outputs/<jid>/<path:name>")
def serve_output(jid: str, name: str):
    if not JOB_ID_RE.match(jid):
        abort(404)
    return send_from_directory(OUTPUTS / jid, name)


@app.route("/media/<jid>/<path:name>")
def serve_media(jid: str, name: str):
    if not JOB_ID_RE.match(jid):
        abort(404)
    return send_from_directory(UPLOADS / jid, name)


@app.errorhandler(413)
def too_large(_e):
    return jsonify({"error": "File quá lớn (giới hạn 4 GB)."}), 413


@app.route("/favicon.ico")
def favicon():
    return ("", 204)


# ---------------------------------------------------------------------------
# Khởi động
# ---------------------------------------------------------------------------

def _port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def pick_port(start: int) -> int:
    if _port_free(start):
        return start
    for p in range(start + 1, start + 40):
        if _port_free(p):
            return p
    return start


def main() -> None:
    ap = argparse.ArgumentParser(description="Video Analyzer — giao diện web local")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="Không tự mở trình duyệt")
    args = ap.parse_args()

    port = pick_port(args.port)
    url = f"http://127.0.0.1:{port}/"

    print("=" * 56)
    print("  🎬 VIDEO ANALYZER — giao diện web")
    print(f"  Mở trình duyệt tại: {url}")
    print("  Nhấn Ctrl+C để dừng server.")
    print("=" * 56)

    import logging
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    if not args.no_browser:
        threading.Timer(0.9, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()

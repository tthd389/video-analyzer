"""Xử lý danh sách link hàng loạt: Google Sheets / CSV / dán trực tiếp.

- Đọc public Google Sheet qua endpoint CSV công khai (không cần đăng nhập, không
  vượt quyền riêng tư). Sheet riêng -> báo người dùng chia sẻ công khai hoặc dán link.
- Tách link TikTok / Facebook công khai từ mọi ô (hỗ trợ danh sách dán thẳng, CSV, tab, nhiều cột).
- Xuất mỗi báo cáo thành 1 file .txt.
"""

from __future__ import annotations

import csv
import io
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

import tiktok_download

URL_RE = re.compile(r"https?://[^\s,;\"'<>]+", re.I)
SHEET_ID_RE = re.compile(r"/spreadsheets/d/([0-9A-Za-z\-_]+)")
PUB_ID_RE = re.compile(r"/spreadsheets/d/e/([^/]+)/pub")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

SHEET_ERR = (
    "Không đọc được Google Sheet. Hãy mở Sheet → Chia sẻ → "
    "“Bất kỳ ai có liên kết đều xem được” (hoặc File → Publish to web), "
    "rồi thử lại; hoặc copy toàn bộ cột link dán vào ô danh sách bên dưới."
)


def sheet_to_csv_url(url: str) -> str | None:
    """Đổi link Google Sheet công khai sang link xuất CSV tương ứng."""
    url = (url or "").strip()
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if "docs.google.com" not in host:
        return None

    m = PUB_ID_RE.search(url)
    if m:
        qs = parse_qs(p.query)
        gid = qs.get("gid", ["0"])[0]
        return f"https://docs.google.com/spreadsheets/d/e/{m.group(1)}/pub?gid={gid}&single=true&output=csv"

    m = SHEET_ID_RE.search(url)
    if not m:
        return None
    qs = parse_qs(p.query)
    gid = qs.get("gid", ["0"])[0]
    frag = parse_qs(p.fragment)
    gid = frag.get("gid", [gid])[0]
    gid = re.sub(r"\D", "", gid) or "0"
    return f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=csv&gid={gid}"


def fetch_sheet_csv(url: str, timeout: int = 25) -> str:
    csv_url = sheet_to_csv_url(url)
    if not csv_url:
        raise ValueError("Link Google Sheet không hợp lệ (cần dạng docs.google.com/spreadsheets/d/...).")
    try:
        r = requests.get(csv_url, headers={"User-Agent": UA}, timeout=timeout, allow_redirects=True)
    except requests.RequestException:
        raise ValueError(SHEET_ERR)
    if r.status_code != 200:
        raise ValueError(SHEET_ERR + f" (HTTP {r.status_code})")
    # Lỗi 403/404 của Google đôi khi trả HTML thay vì CSV
    text = r.content.decode("utf-8-sig", errors="replace")
    if "<html" in text[:500].lower():
        raise ValueError(SHEET_ERR)
    return text


def parse_rows(text: str) -> list[dict]:
    """Trích mọi URL từ CSV hoặc danh sách dán thẳng, giữ số dòng & nội dung gốc."""
    rows: list[dict] = []
    seen: set[str] = set()
    stripped = (text or "").strip()
    if not stripped:
        return rows

    # Nếu có dấu phẩy / tab / ngoặc kép -> thử parse CSV trước, Fallback = mỗi dòng 1 ô
    cells_per_line: list[list[str]] = []
    if any(c in stripped for c in (",", "\t", '"')):
        try:
            cells_per_line = list(csv.reader(io.StringIO(stripped)))
        except csv.Error:
            cells_per_line = []
    if not cells_per_line:
        cells_per_line = [[ln] for ln in stripped.splitlines()]

    for line_no, cells in enumerate(cells_per_line, 1):
        raw = " | ".join(c.strip() for c in cells if c and c.strip())
        if not raw:
            continue
        for cell in cells:
            for m in URL_RE.finditer(cell or ""):
                u = m.group(0).rstrip(").,!?]}")
                if u in seen:
                    continue
                seen.add(u)
                rows.append({"row": line_no, "url": u, "raw": raw[:500]})
    return rows


def load_input(sheet_url: str, links_text: str) -> tuple[list[dict], str | None]:
    """Trả (danh sách link, nguồn); nguồn = 'sheet' / 'text' / None."""
    text = ""
    source = None
    if (sheet_url or "").strip():
        text = fetch_sheet_csv(sheet_url)
        source = "sheet"
    elif (links_text or "").strip():
        text = links_text
        source = "text"
    return parse_rows(text), source


def _strip_markdown(md: str) -> str:
    """Đơn giản hoá markdown thành txt dễ đọc (giữ cấu trúc, bỏ ký hiệu cú pháp)."""
    out = []
    for line in md.splitlines():
        s = line.strip()
        if s.startswith("> [!WARNING]"):
            s = "⚠️ CẢNH BÁO: " + s[len("> [!WARNING]"):].strip()
        elif s.startswith(">"):
            s = "  " + s[1:].strip()
        s = re.sub(r"^#{1,6}\s*", "", s)
        s = re.sub(r"^\s*[-*]\s+", "• ", s)
        s = s.replace("**", "").replace("`", "")
        out.append(s)
    # gộp dòng trắng liên tiếp
    cleaned = []
    blank = False
    for s in out:
        if not s:
            if blank:
                continue
            blank = True
        else:
            blank = False
        cleaned.append(s)
    return "\n".join(cleaned).strip() + "\n"


def _frame_files(out_dir: Path, report: dict) -> list[tuple[str, Path]]:
    """Danh sách (tên file, đường dẫn) các khung hình thật đang có trên đĩa."""
    frames_dir = out_dir / "frames"
    if not frames_dir.is_dir():
        return []
    wanted = [os.path.basename(str(f.get("path") or "")) for f in (report.get("frames") or [])]
    if any(wanted):
        return [(name, frames_dir / name) for name in dict.fromkeys(wanted) if name and (frames_dir / name).exists()]
    return [(p.name, p) for p in sorted(frames_dir.glob("*.jpg"))]


def write_report_txt(out_dir: Path, report: dict, url: str) -> Path:
    """Ghi báo cáo dạng .txt thuần từ report.json (đã có header/md từ analyze)."""
    import analyze

    md = analyze.render_markdown(report)
    txt = _strip_markdown(md)

    # Đổi bảng timeline (tên ảnh trần) thành danh sách ảnh kèm OCR + đường dẫn để mở/giải nén xem.
    frames = report.get("frames") or []
    frame_files = _frame_files(out_dir, report)
    if frames and frame_files:
        replace = ["DANH SÁCH KHUNG HÌNH (" + str(len(frame_files)) + " ảnh):"]
        replace.append("Ảnh khung hình lưu trong thư mục 'frames/' cạnh báo cáo — mở file .jpg để xem.")
        for f in frames:
            name = os.path.basename(str(f.get("path") or ""))
            if not (out_dir / "frames" / name).exists():
                continue
            ocr = " · ".join(str(x) for x in (f.get("ocr") or []))
            replace.append(f"  {f.get('time_str', '?')} | {name}" + (f" | OCR: {ocr}" if ocr else ""))
        replace.append("")
        out_lines, skipping = [], False
        for line in txt.splitlines():
            s = line.strip()
            if s.startswith("Timeline khung hình"):
                skipping = True
                out_lines.extend(replace)
                continue
            if skipping:
                if s.startswith("|") or not s:
                    continue
                skipping = False
            out_lines.append(line)
        txt = "\n".join(out_lines).rstrip() + "\n"

    header = f"LINK NGUỒN: {url}\n" + "=" * 72 + "\n\n"
    dest = out_dir / "report.txt"
    dest.write_text(header + txt, encoding="utf-8")
    return dest


def item_label(url: str, index: int) -> str:
    """Tên file .txt an toàn, có đánh số thứ tự + id video nếu nhận diện được."""
    vid = tiktok_download.extract_video_id(url)
    label = vid or "link"
    stem = re.sub(r"[^0-9A-Za-z_\-]", "_", label)[:40]
    return f"{index:03d}_{stem}.txt"

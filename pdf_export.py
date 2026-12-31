"""Xuất báo cáo PDF từ report.html bằng Chrome/Edge headless (có sẵn trên Windows).

Không cần cài thêm thư viện Python; dùng engine in của trình duyệt nên giữ nguyên
định dạng tiếng Việt, bảng, và ảnh khung hình timeline.
"""

from __future__ import annotations

import html
import os
import shutil
import subprocess
from pathlib import Path

BROWSER_CANDIDATES = [
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

PRINT_CSS = """
@page { size: A4; margin: 16mm 14mm 16mm 14mm; }
html, body { background: #fff !important; color: #1b1f29 !important;
  font: 11.5px/1.6 "Segoe UI", Arial, sans-serif !important; }
.wrap { max-width: none !important; padding: 0 !important; }
.tabs, .report > .tabs { display: none !important; }
.report { background: #fff !important; padding: 0 !important; border-radius: 0 !important; }
h1 { font-size: 21px !important; color: #10141f !important; margin: 0 0 12px; }
h2 { font-size: 15px !important; color: #1a2545 !important;
  border-bottom: 1.5px solid #c9d3ee !important; padding-bottom: 5px !important;
  margin: 22px 0 9px !important; break-after: avoid; }
h3 { font-size: 12.5px !important; color: #24345f !important; margin: 14px 0 5px !important; break-after: avoid; }
p, li { color: #1b1f29 !important; orphans: 2; widows: 2; }
ul, ol { margin: 4px 0 8px; padding-left: 20px; }
li { margin: 2px 0; }
strong, b { color: #10141f !important; }
code { background: #f0f3fa !important; color: #2b3a62 !important; border: 1px solid #e0e6f3; }
blockquote { background: #fff8eb !important; color: #5a441c !important; border-left: 3px solid #e0a458 !important; }
table { width: 100% !important; border-collapse: collapse !important; font-size: 10.5px !important; }
th, td { border: 1px solid #d5dbe8 !important; padding: 4px 7px !important; text-align: left !important; color: #1b1f29 !important; }
th { background: #eef2fb !important; }
a { color: #2b4ea8 !important; text-decoration: none !important; }
.hidden { display: block !important; }
.gallery { display: grid !important; grid-template-columns: repeat(3, 1fr) !important; gap: 8px !important;
  margin-top: 12px !important; }
figure { background: #fafbfe !important; border: 1px solid #dce2ef !important; break-inside: avoid; }
figure img { width: 100% !important; aspect-ratio: auto !important; max-height: 52mm !important; object-fit: contain !important; }
figcaption { color: #55607a !important; font-size: 9.5px !important; padding: 4px 6px !important; }
"""


def find_browser() -> str | None:
    for c in BROWSER_CANDIDATES:
        if os.path.exists(c):
            return c
    for name in ("chrome", "chrome.exe", "msedge", "msedge.exe"):
        p = shutil.which(name)
        if p:
            return p
    return None


def export_pdf(out_dir: Path) -> bool:
    """Tạo out_dir/report.pdf từ report.html; trả True nếu thành công."""
    html_path = out_dir / "report.html"
    if not html_path.exists():
        return False
    exe = find_browser()
    if not exe:
        return False
    pdf_path = out_dir / "report.pdf"
    tmp_html = out_dir / "_print.html"
    try:
        src = html_path.read_text(encoding="utf-8")
        # Chèn CSS in ấn trước </head>, và mở luôn phần timeline khung hình
        src = src.replace("</head>", f"<style>{PRINT_CSS}</style>\n</head>", 1)
        src = src.replace('<div id="frames" class="hidden">', '<div id="frames">', 1)
        tmp_html.write_text(src, encoding="utf-8")
        cmd = [
            exe,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--no-pdf-header-footer",
            f"--print-to-pdf={pdf_path}",
            tmp_html.resolve().as_uri(),
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        return p.returncode == 0 and pdf_path.exists() and pdf_path.stat().st_size > 1000
    except Exception:
        return False
    finally:
        try:
            tmp_html.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    import sys

    d = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent / "outputs" / "demo2"
    print("OK" if export_pdf(d) else "FAILED", d / "report.pdf")

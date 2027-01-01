"""Xuất báo cáo Excel 1 sheet "Research Video" (khớp mẫu Google Sheet của người dùng).

- Cột A→N giữ nguyên bố cục mẫu: STT, Link video, Sản phẩm, Bối cảnh video, Nhóm chính,
  Nhóm phụ, Hook, Nội dung, Cách thể hiện, Điểm thu hút, Sản phẩm xuất hiện, Giây xuất hiện,
  Chốt đơn, Nhận định.
- Cột O→Q: phân tích bổ sung (Key Win, Gợi ý hook thay thế, Đề xuất áp dụng cho sản xuất).
- Cột R→X: tra cứu & trạng thái (Tên KOC, ID video, Trạng thái, Chi tiết lỗi, Token,
  File báo cáo, Thư mục ảnh).
- Mỗi video 1 dòng; video lỗi luôn có mô tả lỗi chi tiết (không bỏ trống).
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

import analyze
import tiktok_download

SHEET_NAME = "Research Video"
TAB_COLOR = "195B5B"
FILL_ACCENT = "195B5B"
FILL_SUB = "CCE5E2"
FILL_HINT = "F2F9F7"
FILL_ERR = "FEE2E2"
FILL_WARN = "FEF3C7"

# (nhóm tiêu đề dòng 3, cột bắt đầu, cột kết thúc)
GROUP_HEADERS = [
    ("STT", "A", "A"),
    ("Nhận diện", "B", "B"),
    ("Bối cảnh", "C", "D"),
    ("Nhóm Content", "E", "F"),
    ("Hook", "G", "G"),
    ("Nội dung", "H", "H"),
    ("Cách thể hiện", "I", "I"),
    ("Điểm thu hút", "J", "J"),
    ("Sản phẩm", "K", "L"),
    ("Chốt đơn", "M", "M"),
    ("Nhận định", "N", "N"),
    ("Phân tích bổ sung", "O", "Q"),
    ("Tra cứu & trạng thái", "R", "X"),
]

# (cột, tiêu đề dòng 4, gợi ý dòng 5, độ rộng)
COLUMNS: list[tuple[str, str, str, float]] = [
    ("A", "STT", "", 5.75),
    ("B", "Link video", "URL video TikTok / Facebook", 24),
    ("C", "Sản phẩm", "Tên sản phẩm xuất hiện trong video", 26),
    ("D", "Bối cảnh video", "Mùa vụ, thời điểm, trend…", 24),
    ("E", "Nhóm chính", "Chọn 1 nhóm", 20.13),
    ("F", "Nhóm phụ", "Tối đa 1–2 nhóm, nếu cần", 24),
    ("G", "3 giây đầu nói gì, hình ảnh gì?", "Câu nói mở đầu, hình ảnh, hành động gây chú ý", 30.13),
    ("H", "Video đang khai thác vấn đề/góc nội dung nào?", "Kiến thức, nỗi đau, trải nghiệm, giải pháp, ưu đãi…", 34),
    ("I", "Video được triển khai theo hình thức nào?", "Chọn 1 hình thức", 18.88),
    ("J", "Chi tiết nào khiến video đáng chú ý?", "Visual, biểu cảm, cách diễn đạt, tình huống, demo…", 26.38),
    ("K", "Sản phẩm xuất hiện như thế nào?", "Cầm sản phẩm, thoa thử, test kết cấu, before-after…", 30),
    ("L", "Sản phẩm xuất hiện ở giây thứ mấy?", "Lần đầu THẤY vật thể sản phẩm thật, chỉ ghi số giây", 21.38),
    ("M", "Có yếu tố thúc đẩy mua hàng không?", "CTA, giá, ưu đãi, voucher, combo, dẫn link…", 26.38),
    ("N", "Yếu tố nổi bật nhất của video", "Ghi ngắn gọn 1 điểm đáng chú ý nhất", 30),
    ("O", "Key Win", "Điểm thắng đáng học: tên + bằng chứng + công thức copy", 46),
    ("P", "Gợi ý hook thay thế", "3 câu hook viết sẵn", 42),
    ("Q", "Đề xuất áp dụng cho sản xuất", "Ý tưởng + cách làm + script mẫu", 48),
    ("R", "Tên KOC", "Lấy sau dấu @ trong link", 18),
    ("S", "ID video", "TikTok: sau /video/ · Facebook: id trong link", 22),
    ("T", "Trạng thái", "Thành công / Lỗi / Chưa có AI", 14),
    ("U", "Chi tiết lỗi", "Ghi rõ lý do nếu lỗi; trống nếu thành công", 44),
    ("V", "Token", "Tổng token AI đã dùng", 10),
    ("W", "File báo cáo", "Tên file .txt báo cáo (001_<id>.txt, …)", 20),
    ("X", "Thư mục ảnh", "Mã job chứa ảnh khung hình (outputs/<mã job>/frames)", 24),
]

KOC_RE = re.compile(r"@([A-Za-z0-9._]+)")
EMPTY_MARK = "(trống — không quan sát được)"

_THIN = Side(style="thin", color="D5E3E0")
BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def koc_from_url(url: str) -> str:
    if tiktok_download.platform_of(url or "") == "facebook":
        return ""
    m = KOC_RE.search(url or "")
    return m.group(1).rstrip(".") if m else ""


def video_id_from_url(url: str) -> str:
    return tiktok_download.extract_video_id(url or "") or ""


def _status_fill(status: str) -> str | None:
    if status == "error":
        return FILL_ERR
    if status == "warn":
        return FILL_WARN
    return None


def _key_win_text(kws: list[dict]) -> str:
    out = []
    for i, kw in enumerate(kws, 1):
        if not isinstance(kw, dict):
            continue
        ten = analyze._clean_text(kw.get("ten"))
        moc = analyze._clean_text(kw.get("moc_thoi_gian"))
        bc = analyze._clean_text(kw.get("bang_chung"))
        vs = analyze._clean_text(kw.get("vi_sao_thang"))
        copy = analyze._clean_text(kw.get("copy_duoc"))
        muc = analyze._clean_text(kw.get("muc_do"))
        head = f"{i}. {ten}" + (f" ({moc})" if moc else "") + (f" [{muc}]" if muc else "")
        parts = [head]
        if bc:
            parts.append(f"   Bằng chứng: {bc}")
        if vs:
            parts.append(f"   Vì sao thắng: {vs}")
        if copy:
            parts.append(f"   Công thức copy: {copy}")
        out.append("\n".join(parts))
    return "\n".join(out)


def _hook_text(hooks: list[str]) -> str:
    return "\n".join(f"{i}. {h}" for i, h in enumerate(hooks, 1))


def _de_xuat_text(props: list[dict]) -> str:
    out = []
    for i, p in enumerate(props, 1):
        if not isinstance(p, dict):
            continue
        yt = analyze._clean_text(p.get("y_tuong"))
        uu = analyze._clean_text(p.get("uu_tien"))
        dk = analyze._clean_text(p.get("do_kho"))
        ke_thua = analyze._clean_text(p.get("lay_tu_key_win"))
        cach = analyze._clean_text(p.get("cach_lam"))
        script = analyze._clean_text(p.get("vi_du_script"))
        head = f"{i}. {yt}" + (f" [{uu} · {dk}]" if (uu or dk) else "")
        parts = [head]
        if ke_thua:
            parts.append(f"   Kế thừa từ: {ke_thua}")
        if cach:
            parts.append(f"   Cách làm: {cach}")
        if script:
            parts.append(f"   Script mẫu: {script}")
        out.append("\n".join(parts))
    return "\n".join(out)


def _error_detail(row: dict) -> str:
    """Mô tả lỗi cụ thể cho cột 'Chi tiết lỗi' — không bao giờ trả rỗng với dòng lỗi."""
    if row["status"] == "error":
        detail = (row.get("error") or "").strip()
        if not detail:
            detail = "Lỗi không rõ nguyên nhân: tiến trình phân tích kết thúc bất thường và không in thông báo lỗi."
        logs = [str(x).strip() for x in (row.get("log_tail") or []) if str(x).strip()]
        if len(detail) < 120 and logs:
            extra = " | ".join(logs[-2:])[:300]
            if extra and extra not in detail:
                detail += f" | Log cuối: {extra}"
        return detail
    if row["status"] == "warn":
        detail = (row.get("ai_error") or "").strip()
        if not detail:
            detail = "Chưa có phân tích AI: video đã trích xuất khung hình nhưng không có kết quả AI (chạy chế độ 'Chỉ trích xuất' hoặc AI không trả kết quả)."
        return detail
    return ""


def _row_heights(texts: list[str], widths: list[float]) -> float:
    max_lines = 1
    for text, w in zip(texts, widths):
        if not text:
            continue
        cpl = max(6.0, w * 1.05)
        lines = 0
        for para in str(text).split("\n"):
            lines += max(1, math.ceil(len(para) / cpl))
        max_lines = max(max_lines, lines)
    return min(88.0, max(28.0, max_lines * 13.6 + 5))


def build_research_excel(rows: list[dict], out_path: Path, title: str = "FRAME RESEARCH VIDEO") -> Path:
    """Tạo file .xlsx 1 sheet 'Research Video' từ danh sách dòng đã chuẩn bị.

    Mỗi row: {index, url, koc?, video_id?, status: done|error|warn, error?, ai_error?,
              log_tail?, report? (dict report.json), tokens?, txt_name?, frame_no?}
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    ws.sheet_properties.tabColor = TAB_COLOR

    ncols = len(COLUMNS)
    last_col = get_column_letter(ncols)

    # Dòng 1: tiêu đề
    ws["A1"] = title
    ws["A1"].font = Font(name="Arial", size=14, bold=True, color="1F3B3B")
    ws["A1"].alignment = Alignment(vertical="center")
    ws.row_dimensions[1].height = 26

    # Dòng 2: hướng dẫn ngắn
    ws["A2"] = (
        "Mỗi video một dòng. Cột E, F, I chọn từ danh sách, các cột còn lại ghi từ khóa ngắn. "
        "Cột O–Q: phân tích bổ sung (Key Win, gợi ý hook thay thế, đề xuất áp dụng). "
        "Ô nền đỏ: link bị trùng hoặc chọn quá 2 nhóm phụ; ô nền hồng: video lỗi."
    )
    ws["A2"].font = Font(name="Arial", size=9.5, italic=True, color="595959")
    ws["A2"].alignment = Alignment(vertical="center")
    ws.row_dimensions[2].height = 20

    # Dòng 3: nhóm tiêu đề (gộp ô)
    for label, c1, c2 in GROUP_HEADERS:
        if c1 != c2:
            ws.merge_cells(f"{c1}3:{c2}3")
        cell = ws[f"{c1}3"]
        cell.value = label
        cell.font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=FILL_ACCENT)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[3].height = 22

    # Dòng 4: tên cột
    for i, (col, name, _hint, width) in enumerate(COLUMNS):
        cell = ws[f"{col}4"]
        cell.value = name if name != "STT" else None
        cell.font = Font(name="Arial", size=10, bold=True, color="1F3B3B")
        cell.fill = PatternFill("solid", fgColor=FILL_SUB)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws.column_dimensions[col].width = width
    # Ô STT gộp A3:A4 như mẫu
    ws["A4"].fill = PatternFill("solid", fgColor=FILL_SUB)
    ws["A4"].border = BORDER
    ws["B4"].fill = PatternFill("solid", fgColor=FILL_SUB)
    ws.row_dimensions[4].height = 34

    # Dòng 5: gợi ý
    for col, _name, hint, _w in COLUMNS:
        cell = ws[f"{col}5"]
        cell.value = hint or None
        cell.font = Font(name="Arial", size=9, italic=True, color="595959")
        cell.fill = PatternFill("solid", fgColor=FILL_HINT)
        cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
        cell.border = BORDER
    ws.row_dimensions[5].height = 30

    # Gộp ô: A3:A4 (STT) + các nhóm ngang ở dòng 3 (B3, G3, H3… là ô tiêu đề 1 ô như mẫu)
    ws.merge_cells("A3:A4")
    for c1, c2 in (("C", "D"), ("E", "F"), ("K", "L"), ("O", "Q"), ("R", "X")):
        ws.merge_cells(f"{c1}3:{c2}3")
    # các cột trong nhóm phụ (O..Q, R..X) cần Header dòng 3 trải nền + dòng 4 viền
    for col in ("O", "P", "Q", "R", "S", "T", "U", "V", "W", "X"):
        ws[f"{col}3"].fill = PatternFill("solid", fgColor=FILL_ACCENT)
        ws[f"{col}3"].border = BORDER
    ws["A3"].alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    first_data_row = 6
    widths = [w for _c, _n, _h, w in COLUMNS]
    data_end = first_data_row + len(rows) - 1

    for ri, row in enumerate(rows):
        r = first_data_row + ri
        status = row.get("status") or "done"
        report = row.get("report") if isinstance(row.get("report"), dict) else None
        raw_ai = report.get("analysis") if report else None
        ai = analyze.normalize_analysis(raw_ai) if raw_ai else None
        detail = _error_detail(row)
        fill_hex = _status_fill(status)
        fill = PatternFill("solid", fgColor=fill_hex) if fill_hex else None

        url = (row.get("url") or "").strip()
        koc = (row.get("koc") or "").strip() or koc_from_url(url)
        vid = (row.get("video_id") or "").strip() or video_id_from_url(url)
        tokens = int(row.get("tokens") or 0)
        txt_name = (row.get("txt_name") or "").strip()
        stem = Path(txt_name).stem if txt_name else ""
        frame_no = row.get("frame_no")
        if frame_no is None:
            frame_no = 0
        frame_dir = f"frames/{stem}/" if (stem and int(frame_no or 0) > 0) else ""

        if status == "error":
            status_label = "Lỗi"
        elif status == "warn":
            status_label = "Chưa có AI"
        else:
            status_label = "Thành công"

        secs = ai.get("san_pham_giay") if ai else None
        values: list[Any] = [
            row.get("index") or (ri + 1),
            url,
            (ai.get("san_pham") if ai else "") or "",
            (ai.get("boi_canh_video") if ai else "") or "",
            (ai.get("nhom_chinh") if ai else "") or "",
            (ai.get("nhom_phu") if ai else "") or "",
            (ai.get("hook_3s") if ai else "") or "",
            (ai.get("goc_noi_dung") if ai else "") or "",
            (ai.get("cach_the_hien") if ai else "") or "",
            (ai.get("diem_thu_hut") if ai else "") or "",
            (ai.get("san_pham_xuat_hien") if ai else "") or "",
            secs if isinstance(secs, (int, float)) else None,
            (ai.get("chot_don") if ai else "") or "",
            (ai.get("nhan_dinh") if ai else "") or "",
            _key_win_text(ai.get("key_win") or []) if ai else "",
            _hook_text(ai.get("goi_y_hook_thay_the") or []) if ai else "",
            _de_xuat_text(ai.get("de_xuat_ap_dung") or []) if ai else "",
            koc,
            vid,
            status_label,
            detail,
            tokens,
            txt_name,
            frame_dir,
        ]

        texts_for_height: list[str] = []
        for ci, val in enumerate(values):
            col = COLUMNS[ci][0]
            cell = ws[f"{col}{r}"]
            cell.value = val if val != "" else None
            cell.font = Font(name="Arial", size=10)
            cell.alignment = Alignment(
                horizontal="center" if col in ("A", "L", "T", "V") else "left",
                vertical="top", wrap_text=True,
            )
            cell.border = BORDER
            if fill is not None:
                cell.fill = fill
            if col == "B" and url:
                cell.hyperlink = url
                cell.font = Font(name="Arial", size=10, color="0563C1", underline="single")
            if col == "L" and isinstance(val, (int, float)):
                cell.number_format = "0.0"
            if col == "V" and tokens:
                cell.number_format = "#,##0"
            if col == "T":
                cell.font = Font(
                    name="Arial", size=10, bold=True,
                    color={"Lỗi": "991B1B", "Chưa có AI": "92400E"}.get(status_label, "166534"),
                )
            if col == "U" and detail and status != "done":
                cell.font = Font(name="Arial", size=10, color="991B1B" if status == "error" else "92400E")
            texts_for_height.append(str(val) if val not in (None, "") else "")
        ws.row_dimensions[r].height = _row_heights(texts_for_height, widths)

    # Vùng áp dụng dropdown + định dạng có điều kiện (phủ sẵn dòng trống như mẫu)
    valid_end = max(305, data_end + 20)
    groups_formula = '"' + ",".join(analyze.RESEARCH_GROUPS) + '"'
    forms_formula = '"' + ",".join(analyze.RESEARCH_FORMS) + '"'
    for col, formula in (("E", groups_formula), ("F", groups_formula), ("I", forms_formula)):
        dv = DataValidation(type="list", formula1=formula, allow_blank=True, showErrorMessage=True,
                            errorTitle="Giá trị không hợp lệ", error="Hãy chọn một giá trị trong danh sách.")
        ws.add_data_validation(dv)
        dv.add(f"{col}{first_data_row}:{col}{valid_end}")

    red_fill = PatternFill("solid", fgColor="FFC7CE")
    red_font = Font(color="9C0006")
    rng_b = f"B{first_data_row}:B{valid_end}"
    ws.conditional_formatting.add(
        rng_b,
        FormulaRule(formula=[f'AND($B{first_data_row}<>"",COUNTIF($B${first_data_row}:$B{valid_end},$B{first_data_row})>1)'],
                    fill=red_fill, font=red_font, stopIfTrue=False),
    )
    rng_f = f"F{first_data_row}:F{valid_end}"
    ws.conditional_formatting.add(
        rng_f,
        FormulaRule(formula=[f'LEN($F{first_data_row})-LEN(SUBSTITUTE($F{first_data_row},",",""))>1'],
                    fill=red_fill, font=red_font, stopIfTrue=False),
    )

    ws.freeze_panes = f"C{first_data_row}"
    ws.sheet_view.zoomScale = 90

    wb.save(out_path)
    return out_path


# ---------------------------------------------------------------------------
# Gom dữ liệu từ thư mục batch trên đĩa (dùng cho web.py + backfill batch cũ)
# ---------------------------------------------------------------------------

def _load_json(path: Path) -> dict | None:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        pass
    return None


def build_rows(batch_items: list[dict], outputs_dir: Path) -> list[dict]:
    rows: list[dict] = []
    for it in sorted(batch_items, key=lambda x: int(x.get("index") or 0)):
        jid = it.get("job_id")
        out_dir = outputs_dir / jid if jid else None
        report = _load_json(out_dir / "report.json") if out_dir else None
        job_meta = _load_json(out_dir / "job.json") if out_dir else None
        tk = {}
        if report and isinstance(report.get("source"), dict):
            tk = report["source"].get("info") or {}
        if job_meta and isinstance(job_meta.get("link_info"), dict):
            tk = {**(tk or {}), **job_meta["link_info"]}
        elif job_meta and isinstance(job_meta.get("tiktok"), dict):
            tk = {**(tk or {}), **job_meta["tiktok"]}

        url = it.get("url") or ""
        koc = koc_from_url(url) or str(tk.get("author") or tk.get("uploader") or "").lstrip("@").strip()
        vid = video_id_from_url(url) or str(tk.get("id") or "").strip()

        frames_dir = out_dir / "frames" if out_dir else None
        frame_no = 0
        if frames_dir and frames_dir.is_dir():
            frame_no = sum(1 for p in frames_dir.glob("*.jpg"))

        status = it.get("status") or "queued"
        if status == "error":
            st = "error"
        elif report and report.get("analysis"):
            st = "done"
        elif report:
            st = "warn"
        elif status == "done":
            st = "warn"
        else:
            st = "error"

        ai_error = ""
        if report and not report.get("analysis"):
            ai_error = (it.get("ai_error") or report.get("ai_error") or "").strip()
        error = it.get("error") or ""
        if st == "error" and not error:
            error = "Không tạo được kết quả phân tích cho link này (không có report.json)."
        if st != "error" and not report:
            error = error or "Không tìm thấy report.json của video này trên đĩa."

        rows.append({
            "index": it.get("index") or len(rows) + 1,
            "url": url,
            "koc": koc,
            "video_id": vid,
            "status": st,
            "error": error,
            "ai_error": ai_error,
            "log_tail": it.get("log_tail") or [],
            "report": report,
            "tokens": int(it.get("tokens") or 0),
            "txt_name": it.get("txt_name") or "",
            "frame_no": frame_no,
        })
    return rows


def build_batch_excel(batch_dir: Path, bid: str, outputs_dir: Path,
                      batch: dict | None = None) -> Path:
    """Đọc batch.json (hoặc dict batch trong bộ nhớ) -> ghi bao_cao_<bid>.xlsx."""
    batch_dir = Path(batch_dir)
    b = batch or _load_json(batch_dir / "batch.json") or {}
    items = b.get("items") or []
    rows = build_rows(items, Path(outputs_dir))
    return build_research_excel(rows, batch_dir / f"bao_cao_{bid}.xlsx")

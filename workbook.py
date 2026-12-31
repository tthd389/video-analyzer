"""Đọc workbook nhiều sheet / nhiều cột từ Google Sheet công khai hoặc file Excel/CSV.

Không cần đăng nhập Google: dùng bản xuất XLSX công khai của Sheet
(`/export?format=xlsx&gid=...`), hoặc nhận file .xlsx/.xls/.csv do người dùng tải lên.
Trả về cấu trúc sheet + tên cột để giao diện cho người dùng chọn, sau đó lọc link
đúng cột đã chọn.
"""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree as ET

import requests

from batch import SHEET_ERR, UA, URL_RE, parse_rows

MAX_PREVIEW = 12
XLSX_EXT = {".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".txt"}
SHARED_STRINGS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}si"


class WorkbookError(ValueError):
    pass


def _sheet_id_from_url(url: str) -> tuple[str, str | None]:
    p = urlparse((url or "").strip())
    if "docs.google.com" not in (p.hostname or "").lower():
        raise WorkbookError("Link Google Sheet không hợp lệ (cần dạng docs.google.com/spreadsheets/d/...).")
    m = re.search(r"/spreadsheets/d/([0-9A-Za-z\-_]+)", url)
    if not m:
        raise WorkbookError("Link Google Sheet không hợp lệ (cần dạng docs.google.com/spreadsheets/d/...).")
    gid = parse_qs(p.fragment).get("gid", parse_qs(p.query).get("gid", [None]))[0]
    return m.group(1), (re.sub(r"\D", "", gid) or None if gid else None)


def download_workbook(sheet_url: str, timeout: int = 40) -> bytes:
    sid, _ = _sheet_id_from_url(sheet_url)
    export = f"https://docs.google.com/spreadsheets/d/{sid}/export?format=xlsx"
    try:
        r = requests.get(export, headers={"User-Agent": UA}, timeout=timeout, allow_redirects=True)
    except requests.RequestException:
        raise WorkbookError(SHEET_ERR)
    if r.status_code != 200 or not r.content[:2] == b"PK":
        raise WorkbookError(SHEET_ERR + f" (HTTP {r.status_code})")
    return r.content


def _col_letter_to_index(ref: str) -> int:
    m = re.match(r"([A-Z]+)", ref or "")
    if not m:
        return 0
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
        return ["".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")) for si in root]
    except Exception:
        return []


def _xlsx_cell_value(c: ET.Element, shared: list[str]) -> str:
    t = c.attrib.get("t")
    if t == "s":
        v = c.find("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}v")
        try:
            return shared[int(v.text)] if v is not None and v.text else ""
        except (ValueError, IndexError):
            return ""
    if t == "inlineStr":
        return "".join(x.text or "" for x in c.iter() if x.tag.endswith("}t"))
    v = c.find("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}v")
    return (v.text or "") if v is not None else ""


def _read_xlsx_sheet(zf: zipfile.ZipFile, path: str, shared: list[str]) -> list[list[str]]:
    root = ET.fromstring(zf.read(path))
    rows: list[list[str]] = []
    for row in root.iter():
        if not row.tag.endswith("}row"):
            continue
        cells: dict[int, str] = {}
        for c in row:
            if not c.tag.endswith("}c"):
                continue
            idx = _col_letter_to_index(c.attrib.get("r", ""))
            val = _xlsx_cell_value(c, shared)
            if val:
                cells[idx] = val
        if not cells:
            rows.append([])
            continue
        width = max(cells) + 1
        rows.append([cells.get(i, "") for i in range(width)])
    return rows


def _xlsx_workbook(path_or_bytes) -> list[dict]:
    """Đọc tên sheet + vài dòng đầu từ .xlsx dùng zipfile + XML (không cần openpyxl)."""
    with zipfile.ZipFile(path_or_bytes) as zf:
        shared = _shared_strings(zf)
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_map = {r.attrib["Id"]: r.attrib["Target"] for r in rels}
        out = []
        for sh in wb.iter():
            if not sh.tag.endswith("}sheet"):
                continue
            name = sh.attrib.get("name", "Sheet")
            rid = sh.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "")
            target = rel_map.get(rid, "")
            sp = target.lstrip("/") if target.startswith("/") else "xl/" + target.lstrip("./")
            if sp not in zf.namelist():
                continue
            grid = _read_xlsx_sheet(zf, sp, shared)
            out.append({"name": name, "grid": grid})
        return out


def _csv_workbook(text: str, name: str = "CSV") -> list[dict]:
    try:
        dialect = csv.Sniffer().sniff(text[:5000], delimiters=",;\t")
        grid = list(csv.reader(io.StringIO(text), dialect))
    except Exception:
        grid = list(csv.reader(io.StringIO(text)))
    return [{"name": name, "grid": grid}]


def _read_xls_workbook(raw: bytes) -> list[dict]:
    """Đọc .xls cũ (BIFF8) nếu có xlrd; nếu không có thì báo rõ."""
    try:
        import xlrd
    except ImportError:
        raise WorkbookError("File .xls (Excel cũ) cần thư viện xlrd: chạy `pip install xlrd`, hoặc lưu lại thành .xlsx / .csv rồi tải lên.")
    try:
        book = xlrd.open_workbook(file_contents=raw)
    except Exception as e:
        raise WorkbookError(f"Không đọc được file .xls: {e}")
    out = []
    for sh in book.sheets():
        grid = [[str(sh.cell_value(r, c)) for c in range(sh.ncols)] for r in range(min(sh.nrows, 3000))]
        out.append({"name": sh.name, "grid": grid})
    return out


def load_workbook(raw: bytes, filename: str = "") -> list[dict]:
    ext = Path(filename or "").suffix.lower()
    if ext == ".xls" or raw[:4] == b"\xd0\xcf\x11\xe0":
        return _read_xls_workbook(raw)
    if raw[:2] == b"PK":
        try:
            return _xlsx_workbook(io.BytesIO(raw))
        except zipfile.BadZipFile:
            pass
    text = raw.decode("utf-8-sig", errors="replace")
    if ext in (".csv", ".tsv", ".txt") or "<html" not in text[:500].lower():
        return _csv_workbook(text, Path(filename).stem if filename else "CSV")
    raise WorkbookError("Không nhận diện được định dạng file. Hỗ trợ .xlsx, .xls, .csv, .txt.")


def _header_row(grid: list[list[str]]) -> int:
    """Dò dòng tiêu đề: dòng có nhiều ô chữ nhất trong 10 dòng đầu."""
    best_i, best_score = 0, -1
    for i, row in enumerate(grid[:10]):
        score = sum(1 for c in row if c.strip() and not URL_RE.search(c) and not re.fullmatch(r"[\d.,]+", c.strip()))
        # Ưu tiên dòng đầu nếu điểm tương đương
        if score > best_score:
            best_i, best_score = i, score
    return best_i if best_score > 0 else 0


def _column_key(idx: int) -> str:
    s = ""
    n = idx + 1
    while n:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def inspect_workbook(sheets: list[dict]) -> dict:
    """Trả cấu trúc để UI render dropdown: tên sheet + tên cột + số link mẫu."""
    out = []
    for si, sh in enumerate(sheets):
        grid = sh["grid"]
        header_i = _header_row(grid)
        header = grid[header_i] if header_i < len(grid) else []
        max_cols = max([len(r) for r in grid[:60]] + [len(header)])
        columns = []
        for ci in range(max_cols):
            label = (header[ci].strip() if ci < len(header) else "") or f"Cột {_column_key(ci)}"
            sample = []
            link_count = 0
            for r in grid[header_i + 1:]:
                val = r[ci].strip() if ci < len(r) else ""
                if not val:
                    continue
                m = URL_RE.search(val)
                if m:
                    link_count += 1
                    if len(sample) < 3:
                        sample.append(m.group(0).rstrip(").,!?]}"))
            columns.append({
                "index": ci, "key": str(ci), "label": label[:120],
                "letter": _column_key(ci), "links": link_count, "sample": sample,
            })
        out.append({
            "index": si, "name": sh["name"], "rows": len(grid),
            "header_row": header_i, "columns": columns,
        })
    return {"sheets": out}


def extract_column(sheets: list[dict], sheet_key: str, col_key: str) -> tuple[list[dict], dict]:
    """Lấy các URL trong đúng (sheet, cột) đã chọn; trả (rows, info)."""
    try:
        si = int(sheet_key)
        ci = int(col_key)
    except (TypeError, ValueError):
        raise WorkbookError("Chọn sheet và cột chứa link trước khi chạy.")
    if not (0 <= si < len(sheets)):
        raise WorkbookError("Sheet đã chọn không tồn tại trong file.")
    sh = sheets[si]
    grid = sh["grid"]
    header_i = _header_row(grid)
    header = grid[header_i] if header_i < len(grid) else []
    label = (header[ci].strip() if ci < len(header) else "") or f"Cột {_column_key(ci)}"

    rows, seen = [], set()
    for row_no, r in enumerate(grid[header_i + 1:], header_i + 2):
        cell = r[ci].strip() if ci < len(r) else ""
        for m in URL_RE.finditer(cell):
            u = m.group(0).rstrip(").,!?]}")
            if u in seen:
                continue
            seen.add(u)
            rows.append({"row": row_no, "url": u, "raw": cell[:500]})
    return rows, {"sheet": sh["name"], "column": label, "column_letter": _column_key(ci)}


def _preview_xlsx(zf: zipfile.ZipFile) -> list[dict]:
    """Giữ nguyên Grid từ workbook đã mở sẵn (dùng nội bộ)."""
    shared = _shared_strings(zf)
    wb = ET.fromstring(zf.read("xl/workbook.xml"))
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rel_map = {r.attrib["Id"]: r.attrib["Target"] for r in rels}
    out = []
    for sh in wb.iter():
        if not sh.tag.endswith("}sheet"):
            continue
        rid = sh.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "")
        target = rel_map.get(rid, "")
        sp = target.lstrip("/") if target.startswith("/") else "xl/" + target.lstrip("./")
        if sp in zf.namelist():
            out.append({"name": sh.attrib.get("name", "Sheet"), "grid": _read_xlsx_sheet(zf, sp, shared)})
    return out


def save_session(sid: str, sheets: list[dict], meta: dict, path: Path) -> None:
    """Lưu workbook đã đọc lên đĩa để /api/batch không phải tải lại từ Google."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"meta": meta, "sheets": sheets}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def load_session(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None

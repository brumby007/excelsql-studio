"""Export Arrow data to Excel / CSV, and write tables back into source files."""
from __future__ import annotations

import csv
import datetime as _dt
import decimal
import os
from dataclasses import dataclass, field
from typing import Callable

import pyarrow as pa

EXCEL_MAX_ROWS = 1_048_576
BATCH = 5000

ProgressFn = Callable[[int, int], None] | None


@dataclass
class SheetSpec:
    name: str
    table: pa.Table
    headers: list[str] | None = None            # display headers (default: column names)
    highlight: dict[str, str] = field(default_factory=dict)  # data column -> boolean flag column
    hidden: set[str] = field(default_factory=set)            # columns not exported (e.g. flag columns)
    status_col: str | None = None                # column whose text colours the whole row label
    above: list[list] = field(default_factory=list)          # rows written above the header


def _py(v):
    if isinstance(v, decimal.Decimal):
        # keep integers exact, otherwise float is what Excel stores anyway
        return int(v) if v == v.to_integral_value() and abs(v) < 10**15 else float(v)
    if isinstance(v, _dt.timedelta):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, (list, dict, tuple)):
        return str(v)
    return v


def _safe_sheet_name(name: str, used: set[str]) -> str:
    bad = '[]:*?/\\'
    n = "".join("_" if c in bad else c for c in (name or "Sheet"))[:31] or "Sheet"
    base, k = n, 1
    while n.lower() in used:
        k += 1
        suffix = f"_{k}"
        n = base[:31 - len(suffix)] + suffix
    used.add(n.lower())
    return n


def export_xlsx(path: str, sheets: list[SheetSpec], progress: ProgressFn = None) -> None:
    """Write sheets to an .xlsx file atomically.

    Data is written to a sibling temporary file first and only moved over ``path`` via
    ``os.replace`` once the workbook has been closed successfully.  A cancelled or failed
    export therefore never deletes or truncates an existing target file; only the
    temporary file is removed.
    """
    import xlsxwriter

    tmp = f"{path}.~tmp.xlsx"
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
    except OSError:
        pass
    wb = xlsxwriter.Workbook(tmp, {
        "constant_memory": True,
        "strings_to_numbers": False,
        "strings_to_formulas": False,
        "strings_to_urls": False,
        "nan_inf_to_errors": True,
        "default_date_format": "yyyy-mm-dd hh:mm:ss",
    })
    ok = False
    closed = False
    try:
        f_head = wb.add_format({"bold": True, "bg_color": "#DDEBF7", "border": 1, "border_color": "#B4C6E7"})
        f_date = wb.add_format({"num_format": "yyyy-mm-dd"})
        f_ts = wb.add_format({"num_format": "yyyy-mm-dd hh:mm:ss"})
        f_diff = wb.add_format({"bg_color": "#FFC7CE", "font_color": "#9C0006"})
        status_fmt = {
            "一致": wb.add_format({"bg_color": "#C6EFCE", "font_color": "#006100"}),
            "不一致": wb.add_format({"bg_color": "#FFC7CE", "font_color": "#9C0006"}),
            "仅左表": wb.add_format({"bg_color": "#FFEB9C", "font_color": "#9C5700"}),
            "仅右表": wb.add_format({"bg_color": "#BDD7EE", "font_color": "#1F4E78"}),
        }
        total = sum(s.table.num_rows for s in sheets) or 1
        done = 0
        used: set[str] = set()
        for spec in sheets:
            tbl = spec.table
            names = tbl.column_names
            visible = [i for i, n in enumerate(names) if n not in spec.hidden]
            headers = spec.headers or names
            flag_idx = {names.index(c): names.index(f) for c, f in spec.highlight.items() if c in names and f in names}
            status_idx = names.index(spec.status_col) if spec.status_col in names else None
            types = [tbl.schema.field(i).type for i in range(len(names))]
            col_fmt = {}
            for i in visible:
                t = types[i]
                if pa.types.is_date(t):
                    col_fmt[i] = f_date
                elif pa.types.is_timestamp(t):
                    col_fmt[i] = f_ts
            limit = EXCEL_MAX_ROWS - 1 - len(spec.above)
            part, row_in_sheet, ws = 0, 0, None

            def new_sheet():
                nonlocal ws, part, row_in_sheet
                part += 1
                ws = wb.add_worksheet(_safe_sheet_name(spec.name if part == 1 else f"{spec.name}_{part}", used))
                r = 0
                for above in spec.above:
                    ws.write_row(r, 0, [_py(v) for v in above])
                    r += 1
                for out_c, i in enumerate(visible):
                    h_val = headers[i]
                    if h_val is None or h_val == "":
                        ws.write_blank(r, out_c, None, f_head)
                    else:
                        ws.write(r, out_c, h_val, f_head)
                    width = max(8, min(40, len(str(h_val or "")) * 2 + 2))
                    ws.set_column(out_c, out_c, width, col_fmt.get(i))
                ws.freeze_panes(r + 1, 0)
                row_in_sheet = r + 1

            new_sheet()
            for batch in tbl.to_batches(BATCH):
                cols = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
                for r in range(batch.num_rows):
                    if row_in_sheet - len(spec.above) - 1 >= limit:
                        new_sheet()
                    for out_c, i in enumerate(visible):
                        v = cols[i][r]
                        fmt = None
                        if i in flag_idx and cols[flag_idx[i]][r]:
                            fmt = f_diff
                        elif status_idx == i:
                            fmt = status_fmt.get(v)
                        elif i in col_fmt:
                            fmt = col_fmt[i]
                        if v is None:
                            if fmt is not None and fmt is not col_fmt.get(i):
                                ws.write_blank(row_in_sheet, out_c, None, fmt)
                            continue
                        v = _py(v)
                        if isinstance(v, str) and len(v) > 32767:
                            v = v[:32767]
                        ws.write(row_in_sheet, out_c, v, fmt)
                    row_in_sheet += 1
                done += batch.num_rows
                if progress:
                    progress(done, total)
            if tbl.num_rows == 0 and progress:
                progress(done, total)
        wb.close()
        closed = True
        os.replace(tmp, path)
        ok = True
    finally:
        if not ok:
            # Failure or user cancellation: release the file handle and remove only the
            # temporary file — the existing target file (if any) must stay untouched.
            if not closed:
                try:
                    wb.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass


_CSV_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r", "\n")
_SAFE_SIGNED_NUM_RE = None


def _sanitize_csv_cell(s: str) -> str:
    global _SAFE_SIGNED_NUM_RE
    if not s or not s.startswith(_CSV_FORMULA_LEAD):
        return s
    if s[0] in ("+", "-"):
        import re
        if _SAFE_SIGNED_NUM_RE is None:
            _SAFE_SIGNED_NUM_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
        if _SAFE_SIGNED_NUM_RE.match(s):
            return s
    return "'" + s


def _csv_val(v, escape_formulas: bool = False):
    if v is None:
        return ""
    if isinstance(v, decimal.Decimal):
        s = format(v, "f")
        return s.rstrip("0").rstrip(".") if "." in s else s
    if isinstance(v, _dt.datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S") if not v.microsecond else v.isoformat(sep=" ")
    if isinstance(v, _dt.date):
        return v.isoformat()
    if isinstance(v, str):
        return _sanitize_csv_cell(v) if escape_formulas else v
    return v


def write_csv(
    tbl: pa.Table,
    path: str,
    headers: list[str] | None = None,
    encoding: str = "utf-8-sig",
    delimiter: str = ",",
    above: list[list] | None = None,
    escape_formulas: bool = False,
    progress: ProgressFn = None,
) -> None:
    total = tbl.num_rows or 1
    done = 0
    tmp = f"{path}.~tmp"
    try:
        with open(tmp, "w", newline="", encoding=encoding, errors="replace") as f:
            w = csv.writer(f, delimiter=delimiter)
            for pre_row in (above or []):
                w.writerow([_csv_val(v, escape_formulas=escape_formulas) for v in pre_row])
            hdr_row = headers if headers is not None else tbl.column_names
            w.writerow([_csv_val(h, escape_formulas=escape_formulas) for h in hdr_row])
            for batch in tbl.to_batches(BATCH * 4):
                cols = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
                for r in range(batch.num_rows):
                    w.writerow([_csv_val(c[r], escape_formulas=escape_formulas) for c in cols])
                done += batch.num_rows
                if progress:
                    progress(done, total)
            f.flush()
            os.fsync(f.fileno())
        # Atomic replace: a failure while writing never truncates/corrupts the original CSV
        os.replace(tmp, path)
    except BaseException:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


FAST_WRITEBACK_THRESHOLD = 100_000


def save_table(
    tbl: pa.Table,
    path: str,
    sheet_name: str = "Sheet1",
    escape_csv_formulas: bool = True,
    progress: ProgressFn = None,
) -> None:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".csv", ".txt"):
        write_csv(tbl, path, escape_formulas=escape_csv_formulas, progress=progress)
    elif ext == ".tsv":
        write_csv(tbl, path, delimiter="\t", escape_formulas=escape_csv_formulas, progress=progress)
    else:
        export_xlsx(path, [SheetSpec(sheet_name, tbl)], progress)


def _snapshot_style(cell) -> dict | None:
    from copy import copy
    if not cell.has_style:
        return None
    return {
        "font": copy(cell.font),
        "fill": copy(cell.fill),
        "border": copy(cell.border),
        "alignment": copy(cell.alignment),
        "number_format": cell.number_format,
    }


def _apply_style(cell, st: dict | None, override_num_fmt: str | None = None) -> None:
    if st is not None:
        cell.font = st["font"]
        cell.fill = st["fill"]
        cell.border = st["border"]
        cell.alignment = st["alignment"]
        cell.number_format = override_num_fmt or st["number_format"]
    elif override_num_fmt:
        cell.number_format = override_num_fmt


def _workbook_has_embedded_media(path: str) -> bool:
    import zipfile
    try:
        if not zipfile.is_zipfile(path):
            return False
        with zipfile.ZipFile(path, "r") as zf:
            return any(name.startswith("xl/media/") for name in zf.namelist())
    except OSError:
        return False


def _pillow_available() -> bool:
    try:
        import PIL.Image  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def write_back_excel(
    path: str,
    sheet: str,
    tbl: pa.Table,
    headers: list[str],
    above: list[list],
    progress: ProgressFn = None,
    allow_fast_fallback: bool = True,
) -> None:
    """Write `tbl` back into `sheet` of `path`, preserving other sheets, above-header merged
    titles/cells, column widths, embedded images, and header/data row styles whenever feasible."""
    import openpyxl

    # Enforce embedded-media Pillow protection before any write-back path (including fast fallback) (4.3)
    if _workbook_has_embedded_media(path) and not _pillow_available():
        raise RuntimeError(
            "当前工作簿包含嵌入图片，原地写回并保留图片需要安装 Pillow 库（Win11 离线打包版已内置），"
            "请先安装 pillow 或使用“另存为”导出数据。"
        )

    keep_vba = path.lower().endswith(".xlsm")

    # Fast streaming fallback only for very large single-sheet .xlsx tables (>100k rows)
    if allow_fast_fallback and tbl.num_rows > FAST_WRITEBACK_THRESHOLD:
        from python_calamine import CalamineWorkbook
        wbc = CalamineWorkbook.from_path(path)
        try:
            sheet_names = list(wbc.sheet_names)
        finally:
            try:
                wbc.close()
            except Exception:  # noqa: BLE001
                pass
        if sheet_names == [sheet] and path.lower().endswith(".xlsx"):
            # export_xlsx already writes to a temp file and atomically replaces `path`
            clean_headers = [h for h in headers]
            export_xlsx(path, [SheetSpec(sheet, tbl, headers=clean_headers, above=above)], progress)
            return

    wb = openpyxl.load_workbook(path, keep_vba=keep_vba)
    ws = wb[sheet]
    hr = len(above) + 1
    old_max_row = ws.max_row or 0
    old_max_col = ws.max_column or 0
    new_ncols = len(headers)

    # Snapshot header styles (by header name and by 1-based column index) and first-data-row styles
    hdr_style_by_name: dict[str, dict | None] = {}
    hdr_style_by_col: dict[int, dict | None] = {}
    data_style_by_col: dict[int, dict | None] = {}
    if old_max_row >= hr:
        for c_idx in range(1, old_max_col + 1):
            hc = ws.cell(row=hr, column=c_idx)
            st = _snapshot_style(hc)
            hdr_style_by_col[c_idx] = st
            if hc.value is not None:
                hdr_style_by_name[str(hc.value).strip().upper()] = st
    if old_max_row >= hr + 1:
        for c_idx in range(1, old_max_col + 1):
            data_style_by_col[c_idx] = _snapshot_style(ws.cell(row=hr + 1, column=c_idx))

    fallback_hdr_style = hdr_style_by_col.get(1)
    fallback_data_style = data_style_by_col.get(1)

    # Unmerge ONLY merged ranges touching header/data rows (>= hr), keeping above-header title merges intact!
    for m_range in list(ws.merged_cells.ranges):
        if m_range.max_row >= hr:
            ws.unmerge_cells(str(m_range))

    # If the sheet originally had no rows above hr (e.g. newly constructed), ensure `above` cells exist
    if old_max_row < len(above):
        for r_idx, row_vals in enumerate(above, start=1):
            for c_idx, val in enumerate(row_vals, start=1):
                ws.cell(row=r_idx, column=c_idx, value=_py(val))

    # Write header row (preserving original header font/fill/border/alignment; keep originally-empty headers blank)
    for c_idx, h_text in enumerate(headers, start=1):
        cell = ws.cell(row=hr, column=c_idx)
        cell.value = h_text if h_text != "" else None
        st = (
            (hdr_style_by_name.get(str(h_text).strip().upper()) if h_text else None)
            or hdr_style_by_col.get(c_idx)
            or fallback_hdr_style
        )
        _apply_style(cell, st)
    for extra_c in range(new_ncols + 1, old_max_col + 1):
        c = ws.cell(row=hr, column=extra_c)
        c.value = None

    # Precompute column date/timestamp format overrides
    col_num_fmt: dict[int, str | None] = {}
    for i, f in enumerate(tbl.schema, start=1):
        if pa.types.is_date(f.type):
            col_num_fmt[i] = "yyyy-mm-dd"
        elif pa.types.is_timestamp(f.type):
            col_num_fmt[i] = "yyyy-mm-dd hh:mm:ss"
        else:
            col_num_fmt[i] = None

    col_data_style = {
        c_idx: (data_style_by_col.get(c_idx) or fallback_data_style)
        for c_idx in range(1, new_ncols + 1)
    }

    # Write data rows in-place
    cur_row = hr + 1
    total = tbl.num_rows or 1
    done = 0
    for batch in tbl.to_batches(BATCH):
        cols = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
        for r in range(batch.num_rows):
            for c_idx in range(1, new_ncols + 1):
                cell = ws.cell(row=cur_row, column=c_idx)
                val = _py(cols[c_idx - 1][r])
                cell.value = val
                if isinstance(val, str) and val.startswith("="):
                    cell.data_type = "s"
                _apply_style(cell, col_data_style[c_idx], col_num_fmt.get(c_idx))
            for extra_c in range(new_ncols + 1, old_max_col + 1):
                ws.cell(row=cur_row, column=extra_c).value = None
            cur_row += 1
        done += batch.num_rows
        if progress:
            progress(done, total)

    new_last_row = cur_row - 1
    if old_max_row > new_last_row:
        ws.delete_rows(new_last_row + 1, old_max_row - new_last_row)

    tmp = path + ".~tmp" + os.path.splitext(path)[1]
    wb.save(tmp)
    os.replace(tmp, path)

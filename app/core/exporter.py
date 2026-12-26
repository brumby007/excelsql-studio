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
    import xlsxwriter

    wb = xlsxwriter.Workbook(path, {
        "constant_memory": True,
        "strings_to_numbers": False,
        "strings_to_formulas": False,
        "strings_to_urls": False,
        "nan_inf_to_errors": True,
        "default_date_format": "yyyy-mm-dd hh:mm:ss",
    })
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
                ws.write(r, out_c, headers[i], f_head)
                width = max(8, min(40, len(str(headers[i])) * 2 + 2))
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


def write_csv(tbl: pa.Table, path: str, headers: list[str] | None = None, encoding: str = "utf-8-sig",
              progress: ProgressFn = None) -> None:
    total = tbl.num_rows or 1
    done = 0
    with open(path, "w", newline="", encoding=encoding, errors="replace") as f:
        w = csv.writer(f)
        w.writerow(headers or tbl.column_names)
        for batch in tbl.to_batches(BATCH * 4):
            cols = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
            for r in range(batch.num_rows):
                row = []
                for c in cols:
                    v = c[r]
                    if v is None:
                        row.append("")
                    elif isinstance(v, _dt.datetime):
                        row.append(v.strftime("%Y-%m-%d %H:%M:%S") if not v.microsecond else v.isoformat(sep=" "))
                    else:
                        row.append(v)
                w.writerow(row)
            done += batch.num_rows
            if progress:
                progress(done, total)


def save_table(tbl: pa.Table, path: str, sheet_name: str = "Sheet1", progress: ProgressFn = None) -> None:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".csv", ".txt"):
        write_csv(tbl, path, progress=progress)
    else:
        export_xlsx(path, [SheetSpec(sheet_name, tbl)], progress)


def write_back_excel(path: str, sheet: str, tbl: pa.Table, headers: list[str], above: list[list],
                     progress: ProgressFn = None) -> None:
    """Replace one sheet of an existing workbook with `tbl` (values only), keeping other sheets."""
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
        # single-sheet workbook: rewrite quickly with xlsxwriter
        tmp = path + ".~tmp.xlsx"
        export_xlsx(tmp, [SheetSpec(sheet, tbl, headers=headers, above=above)], progress)
        os.replace(tmp, path)
        return

    import openpyxl
    keep_vba = path.lower().endswith(".xlsm")
    wb = openpyxl.load_workbook(path, keep_vba=keep_vba)
    old = wb[sheet]
    idx = wb.index(old)
    ws = wb.create_sheet(title="__excelsql_tmp__", index=idx)
    for row in above:
        ws.append([_py(v) for v in row])
    ws.append(list(headers))
    date_cols = [i for i, f in enumerate(tbl.schema) if pa.types.is_date(f.type)]
    ts_cols = [i for i, f in enumerate(tbl.schema) if pa.types.is_timestamp(f.type)]
    start = len(above) + 2
    total = tbl.num_rows or 1
    done = 0
    for batch in tbl.to_batches(BATCH):
        cols = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
        for r in range(batch.num_rows):
            ws.append([_py(c[r]) for c in cols])
        done += batch.num_rows
        if progress:
            progress(done, total)
    for i in date_cols + ts_cols:
        fmt = "yyyy-mm-dd" if i in date_cols else "yyyy-mm-dd hh:mm:ss"
        for row in ws.iter_rows(min_row=start, min_col=i + 1, max_col=i + 1):
            for cell in row:
                cell.number_format = fmt
    wb.remove(old)
    ws.title = sheet
    wb.active = idx
    tmp = path + ".~tmp" + os.path.splitext(path)[1]
    wb.save(tmp)
    os.replace(tmp, path)

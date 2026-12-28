"""Read Excel / CSV files into typed Arrow tables.

Excel is read with python-calamine (Rust) and every column is typed by looking
at the real cell types:

* only numbers           -> BIGINT (all integral) or DECIMAL(38, s) (exact, like Oracle NUMBER)
* only dates/datetimes   -> DATE (all midnight) or TIMESTAMP
* only booleans          -> BOOLEAN
* anything mixed / text  -> VARCHAR (numbers rendered without a trailing ".0")

In "text" mode every column becomes VARCHAR, which keeps leading zeros and long
codes intact - handy when comparing ids.
"""
from __future__ import annotations

import csv
import datetime as _dt
import decimal
import hashlib
import io
import os
import re
from dataclasses import dataclass, field, asdict

import pyarrow as pa
import pyarrow.compute as pc

from .progress import Progress, as_progress

EXCEL_EXT = {".xlsx", ".xlsm", ".xls", ".xlsb", ".ods"}
CSV_EXT = {".csv", ".txt", ".tsv"}
SUPPORTED_EXT = EXCEL_EXT | CSV_EXT


@dataclass
class LoadOptions:
    header_row: int = 1            # 1-based row number of the header line
    type_mode: str = "auto"        # "auto" | "text"
    normalize_names: bool = True   # make column names usable without quotes
    empty_as_null: bool = True     # Oracle semantics: '' is NULL
    trim: bool = True              # trim leading/trailing blanks of text cells
    skip_empty_rows: bool = True   # skip completely blank rows inside data area
    ignore_nameless_trailing_cols: bool = True  # ignore stray cells to the right of the table
    preserve_named_empty_cols: bool = True      # keep columns with header text even after blank separator cols

    def key(self) -> str:
        return (
            f"{self.header_row}|{self.type_mode}|{self.normalize_names}|"
            f"{self.empty_as_null}|{self.trim}|{self.skip_empty_rows}|"
            f"{self.ignore_nameless_trailing_cols}|{self.preserve_named_empty_cols}"
        )

    @classmethod
    def from_dict(cls, d: dict | None) -> "LoadOptions":
        o = cls()
        for k, v in (d or {}).items():
            if hasattr(o, k):
                setattr(o, k, v)
        return o

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class LoadedSheet:
    table: pa.Table
    original_names: list[str]                                    # header text exactly as in the file
    header_rows_above: list[list] = field(default_factory=list)  # rows above the header (kept for write-back)
    csv_encoding: str = "utf-8-sig"
    csv_delimiter: str = ","
    ignored_trailing_cols: int = 0                               # count of stray trailing columns ignored
    ignored_stray_rows: int = 0                                  # count of non-empty trailing isolated stray rows ignored
    skipped_empty_rows: int = 0                                  # count of interior blank rows skipped


class LoadError(Exception):
    pass


# --------------------------------------------------------------------------- names
_BAD_CHARS = re.compile(r"[^\w]+", re.UNICODE)


def normalize_identifier(name: str, fallback: str) -> str:
    n = _BAD_CHARS.sub("_", str(name).strip()).strip("_")
    if not n:
        n = fallback
    if n[0].isdigit():
        n = "C_" + n
    return n


def make_column_names(raw: list, normalize: bool) -> tuple[list[str], list[str]]:
    originals, names, seen = [], [], {}
    for i, v in enumerate(raw):
        raw_text = cell_to_text(v)
        originals.append(raw_text)  # untouched header text (preserved on write-back)
        text = raw_text.strip().replace("\r", " ").replace("\n", " ")
        name = normalize_identifier(text, f"COL_{i + 1}") if normalize else (text or f"COL_{i + 1}")
        base, k = name, 1
        while name.upper() in seen:
            k += 1
            name = f"{base}_{k}"
        seen[name.upper()] = True
        names.append(name)
    return names, originals


def table_name_for(path: str, sheet: str | None, multi_sheet: bool) -> str:
    stem = os.path.splitext(os.path.basename(path))[0]
    name = f"{stem}_{sheet}" if (multi_sheet and sheet) else stem
    return normalize_identifier(name, "T")


# --------------------------------------------------------------------------- cells
def cell_to_text(v) -> str:
    if v is None:
        return ""
    t = type(v)
    if t is str:
        return v
    if t is float:
        if v.is_integer() and abs(v) < 1e16:
            return str(int(v))
        return repr(v)
    if t is bool:
        return "TRUE" if v else "FALSE"
    if t is _dt.datetime:
        if v.microsecond:
            return v.isoformat(sep=" ")
        return v.strftime("%Y-%m-%d %H:%M:%S") if (v.hour or v.minute or v.second) else v.strftime("%Y-%m-%d")
    if t is _dt.date:
        return v.isoformat()
    if t is _dt.time:
        return v.strftime("%H:%M:%S")
    return str(v)


def _decimal_scale(arr: pa.Array) -> int | None:
    """Smallest scale s (0..10) so that round(x, s) == x for every value; None if > 10."""
    for s in range(0, 11):
        if pc.all(pc.equal(pc.round(arr, s), arr)).as_py() in (True, None):
            return s
    return None


def build_column(values: list, opts: LoadOptions) -> pa.Array:
    # normalise blanks
    if opts.trim or opts.empty_as_null:
        out = []
        ap = out.append
        trim, ean = opts.trim, opts.empty_as_null
        for v in values:
            if type(v) is str:
                if trim:
                    v = v.strip()
                if ean and v == "":
                    v = None
            ap(v)
        values = out

    if opts.type_mode == "text":
        return pa.array([None if v is None else cell_to_text(v) for v in values], pa.string())

    kinds = set(map(type, values))
    kinds.discard(type(None))
    if not kinds:
        return pa.array([None] * len(values), pa.string())

    if kinds <= {float, int}:
        arr = pa.array(values, pa.float64())
        valid = pc.drop_null(arr)
        max_abs = pc.max(pc.abs(valid)).as_py() if len(valid) else 0.0
        integral = pc.all(pc.equal(pc.floor(valid), valid)).as_py() in (True, None)
        if integral and (max_abs is None or max_abs < 9.0e15):
            return pc.cast(arr, pa.int64())
        s = _decimal_scale(valid)
        if s is not None and (max_abs is None or max_abs < 1.0e27):
            s = max(s, 6)
            # exact decimal (like Oracle NUMBER) - avoids 0.1+0.2 != 0.3 surprises while allowing cent/rate updates
            return pc.cast(pc.round(arr, s), pa.decimal128(38, s), safe=False)
        # >10 decimal places (or scientific magnitudes): keep full IEEE-754 float64 precision without 10-digit rounding
        return arr

    if kinds <= {_dt.date, _dt.datetime}:
        if _dt.datetime in kinds:
            vals = [v if (v is None or type(v) is _dt.datetime) else _dt.datetime(v.year, v.month, v.day) for v in values]
            return pa.array(vals, pa.timestamp("us"))
        return pa.array(values, pa.date32())

    if kinds == {bool}:
        return pa.array(values, pa.bool_())

    return pa.array([None if v is None else cell_to_text(v) for v in values], pa.string())


def rows_to_table(rows: list[list], opts: LoadOptions, progress: Progress | None = None) -> LoadedSheet:
    p = as_progress(progress)
    p.report(0.02, f"正在解析表格结构（共 {len(rows):,} 行）…")
    p.check()
    hr = max(1, int(opts.header_row)) - 1
    above = [list(r) for r in rows[:hr]]
    if len(rows) <= hr:
        return LoadedSheet(pa.table({}), [], above)
    header = list(rows[hr])
    data = rows[hr + 1:]
    trim = opts.trim

    def _is_blank(v) -> bool:
        return v is None or (type(v) is str and (v.strip() == "" if trim else v == ""))

    raw_width = max([len(header)] + [len(r) for r in data]) if data else len(header)
    header_ext = [header[i] if i < len(header) else None for i in range(raw_width)]
    has_hdr = [cell_to_text(h).strip() != "" for h in header_ext]

    ignored_cols = 0
    # Fast path for clean rectangular tables where every column 0..raw_width-1 has a non-empty header
    if raw_width > 0 and all(has_hdr):
        width = raw_width
    else:
        col_non_blank = [0] * raw_width
        if trim:
            for r in data:
                for c_idx, v in enumerate(r):
                    if v is not None and not (type(v) is str and v.strip() == ""):
                        col_non_blank[c_idx] += 1
        else:
            for r in data:
                for c_idx, v in enumerate(r):
                    if v is not None and v != "":
                        col_non_blank[c_idx] += 1

        # Always drop trailing columns that have neither header nor data
        width = raw_width
        while width > 0 and not has_hdr[width - 1] and col_non_blank[width - 1] == 0:
            width -= 1
        non_empty_width = width

        if opts.ignore_nameless_trailing_cols and any(has_hdr[:width]):
            # 1) Stray columns separated from the main table by >=1 completely empty column:
            #    By default (`preserve_named_empty_cols=True`), columns with header text are always kept;
            #    when `preserve_named_empty_cols=False`, isolated empty named headers after a gap are also stripped.
            for g in range(1, width):
                if not has_hdr[g] and col_non_blank[g] == 0:
                    if opts.preserve_named_empty_cols:
                        can_cut = all(
                            not has_hdr[c] and col_non_blank[c] <= 2
                            for c in range(g + 1, width)
                        )
                    else:
                        can_cut = all(
                            (col_non_blank[c] == 0) or (not has_hdr[c] and col_non_blank[c] <= 2)
                            for c in range(g + 1, width)
                        )
                    if can_cut:
                        main_n = sum(
                            1 for r in data if any(c0 < len(r) and not _is_blank(r[c0]) for c0 in range(g))
                        )
                        if not any(
                            (not has_hdr[c]) and main_n >= 2 and col_non_blank[c] >= 2 and col_non_blank[c] * 2 >= main_n
                            for c in range(g + 1, width)
                        ):
                            width = g
                            break

            while width > 0 and not has_hdr[width - 1] and col_non_blank[width - 1] == 0:
                width -= 1

            # 2) Contiguous trailing blank-header columns: keep if populated across real data rows (S3.5),
            #    drop if only sparse stray remark cell(s) (S3.1)
            if any(has_hdr[:width]):
                last_hdr_idx = max(i for i in range(width) if has_hdr[i])
                if width > last_hdr_idx + 1:
                    main_row_flags = [
                        any(c0 < len(r) and not _is_blank(r[c0]) for c0 in range(last_hdr_idx + 1))
                        for r in data
                    ]
                    n_main = sum(main_row_flags)
                    while width > last_hdr_idx + 1 and not has_hdr[width - 1]:
                        c = width - 1
                        in_main = sum(
                            1
                            for r, is_m in zip(data, main_row_flags)
                            if is_m and c < len(r) and not _is_blank(r[c])
                        )
                        out_main = col_non_blank[c] - in_main
                        keep_col = (
                            (n_main >= 2 and in_main >= 2 and in_main * 2 >= n_main)
                            or (n_main == 1 and in_main == 1 and out_main == 0)
                            or (n_main == 0 and col_non_blank[c] >= 2)
                        )
                        if keep_col:
                            break
                        width -= 1

            while width > 0 and not has_hdr[width - 1] and col_non_blank[width - 1] == 0:
                width -= 1
            ignored_cols = max(0, non_empty_width - width)

    p.report(0.25, f"已识别 {width} 列，正在检查空行与残留数据…")
    p.check()
    # Zero-copy row width alignment: avoid allocating 1M lists when rows already match `width`!
    if any(len(r) != width for r in data):
        data = [
            (list(r[:width]) + [None] * (width - len(r))) if len(r) < width else list(r[:width])
            for r in data
        ]

    def _empty(r) -> bool:
        return all(_is_blank(v) for v in r)

    # Trim trailing completely-empty rows first
    end = len(data)
    while end and _empty(data[end - 1]):
        end -= 1
    if end != len(data):
        data = data[:end]

    ignored_stray_rows = 0
    # O(1) tail detector for isolated single-cell stray notes below blank-row gap(s) (S3.4)
    if opts.ignore_nameless_trailing_cols and opts.skip_empty_rows and width >= 2 and len(data) >= 3:
        def _row_nb(r) -> int:
            cnt = 0
            for v in r:
                if not _is_blank(v):
                    cnt += 1
            return cnt

        while len(data) >= 3:
            t_end = len(data)
            while t_end > 0 and _empty(data[t_end - 1]):
                t_end -= 1
            if t_end == 0 or _row_nb(data[t_end - 1]) > 1:
                break
            # Step back at most 2 non-empty rows
            t_start = t_end - 1
            if t_start > 0 and not _empty(data[t_start - 1]):
                if _row_nb(data[t_start - 1]) > 1:
                    break
                t_start -= 1
                if t_start > 0 and not _empty(data[t_start - 1]):
                    break  # tail block has >=3 contiguous rows -> real data
            if t_start == 0:
                break  # no blank-row gap above
            gap_end = t_start
            gap_start = gap_end
            while gap_start > 0 and _empty(data[gap_start - 1]):
                gap_start -= 1
            if gap_start == 0:
                break
            gap_len = gap_end - gap_start
            has_multi_above = any(
                _row_nb(data[k]) >= 2
                for k in range(max(0, gap_start - 10), gap_start)
                if not _empty(data[k])
            )
            if gap_len >= 2 or has_multi_above:
                ignored_stray_rows += (t_end - t_start)
                data = data[:gap_start]
                continue
            break

    skipped_empty_rows = 0
    if opts.skip_empty_rows:
        # Only rebuild `data` list if there is at least one interior blank row
        if any(_empty(r) for r in data):
            before_len = len(data)
            data = [r for r in data if not _empty(r)]
            skipped_empty_rows = before_len - len(data)

    header = header_ext[:width]
    names, originals = make_column_names(header, opts.normalize_names)
    p.report(0.45, f"共 {width} 列 × {len(data):,} 行，正在推断列类型…")
    p.check()
    cols = list(zip(*data)) if data else [() for _ in range(width)]
    arrays = []
    for i in range(width):
        p.report(0.45 + 0.5 * i / max(1, width), f"正在推断列类型（{i + 1}/{width}）：{names[i]}")
        p.check()
        col = list(cols[i]) if i < len(cols) else [None] * len(data)
        arrays.append(build_column(col, opts))
    p.report(1.0, "表格解析完成")
    return LoadedSheet(
        pa.Table.from_arrays(arrays, names=names),
        originals,
        above,
        ignored_trailing_cols=ignored_cols,
        ignored_stray_rows=ignored_stray_rows,
        skipped_empty_rows=skipped_empty_rows,
    )


# --------------------------------------------------------------------------- excel
def list_sheets(path: str) -> list[str]:
    ext = os.path.splitext(path)[1].lower()
    if ext in CSV_EXT:
        return [""]
    from python_calamine import CalamineWorkbook
    try:
        wb = CalamineWorkbook.from_path(path)
    except Exception as e:  # noqa: BLE001
        raise LoadError(f"无法打开文件：{path}\n{e}") from e
    try:
        return list(wb.sheet_names)
    finally:
        try:
            wb.close()
        except Exception:  # noqa: BLE001
            pass


def read_excel_sheet(path: str, sheet: str, opts: LoadOptions, progress: Progress | None = None) -> LoadedSheet:
    p = as_progress(progress)
    from python_calamine import CalamineWorkbook
    p.report(0.0, f"正在打开工作簿：{os.path.basename(path)}")
    p.check()
    try:
        wb = CalamineWorkbook.from_path(path)
    except Exception as e:  # noqa: BLE001
        raise LoadError(f"无法打开文件：{path}\n{e}") from e
    try:
        p.report(None, f"正在读取工作表「{sheet}」（calamine 解析中，大文件请稍候）…")
        rows = wb.get_sheet_by_name(sheet).to_python(skip_empty_area=False)
    except Exception as e:  # noqa: BLE001
        raise LoadError(f"读取工作表失败：{sheet}\n{e}") from e
    finally:
        try:
            wb.close()
        except Exception:  # noqa: BLE001
            pass
    p.report(0.42, f"已读取 {len(rows):,} 行，正在解析表格结构…")
    return rows_to_table(rows, opts, progress=p.slice(0.42, 1.0))


# --------------------------------------------------------------------------- csv
def _decode_plausibility(text: str) -> tuple[int, int]:
    """(suspicious control/NUL chars, negative delimiter hits) for scoring a candidate decoding."""
    sample = text[:4096]
    bad = 0
    for ch in sample:
        o = ord(ch)
        if (o < 32 and ch not in "\t\r\n") or o == 0x7F or o == 0xFFFD:
            bad += 1
    first = sample.split("\n", 1)[0][:200]
    delims = max(first.count(","), first.count("\t"), first.count(";"))
    return bad, -delims


def _decode_bytes(raw: bytes) -> tuple[str, str]:
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            pass
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            pass
    # BOM-less UTF-16: NUL bytes concentrated in one parity position (ASCII text encoded as UTF-16)
    head = raw[:4096]
    if b"\x00" in head and len(head) >= 4:
        even_nuls = head[0::2].count(0)
        odd_nuls = head[1::2].count(0)
        if odd_nuls > 0 and odd_nuls >= even_nuls * 2:
            try:
                return raw.decode("utf-16-le"), "utf-16-le"
            except UnicodeDecodeError:
                pass
        if even_nuls > 0 and even_nuls >= odd_nuls * 2:
            try:
                return raw.decode("utf-16-be"), "utf-16-be"
            except UnicodeDecodeError:
                pass
    # No BOM / no NUL hint: score strict candidate decodings (covers BOM-less Chinese UTF-16 too,
    # where every byte is valid UTF-8/gb18030 but decodes to control characters / junk).
    candidates: list[tuple[tuple[int, int], int, str, str]] = []
    for order, (enc, label) in enumerate(
        (("utf-8", "utf-8"), ("gb18030", "gb18030"), ("utf-16-le", "utf-16-le"), ("utf-16-be", "utf-16-be"))
    ):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        candidates.append((_decode_plausibility(text), order, enc, text))
    if candidates:
        best = min(candidates, key=lambda c: (c[0], c[1]))
        return best[3], best[2]
    return raw.decode("latin-1"), "latin-1"


def read_csv(path: str, opts: LoadOptions, progress: Progress | None = None) -> LoadedSheet:
    p = as_progress(progress)
    p.report(0.0, f"正在读取 CSV 文件：{os.path.basename(path)}")
    p.check()
    with open(path, "rb") as f:
        raw = f.read()
    p.report(0.08, "正在识别文本编码…")
    text, enc = _decode_bytes(raw)
    sample = text[:65536]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
        delim = dialect.delimiter
    except csv.Error:
        delim = "\t" if path.lower().endswith(".tsv") else ","
    p.check()
    p.report(None, f"正在解析 CSV 文本（{len(text):,} 字符）…")
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    if opts.type_mode == "auto":
        hr = opts.header_row
        total_rows = len(rows)
        out: list[list] = []
        for i in range(total_rows):
            if i % 5000 == 0:
                p.report(0.25 + 0.25 * i / max(1, total_rows), f"正在识别 CSV 列类型（{i:,}/{total_rows:,} 行）…")
                p.check()
            row = rows[i]
            out.append(row if i < hr else [_guess(v) for v in row])
        rows = out
    p.report(0.5, "正在生成数据表…")
    ls = rows_to_table(rows, opts, progress=p.slice(0.5, 1.0))
    ls.csv_encoding = enc
    ls.csv_delimiter = delim
    return ls


_NUM_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
_DATE_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}( \d{1,2}:\d{2}(:\d{2})?)?$")


def _guess(v: str):
    s = v.strip()
    if not s:
        return v
    if _NUM_RE.match(s):
        # keep codes with leading zeros as text
        if len(s) > 1 and s[0] == "0" and s[1].isdigit():
            return v
        if len(s.replace("-", "").replace(".", "")) > 15:
            return v
        return float(s)
    if _DATE_RE.match(s):
        try:
            s2 = s.replace("/", "-")
            if " " in s2:
                fmt = "%Y-%m-%d %H:%M:%S" if s2.count(":") == 2 else "%Y-%m-%d %H:%M"
                return _dt.datetime.strptime(s2, fmt)
            return _dt.datetime.strptime(s2, "%Y-%m-%d").date()
        except ValueError:
            return v
    return v


# --------------------------------------------------------------------------- cache
def cache_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".cache")
    d = os.path.join(base, "ExcelSQL", "cache")
    os.makedirs(d, exist_ok=True)
    return d


def _cache_key(path: str, sheet: str, opts: LoadOptions) -> str:
    st = os.stat(path)
    raw = f"v9|{os.path.abspath(path)}|{st.st_mtime_ns}|{st.st_size}|{sheet}|{opts.key()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _encode_above_cell(c) -> dict:
    if c is None:
        return {"t": "n"}
    t = type(c)
    if t is bool:
        return {"t": "b", "v": c}
    if t is int:
        return {"t": "i", "v": c}
    if t is float:
        return {"t": "f", "v": c}
    if t is _dt.datetime:
        return {"t": "dt", "v": c.isoformat()}
    if t is _dt.date:
        return {"t": "d", "v": c.isoformat()}
    if t is _dt.time:
        return {"t": "tm", "v": c.isoformat()}
    return {"t": "s", "v": str(c)}


def _decode_above_cell(obj):
    if not isinstance(obj, dict):
        return obj
    kind = obj.get("t")
    val = obj.get("v")
    if kind == "n":
        return None
    if kind in ("b", "i", "f", "s"):
        return val
    if kind == "dt":
        return _dt.datetime.fromisoformat(val)
    if kind == "d":
        return _dt.date.fromisoformat(val)
    if kind == "tm":
        return _dt.time.fromisoformat(val)
    return val


def load_sheet(
    path: str, sheet: str, opts: LoadOptions, use_cache: bool = True, progress: Progress | None = None
) -> LoadedSheet:
    """Load one sheet (sheet='' for CSV) into a LoadedSheet, using a parquet cache."""
    import json
    import pyarrow.parquet as pq

    p = as_progress(progress)
    p.report(0.02, f"正在检查文件：{os.path.basename(path)}")
    if not os.path.exists(path):
        raise LoadError(f"文件不存在：{path}")
    key = _cache_key(path, sheet, opts) if use_cache else None
    if key:
        pfile = os.path.join(cache_dir(), key + ".parquet")
        mfile = os.path.join(cache_dir(), key + ".json")
        if os.path.exists(pfile) and os.path.exists(mfile):
            try:
                p.report(0.15, "命中本地缓存，正在读取缓存数据…")
                with open(mfile, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                above = [[_decode_above_cell(c) for c in r] for r in meta.get("above", [])]
                table = pq.read_table(pfile)
                p.report(1.0, f"已从缓存读取：{table.num_rows:,} 行 × {table.num_columns} 列")
                return LoadedSheet(
                    table,
                    meta["original_names"],
                    above,
                    csv_encoding=meta.get("csv_encoding", "utf-8-sig"),
                    csv_delimiter=meta.get("csv_delimiter", ","),
                    ignored_trailing_cols=int(meta.get("ignored_trailing_cols", 0)),
                    ignored_stray_rows=int(meta.get("ignored_stray_rows", 0)),
                    skipped_empty_rows=int(meta.get("skipped_empty_rows", 0)),
                )
            except Exception:  # noqa: BLE001
                pass
    ext = os.path.splitext(path)[1].lower()
    if ext in CSV_EXT:
        ls = read_csv(path, opts, progress=p.slice(0.05, 0.88))
    elif ext in EXCEL_EXT:
        ls = read_excel_sheet(path, sheet, opts, progress=p.slice(0.05, 0.88))
    else:
        raise LoadError(f"不支持的文件类型：{ext}")
    if key and ls.table.num_columns:
        p.report(0.90, "正在写入本地缓存（下次打开更快）…")
        try:
            pq.write_table(ls.table, pfile)
            with open(mfile, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "original_names": ls.original_names,
                        "above": [[_encode_above_cell(c) for c in r] for r in ls.header_rows_above],
                        "csv_encoding": ls.csv_encoding,
                        "csv_delimiter": ls.csv_delimiter,
                        "ignored_trailing_cols": ls.ignored_trailing_cols,
                        "ignored_stray_rows": ls.ignored_stray_rows,
                        "skipped_empty_rows": ls.skipped_empty_rows,
                    },
                    f,
                    ensure_ascii=False,
                )
        except Exception:  # noqa: BLE001
            pass
    p.report(1.0, f"读取完成：{ls.table.num_rows:,} 行 × {ls.table.num_columns} 列")
    return ls

"""DuckDB-backed engine: holds the in-memory database, the registry of loaded
Excel sources and runs (Oracle-dialect) statements."""
from __future__ import annotations

import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field

import duckdb
import pyarrow as pa

from .dialect import TranspileError, install_oracle_functions, split_statements, to_duckdb
from .loader import LoadOptions, LoadError, load_sheet, cell_to_text, EXCEL_EXT, CSV_EXT

ROW_KINDS = {"SELECT", "EXPLAIN", "PRAGMA", "SHOW", "CALL", "RELATION", "EXECUTE"}


def qi(name: str) -> str:
    """Quote an identifier for DuckDB."""
    return '"' + str(name).replace('"', '""') + '"'


@dataclass
class SourceInfo:
    name: str
    path: str
    sheet: str
    options: LoadOptions
    original_names: list[str] = field(default_factory=list)
    above: list[list] = field(default_factory=list)
    file_mtime: float = 0.0
    dirty: bool = False

    @property
    def display_file(self) -> str:
        base = os.path.basename(self.path)
        return f"{base} [{self.sheet}]" if self.sheet else base

    def file_changed(self) -> bool:
        try:
            return os.path.getmtime(self.path) != self.file_mtime
        except OSError:
            return False


@dataclass
class TableInfo:
    name: str
    kind: str                       # "source" | "derived"
    rows: int
    columns: list[tuple[str, str]]  # (name, duckdb type)
    source: SourceInfo | None = None


@dataclass
class ExecResult:
    sql: str                        # original statement text
    duck_sql: str
    kind: str                       # "rows" | "count" | "ok"
    table: pa.Table | None = None
    count: int | None = None
    elapsed: float = 0.0
    message: str = ""
    catalog_changed: bool = False


class EngineError(Exception):
    def __init__(self, message: str, line: int | None = None, col: int | None = None):
        super().__init__(message)
        self.line, self.col = line, col


class Engine:
    def __init__(self) -> None:
        self.con = duckdb.connect(":memory:")
        self.lock = threading.RLock()
        self.mode = "oracle"
        self.sources: dict[str, SourceInfo] = {}   # key: upper(table name)
        try:
            self.con.execute("SET preserve_insertion_order = true")
        except duckdb.Error:
            pass
        install_oracle_functions(self.con)

    # ------------------------------------------------------------------ sources
    def unique_name(self, name: str) -> str:
        existing = {t.upper() for t in self.table_names()}
        base, k, n = name, 1, name
        while n.upper() in existing:
            k += 1
            n = f"{base}_{k}"
        return n

    def add_source(self, path: str, sheet: str, name: str, opts: LoadOptions, replace: bool = False) -> SourceInfo:
        ls = load_sheet(path, sheet, opts)
        if ls.table.num_columns == 0:
            raise LoadError(f"工作表没有数据：{os.path.basename(path)} {sheet}")
        with self.lock:
            if not replace:
                name = self.unique_name(name)
            arrow_tbl = ls.table  # noqa: F841  (referenced by name in SQL)
            self.con.register("__load_tmp", ls.table)
            try:
                self.con.execute(f"CREATE OR REPLACE TABLE {qi(name)} AS SELECT * FROM __load_tmp")
            finally:
                self.con.unregister("__load_tmp")
            info = SourceInfo(name=name, path=os.path.abspath(path), sheet=sheet, options=opts,
                              original_names=ls.original_names, above=ls.header_rows_above,
                              file_mtime=os.path.getmtime(path))
            self.sources[name.upper()] = info
        return info

    def reload_source(self, name: str) -> SourceInfo:
        src = self.sources[name.upper()]
        return self.add_source(src.path, src.sheet, src.name, src.options, replace=True)

    def remove_table(self, name: str) -> None:
        with self.lock:
            self.con.execute(f"DROP TABLE IF EXISTS {qi(name)}")
            self.sources.pop(name.upper(), None)

    def rename_table(self, old: str, new: str) -> None:
        with self.lock:
            self.con.execute(f"ALTER TABLE {qi(old)} RENAME TO {qi(new)}")
            src = self.sources.pop(old.upper(), None)
            if src:
                src.name = new
                self.sources[new.upper()] = src

    def table_names(self) -> list[str]:
        with self.lock:
            rows = self.con.execute(
                "SELECT table_name FROM duckdb_tables() WHERE schema_name='main' AND NOT temporary "
                "AND table_name <> 'dual' ORDER BY table_name").fetchall()
        return [r[0] for r in rows]

    def tables(self) -> list[TableInfo]:
        with self.lock:
            trows = self.con.execute(
                "SELECT table_name, estimated_size FROM duckdb_tables() WHERE schema_name='main' "
                "AND NOT temporary AND lower(table_name) <> 'dual'").fetchall()
            crows = self.con.execute(
                "SELECT table_name, column_name, data_type FROM duckdb_columns() WHERE schema_name='main' "
                "AND NOT internal ORDER BY table_name, column_index").fetchall()
        cols: dict[str, list] = {}
        for t, c, ty in crows:
            cols.setdefault(t, []).append((c, ty))
        names = {t.upper() for t, _ in trows}
        for k in list(self.sources):
            if k not in names:
                del self.sources[k]
        out = []
        for t, n in trows:
            src = self.sources.get(t.upper())
            out.append(TableInfo(t, "source" if src else "derived", int(n or 0), cols.get(t, []), src))
        order = {s.upper(): i for i, s in enumerate(self.sources)}
        out.sort(key=lambda ti: (0, order[ti.name.upper()]) if ti.source else (1, ti.name.upper()))
        return out

    def row_count(self, name: str) -> int:
        with self.lock:
            return int(self.con.execute(f"SELECT count(*) FROM {qi(name)}").fetchall()[0][0])

    def schema_map(self) -> dict[str, dict[str, str]]:
        with self.lock:
            rows = self.con.execute(
                "SELECT table_name, column_name, data_type FROM duckdb_columns() "
                "WHERE schema_name='main' AND NOT internal"
            ).fetchall()
        out: dict[str, dict[str, str]] = {}
        for t, c, ty in rows:
            out.setdefault(t, {})[c] = ty
        return out

    # ------------------------------------------------------------------ execution
    def translate(self, sql: str) -> str:
        schema = self.schema_map() if self.mode == "oracle" else None
        return to_duckdb(sql, self.mode, schema=schema)

    def execute(self, sql: str, max_rows: int | None = None) -> ExecResult:
        """Execute ONE statement (Oracle dialect unless mode == 'duckdb')."""
        try:
            duck_sql = self.translate(sql)
        except TranspileError as e:
            raise EngineError(str(e), getattr(e, "line", None), getattr(e, "col", None)) from e
        t0 = time.perf_counter()
        with self.lock:
            try:
                stmts = self.con.extract_statements(duck_sql)
                if not stmts:
                    return ExecResult(sql, duck_sql, "ok", message="空语句")
                res = None
                last_st = stmts[-1]
                for st in stmts[:-1]:
                    self.con.execute(st).fetchall()
                kind = last_st.type.name
                if kind in ROW_KINDS:
                    rel = self.con.sql(last_st.query)
                    if max_rows is not None and kind == "SELECT":
                        rel = rel.limit(max_rows)
                    tbl = rel.to_arrow_table()
                    if max_rows is not None and tbl.num_rows > max_rows:
                        tbl = tbl.slice(0, max_rows)
                    return ExecResult(sql, duck_sql, "rows", table=tbl, count=tbl.num_rows,
                                      elapsed=time.perf_counter() - t0)
                res = self.con.execute(last_st)
                count = None
                if res is not None and res.description and res.description[0][0] == "Count":
                    rows = res.fetchall()
                    count = int(rows[0][0]) if rows else 0
                elif res is not None and res.description:
                    res.fetchall()
                self._mark_dirty(kind, duck_sql)
                msg = _kind_message(kind, count)
                return ExecResult(sql, duck_sql, "count" if count is not None else "ok", count=count,
                                  elapsed=time.perf_counter() - t0, message=msg,
                                  catalog_changed=kind not in ("INSERT", "UPDATE", "DELETE", "MERGE_INTO"))
            except duckdb.InterruptException as e:
                raise EngineError("查询已取消") from e
            except duckdb.Error as e:
                raise EngineError(_friendly_error(str(e))) from e

    def interrupt(self) -> None:
        try:
            self.con.interrupt()
        except Exception:  # noqa: BLE001
            pass

    def _mark_dirty(self, kind: str, duck_sql: str) -> None:
        if kind not in ("INSERT", "UPDATE", "DELETE", "MERGE_INTO", "ALTER"):
            return
        m = re.search(r"^\s*(?:insert\s+(?:or\s+\w+\s+)?into|update|delete\s+from|merge\s+into|alter\s+table)\s+"
                      r"(\"(?:[^\"]|\"\")+\"|[^\s(]+)", duck_sql, re.I)
        if m:
            name = m.group(1)
            name = name[1:-1].replace('""', '"') if name.startswith('"') else name
            name = name.split(".")[-1]
            src = self.sources.get(name.upper())
            if src:
                src.dirty = True

    def query_arrow(self, sql_duck: str) -> pa.Table:
        with self.lock:
            return self.con.sql(sql_duck).to_arrow_table()

    def query_on_arrow(self, tbl: pa.Table, sql_tail: str) -> pa.Table:
        """Run `SELECT * FROM <tbl> <sql_tail>` on an arrow table (used for result sorting/filtering)."""
        with self.lock:
            self.con.register("__result", tbl)
            try:
                return self.con.sql(f"SELECT * FROM __result {sql_tail}").to_arrow_table()
            finally:
                self.con.unregister("__result")

    def describe_query(self, sql_duck: str) -> list[tuple[str, str]]:
        with self.lock:
            rows = self.con.execute(f"DESCRIBE {sql_duck}").fetchall()
        return [(r[0], r[1]) for r in rows]

    # ------------------------------------------------------------------ saving
    def write_back(self, name: str) -> str:
        """Write the current table content back into its source file. Returns the backup path."""
        src = self.sources.get(name.upper())
        if not src:
            raise EngineError(f"{name} 不是从文件导入的表，无法写回，请使用“另存为”。")
        ext = os.path.splitext(src.path)[1].lower()
        if ext not in (".xlsx", ".xlsm") and ext not in CSV_EXT:
            raise EngineError(f"{ext} 格式不支持直接写回，请使用“另存为”保存为 .xlsx。")
        tbl = self.query_arrow(f"SELECT * FROM {qi(src.name)}")
        backup = backup_file(src.path)
        from .exporter import write_back_excel, write_csv
        from .loader import normalize_identifier
        orig_map: dict[str, str] = {}
        for o in src.original_names:
            if o:
                orig_map.setdefault(normalize_identifier(o, "").upper(), o)
                orig_map.setdefault(o.upper(), o)
        headers = [orig_map.get(col.upper(), col) for col in tbl.column_names]
        if ext in CSV_EXT:
            write_csv(tbl, src.path, headers)
        else:
            write_back_excel(src.path, src.sheet, tbl, headers, src.above)
        src.file_mtime = os.path.getmtime(src.path)
        src.original_names = headers
        src.dirty = False
        return backup


def backup_file(path: str) -> str:
    d = os.path.join(os.path.dirname(path), "ExcelSQL_备份")
    os.makedirs(d, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(path))
    dst = os.path.join(d, f"{stem}_{time.strftime('%Y%m%d_%H%M%S')}{ext}")
    shutil.copy2(path, dst)
    return dst


def _kind_message(kind: str, count: int | None) -> str:
    verbs = {"INSERT": "插入", "UPDATE": "更新", "DELETE": "删除", "MERGE_INTO": "合并"}
    if kind in verbs and count is not None:
        return f"已{verbs[kind]} {count} 行"
    names = {"CREATE": "创建成功", "DROP": "删除成功", "ALTER": "修改成功", "TRANSACTION": "完成"}
    return names.get(kind, "执行成功")


_ERR_PATTERNS = [
    (r"Table with name (.+?) does not exist", r"表或视图不存在：\1"),
    (r'Referenced column "?(.+?)"? not found', r"列名无效：\1"),
    (r"Binder Error: column \"?(.+?)\"? must appear in the GROUP BY clause", r"不是 GROUP BY 表达式：\1"),
    (r"Could not convert string '(.+?)' to (\w+)", r"无效数字/类型转换失败：'\1' 不能转换为 \2"),
    (r"Conversion Error", "类型转换错误"),
    (r"Parser Error", "语法错误"),
    (r"Binder Error", "绑定错误"),
    (r"Catalog Error", "对象错误"),
]


def _friendly_error(msg: str) -> str:
    first = msg.strip()
    for pat, rep in _ERR_PATTERNS:
        m = re.search(pat, first)
        if m:
            return m.expand(rep) + "\n\n原始信息：" + first
    return first


def split(script: str):
    return split_statements(script)

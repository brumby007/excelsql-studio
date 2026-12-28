"""DuckDB-backed engine: holds the in-memory database, the registry of loaded
Excel sources and runs (Oracle-dialect) statements."""
from __future__ import annotations

import datetime as _dt
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field

import duckdb
import pyarrow as pa
import sqlglot
from sqlglot import exp

from . import coltypes
from .dialect import TranspileError, install_oracle_functions, split_statements, to_duckdb
from .loader import CSV_EXT, EXCEL_EXT, LoadError, LoadOptions, load_sheet
from .progress import OperationCancelled, Progress, as_progress

ROW_KINDS = {"SELECT", "EXPLAIN", "PRAGMA", "SHOW", "CALL", "RELATION", "EXECUTE"}
RESERVED_TABLES = {"DUAL"}

SQL_RESERVED_WORDS = {
    "SELECT", "FROM", "WHERE", "GROUP", "BY", "HAVING", "ORDER", "ASC", "DESC",
    "NULLS", "FIRST", "LAST", "DISTINCT", "AS", "AND", "OR", "NOT", "IN", "EXISTS",
    "BETWEEN", "LIKE", "IS", "NULL", "CASE", "WHEN", "THEN", "ELSE", "END",
    "JOIN", "LEFT", "RIGHT", "FULL", "OUTER", "INNER", "CROSS", "ON", "USING",
    "UNION", "ALL", "MINUS", "EXCEPT", "INTERSECT", "WITH", "RECURSIVE",
    "CONNECT", "PRIOR", "START", "LEVEL", "ROWNUM", "DUAL", "FETCH", "NEXT",
    "ROWS", "ONLY", "OFFSET", "LIMIT", "OVER", "PARTITION", "RANGE",
    "INSERT", "INTO", "VALUES", "UPDATE", "SET", "DELETE", "MERGE", "MATCHED",
    "CREATE", "REPLACE", "TABLE", "VIEW", "DROP", "TRUNCATE", "ALTER",
    "ADD", "COLUMN", "RENAME", "TO", "MODIFY", "USER", "DATE", "NUMBER",
    "DEFAULT", "PRIMARY", "KEY", "CHECK", "UNIQUE", "CONSTRAINT", "INDEX",
}

_SIMPLE_IDENT_RE = re.compile(r"^[A-Za-z_\u4e00-\u9fff][\w\u4e00-\u9fff]*$")


def qi(name: str) -> str:
    """Always quote an identifier for DuckDB/Oracle."""
    return '"' + str(name).replace('"', '""') + '"'


def sql_ident(name: str) -> str:
    """Quote an identifier only when needed (reserved keyword, leading digit, or special chars)."""
    s = str(name)
    if not _SIMPLE_IDENT_RE.match(s) or s.upper() in SQL_RESERVED_WORDS:
        return qi(s)
    return s


def _unquote_ident(tok: str) -> str:
    t = tok.strip()
    if t.startswith('"') and t.endswith('"') and len(t) >= 2:
        return t[1:-1].replace('""', '"')
    return t.split(".")[-1]


def _parse_duck_ast(duck_sql: str):
    """Parse a DuckDB statement with sqlglot; None when unsupported (callers fall back to regexes)."""
    try:
        ast = sqlglot.parse_one(duck_sql, read="duckdb")
    except Exception:  # noqa: BLE001
        return None
    if isinstance(ast, exp.Command):
        return None
    return ast


def _unwrap_table_node(node):
    while isinstance(node, exp.Schema):
        node = node.this
    return node if isinstance(node, exp.Table) else None


def _ast_target_tables(ast) -> list[str]:
    """Names of tables written/replaced/dropped by a DDL/DML statement.

    AST based, so quoted identifiers and schema qualifiers (`"main"."DUAL"`, `main."T"`)
    are normalized exactly like DuckDB does (no regex/string-splitting pitfalls)."""
    if ast is None:
        return []
    if isinstance(ast, exp.Create):
        kind = str(ast.args.get("kind") or "").upper()
        if kind not in ("TABLE", "VIEW"):
            return []
        t = _unwrap_table_node(ast.this)
        return [t.name] if t is not None else []
    if isinstance(ast, exp.Drop):
        return [t.name for t in (ast.args.get("tables") or []) if isinstance(t, exp.Table)]
    if isinstance(ast, (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Alter)):
        t = _unwrap_table_node(ast.this)
        return [t.name] if t is not None else []
    if isinstance(ast, exp.TruncateTable):
        return [t.name for t in (ast.expressions or []) if isinstance(t, exp.Table)]
    return []


def _ast_rename_target(ast) -> tuple[str, str] | None:
    """Return (old, new) for a plain `ALTER TABLE old RENAME TO new` statement."""
    if not isinstance(ast, exp.Alter):
        return None
    actions = ast.args.get("actions") or []
    if len(actions) != 1 or not isinstance(actions[0], exp.AlterRename):
        return None
    old_t = _unwrap_table_node(ast.this)
    new_t = _unwrap_table_node(actions[0].this)
    if old_t is None or new_t is None:
        return None
    return old_t.name, new_t.name


@dataclass
class SourceInfo:
    name: str
    path: str
    sheet: str
    options: LoadOptions
    original_names: list[str] = field(default_factory=list)
    col_orig_map: dict[str, str] = field(default_factory=dict)
    above: list[list] = field(default_factory=list)
    file_mtime: float = 0.0
    dirty: bool = False
    csv_encoding: str = "utf-8-sig"
    csv_delimiter: str = ","
    ignored_trailing_cols: int = 0
    ignored_stray_rows: int = 0
    # Manual column type overrides chosen by the user, {COLUMN_UPPER: target kind}.
    # Kept across reload / reconfigure / workspace save so the chosen type sticks.
    col_overrides: dict[str, str] = field(default_factory=dict)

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
class ColumnTypeReport:
    """Result of analysing / applying a column type change."""
    table: str
    column: str
    old_type: str                   # DuckDB type before the change
    new_type: str                   # concrete DuckDB type after the change
    target: str                     # requested kind (coltypes.TARGETS key)
    total: int = 0                  # rows in table
    non_null: int = 0               # rows with a non-blank value
    converted: int = 0              # non-blank rows converted successfully
    failed: int = 0                 # non-blank rows that could not be converted (become NULL)
    samples: list[str] = field(default_factory=list)   # sample unconvertible raw values
    leading_zero: int = 0           # text->number: values starting with 0 (leading zeros lost)
    leading_zero_sample: str = ""
    notes: list[str] = field(default_factory=list)     # extra hints (e.g. DECIMAL->DOUBLE fallback)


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


_RENAME_TBL_RE = re.compile(
    r'^\s*alter\s+table\s+(?:if\s+exists\s+)?("(?:[^"]|"")+"|[^\s(]+)\s+rename\s+to\s+("(?:[^"]|"")+"|[^\s(;]+)\s*;?\s*$',
    re.IGNORECASE,
)
_DROP_TBL_RE = re.compile(
    r'^\s*drop\s+table\s+(?:if\s+exists\s+)?("(?:[^"]|"")+"|[^\s(;]+)',
    re.IGNORECASE,
)
_CREATE_TBL_RE = re.compile(
    r'^\s*create\s+(?:or\s+replace\s+)?table\s+(?:if\s+not\s+exists\s+)?("(?:[^"]|"")+"|[^\s(;]+)',
    re.IGNORECASE,
)
_TRUNCATE_TBL_RE = re.compile(
    r'^\s*truncate(?:\s+table)?\s+("(?:[^"]|"")+"|[^\s(;]+)',
    re.IGNORECASE,
)
# CREATE OR REPLACE ... can silently change a table/view shape and break dependent user views
_REPLACE_DDL_RE = re.compile(
    r"^\s*create\s+or\s+replace\b",
    re.IGNORECASE,
)
_TARGET_DUAL_RE = re.compile(
    r'^\s*(?:create\s+(?:or\s+replace\s+)?(?:temp(?:orary)?\s+)?(?:table|view)(?:\s+if\s+not\s+exists)?|'
    r'drop\s+(?:table|view)(?:\s+if\s+exists)?|'
    r'truncate(?:\s+table)?|insert\s+(?:or\s+\w+\s+)?into|update|delete(?:\s+from)?|merge\s+into|alter\s+table)\s+'
    r'("(?:[^"]|"")+"|[^\s(;]+)',
    re.IGNORECASE,
)


class Engine:
    def __init__(self) -> None:
        self.con = duckdb.connect(":memory:")
        self.lock = threading.RLock()
        self.mode = "oracle"
        self.sources: dict[str, SourceInfo] = {}   # key: upper(table name)
        self.last_view_sync_warnings: list[str] = []
        # Messages about values that failed to convert while replaying remembered
        # column types (reload / reconfigure / workspace reopen).
        self.last_override_warnings: list[str] = []
        try:
            self.con.execute("SET preserve_insertion_order = true")
        except duckdb.Error:
            pass
        install_oracle_functions(self.con)

    # ------------------------------------------------------------------ sources
    def unique_name(self, name: str) -> str:
        base = (name or "T").strip() or "T"
        existing = {t.upper() for t in self.table_names()} | {v.upper() for v, _ in self.user_views()} | RESERVED_TABLES
        k, n = 1, base
        while n.upper() in existing:
            k += 1
            n = f"{base}_{k}"
        return n

    def add_source(
        self,
        path: str,
        sheet: str,
        name: str,
        opts: LoadOptions,
        replace: bool = False,
        col_overrides: dict[str, str] | None = None,
        progress: Progress | None = None,
    ) -> SourceInfo:
        p = as_progress(progress)
        p.report(0.0, f"正在读取 {os.path.basename(path)} …")
        ls = load_sheet(path, sheet, opts, progress=p.slice(0.0, 0.78))
        if ls.table.num_columns == 0:
            raise LoadError(f"工作表没有数据：{os.path.basename(path)} {sheet}")
        # Cancelling before the table is created leaves no partial table behind.
        p.check()
        with self.lock:
            clean_name = (name or "T").strip() or "T"
            if replace:
                if clean_name.upper() in RESERVED_TABLES:
                    raise EngineError(f"表名 '{clean_name}' 是系统保留虚拟表，请使用其他表名（如 {clean_name}_2）。")
                name = clean_name
            else:
                name = self.unique_name(clean_name)
            # Load into a private staging table first and apply remembered column types there.
            # Only after everything succeeded (and the last cancellation check passed) is the
            # staging table swapped in under the final name — cancelling at any point before
            # the swap leaves the previous table, its data and its type overrides untouched.
            staging = self.unique_name(f"__esql_stage_{name}")
            p.report(
                0.80,
                f"正在写入 DuckDB 表「{name}」（{ls.table.num_rows:,} 行 × {ls.table.num_columns} 列）…",
            )
            self.con.register("__load_tmp", ls.table)
            try:
                self.con.execute(f"CREATE OR REPLACE TABLE {qi(staging)} AS SELECT * FROM __load_tmp")
            finally:
                self.con.unregister("__load_tmp")
            col_orig_map = {
                col.upper(): orig for col, orig in zip(ls.table.column_names, ls.original_names)
            }
            info = SourceInfo(
                name=name,
                path=os.path.abspath(path),
                sheet=sheet,
                options=opts,
                original_names=ls.original_names,
                col_orig_map=col_orig_map,
                above=ls.header_rows_above,
                file_mtime=os.path.getmtime(path),
                csv_encoding=ls.csv_encoding,
                csv_delimiter=ls.csv_delimiter,
                ignored_trailing_cols=ls.ignored_trailing_cols,
                ignored_stray_rows=ls.ignored_stray_rows,
            )
            applied: dict[str, str] = {}
            override_warns: list[str] = []
            try:
                if col_overrides:
                    applied, override_warns = self._replay_col_overrides(
                        staging,
                        col_overrides,
                        display_name=name,
                        progress=p.slice(0.90, 0.995),
                    )
                # Last cancellation point: so far only the private staging table has changed.
                p.check()
            except BaseException:
                try:
                    self.con.execute(f"DROP TABLE IF EXISTS {qi(staging)}")
                except Exception:  # noqa: BLE001 - best-effort cleanup of the staging table
                    pass
                raise
            # Atomic commit: replace the visible table and its SourceInfo together.
            broken_before = self._snapshot_broken_views()
            self.con.execute(f"DROP TABLE IF EXISTS {qi(name)}")
            self.con.execute(f"ALTER TABLE {qi(staging)} RENAME TO {qi(name)}")
            info.col_overrides = applied
            info.dirty = False
            self.sources[name.upper()] = info
            self.last_view_sync_warnings = self._newly_broken_views(broken_before)
            self.last_override_warnings = override_warns
        p.report(1.0, f"表「{name}」已写入 DuckDB（{ls.table.num_rows:,} 行）")
        return info

    def _replay_col_overrides(
        self,
        table: str,
        col_overrides: dict[str, str],
        display_name: str | None = None,
        progress: Progress | None = None,
    ) -> tuple[dict[str, str], list[str]]:
        """Re-apply remembered manual column types to ``table``.

        Values that no longer convert (e.g. new dirty rows added to the file externally)
        become NULL; those failures are returned so the UI can tell the user instead of
        silently dropping data.  Returns ``(applied_overrides, warnings)``."""
        p = as_progress(progress)
        override_warns: list[str] = []
        applied: dict[str, str] = {}
        todo = [(c, k) for c, k in col_overrides.items() if k in coltypes.TARGETS]
        for i, (col_u, kind) in enumerate(todo):
            sub = p.slice(i / max(1, len(todo)), (i + 1) / max(1, len(todo)))
            sub.report(0.0, f"正在应用字段类型记忆：{col_u}")
            try:
                rep = self.change_column_type(table, col_u, kind, progress=sub)
            except OperationCancelled:
                raise
            except Exception:  # noqa: BLE001 - column may no longer exist in the file
                continue
            applied[rep.column.upper()] = kind
            if rep.failed:
                sample_txt = (
                    "（示例：" + "、".join(repr(x) for x in rep.samples[:3]) + "）" if rep.samples else ""
                )
                override_warns.append(
                    f"{display_name or table}.{rep.column}：{rep.failed:,} 个值无法转换为 {rep.new_type}，已置为 NULL{sample_txt}"
                )
        return applied, override_warns

    def put_arrow_table(self, name: str, tbl: pa.Table, progress: Progress | None = None) -> None:
        """Create or replace an in-memory DuckDB table from a PyArrow Table."""
        p = as_progress(progress)
        if name.strip().upper() in RESERVED_TABLES:
            raise EngineError(f"不能覆盖系统保留表 {name}。")
        p.report(0.0, f"正在将 {tbl.num_rows:,} 行数据注册到 DuckDB…")
        p.check()
        with self.lock:
            broken_before = self._snapshot_broken_views()
            self.con.register("__load_tmp", tbl)
            try:
                p.report(None, f"正在写入 DuckDB 表「{name}」（{tbl.num_rows:,} 行 × {tbl.num_columns} 列）…")
                self.con.execute(f"CREATE OR REPLACE TABLE {qi(name)} AS SELECT * FROM __load_tmp")
            finally:
                self.con.unregister("__load_tmp")
            p.report(0.9, "正在检查依赖视图…")
            # Replacing an imported/reloaded source with a different column layout may break views
            self.last_view_sync_warnings = self._newly_broken_views(broken_before)
        p.report(1.0, f"表「{name}」已写入 DuckDB")

    def reload_source(self, name: str, progress: Progress | None = None) -> SourceInfo:
        src = self.sources[name.upper()]
        return self.add_source(
            src.path,
            src.sheet,
            src.name,
            src.options,
            replace=True,
            col_overrides=dict(src.col_overrides),
            progress=progress,
        )

    # ------------------------------------------------------------------ column types
    def _resolve_column(self, table: str, column: str) -> tuple[str, str, str]:
        """Return (actual_table_name, actual_column_name, duckdb_type) case-insensitively."""
        with self.lock:
            rows = self.con.execute(
                "SELECT table_name, column_name, data_type FROM duckdb_columns() "
                "WHERE schema_name='main' AND NOT internal"
            ).fetchall()
        tu, cu = table.upper(), column.upper()
        tmatch: str | None = None
        cols: list[tuple[str, str]] = []
        for t, c, ty in rows:
            if t.upper() == tu:
                tmatch = t
                cols.append((c, ty))
        if tmatch is None:
            raise EngineError(f"表或视图不存在：{table}")
        for c, ty in cols:
            if c.upper() == cu:
                return tmatch, c, ty
        raise EngineError(f"列名无效：{table}.{column}")

    def _helper_col_name(self, table: str, base: str = "__esql_clean") -> str:
        """Column name for the pre-cleaned helper column that cannot clash with table columns."""
        rows = self.con.execute(
            "SELECT column_name FROM duckdb_columns() "
            "WHERE schema_name='main' AND NOT internal AND upper(table_name)=upper(?)",
            [table],
        ).fetchall()
        used = {r[0].upper() for r in rows}
        name, i = base, 1
        while name.upper() in used:
            i += 1
            name = f"{base}_{i}"
        return name

    def _plan_column_type(self, table: str, column: str, target: str, progress: Progress | None = None):
        """Resolve (actual_table, actual_col, old_type, target, effective_target, new_type, expr, notes,
        from_sql, helper_col)."""
        p = as_progress(progress)
        if target not in coltypes.TARGETS:
            raise EngineError(f"不支持的目标类型：{target}")
        actual_table, actual_col, cur_type = self._resolve_column(table, column)
        if any(v.upper() == actual_table.upper() for v, _ in self.user_views()):
            raise EngineError(
                f"视图「{actual_table}」不支持直接修改字段类型，请对源表或中间表操作（视图会随源表列类型自动更新）。"
            )
        src_is_text = coltypes.is_text_type(cur_type)
        col_sql = qi(actual_col)
        notes: list[str] = []
        scale: int | None = None
        eff_target = target
        if target == "TEXT":
            new_type = "VARCHAR"
        elif target == "INTEGER":
            new_type = "BIGINT"
        elif target == "DOUBLE":
            new_type = "DOUBLE"
        elif target == "DATE":
            new_type = "DATE"
        elif target == "TIMESTAMP":
            new_type = "TIMESTAMP"
        elif target == "BOOLEAN":
            new_type = "BOOLEAN"
        else:  # DECIMAL: choose the smallest scale that holds every value exactly
            p.report(None, f"正在扫描字段「{actual_col}」的小数位数…")
            with self.lock:
                rows = self.con.execute(
                    f"SELECT {coltypes.decimal_scale_sql(col_sql, src_is_text)} FROM {qi(actual_table)}"
                ).fetchall()
            val = rows[0][0] if rows else None
            scale = int(val) if val is not None else 0
            if scale > 18:
                notes.append(f"检测到小数位最多 {scale} 位（精确小数最多保留 18 位），已自动改用浮点 DOUBLE")
                eff_target = "DOUBLE"
                new_type = "DOUBLE"
            else:
                new_type = f"DECIMAL(38,{scale})"
        # For text -> numeric, clean each value once in a subquery instead of repeating the
        # cleaning expression in every CASE/regex branch (about 10x faster on 100k rows).
        use_clean = src_is_text and target in coltypes.NUMERIC_TARGETS
        helper = ""
        from_sql = qi(actual_table)
        if use_clean:
            helper = self._helper_col_name(actual_table)
            clean_ref = f"__esql_src.{qi(helper)}"
            from_sql = (
                f"(SELECT *, {coltypes.clean_text_sql(col_sql)} AS {qi(helper)} "
                f"FROM {qi(actual_table)}) AS __esql_src"
            )
            expr = coltypes.convert_sql(clean_ref, src_is_text, eff_target, scale, clean_expr=clean_ref)
        else:
            expr = coltypes.convert_sql(col_sql, src_is_text, eff_target, scale)
        return actual_table, actual_col, cur_type, target, eff_target, new_type, expr, notes, from_sql, helper

    def _numeric_source_notes(self, qt: str, col_sql: str, cur_type: str, target: str) -> list[str]:
        """Extra warnings when converting a non-text numeric column (rounding / truthiness)."""
        if target not in ("INTEGER", "BOOLEAN"):
            return []
        if coltypes.kind_of_duck_type(cur_type) not in ("INTEGER", "DECIMAL", "DOUBLE"):
            return []
        notes: list[str] = []
        if target == "INTEGER":
            rows = self.con.execute(
                f"SELECT count(*) FILTER (WHERE {col_sql} IS NOT NULL AND {col_sql} <> floor({col_sql}))::BIGINT, "
                f"min(CAST({col_sql} AS VARCHAR)) FILTER (WHERE {col_sql} IS NOT NULL AND {col_sql} <> floor({col_sql})), "
                f"min(CAST(round({col_sql}) AS VARCHAR)) FILTER (WHERE {col_sql} IS NOT NULL AND {col_sql} <> floor({col_sql})) "
                f"FROM {qt}"
            ).fetchall()
            cnt, sample, rounded = rows[0] if rows else (0, None, None)
            if cnt:
                if isinstance(sample, str) and "." in sample:
                    sample = sample.rstrip("0").rstrip(".")
                ex = f"（如 {sample} → {rounded}）" if sample is not None else ""
                notes.append(f"检测到 {int(cnt):,} 个非整数值，转换为整数时将四舍五入取整{ex}")
        elif target == "BOOLEAN":
            rows = self.con.execute(
                f"SELECT count(*) FILTER (WHERE {col_sql} IS NOT NULL AND {col_sql} <> 0 AND {col_sql} <> 1)::BIGINT, "
                f"min(CAST({col_sql} AS VARCHAR)) FILTER (WHERE {col_sql} IS NOT NULL AND {col_sql} <> 0 AND {col_sql} <> 1) "
                f"FROM {qt}"
            ).fetchall()
            cnt, sample = rows[0] if rows else (0, None)
            if cnt:
                if isinstance(sample, str) and "." in sample:
                    sample = sample.rstrip("0").rstrip(".")
                ex = f"（如 {sample} → TRUE）" if sample is not None else ""
                notes.append(f"检测到 {int(cnt):,} 个非 0/1 数值，转换为布尔时将按“非零为真”处理{ex}")
        return notes

    def _analyze_plan(self, plan) -> ColumnTypeReport:
        actual_table, actual_col, cur_type, target, _eff, new_type, expr, notes, from_sql, helper = plan
        src_is_text = coltypes.is_text_type(cur_type)
        qt, col_sql = qi(actual_table), qi(actual_col)
        if src_is_text:
            raw_ok = f"nullif(trim(CAST({col_sql} AS VARCHAR)), '') IS NOT NULL"
            raw_val = f"trim(CAST({col_sql} AS VARCHAR))"
        else:
            raw_ok = f"{col_sql} IS NOT NULL"
            raw_val = f"CAST({col_sql} AS VARCHAR)"
        with self.lock:
            rows = self.con.execute(
                f"SELECT count(*)::BIGINT, count(*) FILTER (WHERE {raw_ok})::BIGINT, "
                f"count(*) FILTER (WHERE {raw_ok} AND ({expr}) IS NULL)::BIGINT FROM {from_sql}"
            ).fetchall()
            total, non_null, failed = rows[0] if rows else (0, 0, 0)
            samples: list[str] = []
            if failed:
                rows = self.con.execute(
                    f"SELECT DISTINCT {raw_val} FROM {from_sql} WHERE {raw_ok} AND ({expr}) IS NULL LIMIT 5"
                ).fetchall()
                samples = [str(r[0]) for r in rows]
            leading_zero = 0
            leading_zero_sample = ""
            if src_is_text and target in coltypes.NUMERIC_TARGETS:
                c = f"__esql_src.{qi(helper)}" if helper else coltypes.clean_text_sql(col_sql)
                lz = self.con.execute(
                    f"SELECT count(*)::BIGINT, min({c}) FROM {from_sql} "
                    f"WHERE {c} IS NOT NULL AND regexp_matches({c}, '^[+-]?0[0-9]')"
                ).fetchall()[0]
                leading_zero = int(lz[0] or 0)
                leading_zero_sample = str(lz[1]) if lz[1] else ""
            if not src_is_text:
                notes = list(notes) + self._numeric_source_notes(qt, col_sql, cur_type, target)
        return ColumnTypeReport(
            table=actual_table,
            column=actual_col,
            old_type=cur_type,
            new_type=new_type,
            target=target,
            total=int(total),
            non_null=int(non_null),
            converted=int(non_null) - int(failed),
            failed=int(failed),
            samples=samples,
            leading_zero=leading_zero,
            leading_zero_sample=leading_zero_sample,
            notes=notes,
        )

    def analyze_column_type(
        self, table: str, column: str, target: str, progress: Progress | None = None
    ) -> ColumnTypeReport:
        """Dry-run a column type change: report the target type and how many values fail to convert."""
        p = as_progress(progress)
        p.report(0.05, f"正在分析字段「{column}」转换为 {coltypes.TARGETS.get(target, target)} …")
        p.check()
        with self.lock:
            plan = self._plan_column_type(table, column, target, progress=p.slice(0.05, 0.5))
            p.report(0.55, f"正在试算字段「{column}」的转换结果…")
            rep = self._analyze_plan(plan)
        p.report(1.0, f"字段「{column}」分析完成")
        return rep

    def change_column_type(
        self, table: str, column: str, target: str, progress: Progress | None = None
    ) -> ColumnTypeReport:
        """Convert a column to `target` (text/integer/decimal/double/date/timestamp/boolean).

        Unconvertible values become NULL (reported in the returned ColumnTypeReport).  For
        imported sources the chosen type is remembered in SourceInfo.col_overrides so it
        survives reload / workspace reopen, and the table is marked as modified."""
        p = as_progress(progress)
        p.report(0.02, f"正在分析字段「{column}」转换为 {coltypes.TARGETS.get(target, target)} …")
        p.check()
        with self.lock:
            self.last_view_sync_warnings = []
            plan = self._plan_column_type(table, column, target, progress=p.slice(0.02, 0.4))
            p.report(0.45, f"正在试算字段「{column}」的转换结果…")
            report = self._analyze_plan(plan)
            actual_table, actual_col, cur_type, _target, _eff, new_type, expr, _notes, from_sql, helper = plan
            if coltypes.same_type(cur_type, new_type):
                p.report(1.0, f"字段「{column}」已是 {new_type}，无需转换")
                return report
            # Last safe cancellation point: once the table rewrite starts it runs to completion
            # so the table and its recorded type override never get out of sync.
            p.check()
            p.report(None, f"正在转换字段「{column}」：{cur_type} → {new_type}（{report.total:,} 行）…")
            broken_before = self._snapshot_broken_views()
            exclude = f"* EXCLUDE ({qi(helper)}) REPLACE" if helper else "* REPLACE"
            try:
                self.con.execute(
                    f"CREATE OR REPLACE TABLE {qi(actual_table)} AS "
                    f"SELECT {exclude} (({expr}) AS {qi(actual_col)}) FROM {from_sql}"
                )
            except duckdb.Error as exc:
                raise EngineError(_friendly_error(str(exc))) from exc
            p.report(0.92, "正在检查依赖视图…")
            self.last_view_sync_warnings = self._newly_broken_views(broken_before)
            src = self.sources.get(actual_table.upper())
            if src is not None:
                src.col_overrides[actual_col.upper()] = target
                src.dirty = True
        p.report(1.0, f"字段「{column}」已转换为 {new_type}")
        return report

    def _broken_views(self) -> list[str]:
        """Return names of user views that currently fail to bind or to execute.

        A cheap ``DESCRIBE`` catches missing tables/columns; but some breakages only
        surface at execution time (e.g. a view ``WHERE a = 'x'`` after ``a`` became
        INTEGER).  Those are detected with a one-row probe scan ``LIMIT 1``.
        """
        bad: list[str] = []
        with self.lock:
            for vname, _ in self.user_views():
                try:
                    self.con.execute(f"DESCRIBE SELECT * FROM {qi(vname)}").fetchall()
                except Exception:  # noqa: BLE001
                    bad.append(vname)
                    continue
                try:
                    self.con.execute(f"SELECT * FROM {qi(vname)} LIMIT 1").fetchall()
                except Exception:  # noqa: BLE001
                    bad.append(vname)
        return bad

    def _snapshot_broken_views(self) -> set[str] | None:
        """Snapshot currently broken user views (None when there are no user views to check)."""
        if not self.user_views():
            return None
        return set(self._broken_views())

    def _newly_broken_views(self, broken_before: set[str] | None) -> list[str]:
        """Views that became broken since the snapshot (preserves user_views() ordering)."""
        if broken_before is None:
            return []
        return [v for v in self._broken_views() if v not in broken_before]

    def remove_table(self, name: str) -> None:
        if name.strip().upper() in RESERVED_TABLES:
            raise EngineError("不能移除系统保留虚拟表 DUAL。")
        with self.lock:
            broken_before = self._snapshot_broken_views()
            self.con.execute(f"DROP TABLE IF EXISTS {qi(name)}")
            self.sources.pop(name.upper(), None)
            self.last_view_sync_warnings = self._newly_broken_views(broken_before)

    def _rewrite_views_for_renamed_table(self, old_name: str, new_name: str) -> list[str]:
        """Automatically update user views referencing `old_name` (including `main.<old_name>` and
        lexically unshadowed CTE bodies). Returns names of views that failed to rebuild."""
        import sqlglot
        from sqlglot import exp

        self.last_view_sync_warnings = []
        old_u = old_name.strip().upper()
        new_clean = new_name.strip()
        if not old_u or not new_clean or old_u == new_clean.upper():
            return []
        views = self.user_views()
        if not views:
            return []
        need_quote = (not bool(_SIMPLE_IDENT_RE.match(new_clean))) or (new_clean.upper() in SQL_RESERVED_WORDS)
        new_ident = exp.Identifier(this=new_clean, quoted=need_quote)

        def _is_shadowed_by_cte(node: exp.Expression) -> bool:
            child = node
            parent = child.parent
            while parent is not None:
                if isinstance(parent, exp.With) and isinstance(child, exp.CTE):
                    recursive = bool(parent.args.get("recursive"))
                    for cte_item in parent.expressions:
                        if cte_item is child:
                            if recursive and cte_item.alias and cte_item.alias.upper() == old_u:
                                return True
                            break
                        if cte_item.alias and cte_item.alias.upper() == old_u:
                            return True
                else:
                    with_clause = parent.args.get("with_")
                    if isinstance(with_clause, exp.With) and child is not with_clause:
                        for cte_item in with_clause.expressions:
                            if cte_item.alias and cte_item.alias.upper() == old_u:
                                return True
                child = parent
                parent = child.parent
            return False

        def _is_main_or_unqualified_db(db_name: str, cat_name: str = "") -> bool:
            if cat_name and cat_name.lower() != "memory":
                return False
            return (not db_name) or (db_name.lower() == "main")

        failed: list[str] = []
        for vname, vsql in views:
            try:
                ast = sqlglot.parse_one(vsql, read="duckdb")
            except Exception:  # noqa: BLE001
                if re.search(rf"\b{re.escape(old_name.strip())}\b", vsql, re.IGNORECASE):
                    failed.append(vname)
                continue
            changed = False
            unaliased_scopes: set[int] = set()
            for tbl in list(ast.find_all(exp.Table)):
                if tbl.name.upper() != old_u:
                    continue
                if not _is_main_or_unqualified_db(tbl.db, tbl.catalog):
                    continue
                # Schema-qualified `main.B` always refers to base schema, never a CTE
                if not tbl.db and _is_shadowed_by_cte(tbl):
                    continue
                if not tbl.alias:
                    anc = tbl.parent
                    while anc is not None and not isinstance(anc, exp.Select):
                        anc = anc.parent
                    if anc is not None:
                        unaliased_scopes.add(id(anc))
                tbl.set("this", new_ident.copy())
                changed = True

            if unaliased_scopes:
                for col in list(ast.find_all(exp.Column)):
                    if not (col.table and col.table.upper() == old_u):
                        continue
                    col_db = col.db
                    if col_db and col_db.lower() != "main":
                        continue
                    if not col_db and _is_shadowed_by_cte(col):
                        continue
                    # Rewrite if enclosed in (or correlated under) an unaliased rewritten Select scope
                    anc = col.parent
                    in_rewritten_scope = False
                    shadowed_by_local_alias = False
                    while anc is not None:
                        if isinstance(anc, exp.Select):
                            if id(anc) in unaliased_scopes:
                                in_rewritten_scope = True
                                break
                            # Check if this inner Select defines another source aliased as `old_u`
                            from_ = anc.args.get("from_")
                            local_srcs = ([from_.this] if from_ else []) + [
                                j.this for j in (anc.args.get("joins") or [])
                            ]
                            if any(s is not None and s.alias and s.alias.upper() == old_u for s in local_srcs):
                                shadowed_by_local_alias = True
                                break
                        anc = anc.parent
                    if in_rewritten_scope and not shadowed_by_local_alias:
                        col.set("table", new_ident.copy())

            if changed and isinstance(ast, exp.Create):
                ast.set("replace", True)
                try:
                    self.con.execute(ast.sql("duckdb"))
                except Exception:  # noqa: BLE001
                    failed.append(vname)
        self.last_view_sync_warnings = failed
        return failed

    def rename_table(self, old: str, new: str) -> None:
        new_clean = new.strip()
        if not new_clean:
            raise EngineError("新表名不能为空。")
        if old.strip().upper() in RESERVED_TABLES or new_clean.upper() in RESERVED_TABLES:
            raise EngineError("表名 'DUAL' 是系统保留虚拟表，不能用于重命名。")
        with self.lock:
            self.con.execute(f"ALTER TABLE {qi(old)} RENAME TO {qi(new_clean)}")
            src = self.sources.pop(old.upper(), None)
            if src:
                src.name = new_clean
                self.sources[new_clean.upper()] = src
            self._rewrite_views_for_renamed_table(old, new_clean)

    def table_names(self) -> list[str]:
        with self.lock:
            rows = self.con.execute(
                "SELECT table_name FROM duckdb_tables() WHERE schema_name='main' AND NOT temporary "
                "AND lower(table_name) <> 'dual' ORDER BY table_name"
            ).fetchall()
        return [r[0] for r in rows]

    def tables(self) -> list[TableInfo]:
        with self.lock:
            trows = self.con.execute(
                "SELECT table_name, estimated_size FROM duckdb_tables() WHERE schema_name='main' "
                "AND NOT temporary AND lower(table_name) <> 'dual'"
            ).fetchall()
            crows = self.con.execute(
                "SELECT table_name, column_name, data_type FROM duckdb_columns() WHERE schema_name='main' "
                "AND NOT internal ORDER BY table_name, column_index"
            ).fetchall()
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

    def user_views(self) -> list[tuple[str, str]]:
        """Return [(view_name, create_view_sql), ...] for user-created views."""
        with self.lock:
            rows = self.con.execute(
                "SELECT view_name, sql FROM duckdb_views() "
                "WHERE schema_name='main' AND NOT internal AND NOT temporary "
                "AND lower(view_name) <> 'dual' ORDER BY view_name"
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def views(self) -> list[TableInfo]:
        """Return TableInfo entries (kind='view') for user-created views."""
        with self.lock:
            vrows = self.con.execute(
                "SELECT view_name FROM duckdb_views() "
                "WHERE schema_name='main' AND NOT internal AND NOT temporary "
                "AND lower(view_name) <> 'dual' ORDER BY view_name"
            ).fetchall()
            if not vrows:
                return []
            crows = self.con.execute(
                "SELECT table_name, column_name, data_type FROM duckdb_columns() "
                "WHERE schema_name='main' AND NOT internal ORDER BY table_name, column_index"
            ).fetchall()
        cols: dict[str, list[tuple[str, str]]] = {}
        for t, c, ty in crows:
            cols.setdefault(t, []).append((c, ty))
        return [TableInfo(v, "view", 0, cols.get(v, []), None) for (v,) in vrows]

    def remove_view(self, name: str) -> None:
        if name.strip().upper() in RESERVED_TABLES:
            raise EngineError("不能移除系统保留虚拟表 DUAL。")
        with self.lock:
            broken_before = self._snapshot_broken_views()
            self.con.execute(f"DROP VIEW IF EXISTS {qi(name)}")
            self.last_view_sync_warnings = self._newly_broken_views(broken_before)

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

    def execute_script(self, script: str) -> list[ExecResult]:
        """Split and execute a multi-statement SQL script sequentially."""
        return [self.execute(stmt) for _, _, stmt in split_statements(script)]

    def execute(self, sql: str, max_rows: int | None = None) -> ExecResult:
        """Execute ONE statement (Oracle dialect unless mode == 'duckdb')."""
        parts = split_statements(sql)
        if not parts:
            return ExecResult(sql, "", "ok", message="空语句")
        if len(parts) > 1:
            raise EngineError("execute() 每次仅执行单条 SQL 语句；多条语句请先调用 split_statements() 或使用 execute_script()。")
        single_sql = parts[0][2]

        try:
            duck_sql = self.translate(single_sql)
        except TranspileError as e:
            raise EngineError(str(e), getattr(e, "line", None), getattr(e, "col", None)) from e

        # Protect reserved DUAL table against user DDL/DML (AST based: handles quoting & schema qualifiers)
        ast = _parse_duck_ast(duck_sql)
        if ast is not None:
            if any(name.strip().upper() in RESERVED_TABLES for name in _ast_target_tables(ast)):
                raise EngineError("不能修改、删除或覆盖内置系统表 DUAL。")
            ren_target = _ast_rename_target(ast)
            if ren_target and ren_target[1].strip().upper() in RESERVED_TABLES:
                raise EngineError("不能将表重命名为系统保留名 DUAL。")
        else:
            m_dual = _TARGET_DUAL_RE.match(duck_sql)
            if m_dual and _unquote_ident(m_dual.group(1)).upper() in RESERVED_TABLES:
                raise EngineError("不能修改、删除或覆盖内置系统表 DUAL。")
            m_ren_dual = _RENAME_TBL_RE.match(duck_sql)
            if m_ren_dual and _unquote_ident(m_ren_dual.group(2)).upper() in RESERVED_TABLES:
                raise EngineError("不能将表重命名为系统保留名 DUAL。")

        t0 = time.perf_counter()
        with self.lock:
            try:
                stmts = self.con.extract_statements(duck_sql)
                if not stmts:
                    return ExecResult(sql, duck_sql, "ok", message="空语句")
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
                    return ExecResult(
                        sql,
                        duck_sql,
                        "rows",
                        table=tbl,
                        count=tbl.num_rows,
                        elapsed=time.perf_counter() - t0,
                    )
                is_replace_ddl = kind == "CREATE" and bool(_REPLACE_DDL_RE.match(duck_sql))
                is_rename = _ast_rename_target(ast) is not None or bool(_RENAME_TBL_RE.match(duck_sql))
                check_drop_views = (
                    (kind in ("DROP", "ALTER") or is_replace_ddl)
                    and not is_rename
                    and bool(self.user_views())
                )
                broken_before = set(self._broken_views()) if check_drop_views else None
                res = self.con.execute(last_st)
                count = None
                if res is not None and res.description and res.description[0][0] == "Count":
                    rows = res.fetchall()
                    count = int(rows[0][0]) if rows else 0
                elif res is not None and res.description:
                    res.fetchall()
                self.last_view_sync_warnings = []
                self._sync_catalog_and_dirty(kind, duck_sql, ast)
                if broken_before is not None and not self.last_view_sync_warnings:
                    self.last_view_sync_warnings = [
                        v for v in self._broken_views() if v not in broken_before
                    ]
                msg = _kind_message(kind, count)
                if self.last_view_sync_warnings:
                    if kind == "DROP":
                        reason = "因引用对象已删除而失效"
                    elif is_replace_ddl:
                        reason = "因引用对象被替换而失效"
                    else:
                        reason = "未能自动更新"
                    msg += (
                        f"（提示：有 {len(self.last_view_sync_warnings)} 个依赖视图{reason}："
                        + "、".join(self.last_view_sync_warnings)
                        + "）"
                    )
                return ExecResult(
                    sql,
                    duck_sql,
                    "count" if count is not None else "ok",
                    count=count,
                    elapsed=time.perf_counter() - t0,
                    message=msg,
                    catalog_changed=kind not in ("INSERT", "UPDATE", "DELETE", "MERGE_INTO"),
                )
            except duckdb.InterruptException as e:
                raise EngineError("查询已取消") from e
            except duckdb.Error as e:
                raise EngineError(_friendly_error(str(e))) from e

    def interrupt(self) -> None:
        try:
            self.con.interrupt()
        except Exception:  # noqa: BLE001
            pass

    def _sync_catalog_and_dirty(self, kind: str, duck_sql: str, ast=None) -> None:
        if ast is not None:
            self._sync_from_ast(kind, ast)
            return

        # Fallback for statements sqlglot cannot parse: legacy regex path
        # 1. ALTER TABLE <old> RENAME TO <new>: migrate source binding and dependent views (M6, 4.5)
        m_ren = _RENAME_TBL_RE.match(duck_sql)
        if m_ren:
            old_name = _unquote_ident(m_ren.group(1))
            new_name = _unquote_ident(m_ren.group(2))
            src = self.sources.pop(old_name.upper(), None)
            if src:
                src.name = new_name
                self.sources[new_name.upper()] = src
            self._rewrite_views_for_renamed_table(old_name, new_name)
            return

        # 2. DROP TABLE <name>: immediately clean up self.sources (L6)
        if kind == "DROP":
            m_drop = _DROP_TBL_RE.match(duck_sql)
            if m_drop:
                self.sources.pop(_unquote_ident(m_drop.group(1)).upper(), None)
            return

        # 3. TRUNCATE [TABLE] <name>: DuckDB reports kind == "DELETE", so check before DML regex (R2)
        m_trunc = _TRUNCATE_TBL_RE.match(duck_sql)
        if m_trunc:
            src = self.sources.get(_unquote_ident(m_trunc.group(1)).upper())
            if src:
                src.dirty = True
            return

        # 4. CREATE [OR REPLACE] TABLE <existing_source>: replacing an imported source marks it dirty (R5)
        if kind == "CREATE":
            m_cr = _CREATE_TBL_RE.match(duck_sql)
            if m_cr:
                src = self.sources.get(_unquote_ident(m_cr.group(1)).upper())
                if src:
                    src.dirty = True
            return

        # 5. DML / ALTER COLUMN: mark target source table dirty
        if kind not in ("INSERT", "UPDATE", "DELETE", "MERGE_INTO", "ALTER"):
            return

        m = re.search(
            r'^\s*(?:insert\s+(?:or\s+\w+\s+)?into|update|delete(?:\s+from)?|merge\s+into|alter\s+table)\s+'
            r'("(?:[^"]|"")+"|[^\s(;]+)',
            duck_sql,
            re.I,
        )
        if m:
            name = _unquote_ident(m.group(1))
            src = self.sources.get(name.upper())
            if src:
                src.dirty = True

    def _sync_from_ast(self, kind: str, ast) -> None:
        """Catalog/dirty bookkeeping from the sqlglot AST (quote- and schema-qualifier safe)."""
        ren = _ast_rename_target(ast)
        if ren:
            old_name, new_name = ren
            src = self.sources.pop(old_name.upper(), None)
            if src:
                src.name = new_name
                self.sources[new_name.upper()] = src
            self._rewrite_views_for_renamed_table(old_name, new_name)
            return

        targets = _ast_target_tables(ast)
        if not targets:
            return

        if kind == "DROP":
            # DROP VIEW removes a view, not a source binding
            if str(ast.args.get("kind") or "").upper() == "TABLE":
                for name in targets:
                    self.sources.pop(name.upper(), None)
            return

        if kind == "CREATE":
            for name in targets:
                src = self.sources.get(name.upper())
                if src:
                    src.dirty = True
            return

        if kind in ("INSERT", "UPDATE", "DELETE", "MERGE_INTO", "ALTER"):
            for name in targets:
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
    def write_back(
        self,
        name: str,
        escape_csv_formulas: bool = False,
        allow_fast_fallback: bool = True,
        progress: Progress | None = None,
    ) -> str:
        """Write the current table content back into its source file. Returns the backup path."""
        p = as_progress(progress)
        src = self.sources.get(name.upper())
        if not src:
            raise EngineError(f"{name} 不是从文件导入的表，无法写回，请使用“另存为”。")
        ext = os.path.splitext(src.path)[1].lower()
        if ext not in (".xlsx", ".xlsm") and ext not in CSV_EXT:
            raise EngineError(f"{ext} 格式不支持直接写回，请使用“另存为”保存为 .xlsx。")
        p.report(0.02, f"正在从 DuckDB 读取表「{src.name}」…")
        p.check()
        tbl = self.query_arrow(f"SELECT * FROM {qi(src.name)}")
        orig_mtime = os.path.getmtime(src.path)
        p.report(0.08, f"正在备份原文件（{tbl.num_rows:,} 行待写回）…")
        p.check()
        backup = backup_file(src.path)
        p.check()
        from .exporter import write_back_excel, write_csv
        from .loader import normalize_identifier
        orig_map: dict[str, str] = dict(src.col_orig_map)
        for o in src.original_names:
            if o:
                orig_map.setdefault(normalize_identifier(o, "").upper(), o)
                orig_map.setdefault(o.upper(), o)
        headers = [orig_map[col.upper()] if col.upper() in orig_map else col for col in tbl.column_names]
        total_rows = max(1, tbl.num_rows)

        def _cb(done: int, total: int) -> None:
            frac = 0.12 + 0.86 * min(1.0, done / max(1, total))
            p.report(frac, f"正在写回原文件：{done:,}/{total_rows:,} 行…")
            p.check()

        try:
            if ext in CSV_EXT:
                write_csv(
                    tbl,
                    src.path,
                    headers=headers,
                    encoding=src.csv_encoding,
                    delimiter=src.csv_delimiter,
                    above=src.above,
                    escape_formulas=escape_csv_formulas,
                    progress=_cb,
                )
            else:
                write_back_excel(
                    src.path,
                    src.sheet,
                    tbl,
                    headers,
                    src.above,
                    progress=_cb,
                    allow_fast_fallback=allow_fast_fallback,
                )
        except Exception:
            if os.path.exists(src.path) and os.path.getmtime(src.path) == orig_mtime and os.path.exists(backup):
                try:
                    os.remove(backup)
                except OSError:
                    pass
            raise
        p.report(1.0, f"已写回 {tbl.num_rows:,} 行到原文件")
        src.file_mtime = os.path.getmtime(src.path)
        src.original_names = headers
        src.col_orig_map = {col.upper(): h for col, h in zip(tbl.column_names, headers)}
        src.dirty = False
        return backup


def backup_file(path: str) -> str:
    """Create a collision-free timestamped backup under ExcelSQL_备份/ (never overwrites existing backups)."""
    d = os.path.join(os.path.dirname(path), "ExcelSQL_备份")
    os.makedirs(d, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(path))
    now = _dt.datetime.now()
    ts = f"{now.strftime('%Y%m%d_%H%M%S')}_{now.microsecond // 1000:03d}"
    dst = os.path.join(d, f"{stem}_{ts}{ext}")
    seq = 1
    while os.path.exists(dst):
        seq += 1
        dst = os.path.join(d, f"{stem}_{ts}_{seq}{ext}")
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

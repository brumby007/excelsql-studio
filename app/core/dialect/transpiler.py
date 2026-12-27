"""Oracle-to-DuckDB SQL transpiler and SQL*Plus-aware statement splitter."""
from __future__ import annotations

import re
from typing import Iterable

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from .oracle_funcs import (
    QUARTER_PLACEHOLDER,
    oracle_date_fmt_to_strftime,
    oracle_trunc_unit,
    parse_oracle_num_fmt,
    parse_oracle_to_number_mask,
)


class TranspileError(Exception):
    """Raised when an Oracle SQL statement cannot be parsed or translated."""

    def __init__(self, message: str, line: int | None = None, col: int | None = None):
        super().__init__(message)
        self.line = line
        self.col = col


# ---------------------------------------------------------------------------
# 1. Statement splitter (handles '...', "...", q'[...]', --, /* */, ; and /)
# ---------------------------------------------------------------------------
_Q_PAIRS = {"[": "]", "(": ")", "{": "}", "<": ">"}


def _advance_q_quote(text: str, pos: int) -> tuple[int, str]:
    """Given `pos` at 'q' or 'Q' (or 'nq'/'NQ') before `'X...X'`, return (new_pos, inner_str)."""
    n = len(text)
    i = pos
    if text[i] in ("n", "N"):
        i += 1
    # text[i] in ('q', 'Q'), text[i+1] == "'"
    if i + 2 >= n:
        return pos + 1, ""
    open_ch = text[i + 2]
    close_ch = _Q_PAIRS.get(open_ch, open_ch)
    end_marker = close_ch + "'"
    end_idx = text.find(end_marker, i + 3)
    if end_idx == -1:
        return n, text[i + 3:]
    return end_idx + 2, text[i + 3:end_idx]


def _is_q_quote_start(text: str, i: int) -> bool:
    n = len(text)
    prev_ok = (i == 0) or (not (text[i - 1].isalnum() or text[i - 1] == "_"))
    if not prev_ok:
        return False
    if text[i] in ("q", "Q") and i + 2 < n and text[i + 1] == "'":
        return True
    if text[i] in ("n", "N") and i + 3 < n and text[i + 1] in ("q", "Q") and text[i + 2] == "'":
        return True
    return False


def _preprocess_q_quotes(sql: str) -> str:
    """Rewrite Oracle alternative quotes q'[...]' into standard escaped '...' literals."""
    if "q'" not in sql and "Q'" not in sql:
        return sql
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            end = n if nl == -1 else nl + 1
            out.append(sql[i:end])
            i = end
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end_c = sql.find("*/", i + 2)
            end = n if end_c == -1 else end_c + 2
            out.append(sql[i:end])
            i = end
        elif _is_q_quote_start(sql, i):
            new_i, inner = _advance_q_quote(sql, i)
            out.append("'" + inner.replace("'", "''") + "'")
            i = new_i
        elif ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
        elif ch == '"':
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _has_tokens(segment: str) -> bool:
    """Return True if `segment` contains SQL tokens beyond whitespace and comments."""
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch.isspace():
            i += 1
        elif ch == "-" and i + 1 < n and segment[i + 1] == "-":
            nl = segment.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
        elif ch == "/" and i + 1 < n and segment[i + 1] == "*":
            end_c = segment.find("*/", i + 2)
            i = n if end_c == -1 else end_c + 2
        else:
            return True
    return False


def split_statements(script: str) -> list[tuple[int, int, str]]:
    """Split a SQL script into (start_offset, end_offset, stmt_text) tuples.

    Separators:
    * `;` outside strings, quoted identifiers and comments
    * A standalone `/` on its own line (SQL*Plus style)
    """
    results: list[tuple[int, int, str]] = []
    n = len(script)
    stmt_start = 0
    i = 0

    def emit(raw_start: int, raw_end: int) -> None:
        s, e = raw_start, raw_end
        while s < e and script[s].isspace():
            s += 1
        while e > s and script[e - 1].isspace():
            e -= 1
        if s < e and _has_tokens(script[s:e]):
            results.append((s, e, script[s:e]))

    while i < n:
        ch = script[i]
        # Line comment
        if ch == "-" and i + 1 < n and script[i + 1] == "-":
            nl = script.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        # Block comment
        if ch == "/" and i + 1 < n and script[i + 1] == "*":
            end_c = script.find("*/", i + 2)
            i = n if end_c == -1 else end_c + 2
            continue
        # Standalone '/' on its own line (SQL*Plus terminator)
        if ch == "/":
            line_start = script.rfind("\n", 0, i) + 1
            nl = script.find("\n", i + 1)
            line_end = n if nl == -1 else nl
            if script[line_start:i].strip() == "" and script[i + 1:line_end].strip() == "" and _has_tokens(script[stmt_start:line_start]):
                emit(stmt_start, line_start)
                stmt_start = line_end + (1 if nl != -1 else 0)
                i = stmt_start
                continue
        # Oracle q'[...]' literal
        if _is_q_quote_start(script, i):
            i, _ = _advance_q_quote(script, i)
            continue
        # Single-quoted literal
        if ch == "'":
            j = i + 1
            while j < n:
                if script[j] == "'":
                    if j + 1 < n and script[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            i = j
            continue
        # Double-quoted identifier
        if ch == '"':
            j = i + 1
            while j < n:
                if script[j] == '"':
                    if j + 1 < n and script[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            i = j
            continue
        # Semicolon terminator
        if ch == ";":
            emit(stmt_start, i)
            stmt_start = i + 1
        i += 1

    if stmt_start < n:
        emit(stmt_start, n)
    return results


# ---------------------------------------------------------------------------
# 2. AST helpers for type heuristics, (+) joins, ROWNUM, CONNECT BY, functions
# ---------------------------------------------------------------------------
_DATE_TYPE_PREFIXES = ("DATE", "TIMESTAMP")


def _flatten_and(node: exp.Expression) -> list[exp.Expression]:
    out: list[exp.Expression] = []

    def walk(e: exp.Expression) -> None:
        while isinstance(e, exp.Paren):
            e = e.this
        if isinstance(e, exp.And):
            walk(e.this)
            walk(e.expression)
        else:
            out.append(e)

    walk(node)
    return out


def _combine_and(exprs: Iterable[exp.Expression]) -> exp.Expression | None:
    items = list(exprs)
    if not items:
        return None
    acc = items[0]
    for item in items[1:]:
        acc = exp.and_(acc, item, copy=False)
    return acc


def _table_alias_or_name(tbl_expr: exp.Expression) -> str:
    if tbl_expr.alias:
        return tbl_expr.alias.upper()
    if isinstance(tbl_expr, exp.Table):
        return tbl_expr.name.upper()
    return ""


def _rewrite_plus_outer_joins(select: exp.Select) -> None:
    """Rewrite Oracle `(+)` outer join marks in `WHERE` into ANSI `LEFT/RIGHT JOIN ... ON`."""
    where = select.args.get("where")
    from_ = select.args.get("from_")
    if not where or not from_:
        return
    if not any(c.args.get("join_mark") for c in where.find_all(exp.Column)):
        return

    joins: list[exp.Join] = list(select.args.get("joins") or [])
    # Map alias/table_name -> index (0 = from_.this, 1..k = comma joins)
    sources: list[exp.Expression] = [from_.this]
    comma_join_indices: set[int] = set()
    for idx, j in enumerate(joins, start=1):
        sources.append(j.this)
        if not j.args.get("on") and not j.args.get("side") and not j.args.get("kind"):
            comma_join_indices.add(idx)

    alias_to_idx: dict[str, int] = {}
    for idx, src in enumerate(sources):
        key = _table_alias_or_name(src)
        if key:
            alias_to_idx[key] = idx

    conjuncts = _flatten_and(where.this)
    remaining_where: list[exp.Expression] = []
    on_by_target: dict[int, list[exp.Expression]] = {}
    deps: dict[int, set[int]] = {i: set() for i in range(len(sources))}

    for cond in conjuncts:
        marked_cols = [c for c in cond.find_all(exp.Column) if c.args.get("join_mark")]
        if not marked_cols:
            remaining_where.append(cond)
            continue
        marked_tables = {c.table.upper() for c in marked_cols if c.table}
        for c in marked_cols:
            c.set("join_mark", False)
        unmarked_tables = {
            c.table.upper()
            for c in cond.find_all(exp.Column)
            if c.table and c.table.upper() not in marked_tables
        }
        if len(marked_tables) == 1:
            mt_name = next(iter(marked_tables))
            t_idx = alias_to_idx.get(mt_name)
            if t_idx is not None:
                on_by_target.setdefault(t_idx, []).append(cond)
                for ut in unmarked_tables:
                    u_idx = alias_to_idx.get(ut)
                    if u_idx is not None and u_idx != t_idx:
                        deps[t_idx].add(u_idx)
                continue
        remaining_where.append(cond)

    if not on_by_target:
        return

    # Special case: 2 tables FROM a, b WHERE a.id(+) = b.id -> FROM a RIGHT JOIN b ON ...
    if 0 in on_by_target and len(sources) == 2 and 1 in comma_join_indices and 1 not in on_by_target:
        j = joins[0]
        j.set("side", "RIGHT")
        j.set("on", _combine_and(on_by_target[0]))
    else:
        # If table 0 was marked in a multi-table query, move an unmarked comma table to slot 0
        order = list(range(len(sources)))
        if 0 in on_by_target:
            unmarked_candidates = [i for i in order if i not in on_by_target and (i == 0 or i in comma_join_indices)]
            if unmarked_candidates:
                first = unmarked_candidates[0]
                order.remove(first)
                order.insert(0, first)
                comma_join_indices.add(0)
                comma_join_indices.discard(first)

        # Topological sort of comma-joined tables so driving tables precede outer-joined tables
        placed: list[int] = [order[0]]
        todo = order[1:]
        while todo:
            progressed = False
            for idx in list(todo):
                if deps[idx].issubset(set(placed)):
                    placed.append(idx)
                    todo.remove(idx)
                    progressed = True
            if not progressed:
                placed.extend(todo)
                break

        from_.set("this", sources[placed[0]])
        new_joins: list[exp.Join] = []
        orig_join_map = {idx: joins[idx - 1] for idx in range(1, len(sources))}
        for idx in placed[1:]:
            if idx in orig_join_map and idx not in comma_join_indices and idx not in on_by_target:
                new_joins.append(orig_join_map[idx])
            else:
                j = exp.Join(this=sources[idx])
                if idx in on_by_target:
                    j.set("side", "LEFT")
                    j.set("on", _combine_and(on_by_target[idx]))
                new_joins.append(j)
        select.set("joins", new_joins)

    new_where = _combine_and(remaining_where)
    if new_where is None:
        select.set("where", None)
    else:
        where.set("this", new_where)


def _is_rownum_col(node: exp.Expression) -> bool:
    return isinstance(node, exp.Column) and not node.table and node.name.upper() == "ROWNUM"


def _is_level_col(node: exp.Expression) -> bool:
    return isinstance(node, exp.Column) and not node.table and node.name.upper() == "LEVEL"


def _extract_simple_rownum_limit(cond: exp.Expression) -> int | None:
    """Match ROWNUM <= N, ROWNUM < N, ROWNUM = 1 (or reversed N >= ROWNUM)."""
    if isinstance(cond, exp.LTE):
        if _is_rownum_col(cond.this) and isinstance(cond.expression, exp.Literal) and not cond.expression.is_string:
            return max(0, int(float(cond.expression.this)))
    elif isinstance(cond, exp.GTE):
        if _is_rownum_col(cond.expression) and isinstance(cond.this, exp.Literal) and not cond.this.is_string:
            return max(0, int(float(cond.this.this)))
    elif isinstance(cond, exp.LT):
        if _is_rownum_col(cond.this) and isinstance(cond.expression, exp.Literal) and not cond.expression.is_string:
            return max(0, int(float(cond.expression.this)) - 1)
    elif isinstance(cond, exp.GT):
        if _is_rownum_col(cond.expression) and isinstance(cond.this, exp.Literal) and not cond.this.is_string:
            return max(0, int(float(cond.this.this)) - 1)
    elif isinstance(cond, exp.EQ):
        if _is_rownum_col(cond.this) and isinstance(cond.expression, exp.Literal) and str(cond.expression.this) == "1":
            return 1
        if _is_rownum_col(cond.expression) and isinstance(cond.this, exp.Literal) and str(cond.this.this) == "1":
            return 1
    return None


def _replace_rownum_with_window(node: exp.Expression) -> exp.Expression:
    return node.transform(
        lambda n: sqlglot.parse_one("ROW_NUMBER() OVER ()", read="duckdb") if _is_rownum_col(n) else n
    )


def _rewrite_rownum(select: exp.Select) -> None:
    """Handle Oracle ROWNUM in WHERE and SELECT list."""
    where = select.args.get("where")
    if where and any(_is_rownum_col(c) for c in where.find_all(exp.Column)):
        conjuncts = _flatten_and(where.this)
        normal_where: list[exp.Expression] = []
        rownum_preds: list[exp.Expression] = []
        simple_limits: list[int] = []
        has_order = select.args.get("order") is not None

        for cond in conjuncts:
            if any(_is_rownum_col(c) for c in cond.find_all(exp.Column)):
                lim = _extract_simple_rownum_limit(cond) if not has_order and not select.args.get("limit") else None
                if lim is not None:
                    simple_limits.append(lim)
                else:
                    rownum_preds.append(_replace_rownum_with_window(cond))
            else:
                normal_where.append(cond)

        new_w = _combine_and(normal_where)
        if new_w is None:
            select.set("where", None)
        else:
            where.set("this", new_w)

        if simple_limits:
            select.limit(min(simple_limits), copy=False)

        if rownum_preds:
            qual = select.args.get("qualify")
            q_expr = _combine_and(rownum_preds)
            if qual:
                qual.set("this", exp.and_(qual.this, q_expr, copy=False))
            else:
                select.set("qualify", exp.Qualify(this=q_expr))

    # Replace remaining ROWNUM in SELECT list / ORDER BY
    for i, proj in enumerate(select.expressions):
        if any(_is_rownum_col(c) for c in proj.find_all(exp.Column)):
            if _is_rownum_col(proj):
                select.expressions[i] = exp.alias_(
                    sqlglot.parse_one("ROW_NUMBER() OVER ()", read="duckdb"), "ROWNUM"
                )
            else:
                select.expressions[i] = _replace_rownum_with_window(proj)


def _rewrite_connect_by(select: exp.Select) -> exp.Expression:
    """Rewrite Oracle `CONNECT BY LEVEL <= n` on DUAL and hierarchical `CONNECT BY PRIOR`."""
    connect = select.args.get("connect")
    from_ = select.args.get("from_")
    if not connect or not from_:
        return select

    conn_expr = connect.args.get("connect")
    start_expr = connect.args.get("start")

    # Case 1: FROM DUAL CONNECT BY LEVEL <= N (or < N)
    if isinstance(from_.this, exp.Table) and from_.this.name.upper() == "DUAL" and start_expr is None:
        bound_sql: str | None = None
        if isinstance(conn_expr, exp.LTE) and _is_level_col(conn_expr.this):
            bound_sql = f"CAST(({conn_expr.expression.sql('duckdb')}) AS BIGINT) + 1"
        elif isinstance(conn_expr, exp.LT) and _is_level_col(conn_expr.this):
            bound_sql = f"CAST(({conn_expr.expression.sql('duckdb')}) AS BIGINT)"
        if bound_sql is not None:
            select.set("connect", None)
            range_src = sqlglot.parse_one(
                f'SELECT * FROM range(1, {bound_sql}) AS __dual_lvl("LEVEL")', read="duckdb"
            ).args["from_"].this
            from_.set("this", range_src)
            for c in select.find_all(exp.Column):
                if _is_level_col(c):
                    c.set("this", exp.Identifier(this="LEVEL", quoted=True))
            return select

    # Case 2: Single-table START WITH ... CONNECT BY [NOCYCLE] PRIOR parent_expr = child_expr
    if isinstance(from_.this, exp.Table) and any(isinstance(p, exp.Prior) for p in connect.find_all(exp.Prior)):
        orig_tbl = from_.this
        alias_node = orig_tbl.args.get("alias")
        alias = orig_tbl.alias
        bare_tbl = orig_tbl.copy()
        bare_tbl.set("alias", None)
        tbl_name = bare_tbl.sql("duckdb")
        nocycle = bool(connect.args.get("nocycle"))

        self_names = {orig_tbl.name.upper()}
        if alias:
            self_names.add(alias.upper())

        seen_pcols: set[str] = set()
        prior_cols: list[exp.Column] = []
        for p in connect.find_all(exp.Prior):
            for c in p.find_all(exp.Column):
                if not _is_level_col(c) and (not c.table or c.table.upper() in self_names):
                    cu = c.name.upper()
                    if cu not in seen_pcols:
                        seen_pcols.add(cu)
                        prior_cols.append(c)

        if prior_cols:
            base_key = " || '\x1f' || ".join(
                f"COALESCE(CAST(__t.{c.this.sql('duckdb')} AS VARCHAR), '\x00')" for c in prior_cols
            )
            child_key = " || '\x1f' || ".join(
                f"COALESCE(CAST(__c.{c.this.sql('duckdb')} AS VARCHAR), '\x00')" for c in prior_cols
            )
        else:
            base_key = "CAST(1 AS VARCHAR)"
            child_key = "CAST(2 AS VARCHAR)"

        def qualify_for(expr: exp.Expression, target_alias: str) -> exp.Expression:
            def _q(node: exp.Expression) -> exp.Expression:
                if _is_level_col(node):
                    lvl_sql = "CAST(1 AS BIGINT)" if target_alias == "__t" else '(__p."LEVEL" + 1)'
                    return sqlglot.parse_one(lvl_sql, read="duckdb")
                if isinstance(node, exp.Column) and (not node.table or node.table.upper() in self_names):
                    return exp.Column(this=node.this.copy(), table=exp.Identifier(this=target_alias))
                return node

            return expr.copy().transform(_q)

        def rewrite_connect_cond(expr: exp.Expression) -> exp.Expression:
            cloned = expr.copy()
            for p in list(cloned.find_all(exp.Prior)):
                p.replace(qualify_for(p.this, "__p"))
            return qualify_for(cloned, "__c")

        base_where = qualify_for(start_expr, "__t").sql("duckdb") if start_expr else "TRUE"
        join_cond = rewrite_connect_cond(conn_expr).sql("duckdb")

        if nocycle:
            level_expr = (
                'CASE WHEN __p."LEVEL" >= 10000 '
                "THEN CAST(error('CONNECT BY 层级深度超过 10000 层上限') AS BIGINT) "
                'ELSE __p."LEVEL" + 1 END'
            )
            cycle_guard = f' AND NOT list_contains(__p."__ora_path", {child_key})'
        else:
            level_expr = (
                f'CASE WHEN list_contains(__p."__ora_path", {child_key}) '
                "THEN CAST(error('ORA-01436: CONNECT BY 层级数据中存在循环引用（可使用 CONNECT BY NOCYCLE 忽略循环）') AS BIGINT) "
                'WHEN __p."LEVEL" >= 10000 '
                "THEN CAST(error('CONNECT BY 层级深度超过 10000 层上限') AS BIGINT) "
                'ELSE __p."LEVEL" + 1 END'
            )
            cycle_guard = ""

        cte_sql = (
            f'WITH RECURSIVE __ora_hier_raw AS ('
            f'SELECT __t.*, CAST(1 AS BIGINT) AS "LEVEL", ARRAY[{base_key}] AS "__ora_path" '
            f'FROM {tbl_name} AS __t WHERE {base_where} '
            f'UNION ALL '
            f'SELECT __c.*, {level_expr} AS "LEVEL", list_append(__p."__ora_path", {child_key}) AS "__ora_path" '
            f'FROM {tbl_name} AS __c '
            f'JOIN __ora_hier_raw AS __p ON ({join_cond}){cycle_guard}'
            f'), __ora_hier AS (SELECT * EXCLUDE ("__ora_path") FROM __ora_hier_raw) '
            f'SELECT * FROM __ora_hier'
        )
        cte_parsed = sqlglot.parse_one(cte_sql, read="duckdb")
        select.set("connect", None)
        existing_with = select.args.get("with_")
        new_ctes = list(cte_parsed.args["with_"].expressions)
        if existing_with:
            existing_with.expressions.extend(new_ctes)
            existing_with.set("recursive", True)
        else:
            select.set("with_", cte_parsed.args["with_"])
        new_tbl = exp.Table(this=exp.Identifier(this="__ora_hier"))
        if alias_node is not None:
            new_tbl.set("alias", alias_node.copy())
        else:
            new_tbl.set("alias", exp.TableAlias(this=orig_tbl.this.copy()))
        from_.set("this", new_tbl)
        for c in select.find_all(exp.Column):
            if _is_level_col(c):
                c.set("this", exp.Identifier(this="LEVEL", quoted=True))
    return select


# ---------------------------------------------------------------------------
# 3. Date-expression detection & schema-aware column typing
# ---------------------------------------------------------------------------
_DATE_FUNC_NAMES = {
    "ORA_TO_DATE",
    "ORA_TO_TIMESTAMP",
    "ORA_ADD_MONTHS",
    "ORA_LAST_DAY",
    "ORA_NEXT_DAY",
    "ORA_ROUND_DATE",
    "ORA_ADD_DAYS",
    "CURRENT_LOCALTIMESTAMP",
    "DATE_TRUNC",
    "LAST_DAY",
    "MAKE_DATE",
}

_PURE_DATE_ONLY_FUNCS = {
    "ORA_TO_DATE",
    "ORA_LAST_DAY",
    "ORA_NEXT_DAY",
    "LAST_DAY",
    "MAKE_DATE",
}


def _build_col_type_lookup(ast: exp.Expression, schema: dict[str, dict[str, str]] | None) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Build (unqualified_col -> type, (alias_or_table, col) -> type) for top-level/subquery tables."""
    unqual: dict[str, str] = {}
    qual: dict[tuple[str, str], str] = {}
    if not schema:
        return unqual, qual
    up_schema = {t.upper(): {c.upper(): ty.upper() for c, ty in cols.items()} for t, cols in schema.items()}
    for tbl in ast.find_all(exp.Table):
        tname = tbl.name.upper()
        cols = up_schema.get(tname)
        if not cols:
            continue
        alias = (tbl.alias or tbl.name).upper()
        for col, ty in cols.items():
            qual[(alias, col)] = ty
            qual[(tname, col)] = ty
            unqual.setdefault(col, ty)
    return unqual, qual


def _is_date_expr(node: exp.Expression | None, unqual: dict[str, str], qual: dict[tuple[str, str], str]) -> bool:
    if node is None:
        return False
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, (exp.CurrentDate, exp.CurrentTimestamp, exp.Systimestamp, exp.DateTrunc, exp.LastDay,
                        exp.AddMonths, exp.NextDay, exp.StrToDate, exp.StrToTime, exp.TsOrDsToDate,
                        exp.DateStrToDate, exp.TimeStrToTime)):
        return True
    if isinstance(node, exp.Cast):
        to_sql = node.to.sql("duckdb").upper()
        return to_sql.startswith(_DATE_TYPE_PREFIXES)
    if isinstance(node, exp.Anonymous):
        return node.name.upper() in _DATE_FUNC_NAMES
    if isinstance(node, exp.Column):
        cname = node.name.upper()
        if node.table:
            ty = qual.get((node.table.upper(), cname), "")
        else:
            ty = unqual.get(cname, "")
        return ty.startswith(_DATE_TYPE_PREFIXES)
    if isinstance(node, (exp.Add, exp.Sub)):
        return _is_date_expr(node.this, unqual, qual) or _is_date_expr(node.expression, unqual, qual)
    return False


def _is_pure_date_only_expr(node: exp.Expression | None, unqual: dict[str, str], qual: dict[tuple[str, str], str]) -> bool:
    """True when `node` is a calendar DATE (not TIMESTAMP/SYSDATE)."""
    if node is None:
        return False
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, (exp.CurrentDate, exp.LastDay, exp.NextDay, exp.StrToDate, exp.DateStrToDate)):
        return True
    if isinstance(node, exp.Cast):
        return node.to.sql("duckdb").upper() == "DATE"
    if isinstance(node, exp.Anonymous):
        return node.name.upper() in _PURE_DATE_ONLY_FUNCS
    if isinstance(node, exp.Column):
        cname = node.name.upper()
        ty = qual.get((node.table.upper(), cname), "") if node.table else unqual.get(cname, "")
        return ty == "DATE"
    return False


def _is_exact_int_expr(node: exp.Expression | None) -> bool:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Neg):
        node = node.this
    return isinstance(node, exp.Literal) and not node.is_string and "." not in str(node.this) and "e" not in str(node.this).lower()


def _is_numeric_format_mask(fmt: str) -> bool:
    s = fmt.upper().strip()
    if s.startswith("FM"):
        s = s[2:]
    return ("9" in s or "0" in s) and not any(tok in s for tok in ("YYYY", "MM", "DD", "HH", "MI", "SS", "MON", "RR"))


def _build_num_to_char_expr(val_expr: exp.Expression, fmt: str) -> exp.Expression:
    fm, has_comma, zero_width, decimals = parse_oracle_num_fmt(fmt)
    val_sql = val_expr.sql("duckdb")
    if decimals == 0 and zero_width > 0 and not has_comma:
        formatted = f"printf('%0{zero_width}lld', CAST(round({val_sql}, 0) AS BIGINT))"
    else:
        comma = "," if has_comma else ""
        spec = f"{{:{comma}.{decimals}f}}"
        formatted = f"format('{spec}', CAST({val_sql} AS DOUBLE))"
        if zero_width > 0 and not has_comma:
            total_w = zero_width + (decimals + 1 if decimals > 0 else 0)
            formatted = f"printf('%0{total_w}.{decimals}f', CAST({val_sql} AS DOUBLE))"
    if not fm:
        expr_sql = (
            f"CASE WHEN ({val_sql}) IS NULL THEN NULL "
            f"WHEN ({val_sql}) >= 0 THEN ' ' || {formatted} "
            f"ELSE {formatted} END"
        )
    else:
        expr_sql = f"CASE WHEN ({val_sql}) IS NULL THEN NULL ELSE {formatted} END"
    return sqlglot.parse_one(expr_sql, read="duckdb")


def _call(name: str, *args: exp.Expression) -> exp.Anonymous:
    return exp.Anonymous(this=name, expressions=[a.copy() for a in args])


def _rewrite_keep_window(win: exp.Window) -> exp.Expression | None:
    """Rewrite `MAX/MIN(val) KEEP (DENSE_RANK FIRST/LAST ORDER BY ...)` to DuckDB `FIRST(val ORDER BY ...)`."""
    if str(win.args.get("over") or "").upper() != "KEEP":
        return None
    agg = win.this
    if not isinstance(agg, (exp.Max, exp.Min)):
        return None
    is_first = bool(win.args.get("first", True))
    order = win.args.get("order")
    ordered_items: list[exp.Ordered] = []
    if order:
        for o in order.expressions:
            if isinstance(o, exp.Ordered):
                desc = bool(o.args.get("desc"))
                nf = bool(o.args.get("nulls_first"))
                if not is_first:
                    desc = not desc
                    nf = not nf
                ordered_items.append(exp.Ordered(this=o.this.copy(), desc=desc, nulls_first=nf))
    # Tie-breaker matching MAX (DESC) or MIN (ASC) among tied DENSE_RANK rows
    ordered_items.append(
        exp.Ordered(this=agg.this.copy(), desc=isinstance(agg, exp.Max), nulls_first=False)
    )
    order_sql = ", ".join(o.sql("duckdb") for o in ordered_items)
    val_sql = agg.this.sql("duckdb")
    return sqlglot.parse_one(f"FIRST({val_sql} ORDER BY {order_sql})", read="duckdb")


def _rewrite_oracle_types(dt: exp.DataType) -> exp.DataType:
    """Map Oracle DDL/CAST types (VARCHAR2, NVARCHAR2, NUMBER(p,s), CLOB) cleanly to DuckDB types."""
    raw_kind = str(dt.this.value if hasattr(dt.this, "value") else dt.this).upper()
    if raw_kind in ("VARCHAR", "NVARCHAR", "CHAR", "NCHAR", "TEXT", "CLOB"):
        return exp.DataType.build("VARCHAR", dialect="duckdb")
    if raw_kind in ("DECIMAL", "NUMERIC", "DEC") and not dt.expressions:
        # Unqualified Oracle `NUMBER` has arbitrary precision/scale. DECIMAL(38, 10) keeps up to
        # 28 integer digits exact (DECIMAL without args defaults to (18,3); DOUBLE loses >15 digits).
        return exp.DataType.build("DECIMAL(38, 10)", dialect="duckdb")
    return dt


def _build_to_number_expr(node: exp.ToNumber) -> exp.Expression:
    fmt_node = node.args.get("format")
    val_expr = node.this
    if fmt_node is not None:
        if not (isinstance(fmt_node, exp.Literal) and fmt_node.is_string):
            raise TranspileError("TO_NUMBER 的格式掩码参数需为字符串常量")
        parsed = parse_oracle_to_number_mask(fmt_node.name)
        if parsed is None:
            raise TranspileError(f"TO_NUMBER 暂不支持该格式掩码：{fmt_node.name}")
        int_digits, dec_digits = parsed
        dec_digits = min(dec_digits, 18)
        raw_sql = f"ora_to_number({val_expr.sql('duckdb')})"
        rnd_sql = f"round({raw_sql}, {dec_digits})"
        if 0 < int_digits < 38:
            limit_val = 10 ** int_digits
            sql = (
                f"CASE WHEN ({raw_sql}) IS NULL THEN NULL "
                f"WHEN abs({rnd_sql}) >= {limit_val} "
                f"THEN CAST(error('ORA-01722: 数值超出 TO_NUMBER 格式掩码整数位数') AS DECIMAL(38, {dec_digits})) "
                f"ELSE CAST({rnd_sql} AS DECIMAL(38, {dec_digits})) END"
            )
        else:
            sql = f"CAST({rnd_sql} AS DECIMAL(38, {dec_digits}))"
        return sqlglot.parse_one(sql, read="duckdb")

    # 1-argument TO_NUMBER: preserve full 38-digit integer / fixed-decimal precision on literal strings
    if isinstance(val_expr, exp.Literal) and val_expr.is_string:
        cleaned = re.sub(r"[,$¥￥\s]", "", val_expr.name.strip())
        if not cleaned:
            return exp.Null()
        m_int = re.match(r"^[+-]?(\d+)$", cleaned)
        if m_int and 1 <= len(m_int.group(1)) <= 38:
            return sqlglot.parse_one(f"CAST('{cleaned}' AS DECIMAL(38, 0))", read="duckdb")
        m_dec = re.match(r"^[+-]?(\d+)\.(\d+)$", cleaned)
        if m_dec and len(m_dec.group(1)) + len(m_dec.group(2)) <= 38 and len(m_dec.group(2)) <= 18:
            scale = len(m_dec.group(2))
            return sqlglot.parse_one(f"CAST('{cleaned}' AS DECIMAL(38, {scale}))", read="duckdb")
    return _call("ora_to_number", val_expr)


def _transform_oracle_ast(ast: exp.Expression, schema: dict[str, dict[str, str]] | None = None) -> exp.Expression:
    unqual, qual = _build_col_type_lookup(ast, schema)

    # Pre-pass (M2): Oracle treats empty string literal '' as NULL (keep '' only for LISTAGG separator)
    for lit in list(ast.find_all(exp.Literal)):
        if lit.is_string and lit.this == "":
            if isinstance(lit.parent, exp.GroupConcat) and lit.arg_key == "separator":
                continue
            lit.replace(exp.Null())

    # Pass 1: Structural query rewrites (`(+)` outer joins, CONNECT BY, ROWNUM, UPDATE/MERGE SET lhs)
    for sel in list(ast.find_all(exp.Select)):
        _rewrite_plus_outer_joins(sel)
        _rewrite_connect_by(sel)
        _rewrite_rownum(sel)

    # Strip table qualifiers from UPDATE SET / MERGE UPDATE SET left-hand columns (DuckDB rejects `SET t.col = ...`)
    for upd in ast.find_all(exp.Update):
        for eq in upd.expressions:
            if isinstance(eq, exp.EQ) and isinstance(eq.this, exp.Column) and eq.this.table:
                eq.this.set("table", None)

    # Pass 2: Bottom-up expression & function rewrites
    def rewrite_node(node: exp.Expression) -> exp.Expression:
        # Oracle data types (NUMBER without precision -> DOUBLE, VARCHAR2 -> VARCHAR)
        if isinstance(node, exp.DataType):
            return _rewrite_oracle_types(node)

        # SYSDATE / SYSTIMESTAMP / USER
        if isinstance(node, exp.CurrentTimestamp) and node.args.get("sysdate"):
            return sqlglot.parse_one("current_localtimestamp()", read="duckdb")
        if isinstance(node, exp.Systimestamp):
            return sqlglot.parse_one("current_timestamp", read="duckdb")
        if isinstance(node, exp.CurrentUser):
            return _call("ora_user")

        # Date + number, Date - number, Date - Date (Oracle day-based date arithmetic)
        if isinstance(node, exp.Add):
            l_date = _is_date_expr(node.this, unqual, qual)
            r_date = _is_date_expr(node.expression, unqual, qual)
            if l_date and not r_date and not isinstance(node.expression, exp.Interval):
                if _is_pure_date_only_expr(node.this, unqual, qual) and _is_exact_int_expr(node.expression):
                    return sqlglot.parse_one(
                        f"(CAST({node.this.sql('duckdb')} AS DATE) + CAST({node.expression.sql('duckdb')} AS INTEGER))",
                        read="duckdb",
                    )
                return _call("ora_add_days", node.this, node.expression)
            if r_date and not l_date and not isinstance(node.this, exp.Interval):
                if _is_pure_date_only_expr(node.expression, unqual, qual) and _is_exact_int_expr(node.this):
                    return sqlglot.parse_one(
                        f"(CAST({node.expression.sql('duckdb')} AS DATE) + CAST({node.this.sql('duckdb')} AS INTEGER))",
                        read="duckdb",
                    )
                return _call("ora_add_days", node.expression, node.this)

        if isinstance(node, exp.Sub):
            l_date = _is_date_expr(node.this, unqual, qual)
            r_date = _is_date_expr(node.expression, unqual, qual)
            if l_date and r_date:
                return _call("ora_days_between", node.this, node.expression)
            if l_date and not r_date and not isinstance(node.expression, exp.Interval):
                if _is_pure_date_only_expr(node.this, unqual, qual) and _is_exact_int_expr(node.expression):
                    return sqlglot.parse_one(
                        f"(CAST({node.this.sql('duckdb')} AS DATE) - CAST({node.expression.sql('duckdb')} AS INTEGER))",
                        read="duckdb",
                    )
                return _call("ora_add_days", node.this, exp.Neg(this=node.expression.copy()))

        # Null-safe Oracle `||` and `CONCAT(a, b)`
        if isinstance(node, exp.DPipe):
            return _call("ora_concat", node.this, node.expression)
        if isinstance(node, exp.Concat) and len(node.expressions) == 2:
            return _call("ora_concat", node.expressions[0], node.expressions[1])

        # DECODE(expr, s1, r1, ..., default) with NULL-matching (`IS NOT DISTINCT FROM`)
        if isinstance(node, exp.DecodeCase):
            args = node.expressions
            if len(args) >= 3:
                target = args[0]
                ifs: list[exp.If] = []
                i = 1
                while i + 1 < len(args):
                    search_val = args[i]
                    res_val = args[i + 1]
                    if isinstance(search_val, exp.Null):
                        cond = exp.Is(this=target.copy(), expression=exp.Null())
                    else:
                        cond = sqlglot.parse_one(
                            f"({target.sql('duckdb')}) IS NOT DISTINCT FROM ({search_val.sql('duckdb')})",
                            read="duckdb",
                        )
                    ifs.append(exp.If(this=cond, true=res_val.copy()))
                    i += 2
                default = args[i].copy() if i < len(args) else exp.Null()
                return exp.Case(ifs=ifs, default=default)

        # SUBSTR
        if isinstance(node, exp.Substring):
            start = node.args.get("start")
            length = node.args.get("length")
            if start is not None and length is not None:
                return _call("ora_substr", node.this, start, length)
            if start is not None:
                return _call("ora_substr", node.this, start)

        # INSTR
        if isinstance(node, exp.StrPosition):
            s = node.this
            sub = node.args.get("substr")
            pos = node.args.get("position")
            occ = node.args.get("occurrence")
            if sub is not None:
                if occ is not None:
                    return _call("ora_instr", s, sub, pos or exp.Literal.number(1), occ)
                if pos is not None:
                    return _call("ora_instr", s, sub, pos)
                return _call("ora_instr", s, sub)

        # LENGTH / ASCII / CHR / INITCAP
        if isinstance(node, exp.Length):
            return _call("ora_length", node.this)
        if isinstance(node, exp.Ascii):
            return _call("ora_ascii", node.this)
        if isinstance(node, exp.Chr) and node.expressions:
            return _call("ora_chr", node.expressions[0])
        if isinstance(node, exp.Initcap):
            return _call("ora_initcap", node.this)

        # LPAD / RPAD
        if isinstance(node, exp.Pad):
            fn = "ora_lpad" if node.args.get("is_left", True) else "ora_rpad"
            fill = node.args.get("fill_pattern")
            if fill is not None:
                return _call(fn, node.this, node.expression, fill)
            return _call(fn, node.this, node.expression)

        # TRIM / LTRIM / RTRIM
        if isinstance(node, exp.Trim):
            pos_type = str(node.args.get("position") or "").upper()
            chars = node.args.get("expression")
            if pos_type == "LEADING":
                return _call("ora_ltrim", node.this, chars) if chars is not None else _call("ora_ltrim", node.this)
            if pos_type == "TRAILING":
                return _call("ora_rtrim", node.this, chars) if chars is not None else _call("ora_rtrim", node.this)
            if chars is not None:
                return _call("ora_rtrim", _call("ora_ltrim", node.this, chars), chars)
            return _call("ora_trim", node.this)

        # REPLACE / TRANSLATE
        if isinstance(node, exp.Replace):
            rep = node.args.get("replacement")
            if rep is not None:
                return _call("ora_replace", node.this, node.expression, rep)
            return _call("ora_replace", node.this, node.expression)
        if isinstance(node, exp.Translate):
            return _call("ora_translate", node.this, node.args["from_"], node.args["to"])

        # MOD / LOG / SIGN / GREATEST / LEAST
        if isinstance(node, exp.Mod):
            return _call("ora_mod", node.this, node.expression)
        if isinstance(node, exp.Log) and node.expression is not None:
            return _call("ora_log", node.this, node.expression)
        if isinstance(node, exp.Sign):
            return _call("ora_sign", node.this)
        if isinstance(node, (exp.Greatest, exp.Least)) and node.expressions:
            all_args = [node.this] + list(node.expressions)
            null_checks = _combine_and([exp.Not(this=exp.Is(this=a.copy(), expression=exp.Null())) for a in all_args])
            fn_sql = "GREATEST" if isinstance(node, exp.Greatest) else "LEAST"
            args_sql = ", ".join(a.sql("duckdb") for a in all_args)
            return sqlglot.parse_one(
                f"CASE WHEN NOT ({null_checks.sql('duckdb')}) THEN NULL ELSE {fn_sql}({args_sql}) END",
                read="duckdb",
            )

        # TRUNC(date, unit) / ROUND(date, unit) / ROUND(num[, scale])
        if isinstance(node, exp.DateTrunc):
            unit_expr = node.unit
            if isinstance(unit_expr, exp.Literal):
                u = oracle_trunc_unit(unit_expr.name)
                return sqlglot.parse_one(f"CAST(date_trunc('{u}', CAST({node.this.sql('duckdb')} AS TIMESTAMP)) AS {'TIMESTAMP' if u in ('hour', 'minute', 'second') else 'DATE'})", read="duckdb")
        if isinstance(node, exp.Round):
            dec = node.args.get("decimals")
            if isinstance(dec, exp.Literal) and dec.is_string:
                u = oracle_trunc_unit(dec.name)
                call_expr = _call("ora_round_date", node.this, dec)
                if u not in ("hour", "minute", "second"):
                    return exp.Cast(this=call_expr, to=exp.DataType.build("DATE"))
                return call_expr
            if dec is None and _is_date_expr(node.this, unqual, qual):
                return exp.Cast(this=_call("ora_round_date", node.this), to=exp.DataType.build("DATE"))

        # TO_CHAR / TO_DATE / TO_TIMESTAMP / TO_NUMBER
        if isinstance(node, (exp.ToChar, exp.TimeToStr)):
            fmt_node = node.args.get("format")
            if fmt_node is None:
                if _is_date_expr(node.this, unqual, qual):
                    return sqlglot.parse_one(f"strftime(CAST({node.this.sql('duckdb')} AS TIMESTAMP), '%Y-%m-%d')", read="duckdb")
                return exp.Cast(this=node.this.copy(), to=exp.DataType.build("VARCHAR"))
            if isinstance(fmt_node, exp.Literal) and fmt_node.is_string:
                fmt_str = fmt_node.name
                if _is_numeric_format_mask(fmt_str):
                    return _build_num_to_char_expr(node.this, fmt_str)
                raw_sfmt = oracle_date_fmt_to_strftime(fmt_str)
                sfmt = raw_sfmt.replace("'", "''")
                ts_sql = f"COALESCE(TRY_CAST({node.this.sql('duckdb')} AS TIMESTAMP), ora_parse_ts({node.this.sql('duckdb')}))"
                res_sql = f"strftime({ts_sql}, '{sfmt}')"
                if QUARTER_PLACEHOLDER in raw_sfmt:
                    res_sql = f"replace({res_sql}, '{QUARTER_PLACEHOLDER}', CAST(quarter({ts_sql}) AS VARCHAR))"
                return sqlglot.parse_one(res_sql, read="duckdb")
            return sqlglot.parse_one(
                f"strftime(CAST({node.this.sql('duckdb')} AS TIMESTAMP), ora_fmt_to_strftime({fmt_node.sql('duckdb')}))",
                read="duckdb",
            )

        if isinstance(node, exp.StrToDate):
            fmt_node = node.args.get("format")
            if fmt_node is None:
                return _call("ora_to_date", node.this)
            if isinstance(fmt_node, exp.Literal) and fmt_node.is_string:
                sfmt = oracle_date_fmt_to_strftime(fmt_node.name)
                return _call("ora_to_date", node.this, exp.Literal.string(sfmt))
            return sqlglot.parse_one(
                f"ora_to_date({node.this.sql('duckdb')}, ora_fmt_to_strftime({fmt_node.sql('duckdb')}))",
                read="duckdb",
            )

        if isinstance(node, exp.StrToTime):
            fmt_node = node.args.get("format")
            if fmt_node is None:
                return _call("ora_to_timestamp", node.this)
            if isinstance(fmt_node, exp.Literal) and fmt_node.is_string:
                sfmt = oracle_date_fmt_to_strftime(fmt_node.name)
                return _call("ora_to_timestamp", node.this, exp.Literal.string(sfmt))
            return sqlglot.parse_one(
                f"ora_to_timestamp({node.this.sql('duckdb')}, ora_fmt_to_strftime({fmt_node.sql('duckdb')}))",
                read="duckdb",
            )

        if isinstance(node, exp.ToNumber):
            return _build_to_number_expr(node)

        # ADD_MONTHS / MONTHS_BETWEEN / LAST_DAY / NEXT_DAY
        if isinstance(node, exp.AddMonths):
            return _call("ora_add_months", node.this, node.expression)
        if isinstance(node, exp.MonthsBetween):
            return _call("ora_months_between", node.this, node.expression)
        if isinstance(node, exp.LastDay):
            return _call("ora_last_day", node.this)
        if isinstance(node, exp.NextDay):
            return _call("ora_next_day", node.this, node.expression)

        # REGEXP_LIKE / REGEXP_SUBSTR / REGEXP_INSTR / REGEXP_REPLACE / REGEXP_COUNT
        if isinstance(node, exp.RegexpLike):
            flag = node.args.get("flag")
            return _call("ora_regexp_like", node.this, node.expression, flag) if flag else _call("ora_regexp_like", node.this, node.expression)
        if isinstance(node, exp.RegexpSubstr):
            args = [
                node.this,
                node.expression,
                node.args.get("position") or exp.Literal.number(1),
                node.args.get("occurrence") or exp.Literal.number(1),
                node.args.get("parameters") or exp.Literal.string(""),
                node.args.get("group") or exp.Literal.number(0),
            ]
            return _call("ora_regexp_substr", *args)
        if isinstance(node, exp.RegexpInstr):
            args = [
                node.this,
                node.expression,
                node.args.get("position") or exp.Literal.number(1),
                node.args.get("occurrence") or exp.Literal.number(1),
                node.args.get("option") or exp.Literal.number(0),
                node.args.get("parameters") or exp.Literal.string(""),
            ]
            return _call("ora_regexp_instr", *args)
        if isinstance(node, exp.RegexpReplace):
            args = [
                node.this,
                node.expression,
                node.args.get("replacement") or exp.Literal.string(""),
                node.args.get("position") or exp.Literal.number(1),
                node.args.get("occurrence") or exp.Literal.number(0),
                node.args.get("parameters") or exp.Literal.string(""),
            ]
            return _call("ora_regexp_replace", *args)
        if isinstance(node, exp.RegexpCount):
            args = [
                node.this,
                node.expression,
                node.args.get("position") or exp.Literal.number(1),
                node.args.get("parameters") or exp.Literal.string(""),
            ]
            return _call("ora_regexp_count", *args)

        # DBMS_RANDOM.VALUE([low, high])
        if isinstance(node, exp.Rand):
            low = node.args.get("lower")
            high = node.args.get("upper")
            if low is not None and high is not None:
                return sqlglot.parse_one(
                    f"({low.sql('duckdb')} + random() * (({high.sql('duckdb')}) - ({low.sql('duckdb')})))",
                    read="duckdb",
                )
            return sqlglot.parse_one("random()", read="duckdb")

        # Window specials: RATIO_TO_REPORT(x) OVER (...), MAX/MIN(x) KEEP (DENSE_RANK FIRST/LAST ...)
        if isinstance(node, exp.Window):
            keep_rewritten = _rewrite_keep_window(node)
            if keep_rewritten is not None:
                return keep_rewritten
            inner = node.this
            if isinstance(inner, exp.Anonymous) and inner.name.upper() == "RATIO_TO_REPORT" and inner.expressions:
                val = inner.expressions[0]
                sum_win = exp.Window(
                    this=exp.Sum(this=val.copy()),
                    partition_by=[p.copy() for p in (node.args.get("partition_by") or [])],
                )
                return sqlglot.parse_one(
                    f"CAST({val.sql('duckdb')} AS DOUBLE) / NULLIF(CAST({sum_win.sql('duckdb')} AS DOUBLE), 0.0)",
                    read="duckdb",
                )

        # LISTAGG without separator or with NULL separator
        if isinstance(node, exp.GroupConcat):
            sep = node.args.get("separator")
            if sep is not None and isinstance(sep, exp.Null):
                node.set("separator", exp.Literal.string(""))

        # Anonymous Oracle built-ins: TRUNC(1-arg), SUBSTRB, INSTRB, LENGTHB, REMAINDER, BITAND, LNNVL, SYS_GUID, WM_CONCAT, TO_TIMESTAMP(1-arg), WIDTH_BUCKET
        if isinstance(node, exp.Anonymous):
            fn = node.name.upper()
            args = node.expressions
            if fn == "TRUNC":
                if len(args) == 1:
                    if _is_date_expr(args[0], unqual, qual):
                        return sqlglot.parse_one(f"CAST(date_trunc('day', CAST({args[0].sql('duckdb')} AS TIMESTAMP)) AS DATE)", read="duckdb")
                    return _call("trunc", args[0])
                if len(args) == 2:
                    if isinstance(args[1], exp.Literal) and args[1].is_string:
                        u = oracle_trunc_unit(args[1].name)
                        ret_ty = "TIMESTAMP" if u in ("hour", "minute", "second") else "DATE"
                        return sqlglot.parse_one(f"CAST(date_trunc('{u}', CAST({args[0].sql('duckdb')} AS TIMESTAMP)) AS {ret_ty})", read="duckdb")
                    return _call("trunc", args[0], args[1])
            elif fn == "SUBSTRB":
                return _call("ora_substrb", *args)
            elif fn == "INSTRB":
                return _call("ora_instrb", *args)
            elif fn == "LENGTHB" and len(args) == 1:
                return _call("ora_lengthb", args[0])
            elif fn == "REMAINDER" and len(args) == 2:
                return _call("ora_remainder", args[0], args[1])
            elif fn == "BITAND" and len(args) == 2:
                return _call("ora_bitand", args[0], args[1])
            elif fn == "WIDTH_BUCKET" and len(args) == 4:
                return _call("ora_width_bucket", *args)
            elif fn == "LNNVL" and len(args) == 1:
                c_sql = args[0].sql("duckdb")
                return sqlglot.parse_one(f"(NOT ({c_sql}) OR ({c_sql}) IS NULL)", read="duckdb")
            elif fn == "SYS_GUID":
                return _call("ora_sys_guid")
            elif fn == "WM_CONCAT" and len(args) == 1:
                return _call("wm_concat", args[0])
            elif fn == "TO_TIMESTAMP" and len(args) >= 1:
                if len(args) == 1:
                    return _call("ora_to_timestamp", args[0])
                if isinstance(args[1], exp.Literal) and args[1].is_string:
                    return _call("ora_to_timestamp", args[0], exp.Literal.string(oracle_date_fmt_to_strftime(args[1].name)))
                return sqlglot.parse_one(
                    f"ora_to_timestamp({args[0].sql('duckdb')}, ora_fmt_to_strftime({args[1].sql('duckdb')}))",
                    read="duckdb",
                )
            elif fn == "NVL" and len(args) == 2:
                return exp.Coalesce(this=args[0].copy(), expressions=[args[1].copy()])
            elif fn == "NVL2" and len(args) == 3:
                return _call("nvl2", *args)

        return node

    def walk_bottom_up(n: exp.Expression) -> exp.Expression:
        for key, val in list(n.args.items()):
            if isinstance(val, exp.Expression):
                new_val = walk_bottom_up(val)
                if new_val is not val:
                    n.set(key, new_val)
            elif isinstance(val, list):
                changed = False
                new_list = []
                for item in val:
                    if isinstance(item, exp.Expression):
                        new_item = walk_bottom_up(item)
                        if new_item is not item:
                            changed = True
                        new_list.append(new_item)
                    else:
                        new_list.append(item)
                if changed:
                    n.set(key, new_list)
        return rewrite_node(n)

    return walk_bottom_up(ast)


# ---------------------------------------------------------------------------
# 4. Public entry point: to_duckdb
# ---------------------------------------------------------------------------
_PRE_ALTER_MODIFY_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(\"[^\"]+\"|[^\s(]+)\s+MODIFY\s*\(?\s*(\"[^\"]+\"|[^\s,)]+)\s+([^)]+?)\)?\s*$",
    re.IGNORECASE,
)


def to_duckdb(
    sql: str,
    mode: str = "oracle",
    schema: dict[str, dict[str, str]] | None = None,
) -> str:
    """Translate ONE Oracle SQL statement into ONE DuckDB SQL statement.

    When `mode == 'duckdb'`, `sql` is returned unchanged.
    """
    cleaned = sql.strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    if not cleaned:
        return ""
    if mode == "duckdb":
        return cleaned

    pre = _preprocess_q_quotes(cleaned)

    # Support Oracle `ALTER TABLE t MODIFY (col VARCHAR2(50))`
    m_mod = _PRE_ALTER_MODIFY_RE.match(pre)
    if m_mod:
        tbl, col, typ = m_mod.group(1), m_mod.group(2), m_mod.group(3)
        pre = f"ALTER TABLE {tbl} ALTER COLUMN {col} TYPE {typ}"

    try:
        ast = sqlglot.parse_one(pre, read="oracle")
    except (ParseError, TokenError) as exc:
        line: int | None = None
        col: int | None = None
        errors = getattr(exc, "errors", None) or []
        if errors and isinstance(errors[0], dict):
            line = errors[0].get("line")
            col = errors[0].get("col")
        loc = f"（第 {line} 行，第 {col} 列）" if line else ""
        raise TranspileError(f"Oracle SQL 语法解析失败{loc}：{exc}", line=line, col=col) from exc

    try:
        transformed = _transform_oracle_ast(ast, schema=schema)
        return transformed.sql("duckdb")
    except TranspileError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise TranspileError(f"SQL 方言转换失败：{exc}") from exc

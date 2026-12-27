"""Visual data comparison: builds a FULL OUTER JOIN based comparison query."""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from decimal import Decimal, InvalidOperation

import pyarrow as pa

from .engine import Engine, EngineError, qi
from .dialect import TranspileError

STATUS_COL = "比对结果"
STATUSES = ["不一致", "仅左表", "仅右表", "一致"]

NUMERIC_PREFIX = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER",
                  "UBIGINT", "FLOAT", "DOUBLE", "DECIMAL", "REAL", "NUMERIC")
APPROX_PREFIX = ("FLOAT", "DOUBLE", "REAL")


def is_numeric(t: str) -> bool:
    return t.upper().startswith(NUMERIC_PREFIX)


def is_exact_numeric(t: str) -> bool:
    """Integer / DECIMAL types: compare exactly without routing through DOUBLE."""
    u = t.upper()
    return u.startswith(NUMERIC_PREFIX) and not u.startswith(APPROX_PREFIX)


def is_temporal(t: str) -> bool:
    return t.upper().startswith(("DATE", "TIMESTAMP"))


@dataclass
class CompareSpec:
    left: str = ""
    right: str = ""
    left_is_sql: bool = False
    right_is_sql: bool = False
    keys: list[tuple[str, str]] = field(default_factory=list)
    values: list[tuple[str, str]] = field(default_factory=list)
    tolerance: float = 0.0
    ignore_case: bool = False
    trim: bool = True
    null_as_zero: bool = False
    title: str = "数据比对"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["keys"] = [list(k) for k in self.keys]
        d["values"] = [list(v) for v in self.values]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "CompareSpec":
        s = cls()
        for k, v in d.items():
            if hasattr(s, k):
                setattr(s, k, v)
        s.keys = [tuple(k) for k in s.keys]
        s.values = [tuple(v) for v in s.values]
        return s


@dataclass
class CompareResult:
    table: pa.Table
    summary: dict[str, int]
    warnings: list[str]
    sql: str
    highlight: dict[str, str]     # value column -> flag column
    hidden: set[str]
    elapsed: float
    spec: CompareSpec


def source_sql(engine: Engine, text: str, is_sql: bool) -> str:
    text = text.strip().rstrip(";").strip()
    if not text:
        raise EngineError("请填写比对的数据来源。")
    if not is_sql:
        return f"SELECT * FROM {qi(text)}"
    try:
        return engine.translate(text)
    except TranspileError as e:
        raise EngineError(f"SQL 有误：{e}") from e


def _key_expr(col: str, typ: str, spec: CompareSpec) -> str:
    c = col
    tu = typ.upper()
    if is_numeric(tu):
        if tu.startswith(APPROX_PREFIX):
            # Approximate floats: keep the historical integral normalization (so 1.0 matches 1)
            e = (f"CASE WHEN {c} = trunc({c}) AND abs({c}) < 1e18 THEN CAST(CAST({c} AS HUGEINT) AS VARCHAR) "
                 f"ELSE CAST({c} AS VARCHAR) END")
        elif tu.startswith(("DECIMAL", "NUMERIC")):
            # Exact decimals: never route through DOUBLE (20-digit integers would collide)
            e = (f"CASE WHEN {c} = trunc({c}) THEN CAST(CAST({c} AS DECIMAL(38,0)) AS VARCHAR) "
                 f"ELSE rtrim(CAST({c} AS VARCHAR), '0') END")
        else:
            # Integer types: exact string rendering
            e = f"CAST({c} AS VARCHAR)"
    elif tu.startswith("DATE"):
        e = f"strftime({c}, '%Y-%m-%d')"
    elif tu.startswith("TIMESTAMP"):
        # Preserve microsecond precision; midnight timestamps still match DATE keys
        e = (f"CASE WHEN CAST({c} AS TIME) = TIME '00:00:00' THEN strftime({c}, '%Y-%m-%d') "
             f"ELSE strftime({c}, '%Y-%m-%d %H:%M:%S.%f') END")
    else:
        e = f"CAST({c} AS VARCHAR)"
        if spec.trim:
            e = f"trim({e})"
        if spec.ignore_case:
            e = f"upper({e})"
        e = f"NULLIF({e}, '')"
    return f"COALESCE({e}, '\u2400NULL')"


def _text_expr(col: str, typ: str, spec: CompareSpec) -> str:
    if is_numeric(typ) or is_temporal(typ):
        return _key_expr(col, typ, spec).replace("COALESCE(", "NULLIF(COALESCE(", 1) + ", '\u2400NULL')"
    e = f"CAST({col} AS VARCHAR)"
    if spec.trim:
        e = f"trim({e})"
    if spec.ignore_case:
        e = f"upper({e})"
    return f"NULLIF({e}, '')"


def _tol_decimal_sql(tol: float) -> str | None:
    """Exact DECIMAL literal for the tolerance so DECIMAL comparisons never go through DOUBLE."""
    if tol <= 0:
        return None
    try:
        d = Decimal(repr(float(tol)))
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d <= 0:
        return None
    s = format(d, "f")
    int_part, _, frac_part = s.partition(".")
    int_digits = len(int_part.lstrip("0")) or 1
    scale = len(frac_part)
    if scale > 30 or int_digits + scale > 38:
        return None
    return f"CAST('{s}' AS DECIMAL(38, {max(scale, 1)}))"


def _num_close(ln: str, rn: str, exact: bool, tol: float, tol_dec: str | None) -> str:
    """SQL condition: two non-NULL numeric expressions are within tolerance."""
    if exact and tol_dec is not None:
        return f"(abs(({ln}) - ({rn})) <= {tol_dec})"
    ld = f"CAST(({ln}) AS DOUBLE)"
    rd = f"CAST(({rn}) AS DOUBLE)"
    if exact:
        # Exact types with an unrepresentable tolerance literal: still use DOUBLE distance
        return f"(abs({ld} - {rd}) <= {tol!r})"
    # Approximate floats: only a tiny relative epsilon (never a fixed absolute slack)
    return f"(abs({ld} - {rd}) <= {tol!r} + 1e-12 * greatest(abs({ld}), abs({rd})))"


def _num_eq(ln: str, rn: str, exact: bool, tol: float, tol_dec: str | None) -> str:
    if tol <= 0:
        return f"(({ln}) IS NOT DISTINCT FROM ({rn}))"
    close = _num_close(ln, rn, exact, tol, tol_dec)
    return (
        f"((({ln}) IS NULL AND ({rn}) IS NULL) OR "
        f"(({ln}) IS NOT NULL AND ({rn}) IS NOT NULL AND {close}))"
    )


def run_compare(engine: Engine, spec: CompareSpec) -> CompareResult:
    t0 = time.perf_counter()
    if not spec.keys:
        raise EngineError("请至少设置一组关联键。")
    lsql = source_sql(engine, spec.left, spec.left_is_sql)
    rsql = source_sql(engine, spec.right, spec.right_is_sql)
    ltypes = {n.upper(): (n, t) for n, t in engine.describe_query(lsql)}
    rtypes = {n.upper(): (n, t) for n, t in engine.describe_query(rsql)}

    def lt(c):
        if c.upper() not in ltypes:
            raise EngineError(f"左侧数据中没有列：{c}")
        return ltypes[c.upper()]

    def rt(c):
        if c.upper() not in rtypes:
            raise EngineError(f"右侧数据中没有列：{c}")
        return rtypes[c.upper()]

    lk = [_key_expr("L." + qi(lt(a)[0]), lt(a)[1], spec) for a, _ in spec.keys]
    rk = [_key_expr("R." + qi(rt(b)[0]), rt(b)[1], spec) for _, b in spec.keys]

    warnings: list[str] = []
    with engine.lock:
        for side, sql, ks in (("左侧", lsql, lk), ("右侧", rsql, rk)):
            alias = "L" if side == "左侧" else "R"
            kx = ", ".join(ks)
            n, nd = engine.con.execute(
                f"SELECT count(*), count(DISTINCT ({kx})) FROM ({sql}) {alias}").fetchall()[0]
            if n != nd:
                warnings.append(f"{side}数据有 {n - nd} 行关联键重复（共 {n} 行），重复键会产生多对多匹配，"
                                f"建议先 GROUP BY 汇总。")

    out_cols: list[str] = [f"CASE WHEN L.__lp IS NULL THEN '仅右表' WHEN R.__rp IS NULL THEN '仅左表' "
                           f"WHEN NOT COALESCE(({{all_eq}}), FALSE) THEN '不一致' ELSE '一致' END AS {qi(STATUS_COL)}"]
    used = {STATUS_COL.upper()}

    def uniq(n):
        b, k = n, 1
        while n.upper() in used:
            k += 1
            n = f"{b}_{k}"
        used.add(n.upper())
        return n

    for a, b in spec.keys:
        la, lty = lt(a)
        rb, rty = rt(b)
        name = uniq(la if la.upper() == rb.upper() else f"{la}/{rb}")
        if lty == rty:
            out_cols.append(f"COALESCE(L.{qi(la)}, R.{qi(rb)}) AS {qi(name)}")
        else:
            out_cols.append(f"COALESCE(CAST(L.{qi(la)} AS VARCHAR), CAST(R.{qi(rb)} AS VARCHAR)) AS {qi(name)}")

    eqs: list[str] = []
    highlight: dict[str, str] = {}
    hidden: set[str] = set()
    tol = float(spec.tolerance or 0)
    tol_dec = _tol_decimal_sql(tol)
    for i, (a, b) in enumerate(spec.values):
        la, lty = lt(a)
        rb, rty = rt(b)
        lc, rc = f"L.{qi(la)}", f"R.{qi(rb)}"
        l_num, r_num = is_numeric(lty), is_numeric(rty)
        both_num = l_num and r_num
        mixed_num = (l_num and not r_num and not is_temporal(rty)) \
            or (r_num and not l_num and not is_temporal(lty))
        n_left = uniq(f"左_{la}")
        n_right = uniq(f"右_{rb}")
        out_cols.append(f"{lc} AS {qi(n_left)}")
        out_cols.append(f"{rc} AS {qi(n_right)}")
        if both_num:
            ln, rn = lc, rc
            if spec.null_as_zero:
                ln, rn = f"COALESCE({ln}, 0)", f"COALESCE({rn}, 0)"
            exact = is_exact_numeric(lty) and is_exact_numeric(rty)
            eq = _num_eq(ln, rn, exact, tol, tol_dec)
            diff_expr = f"({ln}) - ({rn})"
        elif mixed_num:
            # One side numeric, the other text: only text that parses as a number is compared
            # numerically; unparseable text is a real difference (never NULL-equals-NULL).
            num_expr, text_expr, num_type = (lc, rc, lty) if l_num else (rc, lc, rty)
            txt_raw = f"CAST({text_expr} AS VARCHAR)"
            txt_blank = f"({text_expr} IS NULL OR trim({txt_raw}) = '')"
            txt_dec = f"TRY_CAST(replace(trim({txt_raw}), ',', '') AS DECIMAL(38, 12))"
            unparseable = f"(NOT {txt_blank} AND {txt_dec} IS NULL)"
            if spec.null_as_zero:
                num_eff = f"COALESCE({num_expr}, 0)"
                txt_eff = f"CASE WHEN {txt_blank} THEN CAST(0 AS DECIMAL(38, 12)) ELSE {txt_dec} END"
            else:
                num_eff = num_expr
                txt_eff = f"CASE WHEN {txt_blank} THEN NULL ELSE {txt_dec} END"
            if is_exact_numeric(num_type):
                num_cmp = f"CAST({num_eff} AS DECIMAL(38, 12))"
                txt_cmp = txt_eff
                exact = True
            else:
                num_cmp = f"CAST({num_eff} AS DOUBLE)"
                txt_cmp = f"CAST({txt_eff} AS DOUBLE)"
                exact = False
            if tol <= 0:
                close = f"(({num_cmp}) IS NOT DISTINCT FROM ({txt_cmp}))"
            else:
                close = _num_close(num_cmp, txt_cmp, exact, tol, tol_dec)
            eq = (
                f"(NOT {unparseable} AND "
                f"((({num_eff}) IS NULL AND ({txt_eff}) IS NULL) OR "
                f"(({num_eff}) IS NOT NULL AND ({txt_eff}) IS NOT NULL AND {close})))"
            )
            diff_expr = f"(CAST({num_eff} AS DOUBLE) - CAST({txt_eff} AS DOUBLE))"
        else:
            eq = f"({_text_expr(lc, lty, spec)} IS NOT DISTINCT FROM {_text_expr(rc, rty, spec)})"
            diff_expr = None
        if diff_expr is not None:
            n_diff = uniq(f"差值_{la}")
            out_cols.append(f"{diff_expr} AS {qi(n_diff)}")
        flag = f"__diff_{i}"
        out_cols.append(f"(L.__lp IS NOT NULL AND R.__rp IS NOT NULL AND NOT COALESCE({eq}, FALSE)) AS {qi(flag)}")
        highlight[n_left] = flag
        highlight[n_right] = flag
        hidden.add(flag)
        eqs.append(eq)

    all_eq = " AND ".join(eqs) if eqs else "TRUE"
    out_cols[0] = out_cols[0].replace("{all_eq}", all_eq)
    on = " AND ".join(f"{a} = {b}" for a, b in zip(lk, rk))
    sql = (f"WITH L AS (SELECT *, TRUE AS __lp FROM ({lsql}) __l), "
           f"R AS (SELECT *, TRUE AS __rp FROM ({rsql}) __r)\n"
           f"SELECT {', '.join(out_cols)}\nFROM L FULL OUTER JOIN R ON {on}\n"
           f"ORDER BY CASE {qi(STATUS_COL)} WHEN '不一致' THEN 1 WHEN '仅左表' THEN 2 WHEN '仅右表' THEN 3 ELSE 4 END")
    try:
        tbl = engine.query_arrow(sql)
    except Exception as e:  # noqa: BLE001
        raise EngineError(f"比对执行失败：{e}") from e
    import pyarrow.compute as pc
    vc = pc.value_counts(tbl.column(STATUS_COL)).to_pylist() if tbl.num_rows else []
    summary = {s: 0 for s in STATUSES}
    for item in vc:
        summary[item["values"]] = item["counts"]
    return CompareResult(tbl, summary, warnings, sql, highlight, hidden, time.perf_counter() - t0, spec)

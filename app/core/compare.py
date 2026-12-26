"""Visual data comparison: builds a FULL OUTER JOIN based comparison query."""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict

import pyarrow as pa

from .engine import Engine, EngineError, qi
from .dialect import TranspileError

STATUS_COL = "比对结果"
STATUSES = ["不一致", "仅左表", "仅右表", "一致"]

NUMERIC_PREFIX = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER",
                  "UBIGINT", "FLOAT", "DOUBLE", "DECIMAL", "REAL", "NUMERIC")


def is_numeric(t: str) -> bool:
    return t.upper().startswith(NUMERIC_PREFIX)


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
    if is_numeric(typ):
        e = (f"CASE WHEN {c} = trunc({c}) AND abs({c}) < 1e18 THEN CAST(CAST({c} AS HUGEINT) AS VARCHAR) "
             f"ELSE CAST(CAST({c} AS DOUBLE) AS VARCHAR) END")
    elif typ.upper().startswith("DATE"):
        e = f"strftime({c}, '%Y-%m-%d')"
    elif typ.upper().startswith("TIMESTAMP"):
        e = (f"CASE WHEN CAST({c} AS TIME) = TIME '00:00:00' THEN strftime({c}, '%Y-%m-%d') "
             f"ELSE strftime({c}, '%Y-%m-%d %H:%M:%S') END")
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
    for i, (a, b) in enumerate(spec.values):
        la, lty = lt(a)
        rb, rty = rt(b)
        lc, rc = f"L.{qi(la)}", f"R.{qi(rb)}"
        numeric = (is_numeric(lty) and is_numeric(rty)) or (is_numeric(lty) and not is_temporal(rty)) \
            or (is_numeric(rty) and not is_temporal(lty))
        n_left = uniq(f"左_{la}")
        n_right = uniq(f"右_{rb}")
        out_cols.append(f"{lc} AS {qi(n_left)}")
        out_cols.append(f"{rc} AS {qi(n_right)}")
        if numeric:
            ln = lc if is_numeric(lty) else f"TRY_CAST(replace(trim(CAST({lc} AS VARCHAR)), ',', '') AS DOUBLE)"
            rn = rc if is_numeric(rty) else f"TRY_CAST(replace(trim(CAST({rc} AS VARCHAR)), ',', '') AS DOUBLE)"
            if spec.null_as_zero:
                ln, rn = f"COALESCE({ln}, 0)", f"COALESCE({rn}, 0)"
            if tol > 0:
                eq = (
                    f"((({ln}) IS NULL AND ({rn}) IS NULL) OR "
                    f"(({ln}) IS NOT NULL AND ({rn}) IS NOT NULL AND "
                    f"abs(CAST({ln} AS DOUBLE) - CAST({rn} AS DOUBLE)) <= {tol!r} + 1e-9))"
                )
            else:
                eq = f"(({ln}) IS NOT DISTINCT FROM ({rn}))"
            n_diff = uniq(f"差值_{la}")
            out_cols.append(f"({ln}) - ({rn}) AS {qi(n_diff)}")
        else:
            eq = f"({_text_expr(lc, lty, spec)} IS NOT DISTINCT FROM {_text_expr(rc, rty, spec)})"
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

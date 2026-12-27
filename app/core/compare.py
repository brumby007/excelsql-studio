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


_PLAIN_DEC_RE = r"^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)$"


def _canon_decimal_sql(s: str) -> str:
    """SQL expression canonicalizing a plain decimal literal string.

    Drops a leading '+', leading zeros in the integer part, trailing zeros in the
    fractional part, and normalizes '-0' to '0'. Two numeric values are equal iff their
    canonical strings match, which keeps full precision beyond DECIMAL(38, 18).
    """
    body = f"ltrim({s}, '+-')"
    trimmed = f"(CASE WHEN contains({body}, '.') THEN rtrim(rtrim({body}, '0'), '.') ELSE {body} END)"
    int_p = f"split_part({trimmed}, '.', 1)"
    frac_p = f"split_part({trimmed}, '.', 2)"
    int_n = f"COALESCE(NULLIF(regexp_replace({int_p}, '^0+', ''), ''), '0')"
    return (f"(CASE WHEN left({s}, 1) = '-' AND NOT ({int_n} = '0' AND {frac_p} = '') THEN '-' ELSE '' END"
            f" || {int_n} || CASE WHEN {frac_p} = '' THEN '' ELSE '.' || {frac_p} END)")


_SCI_DEC_RE = r"^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)[eE][+-]?[0-9]+$"
_MAX_SCI_EXP = 330


def _sci_to_plain_sql(c: str) -> str:
    """SQL expression yielding the plain-decimal form of text ``c`` (or NULL).

    Plain decimal strings pass through unchanged; scientific notation (``1e5``,
    ``-1.0e-3`` ...) is expanded digit-by-digit into a plain decimal string, so no
    value is ever rounded through DECIMAL(38, 18) before it is inspected. Exponents
    beyond +-330 (well past DOUBLE range) are left unexpanded.
    """
    low = f"lower({c})"
    mant = f"split_part({low}, 'e', 1)"
    expo = f"TRY_CAST(split_part({low}, 'e', 2) AS INTEGER)"
    body = f"ltrim({mant}, '+-')"
    ip = f"split_part({body}, '.', 1)"
    fp = f"CASE WHEN contains({body}, '.') THEN split_part({body}, '.', 2) ELSE '' END"
    digits = f"({ip} || {fp})"
    sign = f"CASE WHEN left({mant}, 1) = '-' THEN '-' ELSE '' END"
    pos = f"(length({ip}) + {expo})"
    expanded = (
        f"CASE WHEN {expo} IS NULL OR abs({expo}) > {_MAX_SCI_EXP} THEN NULL "
        f"WHEN {pos} <= 0 THEN {sign} || '0.' || repeat('0', -({pos})) || {digits} "
        f"WHEN {pos} >= length({digits}) THEN {sign} || {digits} || repeat('0', {pos} - length({digits})) "
        f"ELSE {sign} || left({digits}, {pos}) || '.' || substr({digits}, {pos} + 1) END"
    )
    return (f"(CASE WHEN regexp_matches({c}, '{_PLAIN_DEC_RE}') THEN {c} "
            f"WHEN regexp_matches({c}, '{_SCI_DEC_RE}') THEN {expanded} ELSE NULL END)")


def _dec_frac_len_sql(c: str) -> str:
    return (f"(CASE WHEN {c} IS NULL THEN NULL WHEN contains({c}, '.') "
            f"THEN length(split_part(ltrim({c}, '-'), '.', 2)) ELSE 0 END)")


def _dec_digits_sql(c: str) -> str:
    return f"replace(ltrim({c}, '-'), '.', '')"


def _tol_floor_sql(tol: float, scale_expr: str) -> str:
    """SQL string expression: floor(tol * 10^scale_expr) as a digit string."""
    try:
        d = Decimal(repr(float(tol)))
    except (InvalidOperation, ValueError):
        return "'0'"
    if not d.is_finite() or d <= 0:
        return "'0'"
    int_p, _, frac_p = format(d, "f").partition(".")
    frac_p = frac_p.rstrip("0")
    digits = (int_p + frac_p).lstrip("0") or "0"
    f_len = len(frac_p)
    if f_len == 0:
        return f"('{digits}' || repeat('0', {scale_expr}))"
    return (f"(CASE WHEN {scale_expr} >= {f_len} THEN '{digits}' || repeat('0', {scale_expr} - {f_len}) "
            f"ELSE COALESCE(NULLIF(left('{digits}', "
            f"greatest(0, {len(digits)} - ({f_len} - {scale_expr}))), ''), '0') END)")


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
    # Columns already present in either source. Generated helper / flag columns must never
    # collide with them: DuckDB would rename the duplicate, and later layers referencing
    # the un-renamed name would silently bind to the user's column instead.
    source_names = set(ltypes) | set(rtypes)
    helper_prefix = "__h_"
    _hp_n = 2
    while any(n.startswith(helper_prefix.upper()) for n in source_names):
        helper_prefix = f"__h{_hp_n}_"
        _hp_n += 1

    def _free_flag(base: str) -> str:
        name, k = base, 2
        while name.upper() in source_names:
            name, k = f"{base}{k}", k + 1
        return name

    lp_flag = _free_flag("__lp")
    rp_flag = _free_flag("__rp")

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

    out_cols: list[str] = [f"CASE WHEN L.{lp_flag} IS NULL THEN '仅右表' WHEN R.{rp_flag} IS NULL THEN '仅左表' "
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
    # Helper columns for mixed numeric/text comparison, grouped by dependency depth so
    # each layer is a real column of a nested subquery (never re-evaluated / inlined).
    l_layers: list[list[str]] = [[] for _ in range(5)]
    r_layers: list[list[str]] = [[] for _ in range(5)]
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
            # Precision model (no silent rounding):
            #   * Text is normalised to a plain decimal string first: plain literals pass
            #     through and scientific notation is expanded exactly (no DECIMAL cast), so
            #     '1.0000000000000000001e0' or '-1e-30' keep every digit.
            #   * Exact equality: canonical decimal strings (sign / leading & trailing zeros
            #     normalised) must match character for character; when both sides are
            #     canonical and differ the values differ, regardless of tolerance.
            #   * Tolerance: both canonical strings are scaled by 10^S (S = max fractional
            #     digits) into exact integers that fit HUGEINT (<= 38 digits) and compared
            #     with floor(tol * 10^S) using pure integer arithmetic. The scale adapts to
            #     the data, so wide decimals (e.g. 25 integer digits) never overflow and
            #     never silently fall back to DOUBLE.
            #   * DOUBLE is only the last resort for non-decimal text or >38-digit values.
            # Per-row parsing helpers are extra columns in the L/R CTEs, computed once.
            num_col = la if l_num else rb
            text_col = rb if l_num else la
            num_type = lty if l_num else rty
            n_side, t_side = ("L", "R") if l_num else ("R", "L")
            nq, tq = qi(num_col), qi(text_col)

            def _raw(side: str, tag: str, expr: str, depth: int, idx: int = i) -> str:
                name = qi(f"{helper_prefix}{idx}_{tag}")
                (r_layers if side == "R" else l_layers)[depth].append(f"{expr} AS {name}")
                return name

            def _out(side: str, raw: str) -> str:
                return f"{side}.{raw}"

            t_raw = f"CAST({tq} AS VARCHAR)"
            t_blank = _raw(t_side, "blank", f"({tq} IS NULL OR trim({t_raw}) = '')", 0)
            t_clean = _raw(t_side, "clean", f"replace(trim({t_raw}), ',', '')", 0)
            t_parse = _raw(t_side, "parse", _sci_to_plain_sql(t_clean), 1)
            t_canon = _raw(t_side, "canon",
                           f"(CASE WHEN {t_parse} IS NOT NULL THEN {_canon_decimal_sql(t_parse)} ELSE NULL END)", 2)
            t_dbl = _raw(t_side, "dbl", f"TRY_CAST({t_clean} AS DOUBLE)", 1)
            n_eff_unq = f"COALESCE({nq}, 0)" if spec.null_as_zero else nq
            n_eff = f"COALESCE({n_side}.{nq}, 0)" if spec.null_as_zero else f"{n_side}.{nq}"
            n_dbl = _raw(n_side, "dbl", f"CAST({n_eff_unq} AS DOUBLE)", 0)
            if spec.null_as_zero:
                zero_dbl, zero_txt = "CAST(0 AS DOUBLE)", "'0'"
                t_eff_isnull = "FALSE"
            else:
                zero_dbl, zero_txt = "CAST(NULL AS DOUBLE)", "NULL"
                t_eff_isnull = _out(t_side, t_blank)
            t_blank_o, t_parse_o, t_dbl_o, n_dbl_o = (
                _out(t_side, t_blank), _out(t_side, t_parse), _out(t_side, t_dbl), _out(n_side, n_dbl))
            t_dbl_eff = f"(CASE WHEN {t_blank_o} THEN {zero_dbl} ELSE {t_dbl_o} END)"
            if is_exact_numeric(num_type):
                t_ceff = _raw(t_side, "ceff", f"(CASE WHEN {t_blank} THEN {zero_txt} ELSE {t_canon} END)", 3)
                n_canon = _raw(n_side, "canon", _canon_decimal_sql(f"CAST({n_eff_unq} AS VARCHAR)"), 0)
                n_fl = _raw(n_side, "fl", _dec_frac_len_sql(n_canon), 4)
                n_dg = _raw(n_side, "dg", _dec_digits_sql(n_canon), 4)
                t_fl = _raw(t_side, "fl", _dec_frac_len_sql(t_ceff), 4)
                t_dg = _raw(t_side, "dg", _dec_digits_sql(t_ceff), 4)
                # Scientific notation beyond the expansion limit (|exp| > 330) is a non-zero
                # value far outside every exact numeric range; it cannot equal a numeric
                # value, so tolerance 0 must not fall through to DOUBLE (where it underflows
                # to 0.0 and matches 0). Zero mantissas ('0e-400') are genuinely zero.
                t_far = _raw(
                    t_side, "far",
                    f"({t_parse} IS NULL AND regexp_matches({t_clean}, '{_SCI_DEC_RE}') "
                    f"AND regexp_matches(split_part(lower({t_clean}), 'e', 1), '[1-9]'))", 2)
                t_ceff_o, n_canon_o = _out(t_side, t_ceff), _out(n_side, n_canon)
                n_fl_o, n_dg_o = _out(n_side, n_fl), _out(n_side, n_dg)
                t_fl_o, t_dg_o = _out(t_side, t_fl), _out(t_side, t_dg)
                t_far_o = _out(t_side, t_far)
                t_parseable = f"({t_parse_o} IS NOT NULL OR {t_dbl_o} IS NOT NULL)"
                unparseable = f"(NOT {t_blank_o} AND NOT {t_parseable})"
                both_canon = f"({n_canon_o} IS NOT NULL AND {t_ceff_o} IS NOT NULL)"
                both_same = f"({both_canon} AND {n_canon_o} = {t_ceff_o})"
                scale = f"greatest({n_fl_o}, {t_fl_o})"
                # Scaled integers may use up to 38 digits. Same-sign subtraction always
                # fits HUGEINT; opposite-sign values can reach ~2e38 (over the 1.70e38
                # limit), so the distance check below never subtracts them directly.
                scale_ok = (f"(length({n_dg_o}) + ({scale} - {n_fl_o}) <= 38 "
                            f"AND length({t_dg_o}) + ({scale} - {t_fl_o}) <= 38)")

                def _scaled(canon: str, dg: str, fl: str) -> str:
                    digits = f"{dg} || repeat('0', {scale} - {fl})"
                    return (f"(CASE WHEN left({canon}, 1) = '-' THEN -CAST({digits} AS HUGEINT) "
                            f"ELSE CAST({digits} AS HUGEINT) END)")

                if tol > 0:
                    dbl_close = f"(abs(({n_dbl_o}) - ({t_dbl_eff})) <= {tol!r})"
                    kstr = _tol_floor_sql(tol, scale)
                    k = f"CAST({kstr} AS HUGEINT)"
                    n_sc = _scaled(n_canon_o, n_dg_o, n_fl_o)
                    t_sc = _scaled(t_ceff_o, t_dg_o, t_fl_o)
                    exact_ok = f"({both_canon} AND {scale_ok})"
                    # Same-sign subtraction never overflows HUGEINT; opposite-sign distances
                    # (|a| + |b|, up to ~2e38) are checked by rearranging into sums that stay
                    # inside the 38-digit range instead of subtracting the two values.
                    exact_cmp = (
                        f"(CASE WHEN length({kstr}) >= 39 THEN TRUE "
                        f"WHEN ({n_sc} >= 0) = ({t_sc} >= 0) "
                        f"THEN abs(({n_sc}) - ({t_sc})) <= {k} "
                        f"WHEN {n_sc} >= 0 THEN (({n_sc}) <= {k} AND -({t_sc}) <= {k} - ({n_sc})) "
                        f"ELSE (-({n_sc}) <= {k} AND ({t_sc}) <= {k} + ({n_sc})) END)")
                    close = (f"(CASE WHEN {both_same} THEN TRUE "
                             f"WHEN {exact_ok} THEN {exact_cmp} "
                             f"ELSE {dbl_close} END)")
                else:
                    dbl_close = f"(({n_dbl_o}) IS NOT DISTINCT FROM ({t_dbl_eff}))"
                    close = (f"(CASE WHEN {both_same} THEN TRUE "
                             f"WHEN {both_canon} THEN FALSE "
                             f"WHEN {t_far_o} THEN FALSE "
                             f"ELSE {dbl_close} END)")
            else:
                # Approximate numeric column: compare as DOUBLE, tolerate a tiny relative epsilon
                unparseable = f"(NOT {t_blank_o} AND {t_dbl_o} IS NULL)"
                if tol <= 0:
                    close = f"({n_dbl_o} IS NOT DISTINCT FROM {t_dbl_eff})"
                else:
                    close = _num_close(n_dbl_o, t_dbl_eff, False, tol, tol_dec)
            eq = (
                f"(NOT {unparseable} AND "
                f"((({n_eff}) IS NULL AND {t_eff_isnull}) OR "
                f"(({n_eff}) IS NOT NULL AND NOT ({t_eff_isnull}) AND {close})))"
            )
            diff_expr = f"(CAST({n_eff} AS DOUBLE) - {t_dbl_eff})"
        else:
            eq = f"({_text_expr(lc, lty, spec)} IS NOT DISTINCT FROM {_text_expr(rc, rty, spec)})"
            diff_expr = None
        if diff_expr is not None:
            n_diff = uniq(f"差值_{la}")
            out_cols.append(f"{diff_expr} AS {qi(n_diff)}")
        flag = uniq(f"__diff_{i}")
        out_cols.append(f"(L.{lp_flag} IS NOT NULL AND R.{rp_flag} IS NOT NULL AND "
                        f"NOT COALESCE({eq}, FALSE)) AS {qi(flag)}")
        highlight[n_left] = flag
        highlight[n_right] = flag
        hidden.add(flag)
        eqs.append(eq)

    all_eq = " AND ".join(eqs) if eqs else "TRUE"
    out_cols[0] = out_cols[0].replace("{all_eq}", all_eq)
    on = " AND ".join(f"{a} = {b}" for a, b in zip(lk, rk))

    def _side_sql(src: str, layers: list[list[str]], flag: str) -> str:
        sql = f"(SELECT * FROM ({src}) __src)"
        for depth, layer in enumerate(layers):
            if layer:
                sql = f"(SELECT *, {', '.join(layer)} FROM {sql} __d{depth})"
        return f"SELECT *, TRUE AS {flag} FROM {sql} __s"

    l_sel = _side_sql(lsql, l_layers, lp_flag)
    r_sel = _side_sql(rsql, r_layers, rp_flag)
    sql = (f"WITH L AS ({l_sel}), "
           f"R AS ({r_sel})\n"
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

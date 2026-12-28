"""Column type conversion helpers: labels, DuckDB type mapping and conversion SQL.

Excel columns that look like numbers are frequently stored as text (mixed cells,
leading spaces, "1,234.50", "¥88", full-width digits...).  Because the loader keeps
such columns as VARCHAR, ``SELECT SUM(xxx)`` fails with a binder error.  The helpers
here build the DuckDB expressions used by ``Engine.analyze_column_type`` /
``Engine.change_column_type`` to convert a column to the type the user picked.

Conversion is always safe: ``TRY_CAST`` is used everywhere, so values that cannot be
converted become NULL (the engine reports how many rows and which sample values).
"""
from __future__ import annotations

TARGETS: dict[str, str] = {
    "TEXT": "文本",
    "INTEGER": "整数",
    "DECIMAL": "数值（精确小数）",
    "DOUBLE": "数值（浮点）",
    "DATE": "日期",
    "TIMESTAMP": "时间",
    "BOOLEAN": "布尔",
}
TARGET_ORDER: list[str] = ["TEXT", "INTEGER", "DECIMAL", "DOUBLE", "DATE", "TIMESTAMP", "BOOLEAN"]
NUMERIC_TARGETS: set[str] = {"INTEGER", "DECIMAL", "DOUBLE"}

# Full-width digits / signs / dot / comma / space -> half-width counterparts (same length!).
_FW_FROM = "０１２３４５６７８９．＋－，　"
_FW_TO = "0123456789.+-, "


def is_text_type(duck_type: str) -> bool:
    u = (duck_type or "").upper()
    return u.startswith(("VARCHAR", "CHAR", "TEXT", "STRING"))


def kind_of_duck_type(duck_type: str) -> str:
    """Best matching TARGETS key for a DuckDB data type ('' when unknown)."""
    u = (duck_type or "").upper()
    if is_text_type(u):
        return "TEXT"
    if u.startswith(("TIMESTAMP", "DATETIME")):
        return "TIMESTAMP"
    if u.startswith("DATE"):
        return "DATE"
    if u.startswith("BOOL"):
        return "BOOLEAN"
    if u.startswith(("DECIMAL", "NUMERIC")):
        return "DECIMAL"
    if u.startswith(("DOUBLE", "FLOAT", "REAL")):
        return "DOUBLE"
    if u.startswith(("BIGINT", "INTEGER", "SMALLINT", "TINYINT", "HUGEINT", "INT", "UBIGINT", "UINTEGER", "UTINYINT", "USMALLINT")):
        return "INTEGER"
    return ""


def friendly_type(duck_type: str) -> str:
    """'DECIMAL(38,2)' -> '数值（精确小数） (DECIMAL(38,2))'."""
    k = kind_of_duck_type(duck_type)
    return f"{TARGETS[k]} ({duck_type})" if k else str(duck_type)


def same_type(a: str, b: str) -> bool:
    return a.replace(" ", "").upper() == b.replace(" ", "").upper()


def clean_text_sql(expr: str) -> str:
    """Normalise numeric text; '' -> NULL.

    Full-width digits/signs are converted to half-width.  Currency symbols and the
    Chinese unit marks 元/圆 are only stripped at the *ends* of the value ("¥1,000",
    "12.5元"), never from the middle - otherwise dirty values such as '1元2' or
    '1$2' would be silently glued into 12/23.  Thousand separators (comma or space)
    are removed only when the whole string follows digit-grouping rules
    ('1,234.50', '1 234'); anything else is returned untouched so that the strict
    numeric regexes reject it and the caller reports it as a failed value.
    """
    t = f"trim(translate(CAST({expr} AS VARCHAR), '{_FW_FROM}', '{_FW_TO}'))"
    s = (
        f"trim(regexp_replace(regexp_replace({t}, '^[¥￥$]+\\s*', ''), "
        f"'\\s*[元圆¥￥$]+$', ''))"
    )
    grouped = r"^[+-]?[0-9]{1,3}([ ,][0-9]{3})+(\.[0-9]+)?([eE][+-]?[0-9]+)?$"
    return (
        "CASE WHEN {s} = '' THEN NULL "
        "WHEN regexp_matches({s}, '{grouped}') THEN regexp_replace({s}, '[ ,]', '', 'g') "
        "ELSE {s} END"
    ).format(s=s, grouped=grouped)


def clean_date_sql(expr: str) -> str:
    """Trimmed text with Chinese date units normalised ('2024年1月5日' -> '2024-1-5'); '' -> NULL."""
    return (
        "nullif(trim(regexp_replace(translate(CAST({e} AS VARCHAR), '年月', '--'), '[日号]', '', 'g')), '')"
    ).format(e=expr)


def decimal_scale_sql(expr: str, src_is_text: bool) -> str:
    """SQL aggregate returning the max number of fractional digits needed (NULL when nothing parses).

    Scientific notation ('1e-19', '1.50e-3') is handled analytically from the mantissa and
    exponent instead of being rounded through DECIMAL(38,18) - the old approach turned
    '1e-19' into 0.000000000000000000 and silently picked scale 0.
    """
    c = clean_text_sql(expr) if src_is_text else f"nullif(trim(CAST({expr} AS VARCHAR)), '')"
    low = f"lower({c})"
    mant = f"split_part({low}, 'e', 1)"
    exp_raw = f"split_part({low}, 'e', 2)"
    exp = (
        f"coalesce(TRY_CAST({exp_raw} AS INTEGER), "
        f"CASE WHEN {exp_raw} LIKE '-%' THEN -999999 ELSE 999999 END)"
    )
    return (
        "max(CASE WHEN {c} IS NULL THEN NULL "
        "WHEN regexp_matches({c}, '^[+-]?[0-9]+(\\.[0-9]+)?$') THEN coalesce(length(split_part({c}, '.', 2)), 0) "
        "WHEN regexp_matches({c}, '^[+-]?[0-9]+(\\.[0-9]+)?[eE][+-]?[0-9]+$') THEN "
        "greatest(0, length(rtrim(split_part({mant}, '.', 2), '0')) - {exp}) "
        "ELSE NULL END)"
    ).format(c=c, mant=mant, exp=exp)


def convert_sql(
    expr: str,
    src_is_text: bool,
    target: str,
    scale: int | None = None,
    clean_expr: str | None = None,
) -> str:
    """DuckDB expression converting `expr` to `target` (TRY_CAST based, never raises).

    ``clean_expr`` lets the engine pass an already-cleaned column reference (computed once
    in a subquery) instead of re-evaluating ``clean_text_sql(expr)`` in every branch.
    """
    if target == "TEXT":
        return f"CAST({expr} AS VARCHAR)"

    if src_is_text:
        c = clean_expr if clean_expr is not None else clean_text_sql(expr)
        if target == "INTEGER":
            return (
                f"CASE WHEN {c} IS NULL THEN NULL "
                f"WHEN regexp_matches({c}, '^[+-]?[0-9]+(\\.[0]+)?$') THEN TRY_CAST({c} AS BIGINT) "
                f"WHEN regexp_matches({c}, '^[+-]?[0-9]+(\\.[0-9]+)?[eE][+-]?[0-9]+$') THEN "
                f"CASE WHEN TRY_CAST({c} AS DOUBLE) = floor(TRY_CAST({c} AS DOUBLE)) "
                f"THEN TRY_CAST({c} AS BIGINT) ELSE NULL END "
                f"ELSE NULL END"
            )
        if target == "DECIMAL":
            return f"TRY_CAST({c} AS DECIMAL(38, {int(scale or 0)}))"
        if target == "DOUBLE":
            return f"TRY_CAST({c} AS DOUBLE)"
        if target == "DATE":
            d = clean_date_sql(expr)
            return (
                f"COALESCE(TRY_CAST({d} AS DATE), "
                f"CAST(TRY_STRPTIME({d}, '%Y%m%d') AS DATE), "
                f"CAST(TRY_STRPTIME({d}, '%Y%m%d%H%M%S') AS DATE))"
            )
        if target == "TIMESTAMP":
            d = clean_date_sql(expr)
            return (
                f"COALESCE(TRY_CAST({d} AS TIMESTAMP), "
                f"TRY_STRPTIME({d}, '%Y%m%d'), "
                f"TRY_STRPTIME({d}, '%Y%m%d%H%M%S'))"
            )
        if target == "BOOLEAN":
            t = f"upper(trim(CAST({expr} AS VARCHAR)))"
            return (
                f"CASE WHEN {t} IN ('TRUE','T','YES','Y','是','1','真') THEN TRUE "
                f"WHEN {t} IN ('FALSE','F','NO','N','否','0','假') THEN FALSE ELSE NULL END"
            )
    else:
        if target == "INTEGER":
            return f"TRY_CAST({expr} AS BIGINT)"
        if target == "DECIMAL":
            return f"TRY_CAST({expr} AS DECIMAL(38, {int(scale or 0)}))"
        if target == "DOUBLE":
            return f"TRY_CAST({expr} AS DOUBLE)"
        if target == "DATE":
            return f"TRY_CAST({expr} AS DATE)"
        if target == "TIMESTAMP":
            return f"TRY_CAST({expr} AS TIMESTAMP)"
        if target == "BOOLEAN":
            return f"TRY_CAST({expr} AS BOOLEAN)"
    raise ValueError(f"unknown target type: {target}")

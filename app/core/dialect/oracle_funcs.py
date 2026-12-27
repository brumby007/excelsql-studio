"""DuckDB macros and helper tables implementing Oracle built-in functions.

All runtime functions are defined as native DuckDB SQL macros (zero Python UDF
call overhead, zero numpy dependency, vectorized C++ execution on 1M+ rows).
"""
from __future__ import annotations

import re

QUARTER_PLACEHOLDER = "{__ORA_Q__}"

# Ordered longest-first so HH24 matches before HH, MONTH before MON, etc.
_DATE_TOKENS: list[tuple[str, str]] = [
    ("SYYYY", "%Y"),
    ("YYYY", "%Y"),
    ("RRRR", "%Y"),
    ("MONTH", "%B"),
    ("HH24", "%H"),
    ("HH12", "%I"),
    ("FF6", "%f"),
    ("FF3", "%g"),
    ("MON", "%b"),
    ("DDD", "%j"),
    ("DAY", "%A"),
    ("YY", "%y"),
    ("RR", "%y"),
    ("MM", "%m"),
    ("DD", "%d"),
    ("DY", "%a"),
    ("HH", "%I"),
    ("MI", "%M"),
    ("SS", "%S"),
    ("FF", "%f"),
    ("AM", "%p"),
    ("PM", "%p"),
    ("A.M.", "%p"),
    ("P.M.", "%p"),
    ("IW", "%V"),
    ("WW", "%W"),
    ("D", "%w"),
    ("Q", QUARTER_PLACEHOLDER),
]

_TOKEN_RE = re.compile(
    r'"([^"]*)"|FM|FX|' + "|".join(re.escape(k) for k, _ in _DATE_TOKENS),
    re.IGNORECASE,
)
_TOKEN_MAP = {k.upper(): v for k, v in _DATE_TOKENS}


def oracle_date_fmt_to_strftime(fmt: str) -> str:
    """Translate an Oracle DATE/TIMESTAMP format mask into DuckDB strftime/strptime."""
    if "%" in fmt:
        # SQLGlot may pre-convert YYYY/MM/DD to %Y/%m/%d while leaving "年"/"月" quotes and Q intact
        out_pre: list[str] = []
        i = 0
        n = len(fmt)
        while i < n:
            ch = fmt[i]
            if ch == '"':
                end_q = fmt.find('"', i + 1)
                if end_q == -1:
                    lit = fmt[i + 1:]
                    i = n
                else:
                    lit = fmt[i + 1:end_q]
                    i = end_q + 1
                out_pre.append(lit.replace("%", "%%"))
            elif ch == "%" and i + 1 < n:
                out_pre.append(fmt[i:i + 2])
                i += 2
            elif ch in ("Q", "q") and (i == 0 or not fmt[i - 1].isalpha()) and (i + 1 >= n or not fmt[i + 1].isalpha()):
                out_pre.append(QUARTER_PLACEHOLDER)
                i += 1
            else:
                out_pre.append(ch)
                i += 1
        return "".join(out_pre)

    out: list[str] = []
    pos = 0
    while pos < len(fmt):
        m = _TOKEN_RE.match(fmt, pos)
        if m:
            if m.group(1) is not None:
                out.append(m.group(1).replace("%", "%%"))
            else:
                tok = m.group(0).upper()
                if tok not in ("FM", "FX"):
                    out.append(_TOKEN_MAP[tok])
            pos = m.end()
        else:
            ch = fmt[pos]
            out.append("%%" if ch == "%" else ch)
            pos += 1
    return "".join(out)


def oracle_trunc_unit(unit: str) -> str:
    """Normalize an Oracle TRUNC/ROUND date unit string to DuckDB date_trunc unit."""
    u = (unit or "DD").strip().upper()
    if u in ("YYYY", "SYYYY", "YEAR", "SYEAR", "YYY", "YY", "Y", "RRRR", "RR"):
        return "year"
    if u in ("Q", "QUARTER"):
        return "quarter"
    if u in ("MM", "MON", "MONTH", "RM"):
        return "month"
    if u in ("IW", "WW", "W"):
        return "week"
    if u in ("DAY", "DY", "D"):
        return "week"
    if u in ("DD", "DDD", "J"):
        return "day"
    if u in ("HH", "HH24", "HH12"):
        return "hour"
    if u in ("MI", "MINUTE"):
        return "minute"
    if u in ("SS", "SECOND"):
        return "second"
    return "day"


def parse_oracle_num_fmt(fmt: str) -> tuple[bool, bool, int, int]:
    """Parse an Oracle TO_CHAR numeric mask like 'FM999,999,990.00' or '0000'.

    Returns (fm_trim, has_comma, zero_pad_int_width, decimal_places).
    """
    s = fmt.strip()
    fm = s.upper().startswith("FM")
    if fm:
        s = s[2:]
    has_comma = "," in s
    s_clean = s.replace(",", "").replace("$", "").replace("L", "").replace("S", "").replace("MI", "")
    if "." in s_clean:
        int_part, dec_part = s_clean.split(".", 1)
    else:
        int_part, dec_part = s_clean, ""
    decimals = sum(1 for c in dec_part if c in ("0", "9"))
    first_zero = int_part.find("0")
    zero_width = (len(int_part) - first_zero) if first_zero >= 0 else 0
    return fm, has_comma, zero_width, decimals


def parse_oracle_to_number_mask(fmt: str) -> tuple[int, int] | None:
    """Parse a 2nd-argument Oracle TO_NUMBER mask into (int_digits, dec_digits), or None if unsupported."""
    s = fmt.strip().upper()
    if s.startswith("FM"):
        s = s[2:]
    for tok in ("MI", "PR", "$", "L", "S", "G", ",", "U", "C"):
        s = s.replace(tok, "")
    s = s.replace("D", ".")
    if not s or s.count(".") > 1:
        return None
    if any(c not in ("0", "9", ".") for c in s):
        return None
    int_part, dec_part = s.split(".", 1) if "." in s else (s, "")
    int_digits = sum(1 for c in int_part if c in ("0", "9"))
    dec_digits = sum(1 for c in dec_part if c in ("0", "9"))
    if int_digits + dec_digits == 0:
        return None
    return int_digits, dec_digits


_MACROS_SQL = r"""
CREATE TABLE IF NOT EXISTS dual (dummy VARCHAR);
DELETE FROM dual;
INSERT INTO dual VALUES ('X');

-- Null & conditional helpers
CREATE OR REPLACE MACRO nvl(a, b) AS COALESCE(a, b);
CREATE OR REPLACE MACRO nvl2(a, b, c) AS CASE WHEN a IS NOT NULL THEN b ELSE c END;

-- Null-safe Oracle concatenation ('a' || NULL = 'a', NULL || NULL = NULL)
CREATE OR REPLACE MACRO ora_concat(a, b) AS (
    CASE
        WHEN a IS NULL AND b IS NULL THEN NULL
        ELSE NULLIF(COALESCE(CAST(a AS VARCHAR), '') || COALESCE(CAST(b AS VARCHAR), ''), '')
    END
);

-- SUBSTR with Oracle 0-as-1, negative start, <=0 length -> NULL, '' -> NULL
CREATE OR REPLACE MACRO ora_substr(s, pos) AS (
    CASE
        WHEN s IS NULL OR pos IS NULL THEN NULL
        WHEN CAST(pos AS BIGINT) >= 0 THEN
            NULLIF(substring(CAST(s AS VARCHAR), greatest(1, CAST(pos AS BIGINT))), '')
        WHEN length(CAST(s AS VARCHAR)) + CAST(pos AS BIGINT) + 1 < 1 THEN NULL
        ELSE
            NULLIF(substring(CAST(s AS VARCHAR), length(CAST(s AS VARCHAR)) + CAST(pos AS BIGINT) + 1), '')
    END
), (s, pos, n) AS (
    CASE
        WHEN s IS NULL OR pos IS NULL OR n IS NULL OR CAST(n AS BIGINT) <= 0 THEN NULL
        WHEN CAST(pos AS BIGINT) >= 0 THEN
            NULLIF(substring(CAST(s AS VARCHAR), greatest(1, CAST(pos AS BIGINT)), CAST(n AS BIGINT)), '')
        WHEN length(CAST(s AS VARCHAR)) + CAST(pos AS BIGINT) + 1 < 1 THEN NULL
        ELSE
            NULLIF(substring(CAST(s AS VARCHAR), length(CAST(s AS VARCHAR)) + CAST(pos AS BIGINT) + 1, CAST(n AS BIGINT)), '')
    END
);

CREATE OR REPLACE MACRO ora_substrb(s, pos) AS ora_substr(s, pos),
                        (s, pos, n) AS ora_substr(s, pos, n);

-- INSTR with 2, 3, or 4 args (positive & negative start position, Nth occurrence)
CREATE OR REPLACE MACRO ora_instr(s, sub, pos := 1, occ := 1) AS (
    CASE
        WHEN s IS NULL OR sub IS NULL OR pos IS NULL OR occ IS NULL THEN NULL
        WHEN CAST(pos AS BIGINT) = 0 OR CAST(occ AS BIGINT) < 1 THEN 0
        WHEN CAST(pos AS BIGINT) = 1 AND CAST(occ AS BIGINT) = 1 THEN
            strpos(CAST(s AS VARCHAR), CAST(sub AS VARCHAR))
        WHEN CAST(pos AS BIGINT) > 0 THEN COALESCE(
            list_extract(
                list_filter(
                    range(
                        CAST(pos AS BIGINT),
                        greatest(CAST(pos AS BIGINT), length(CAST(s AS VARCHAR)) - length(CAST(sub AS VARCHAR)) + 2)
                    ),
                    lambda i: substring(CAST(s AS VARCHAR), i, length(CAST(sub AS VARCHAR))) = CAST(sub AS VARCHAR)
                ),
                CAST(occ AS BIGINT)
            ),
            0
        )
        ELSE COALESCE(
            list_extract(
                list_reverse(
                    list_filter(
                        range(1, greatest(1, length(CAST(s AS VARCHAR)) + CAST(pos AS BIGINT) + 2)),
                        lambda i: substring(CAST(s AS VARCHAR), i, length(CAST(sub AS VARCHAR))) = CAST(sub AS VARCHAR)
                    )
                ),
                CAST(occ AS BIGINT)
            ),
            0
        )
    END
);

CREATE OR REPLACE MACRO ora_instrb(s, sub, pos := 1, occ := 1) AS ora_instr(s, sub, pos, occ);

-- String length, padding, trimming, replacement, translation, case
CREATE OR REPLACE MACRO ora_length(s) AS (
    CASE WHEN s IS NULL OR CAST(s AS VARCHAR) = '' THEN NULL ELSE length(CAST(s AS VARCHAR)) END
);
CREATE OR REPLACE MACRO ora_lengthb(s) AS (
    CASE WHEN s IS NULL OR CAST(s AS VARCHAR) = '' THEN NULL ELSE octet_length(encode(CAST(s AS VARCHAR))) END
);

CREATE OR REPLACE MACRO ora_lpad(s, n, pad := ' ') AS (
    CASE
        WHEN s IS NULL OR n IS NULL OR pad IS NULL OR CAST(n AS INTEGER) <= 0 OR CAST(pad AS VARCHAR) = '' THEN NULL
        WHEN length(CAST(s AS VARCHAR)) >= CAST(n AS INTEGER) THEN substring(CAST(s AS VARCHAR), 1, CAST(n AS INTEGER))
        ELSE lpad(CAST(s AS VARCHAR), CAST(n AS INTEGER), CAST(pad AS VARCHAR))
    END
);

CREATE OR REPLACE MACRO ora_rpad(s, n, pad := ' ') AS (
    CASE
        WHEN s IS NULL OR n IS NULL OR pad IS NULL OR CAST(n AS INTEGER) <= 0 OR CAST(pad AS VARCHAR) = '' THEN NULL
        WHEN length(CAST(s AS VARCHAR)) >= CAST(n AS INTEGER) THEN substring(CAST(s AS VARCHAR), 1, CAST(n AS INTEGER))
        ELSE rpad(CAST(s AS VARCHAR), CAST(n AS INTEGER), CAST(pad AS VARCHAR))
    END
);

CREATE OR REPLACE MACRO ora_ltrim(s, chars := ' ') AS (
    CASE
        WHEN s IS NULL OR chars IS NULL THEN NULL
        ELSE NULLIF(ltrim(CAST(s AS VARCHAR), CAST(chars AS VARCHAR)), '')
    END
);

CREATE OR REPLACE MACRO ora_rtrim(s, chars := ' ') AS (
    CASE
        WHEN s IS NULL OR chars IS NULL THEN NULL
        ELSE NULLIF(rtrim(CAST(s AS VARCHAR), CAST(chars AS VARCHAR)), '')
    END
);

CREATE OR REPLACE MACRO ora_trim(s) AS (
    CASE WHEN s IS NULL THEN NULL ELSE NULLIF(trim(CAST(s AS VARCHAR)), '') END
);

CREATE OR REPLACE MACRO ora_replace(s, old_s, new_s := '') AS (
    CASE
        WHEN s IS NULL THEN NULL
        WHEN old_s IS NULL OR CAST(old_s AS VARCHAR) = '' THEN NULLIF(CAST(s AS VARCHAR), '')
        ELSE NULLIF(replace(CAST(s AS VARCHAR), CAST(old_s AS VARCHAR), COALESCE(CAST(new_s AS VARCHAR), '')), '')
    END
);

CREATE OR REPLACE MACRO ora_translate(s, from_s, to_s) AS (
    CASE
        WHEN s IS NULL OR from_s IS NULL OR to_s IS NULL THEN NULL
        WHEN CAST(from_s AS VARCHAR) = '' OR CAST(to_s AS VARCHAR) = '' THEN NULL
        ELSE NULLIF(translate(CAST(s AS VARCHAR), CAST(from_s AS VARCHAR), CAST(to_s AS VARCHAR)), '')
    END
);

CREATE OR REPLACE MACRO ora_initcap(s) AS (
    CASE
        WHEN s IS NULL OR CAST(s AS VARCHAR) = '' THEN NULL
        ELSE array_to_string(
            list_transform(
                regexp_extract_all(lower(CAST(s AS VARCHAR)), '[[:alnum:]]+|[^[:alnum:]]+'),
                lambda tok: upper(substring(tok, 1, 1)) || substring(tok, 2)
            ),
            ''
        )
    END
);

CREATE OR REPLACE MACRO ora_ascii(s) AS (
    CASE WHEN s IS NULL OR CAST(s AS VARCHAR) = '' THEN NULL ELSE ascii(CAST(s AS VARCHAR)) END
);

CREATE OR REPLACE MACRO ora_chr(n) AS (
    CASE WHEN n IS NULL THEN NULL ELSE chr(CAST(n AS INTEGER)) END
);

-- Numeric functions
CREATE OR REPLACE MACRO ora_mod(n2, n1) AS (
    CASE
        WHEN n2 IS NULL OR n1 IS NULL THEN NULL
        WHEN n1 = 0 THEN n2
        ELSE n2 - n1 * CAST(trunc(CAST(n2 AS DOUBLE) / CAST(n1 AS DOUBLE)) AS BIGINT)
    END
);

CREATE OR REPLACE MACRO ora_remainder(n2, n1) AS (
    CASE
        WHEN n2 IS NULL OR n1 IS NULL THEN NULL
        ELSE CAST(n2 AS DOUBLE) - CAST(n1 AS DOUBLE) * round_even(CAST(n2 AS DOUBLE) / CAST(n1 AS DOUBLE), 0)
    END
);

CREATE OR REPLACE MACRO ora_log(base_n, val_n) AS (
    CASE
        WHEN base_n IS NULL OR val_n IS NULL THEN NULL
        ELSE ln(CAST(val_n AS DOUBLE)) / ln(CAST(base_n AS DOUBLE))
    END
);

CREATE OR REPLACE MACRO ora_bitand(a, b) AS (
    CASE WHEN a IS NULL OR b IS NULL THEN NULL ELSE CAST(a AS HUGEINT) & CAST(b AS HUGEINT) END
);

CREATE OR REPLACE MACRO ora_sign(n) AS (
    CASE WHEN n IS NULL THEN NULL WHEN n > 0 THEN 1 WHEN n < 0 THEN -1 ELSE 0 END
);

CREATE OR REPLACE MACRO ora_width_bucket(expr, min_v, max_v, num_buckets) AS (
    CASE
        WHEN expr IS NULL THEN NULL
        WHEN min_v < max_v THEN
            CASE
                WHEN expr < min_v THEN 0
                WHEN expr >= max_v THEN CAST(num_buckets AS BIGINT) + 1
                ELSE CAST(floor(((CAST(expr AS DOUBLE) - CAST(min_v AS DOUBLE)) / (CAST(max_v AS DOUBLE) - CAST(min_v AS DOUBLE))) * CAST(num_buckets AS DOUBLE)) AS BIGINT) + 1
            END
        ELSE
            CASE
                WHEN expr > min_v THEN 0
                WHEN expr <= max_v THEN CAST(num_buckets AS BIGINT) + 1
                ELSE CAST(floor(((CAST(min_v AS DOUBLE) - CAST(expr AS DOUBLE)) / (CAST(min_v AS DOUBLE) - CAST(max_v AS DOUBLE))) * CAST(num_buckets AS DOUBLE)) AS BIGINT) + 1
            END
    END
);
CREATE OR REPLACE MACRO width_bucket(expr, min_v, max_v, num_buckets) AS ora_width_bucket(expr, min_v, max_v, num_buckets);

-- Conversion functions (DECIMAL(38, 10) preserves up to 28 integer digits + 10 fractional digits without DOUBLE loss)
CREATE OR REPLACE MACRO ora_to_number(x) AS (
    CASE
        WHEN x IS NULL THEN NULL
        WHEN trim(CAST(x AS VARCHAR)) = '' THEN NULL
        ELSE COALESCE(
            TRY_CAST(regexp_replace(trim(CAST(x AS VARCHAR)), '[,$¥￥\s]', '', 'g') AS DECIMAL(38, 10)),
            CAST(CAST(regexp_replace(trim(CAST(x AS VARCHAR)), '[,$¥￥\s]', '', 'g') AS DOUBLE) AS DECIMAL(38, 10))
        )
    END
);

-- Lenient timestamp parser: tries common formats, returns NULL when nothing matches.
-- Used by implicit conversions and TO_CHAR, where a NULL fallback is the historical
-- behaviour. The single-argument TO_DATE(s) / TO_TIMESTAMP(s) macros below stay strict:
-- they call ora_parse_ts_try(s) and raise via error(...) when it returns NULL.
CREATE OR REPLACE MACRO ora_parse_ts_try(s) AS (
    CASE
        WHEN s IS NULL OR trim(CAST(s AS VARCHAR)) = '' THEN NULL
        ELSE COALESCE(
            try_strptime(trim(CAST(s AS VARCHAR)), '%Y-%m-%d %H:%M:%S.%f'),
            try_strptime(trim(CAST(s AS VARCHAR)), '%Y-%m-%d %H:%M:%S'),
            try_strptime(trim(CAST(s AS VARCHAR)), '%Y/%m/%d %H:%M:%S'),
            try_strptime(trim(CAST(s AS VARCHAR)), '%Y-%m-%d %H:%M'),
            try_strptime(trim(CAST(s AS VARCHAR)), '%Y/%m/%d %H:%M'),
            try_strptime(trim(CAST(s AS VARCHAR)), '%Y-%m-%d'),
            try_strptime(trim(CAST(s AS VARCHAR)), '%Y/%m/%d'),
            try_strptime(trim(CAST(s AS VARCHAR)), '%Y%m%d%H%M%S'),
            try_strptime(trim(CAST(s AS VARCHAR)), '%Y%m%d'),
            try_strptime(trim(CAST(s AS VARCHAR)), '%d-%b-%Y'),
            try_strptime(trim(CAST(s AS VARCHAR)), '%d-%b-%y'),
            TRY_CAST(trim(CAST(s AS VARCHAR)) AS TIMESTAMP)
        )
    END
);

CREATE OR REPLACE MACRO ora_parse_ts(s) AS ora_parse_ts_try(s);

CREATE OR REPLACE MACRO ora_to_date(s) AS (
    CASE
        WHEN s IS NULL OR trim(CAST(s AS VARCHAR)) = '' THEN NULL
        ELSE CAST(COALESCE(
            ora_parse_ts_try(s),
            error('TO_DATE 解析失败：字符串 "' || trim(CAST(s AS VARCHAR)) || '" 不是有效的日期格式')
        ) AS DATE)
    END
),
                        (s, strftime_fmt) AS (
    CASE
        WHEN s IS NULL OR trim(CAST(s AS VARCHAR)) = '' OR strftime_fmt IS NULL THEN NULL
        ELSE CAST(COALESCE(
            try_strptime(trim(CAST(s AS VARCHAR)), strftime_fmt),
            try_strptime(trim(CAST(s AS VARCHAR)), replace(strftime_fmt, '.%f', '')),
            try_strptime(trim(CAST(s AS VARCHAR)), replace(strftime_fmt, '%f', '')),
            error('TO_DATE 解析失败：字符串 "' || trim(CAST(s AS VARCHAR)) || '" 与格式 "' || CAST(strftime_fmt AS VARCHAR) || '" 不匹配')
        ) AS DATE)
    END
);

CREATE OR REPLACE MACRO ora_to_timestamp(s) AS (
    CASE
        WHEN s IS NULL OR trim(CAST(s AS VARCHAR)) = '' THEN NULL
        ELSE COALESCE(
            ora_parse_ts_try(s),
            error('TO_TIMESTAMP 解析失败：字符串 "' || trim(CAST(s AS VARCHAR)) || '" 不是有效的日期时间格式')
        )
    END
),
                        (s, strftime_fmt) AS (
    CASE
        WHEN s IS NULL OR trim(CAST(s AS VARCHAR)) = '' OR strftime_fmt IS NULL THEN NULL
        ELSE COALESCE(
            try_strptime(trim(CAST(s AS VARCHAR)), strftime_fmt),
            try_strptime(trim(CAST(s AS VARCHAR)), replace(strftime_fmt, '.%f', '')),
            try_strptime(trim(CAST(s AS VARCHAR)), replace(strftime_fmt, '%f', '')),
            error('TO_TIMESTAMP 解析失败：字符串 "' || trim(CAST(s AS VARCHAR)) || '" 与格式 "' || CAST(strftime_fmt AS VARCHAR) || '" 不匹配')
        )
    END
);

CREATE OR REPLACE MACRO ora_fmt_to_strftime(fmt) AS (
    replace(replace(replace(replace(replace(replace(replace(replace(
    replace(replace(replace(replace(replace(replace(replace(replace(replace(
        upper(CAST(fmt AS VARCHAR)),
        '"', ''),
        'FM', ''),
        'SYYYY', '%Y'),
        'YYYY', '%Y'),
        'RRRR', '%Y'),
        'HH24', '%H'),
        'HH12', '%I'),
        'MONTH', '%B'),
        'MON', '%b'),
        'DDD', '%j'),
        'DAY', '%A'),
        'DY', '%a'),
        'MI', '%M'),
        'SS', '%S'),
        'MM', '%m'),
        'DD', '%d'),
        'YY', '%y')
);

-- Date & Timestamp arithmetic & calendar functions
CREATE OR REPLACE MACRO ora_add_months(d, n) AS (
    CASE
        WHEN d IS NULL OR n IS NULL THEN NULL
        WHEN CAST(d AS DATE) = last_day(CAST(d AS DATE)) THEN
            CAST(last_day(CAST(CAST(d AS DATE) + to_months(CAST(trunc(n) AS INTEGER)) AS DATE)) AS DATE)
            + (CAST(d AS TIMESTAMP) - CAST(CAST(d AS DATE) AS TIMESTAMP))
        ELSE
            CAST(CAST(d AS DATE) + to_months(CAST(trunc(n) AS INTEGER)) AS DATE)
            + (CAST(d AS TIMESTAMP) - CAST(CAST(d AS DATE) AS TIMESTAMP))
    END
);

CREATE OR REPLACE MACRO ora_months_between(d1, d2) AS (
    CASE
        WHEN d1 IS NULL OR d2 IS NULL THEN NULL
        WHEN (day(CAST(d1 AS TIMESTAMP)) = day(CAST(d2 AS TIMESTAMP)))
          OR (CAST(d1 AS DATE) = last_day(CAST(d1 AS DATE)) AND CAST(d2 AS DATE) = last_day(CAST(d2 AS DATE)))
        THEN CAST((year(CAST(d1 AS TIMESTAMP)) - year(CAST(d2 AS TIMESTAMP))) * 12
                + (month(CAST(d1 AS TIMESTAMP)) - month(CAST(d2 AS TIMESTAMP))) AS DOUBLE)
        ELSE
            (year(CAST(d1 AS TIMESTAMP)) - year(CAST(d2 AS TIMESTAMP))) * 12.0
            + (month(CAST(d1 AS TIMESTAMP)) - month(CAST(d2 AS TIMESTAMP)))
            + (
                (day(CAST(d1 AS TIMESTAMP)) - day(CAST(d2 AS TIMESTAMP)))
                + (
                    epoch(CAST(d1 AS TIMESTAMP) - date_trunc('day', CAST(d1 AS TIMESTAMP)))
                    - epoch(CAST(d2 AS TIMESTAMP) - date_trunc('day', CAST(d2 AS TIMESTAMP)))
                  ) / 86400.0
              ) / 31.0
    END
);

CREATE OR REPLACE MACRO ora_last_day(d) AS (
    CASE WHEN d IS NULL THEN NULL ELSE last_day(CAST(d AS DATE)) END
);

CREATE OR REPLACE MACRO ora_dow_target(name_s) AS (
    CASE upper(trim(CAST(name_s AS VARCHAR)))
        WHEN 'MON' THEN 1 WHEN 'MONDAY' THEN 1 WHEN '星期一' THEN 1 WHEN '周一' THEN 1 WHEN '礼拜一' THEN 1 WHEN '2' THEN 1
        WHEN 'TUE' THEN 2 WHEN 'TUESDAY' THEN 2 WHEN '星期二' THEN 2 WHEN '周二' THEN 2 WHEN '礼拜二' THEN 2 WHEN '3' THEN 2
        WHEN 'WED' THEN 3 WHEN 'WEDNESDAY' THEN 3 WHEN '星期三' THEN 3 WHEN '周三' THEN 3 WHEN '礼拜三' THEN 3 WHEN '4' THEN 3
        WHEN 'THU' THEN 4 WHEN 'THURSDAY' THEN 4 WHEN '星期四' THEN 4 WHEN '周四' THEN 4 WHEN '礼拜四' THEN 4 WHEN '5' THEN 4
        WHEN 'FRI' THEN 5 WHEN 'FRIDAY' THEN 5 WHEN '星期五' THEN 5 WHEN '周五' THEN 5 WHEN '礼拜五' THEN 5 WHEN '6' THEN 5
        WHEN 'SAT' THEN 6 WHEN 'SATURDAY' THEN 6 WHEN '星期六' THEN 6 WHEN '周六' THEN 6 WHEN '礼拜六' THEN 6 WHEN '7' THEN 6
        WHEN 'SUN' THEN 7 WHEN 'SUNDAY' THEN 7 WHEN '星期日' THEN 7 WHEN '星期天' THEN 7 WHEN '周日' THEN 7 WHEN '周天' THEN 7 WHEN '礼拜日' THEN 7 WHEN '礼拜天' THEN 7 WHEN '1' THEN 7
        ELSE 1
    END
);

CREATE OR REPLACE MACRO ora_next_day(d, dow_s) AS (
    CASE
        WHEN d IS NULL OR dow_s IS NULL THEN NULL
        ELSE CAST(d AS DATE) + CAST(((ora_dow_target(dow_s) - isodow(CAST(d AS DATE)) + 6) % 7) + 1 AS INTEGER)
    END
);

CREATE OR REPLACE MACRO ora_round_date(d, unit := 'DD') AS (
    CASE
        WHEN d IS NULL THEN NULL
        WHEN upper(trim(CAST(unit AS VARCHAR))) IN ('YYYY', 'SYYYY', 'YEAR', 'YY', 'Y', 'RRRR', 'RR') THEN
            CASE WHEN month(CAST(d AS TIMESTAMP)) >= 7
                 THEN make_date(year(CAST(d AS TIMESTAMP)) + 1, 1, 1)
                 ELSE make_date(year(CAST(d AS TIMESTAMP)), 1, 1) END
        WHEN upper(trim(CAST(unit AS VARCHAR))) IN ('Q', 'QUARTER') THEN
            CASE WHEN CAST(d AS DATE) >= CAST(date_trunc('quarter', CAST(d AS DATE)) + INTERVAL 1 MONTH + INTERVAL 15 DAY AS DATE)
                 THEN CAST(date_trunc('quarter', CAST(d AS DATE)) + INTERVAL 3 MONTH AS DATE)
                 ELSE CAST(date_trunc('quarter', CAST(d AS DATE)) AS DATE) END
        WHEN upper(trim(CAST(unit AS VARCHAR))) IN ('MM', 'MON', 'MONTH') THEN
            CASE WHEN day(CAST(d AS TIMESTAMP)) >= 16
                 THEN CAST(date_trunc('month', CAST(d AS DATE)) + INTERVAL 1 MONTH AS DATE)
                 ELSE CAST(date_trunc('month', CAST(d AS DATE)) AS DATE) END
        WHEN upper(trim(CAST(unit AS VARCHAR))) IN ('HH', 'HH24', 'HH12') THEN
            date_trunc('hour', CAST(d AS TIMESTAMP) + INTERVAL 30 MINUTE)
        WHEN upper(trim(CAST(unit AS VARCHAR))) IN ('MI', 'MINUTE') THEN
            date_trunc('minute', CAST(d AS TIMESTAMP) + INTERVAL 30 SECOND)
        ELSE
            CAST(date_trunc('day', CAST(d AS TIMESTAMP) + INTERVAL 12 HOUR) AS DATE)
    END
);

CREATE OR REPLACE MACRO ora_days_between(d1, d2) AS (
    epoch(CAST(d1 AS TIMESTAMP) - CAST(d2 AS TIMESTAMP)) / 86400.0
);

CREATE OR REPLACE MACRO ora_add_days(d, n) AS (
    CAST(d AS TIMESTAMP) + to_microseconds(CAST(round(CAST(n AS DOUBLE) * 86400000000.0) AS BIGINT))
);

-- Regular expression macros (Oracle match_parameter: i=ignorecase, m=multiline, n=dotall, c=casesensitive)
CREATE OR REPLACE MACRO ora_re_pat(pat, flags) AS (
    (CASE
        WHEN flags IS NULL OR CAST(flags AS VARCHAR) = '' THEN ''
        ELSE
            (CASE WHEN contains(lower(CAST(flags AS VARCHAR)), 'i') AND NOT contains(lower(CAST(flags AS VARCHAR)), 'c') THEN '(?i)' ELSE '' END)
            || (CASE WHEN contains(lower(CAST(flags AS VARCHAR)), 'm') THEN '(?m)' ELSE '' END)
            || (CASE WHEN contains(lower(CAST(flags AS VARCHAR)), 'n') THEN '(?s)' ELSE '' END)
    END) || CAST(pat AS VARCHAR)
);

CREATE OR REPLACE MACRO ora_regexp_like(s, pat, flags := '') AS (
    CASE
        WHEN s IS NULL OR pat IS NULL THEN FALSE
        ELSE regexp_matches(CAST(s AS VARCHAR), ora_re_pat(pat, flags))
    END
);

CREATE OR REPLACE MACRO ora_regexp_substr(s, pat, pos := 1, occ := 1, flags := '', subexpr := 0) AS (
    CASE
        WHEN s IS NULL OR pat IS NULL OR pos IS NULL OR occ IS NULL OR CAST(pos AS BIGINT) < 1 OR CAST(occ AS BIGINT) < 1 THEN NULL
        ELSE NULLIF(
            list_extract(
                regexp_extract_all(
                    substring(CAST(s AS VARCHAR), CAST(pos AS BIGINT)),
                    ora_re_pat(pat, flags),
                    CAST(subexpr AS INTEGER)
                ),
                CAST(occ AS BIGINT)
            ),
            ''
        )
    END
);

CREATE OR REPLACE MACRO ora_regexp_count(s, pat, pos := 1, flags := '') AS (
    CASE
        WHEN s IS NULL OR pat IS NULL OR pos IS NULL THEN NULL
        WHEN CAST(pos AS BIGINT) < 1 THEN 0
        ELSE len(regexp_extract_all(substring(CAST(s AS VARCHAR), CAST(pos AS BIGINT)), ora_re_pat(pat, flags)))
    END
);

-- Exact 1-based start position of the occ-th regex match in s starting at pos (0 if not found)
CREATE OR REPLACE MACRO ora_re_match_pos(s, pat, pos, occ, flags) AS (
    CASE
        WHEN CAST(pos AS BIGINT) < 1 OR CAST(occ AS BIGINT) < 1 THEN 0
        WHEN CAST(occ AS BIGINT) > len(regexp_extract_all(substring(CAST(s AS VARCHAR), CAST(pos AS BIGINT)), ora_re_pat(pat, flags), 0)) THEN 0
        ELSE
            CAST(pos AS BIGINT)
            + length(array_to_string(
                list_slice(
                    regexp_split_to_array(substring(CAST(s AS VARCHAR), CAST(pos AS BIGINT)), ora_re_pat(pat, flags)),
                    1,
                    CAST(occ AS BIGINT)
                ),
                ''
            ))
            + CASE
                WHEN CAST(occ AS BIGINT) <= 1 THEN 0
                ELSE length(array_to_string(
                    list_slice(
                        regexp_extract_all(substring(CAST(s AS VARCHAR), CAST(pos AS BIGINT)), ora_re_pat(pat, flags), 0),
                        1,
                        CAST(occ AS BIGINT) - 1
                    ),
                    ''
                ))
              END
    END
);

CREATE OR REPLACE MACRO ora_regexp_replace(s, pat, rep := '', pos := 1, occ := 0, flags := '') AS (
    CASE
        WHEN s IS NULL THEN NULL
        WHEN pat IS NULL OR CAST(pat AS VARCHAR) = '' THEN NULLIF(CAST(s AS VARCHAR), '')
        WHEN pos IS NULL OR occ IS NULL OR CAST(pos AS BIGINT) < 1 OR CAST(occ AS BIGINT) < 0 THEN NULL
        WHEN CAST(pos AS BIGINT) = 1 AND CAST(occ AS BIGINT) = 0 THEN
            NULLIF(
                regexp_replace(
                    CAST(s AS VARCHAR),
                    ora_re_pat(pat, flags),
                    COALESCE(CAST(rep AS VARCHAR), ''),
                    'g'
                ),
                ''
            )
        WHEN CAST(occ AS BIGINT) = 0 THEN
            NULLIF(
                substring(CAST(s AS VARCHAR), 1, CAST(pos AS BIGINT) - 1)
                || regexp_replace(
                    substring(CAST(s AS VARCHAR), CAST(pos AS BIGINT)),
                    ora_re_pat(pat, flags),
                    COALESCE(CAST(rep AS VARCHAR), ''),
                    'g'
                ),
                ''
            )
        WHEN ora_re_match_pos(s, pat, pos, occ, flags) = 0 THEN
            NULLIF(CAST(s AS VARCHAR), '')
        ELSE
            NULLIF(
                substring(CAST(s AS VARCHAR), 1, ora_re_match_pos(s, pat, pos, occ, flags) - 1)
                || regexp_replace(
                    list_extract(
                        regexp_extract_all(substring(CAST(s AS VARCHAR), CAST(pos AS BIGINT)), ora_re_pat(pat, flags), 0),
                        CAST(occ AS BIGINT)
                    ),
                    ora_re_pat(pat, flags),
                    COALESCE(CAST(rep AS VARCHAR), '')
                )
                || substring(
                    CAST(s AS VARCHAR),
                    ora_re_match_pos(s, pat, pos, occ, flags)
                    + length(
                        list_extract(
                            regexp_extract_all(substring(CAST(s AS VARCHAR), CAST(pos AS BIGINT)), ora_re_pat(pat, flags), 0),
                            CAST(occ AS BIGINT)
                        )
                    )
                ),
                ''
            )
    END
);

CREATE OR REPLACE MACRO ora_regexp_instr(s, pat, pos := 1, occ := 1, return_opt := 0, flags := '') AS (
    CASE
        WHEN s IS NULL OR pat IS NULL OR pos IS NULL OR occ IS NULL OR return_opt IS NULL THEN NULL
        WHEN ora_re_match_pos(s, pat, pos, occ, flags) = 0 THEN 0
        WHEN CAST(return_opt AS INTEGER) = 0 THEN
            ora_re_match_pos(s, pat, pos, occ, flags)
        ELSE
            ora_re_match_pos(s, pat, pos, occ, flags)
            + length(
                list_extract(
                    regexp_extract_all(substring(CAST(s AS VARCHAR), CAST(pos AS BIGINT)), ora_re_pat(pat, flags), 0),
                    CAST(occ AS BIGINT)
                )
            )
    END
);

-- Utility & Legacy aggregate macros
CREATE OR REPLACE MACRO ora_sys_guid() AS upper(replace(CAST(uuid() AS VARCHAR), '-', ''));
CREATE OR REPLACE MACRO ora_user() AS 'EXCELSQL';
CREATE OR REPLACE MACRO wm_concat(x) AS string_agg(CAST(x AS VARCHAR), ',');
"""


def install_oracle_functions(con) -> None:
    """Install DUAL table and all Oracle compatibility macros into `con` (idempotent)."""
    con.execute(_MACROS_SQL)

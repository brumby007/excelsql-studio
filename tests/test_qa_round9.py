# -*- coding: utf-8 -*-
"""Regression tests for the v1.0.8 retest report findings (R-01 / R-02).

R-01: mixed numeric/text comparison rounded scientific-notation text through
      DECIMAL(38, 18), so '1.0000000000000000001e0' matched 1 and '-1e-30' matched 0
      at tolerance 0. Scientific notation is now expanded exactly to a plain decimal
      string before any comparison.
R-02: wide decimals (more than 20 integer digits) could not fit DECIMAL(38, 18); with a
      positive tolerance they silently fell back to DOUBLE and lost unit differences.
      Tolerance comparison now scales both sides to a common power of ten using exact
      integer arithmetic (arbitrary-precision BIGNUM since v1.0.11).
Also covers: single-argument TO_DATE / TO_TIMESTAMP now reject invalid non-empty text
instead of silently returning NULL.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pyarrow as pa
import pytest

from app.core.compare import CompareSpec, run_compare
from app.core.engine import Engine, EngineError

EMPTY = {"不一致": 0, "仅左表": 0, "仅右表": 0, "一致": 0}
D5 = pa.decimal128(38, 5)
D10 = pa.decimal128(38, 10)


def _summary(**kw) -> dict:
    d = dict(EMPTY)
    d.update(kw)
    return d


def _cmp_one(left_val, left_type, right_val, tol: float = 0.0, null_as_zero: bool = False,
             reverse: bool = False):
    eng = Engine()
    if reverse:
        eng.put_arrow_table("L", pa.table({"k": ["k1"], "v": [right_val]}))
        eng.put_arrow_table("R", pa.table({"k": ["k1"], "v": pa.array([left_val], type=left_type)}))
    else:
        eng.put_arrow_table("L", pa.table({"k": ["k1"], "v": pa.array([left_val], type=left_type)}))
        eng.put_arrow_table("R", pa.table({"k": ["k1"], "v": [right_val]}))
    return run_compare(
        eng,
        CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")],
                    tolerance=tol, null_as_zero=null_as_zero),
    )


# ---------------------------------------------------------------------------
# R-01: scientific notation must be expanded, never rounded
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "num, ntype, txt, tol, expected",
    [
        (0, pa.int64(), "-1e-30", 0.0, _summary(**{"不一致": 1})),
        (1, pa.int64(), "1.0000000000000000001e0", 0.0, _summary(**{"不一致": 1})),
        (0, pa.int64(), "1e-30", 0.0, _summary(**{"不一致": 1})),
        (0, pa.int64(), "-1e-30", 1e-31, _summary(**{"不一致": 1})),
        (0, pa.int64(), "-1e-30", 1e-29, _summary(**{"一致": 1})),
        (99999, pa.int64(), "1e5", 0.5, _summary(**{"不一致": 1})),
        (99999, pa.int64(), "1e5", 0.0, _summary(**{"不一致": 1})),
        (100000, pa.int64(), "1e5", 0.0, _summary(**{"一致": 1})),
        (150, pa.int64(), "+1.5E+2", 0.0, _summary(**{"一致": 1})),
        (5, pa.int64(), ".5e1", 0.0, _summary(**{"一致": 1})),
        (Decimal("1234.5"), D10, "1.2345e3", 0.0, _summary(**{"一致": 1})),
        (Decimal("1234.5"), D10, "1.2345000000000000001e3", 0.0, _summary(**{"不一致": 1})),
        (Decimal("1234.5"), D10, "1.2345000000000000001e3", 1e-9, _summary(**{"一致": 1})),
        (Decimal("-0.001"), D10, "-1e-3", 0.0, _summary(**{"一致": 1})),
        (9223372036854775807, pa.int64(), "9.223372036854775807e18", 0.0, _summary(**{"一致": 1})),
        (9223372036854775807, pa.int64(), "9.223372036854775808e18", 1.0, _summary(**{"一致": 1})),
    ],
)
def test_r01_scientific_notation_is_not_rounded(num, ntype, txt, tol, expected):
    assert _cmp_one(num, ntype, txt, tol).summary == expected


@pytest.mark.parametrize(
    "num, txt, tol, expected",
    [
        (0, "-1e-30", 0.0, _summary(**{"不一致": 1})),
        (1, "1.0000000000000000001e0", 0.0, _summary(**{"不一致": 1})),
        (100000, "1e5", 0.0, _summary(**{"一致": 1})),
        (Decimal("1234567890123456789012345.12345"), "1.23456789012345678901234612345e24", 0.0,
         _summary(**{"不一致": 1})),
        (Decimal("1234567890123456789012345.12345"), "1.23456789012345678901234512345e24", 0.0,
         _summary(**{"一致": 1})),
    ],
)
def test_r01_scientific_notation_left_text_right_numeric(num, txt, tol, expected):
    ntype = D5 if isinstance(num, Decimal) else pa.int64()
    assert _cmp_one(num, ntype, txt, tol, reverse=True).summary == expected


# ---------------------------------------------------------------------------
# R-02: wide decimals keep exact tolerance comparison
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "tol, expected",
    [
        (0.0, _summary(**{"不一致": 1})),
        (0.5, _summary(**{"不一致": 1})),
        (1.5, _summary(**{"一致": 1})),
    ],
)
def test_r02_wide_decimal_tolerance_is_exact(tol, expected):
    left = Decimal("1234567890123456789012345.12345")
    right = "1234567890123456789012346.12345"
    assert _cmp_one(left, D5, right, tol).summary == expected
    assert _cmp_one(left, D5, right + "e0", tol).summary == expected
    assert _cmp_one(left, D5, "+" + right, tol).summary == expected
    assert _cmp_one(left, D5, right, tol, reverse=True).summary == expected


def test_r02_wide_decimal_equal_and_negative():
    left = Decimal("1234567890123456789012345.12345")
    assert _cmp_one(left, D5, "1234567890123456789012345.12345", 0.5).summary == _summary(**{"一致": 1})
    assert _cmp_one(left, D5, "1234567890123456789012345.12345", 0.0).summary == _summary(**{"一致": 1})
    neg = Decimal("-1234567890123456789012345.12345")
    assert _cmp_one(neg, D5, "-1234567890123456789012346.12345", 0.5).summary == _summary(**{"不一致": 1})
    assert _cmp_one(neg, D5, "-1234567890123456789012346.12345", 1.5).summary == _summary(**{"一致": 1})


def test_r02_38_digit_integer_decimal():
    dtype = pa.decimal128(38, 0)
    a = "12345678901234567890123456789012345678"
    b = "12345678901234567890123456789012345679"
    assert _cmp_one(Decimal(a), dtype, a, 0.0).summary == _summary(**{"一致": 1})
    assert _cmp_one(Decimal(a), dtype, b, 0.0).summary == _summary(**{"不一致": 1})
    assert _cmp_one(Decimal(a), dtype, b, 0.5).summary == _summary(**{"不一致": 1})
    assert _cmp_one(Decimal(a), dtype, b, 1.5).summary == _summary(**{"一致": 1})


def test_r01_r02_sql_stays_compact_and_binding_is_fast():
    import time

    cr = _cmp_one(Decimal("1234567890123456789012345.12345"), D5, "-1e-30", 0.5)
    assert len(cr.sql) < 60000
    t0 = time.perf_counter()
    _cmp_one(Decimal("1234567890123456789012345.12345"), D5, "1234567890123456789012346.12345", 0.5)
    assert time.perf_counter() - t0 < 3.0


def test_r02_multiple_mixed_columns_in_one_compare():
    eng = Engine()
    eng.put_arrow_table("L", pa.table({
        "k": ["k1", "k2"],
        "a": [0, 1],
        "b": pa.array([Decimal("1234567890123456789012345.12345"),
                       Decimal("10.5000000000")], type=D5),
    }))
    eng.put_arrow_table("R", pa.table({
        "k": ["k1", "k2"],
        "a": ["-1e-30", "1.0000000000000000001e0"],
        "b": ["1234567890123456789012346.12345", "10.50000000000000000001"],
    }))
    cr = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")],
                                      values=[("a", "a"), ("b", "b")], tolerance=0.5))
    # k1: column b differs by 1 (> 0.5) while a is within tolerance -> 不一致;
    # k2: both columns within tolerance -> 一致
    assert cr.summary == _summary(**{"不一致": 1, "一致": 1})


# ---------------------------------------------------------------------------
# Single-argument TO_DATE / TO_TIMESTAMP: invalid non-empty text must raise
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sql, fn",
    [
        ("SELECT TO_TIMESTAMP('not_a_date') FROM DUAL", "TO_TIMESTAMP"),
        ("SELECT TO_TIMESTAMP('2024-13-40') FROM DUAL", "TO_TIMESTAMP"),
        ("SELECT TO_DATE('not_a_date') FROM DUAL", "TO_DATE"),
        ("SELECT TO_DATE('2024-13-40') FROM DUAL", "TO_DATE"),
    ],
)
def test_single_arg_date_functions_raise_on_invalid_text(sql, fn):
    eng = Engine()
    with pytest.raises(EngineError, match=f"{fn} 解析失败"):
        eng.execute(sql)


def test_single_arg_date_functions_valid_and_null_inputs():
    eng = Engine()
    assert eng.execute("SELECT TO_TIMESTAMP('2024-03-15 14:30:05') AS v FROM DUAL") \
        .table.to_pydict()["v"] == [dt.datetime(2024, 3, 15, 14, 30, 5)]
    assert eng.execute("SELECT TO_TIMESTAMP('2024-03-15') AS v FROM DUAL") \
        .table.to_pydict()["v"] == [dt.datetime(2024, 3, 15, 0, 0)]
    assert eng.execute("SELECT TO_DATE('2024/03/15') AS v FROM DUAL") \
        .table.to_pydict()["v"] == [dt.date(2024, 3, 15)]
    for sql in (
        "SELECT TO_TIMESTAMP('') AS v FROM DUAL",
        "SELECT TO_TIMESTAMP(NULL) AS v FROM DUAL",
        "SELECT TO_DATE('   ') AS v FROM DUAL",
        "SELECT TO_DATE(NULL) AS v FROM DUAL",
    ):
        assert eng.execute(sql).table.to_pydict()["v"] == [None]


def test_single_arg_dirty_column_raises_with_value():
    eng = Engine()
    eng.execute("CREATE TABLE DT_T AS SELECT '2024-01-01' AS s UNION ALL SELECT 'bad_date'")
    with pytest.raises(EngineError, match="bad_date"):
        eng.execute("SELECT TO_DATE(s) FROM DT_T")


def test_lenient_parser_kept_for_to_char_and_implicit_cast():
    eng = Engine()
    assert eng.execute("SELECT TO_CHAR('not_a_date', 'YYYY-MM-DD') AS v FROM DUAL") \
        .table.to_pydict()["v"] == [None]
    assert eng.execute("SELECT TO_CHAR(TO_DATE('2024-03-15'), 'YYYY-MM-DD') AS v FROM DUAL") \
        .table.to_pydict()["v"] == ["2024-03-15"]
    assert eng.execute("SELECT CAST('2024-03-15' AS TIMESTAMP) AS v FROM DUAL") \
        .table.to_pydict()["v"] == [dt.datetime(2024, 3, 15, 0, 0)]

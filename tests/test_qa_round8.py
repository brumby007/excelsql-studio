# -*- coding: utf-8 -*-
"""Regression tests for the v1.0.7 retest report findings (N-01 / N-02).

N-01: mixed numeric/text comparison must not round text to a fixed DECIMAL(38, 12)
      scale (tiny differences beyond 12 fractional digits were reported as equal,
      and wide DECIMAL values could fail the cast with an out-of-range error).
N-02: TO_DATE / TO_TIMESTAMP with an explicit format must raise on non-empty input
      that matches none of the parse attempts (blank / NULL still return NULL).
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pyarrow as pa
import pytest

from app.core.compare import CompareSpec, run_compare
from app.core.engine import Engine, EngineError

EMPTY = {"不一致": 0, "仅左表": 0, "仅右表": 0, "一致": 0}


def _summary(**kw) -> dict:
    d = dict(EMPTY)
    d.update(kw)
    return d


def _cmp_one(left_val, left_type, right_val, tol: float = 0.0, null_as_zero: bool = False):
    eng = Engine()
    eng.put_arrow_table("L", pa.table({"k": ["k1"], "v": pa.array([left_val], type=left_type)}))
    eng.put_arrow_table("R", pa.table({"k": ["k1"], "v": [right_val]}))
    return run_compare(
        eng,
        CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")],
                    tolerance=tol, null_as_zero=null_as_zero),
    )


# ---------------------------------------------------------------------------
# N-01: mixed numeric / text comparison precision
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "tol, expected",
    [
        (0.0, _summary(**{"不一致": 1})),
        (1e-14, _summary(**{"不一致": 1})),
        (1e-12, _summary(**{"一致": 1})),
    ],
)
def test_n01_mixed_tiny_difference_not_rounded_away(tol, expected):
    cr = _cmp_one(1, pa.int64(), "1.0000000000001", tol)
    assert cr.summary == expected


@pytest.mark.parametrize(
    "num, ntype, txt, tol, expected",
    [
        (0, pa.int64(), "0.0000000000001", 0.0, _summary(**{"不一致": 1})),
        (0, pa.int64(), "0.0000000000000000000001", 0.0, _summary(**{"不一致": 1})),
        (0, pa.int64(), "-0.0000000000001", 0.0, _summary(**{"不一致": 1})),
        (0, pa.int64(), "0.0000000000000000000001", 1e-21, _summary(**{"一致": 1})),
        (0, pa.int64(), "0.0000000000000000000001", 1e-23, _summary(**{"不一致": 1})),
        (1, pa.int64(), "1.0000000000000000000000", 0.0, _summary(**{"一致": 1})),
        (1, pa.int64(), "1." + "0" * 38 + "1", 0.0, _summary(**{"不一致": 1})),
    ],
)
def test_n01_mixed_zero_and_long_fraction_cases(num, ntype, txt, tol, expected):
    assert _cmp_one(num, ntype, txt, tol).summary == expected


@pytest.mark.parametrize(
    "num, ntype, txt",
    [
        (1, pa.int64(), "1.0000"),
        (100, pa.int64(), " 100 "),
        (Decimal("12.5000000000"), pa.decimal128(38, 10), "12.50"),
        (Decimal("1234.5000000000"), pa.decimal128(38, 10), "1,234.50"),
        (100000, pa.int64(), "1e5"),
        (-5, pa.int64(), "-5.0"),
        (0, pa.int64(), "-0.000"),
        (1, pa.int64(), "+1"),
    ],
)
def test_n01_mixed_equal_values_still_match(num, ntype, txt):
    assert _cmp_one(num, ntype, txt).summary == _summary(**{"一致": 1})


def test_n01_mixed_wide_decimals_do_not_crash_and_stay_exact():
    dtype = pa.decimal128(38, 10)
    big = Decimal("1234567890123456789012345677")
    assert _cmp_one(big, dtype, "1234567890123456789012345678").summary == _summary(**{"不一致": 1})
    assert _cmp_one(big, dtype, "1234567890123456789012345678", 0.5).summary == _summary(**{"不一致": 1})
    assert _cmp_one(big, dtype, "1234567890123456789012345677").summary == _summary(**{"一致": 1})


@pytest.mark.parametrize(
    "tol, expected",
    [
        (0.0, _summary(**{"不一致": 1})),
        (0.5, _summary(**{"不一致": 1})),
        (1.0, _summary(**{"一致": 1})),
    ],
)
def test_n01_mixed_bigint_boundary_text(tol, expected):
    val = 9223372036854775807
    assert _cmp_one(val, pa.int64(), "9223372036854775807", tol).summary == _summary(**{"一致": 1})
    assert _cmp_one(val, pa.int64(), "9223372036854775806", tol).summary == expected


def test_n01_mixed_blank_null_and_unparseable_semantics():
    i64 = pa.int64()
    assert _cmp_one(5, i64, "").summary == _summary(**{"不一致": 1})
    assert _cmp_one(None, i64, "").summary == _summary(**{"一致": 1})
    assert _cmp_one(0, i64, "", null_as_zero=True).summary == _summary(**{"一致": 1})
    assert _cmp_one(5, i64, "", null_as_zero=True).summary == _summary(**{"不一致": 1})
    assert _cmp_one(None, i64, "", null_as_zero=True).summary == _summary(**{"一致": 1})
    assert _cmp_one(0, i64, "xyz", null_as_zero=True).summary == _summary(**{"不一致": 1})
    assert _cmp_one(None, i64, "xyz").summary == _summary(**{"不一致": 1})
    assert _cmp_one(0, i64, "xyz").summary == _summary(**{"不一致": 1})


def test_n01_mixed_approximate_numeric_column():
    f64 = pa.float64()
    assert _cmp_one(5.5, f64, "5.50").summary == _summary(**{"一致": 1})
    assert _cmp_one(5.5, f64, "5.5000001", 1e-9).summary == _summary(**{"不一致": 1})
    assert _cmp_one(5.5, f64, "5.5000001", 1e-6).summary == _summary(**{"一致": 1})
    assert _cmp_one(5.5, f64, "xyz", 1e-6).summary == _summary(**{"不一致": 1})
    assert _cmp_one(None, f64, "").summary == _summary(**{"一致": 1})


def test_n01_mixed_sql_stays_compact():
    # Text parsing helpers are computed once in the L/R CTEs; the join expression must not
    # inline the canonicalisation many times (would blow up binding time).
    cr = _cmp_one(1, pa.int64(), "1.0000000000001")
    assert len(cr.sql) < 30000
    assert len(cr.table) == 1


def test_n01_multiple_mixed_columns_in_one_compare():
    eng = Engine()
    eng.put_arrow_table("L", pa.table({
        "k": ["k1", "k2"],
        "a": [1, 2],
        "b": [Decimal("10.5000000000"), Decimal("20.5000000000")],
    }))
    eng.put_arrow_table("R", pa.table({
        "k": ["k1", "k2"],
        "a": ["1.0000000000001", "2.0"],
        "b": ["10.50000000000000000001", "20.50"],
    }))
    cr = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")],
                                      values=[("a", "a"), ("b", "b")]))
    assert cr.summary == _summary(**{"不一致": 1, "一致": 1})


# ---------------------------------------------------------------------------
# N-02: invalid non-empty date strings must raise, not silently become NULL
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sql, fn",
    [
        ("SELECT TO_TIMESTAMP('not_a_date', 'YYYY-MM-DD') FROM DUAL", "TO_TIMESTAMP"),
        ("SELECT TO_TIMESTAMP('2024-13-40', 'YYYY-MM-DD') FROM DUAL", "TO_TIMESTAMP"),
        ("SELECT TO_DATE('not_a_date', 'YYYY-MM-DD') FROM DUAL", "TO_DATE"),
        ("SELECT TO_DATE('2024-13-40', 'YYYY-MM-DD') FROM DUAL", "TO_DATE"),
        ("SELECT TO_TIMESTAMP('2024-03-15 25:00:00', 'YYYY-MM-DD HH24:MI:SS') FROM DUAL", "TO_TIMESTAMP"),
    ],
)
def test_n02_invalid_date_string_raises(sql, fn):
    eng = Engine()
    with pytest.raises(EngineError, match=f"{fn} 解析失败"):
        eng.execute(sql)


def test_n02_blank_and_null_inputs_still_return_null():
    eng = Engine()
    for sql in (
        "SELECT TO_TIMESTAMP('', 'YYYY-MM-DD') AS v FROM DUAL",
        "SELECT TO_TIMESTAMP(NULL, 'YYYY-MM-DD') AS v FROM DUAL",
        "SELECT TO_DATE('', 'YYYY-MM-DD') AS v FROM DUAL",
        "SELECT TO_DATE(NULL, 'YYYY-MM-DD') AS v FROM DUAL",
    ):
        assert eng.execute(sql).table.to_pydict()["v"] == [None]


def test_n02_valid_values_and_optional_fraction_still_work():
    eng = Engine()
    assert eng.execute("SELECT TO_TIMESTAMP('2024-03-15 14:30:05', 'YYYY-MM-DD HH24:MI:SS') AS v FROM DUAL") \
        .table.to_pydict()["v"] == [dt.datetime(2024, 3, 15, 14, 30, 5)]
    assert eng.execute("SELECT TO_TIMESTAMP('2024-03-15 14:30:05.123456', 'YYYY-MM-DD HH24:MI:SS.FF6') AS v FROM DUAL") \
        .table.to_pydict()["v"] == [dt.datetime(2024, 3, 15, 14, 30, 5, 123456)]
    assert eng.execute("SELECT TO_DATE('2024-02-29', 'YYYY-MM-DD') AS v FROM DUAL") \
        .table.to_pydict()["v"] == [dt.date(2024, 2, 29)]
    assert eng.execute("SELECT TO_DATE('2024/03/15', 'YYYY/MM/DD') AS v FROM DUAL") \
        .table.to_pydict()["v"] == [dt.date(2024, 3, 15)]

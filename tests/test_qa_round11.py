# -*- coding: utf-8 -*-
"""Regression tests for the v1.0.10 retest report findings (T-01 / T-02).

T-01: mixed numeric/text comparison with a positive tolerance fell back to DOUBLE when
      the scaled integers exceeded 38 digits. At >= 1e16 the DOUBLE ULP swallows the
      fractional difference, so values differing by e.g. 0.22 were reported equal for
      any small positive tolerance. Tolerance comparison now scales both canonical
      decimal strings into arbitrary-precision DuckDB BIGNUM integers, so there is no
      width cap and no DOUBLE fallback for decimal text.
T-02: the 39-digit tolerance shortcut (length(kstr) >= 39 => TRUE) assumed the largest
      distance was 1e38, but opposite-signed 38-digit scaled values can be almost 2e38
      apart. The shortcut is gone: BIGNUM arithmetic covers the full range exactly.
"""
from __future__ import annotations

from decimal import Decimal

import pyarrow as pa
import pytest

from app.core.compare import CompareSpec, run_compare
from app.core.engine import Engine

EMPTY = {"不一致": 0, "仅左表": 0, "仅右表": 0, "一致": 0}
D0 = pa.decimal128(38, 0)
D1 = pa.decimal128(38, 1)
D10 = pa.decimal128(38, 10)
D18 = pa.decimal128(38, 18)


def _summary(**kw) -> dict:
    d = dict(EMPTY)
    d.update(kw)
    return d


def _cmp_one(left_val, left_type, right_val, tol: float = 0.0, reverse: bool = False):
    eng = Engine()
    if reverse:
        eng.put_arrow_table("L", pa.table({"k": ["k1"], "v": [right_val]}))
        eng.put_arrow_table("R", pa.table({"k": ["k1"], "v": pa.array([left_val], type=left_type)}))
    else:
        eng.put_arrow_table("L", pa.table({"k": ["k1"], "v": pa.array([left_val], type=left_type)}))
        eng.put_arrow_table("R", pa.table({"k": ["k1"], "v": [right_val]}))
    return run_compare(
        eng,
        CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")], tolerance=tol),
    )


def _assert_both_dirs(left_val, left_type, right_val, tol: float, expected: dict):
    assert _cmp_one(left_val, left_type, right_val, tol).summary == expected
    assert _cmp_one(left_val, left_type, right_val, tol, reverse=True).summary == expected


# ---------------------------------------------------------------------------
# T-01: exact tolerance comparison beyond 38 scaled digits (no DOUBLE fallback)
# ---------------------------------------------------------------------------
T01_LEFT = Decimal("10000000000000000.123456789012345678")       # 17 + 18 digits
T01_RIGHT = "10000000000000000.3481302451180032354901"           # 17 + 22 digits


@pytest.mark.parametrize(
    "tol, expected",
    [
        (0.0, _summary(**{"不一致": 1})),
        (0.01, _summary(**{"不一致": 1})),   # true diff ~0.22467, 22x the tolerance
        (0.1, _summary(**{"不一致": 1})),
        (0.2246734561056575, _summary(**{"不一致": 1})),
        (0.2246734561056576, _summary(**{"一致": 1})),
        (0.5, _summary(**{"一致": 1})),
    ],
)
def test_t01_wide_fraction_not_swallowed_by_double(tol, expected):
    _assert_both_dirs(T01_LEFT, D18, T01_RIGHT, tol, expected)


def test_t01_wide_fraction_negative_and_scientific_forms():
    neg = "-" + T01_RIGHT
    neg_left = T01_LEFT.copy_negate()
    _assert_both_dirs(neg_left, D18, neg, 0.01, _summary(**{"不一致": 1}))
    _assert_both_dirs(neg_left, D18, neg, 0.5, _summary(**{"一致": 1}))
    sci = "1.00000000000000003481302451180032354901e16"
    _assert_both_dirs(T01_LEFT, D18, sci, 0.01, _summary(**{"不一致": 1}))
    _assert_both_dirs(T01_LEFT, D18, sci, 0.5, _summary(**{"一致": 1}))


def test_t01_more_than_40_scaled_digits():
    # 28 integer digits + 10 fractional digits vs text with 22 fractional digits:
    # 50 scaled digits, far beyond any fixed 38-digit integer type.
    left = Decimal("1234567890123456789012345678.1234567890")
    right = "1234567890123456789012345678.1234567891"
    _assert_both_dirs(left, D10, right, 0.0, _summary(**{"不一致": 1}))
    _assert_both_dirs(left, D10, right, 1e-11, _summary(**{"不一致": 1}))
    _assert_both_dirs(left, D10, right, 1e-9, _summary(**{"一致": 1}))
    _assert_both_dirs(left.copy_negate(), D10, "-" + right, 1e-11, _summary(**{"不一致": 1}))
    _assert_both_dirs(left.copy_negate(), D10, "-" + right, 1e-9, _summary(**{"一致": 1}))


def test_t01_tiny_difference_between_huge_integers_stays_exact():
    # 20-digit integers differing by 1 with 22-digit fractions on the text side
    # (42 scaled digits): tolerance 1.0 is just below the true difference.
    left = Decimal("99999999999999999999.000000000000000000")
    right = "99999999999999999997.9999999999999999999999"
    _assert_both_dirs(left, D18, right, 0.0, _summary(**{"不一致": 1}))
    _assert_both_dirs(left, D18, right, 1.0, _summary(**{"不一致": 1}))
    _assert_both_dirs(left, D18, right, 1.5, _summary(**{"一致": 1}))


def test_t01_huge_tolerance_beyond_double_mantissa():
    # kstr is 301 digits; BIGNUM handles it without an overflow or a magic cutoff.
    _assert_both_dirs(1, pa.int64(), "1e200", 1e199, _summary(**{"不一致": 1}))
    _assert_both_dirs(1, pa.int64(), "1e200", 1e300, _summary(**{"一致": 1}))
    _assert_both_dirs(0, pa.int64(), "1e-200", 1e-300, _summary(**{"不一致": 1}))
    _assert_both_dirs(0, pa.int64(), "1e-200", 1e-100, _summary(**{"一致": 1}))


# ---------------------------------------------------------------------------
# T-02: opposite-signed 38-digit scaled values, tolerance around [1e38, 2e38)
# ---------------------------------------------------------------------------
T02_NUM = "9000000000000000000000000000000000000.1"   # 9e36 + 0.1, DECIMAL(38,1)


@pytest.mark.parametrize(
    "tol, expected",
    [
        ("9.9e36", _summary(**{"不一致": 1})),
        ("1.0e37", _summary(**{"不一致": 1})),    # kstr reaches 39 digits (1e38)
        ("1.05e37", _summary(**{"不一致": 1})),
        ("1.2e37", _summary(**{"不一致": 1})),
        ("1.8e37", _summary(**{"不一致": 1})),    # true diff is 1.800...02e37
        ("1.9e37", _summary(**{"一致": 1})),
        ("2.0e37", _summary(**{"一致": 1})),
    ],
)
def test_t02_opposite_sign_39_digit_tolerance(tol, expected):
    left = Decimal(T02_NUM)
    right = "-" + T02_NUM
    _assert_both_dirs(left, D1, right, float(tol), expected)


@pytest.mark.parametrize(
    "tol, expected",
    [
        (9.9e37, _summary(**{"不一致": 1})),
        (1.0e38, _summary(**{"不一致": 1})),
        (1.2e38, _summary(**{"不一致": 1})),
        (1.99e38, _summary(**{"不一致": 1})),
        (2.0e38, _summary(**{"一致": 1})),
        (2.5e38, _summary(**{"一致": 1})),
        (1e40, _summary(**{"一致": 1})),
    ],
)
def test_t02_scale_zero_opposite_sign_extremes(tol, expected):
    left = Decimal("9" * 38)
    right = "-" + "9" * 38
    _assert_both_dirs(left, D0, right, tol, expected)


def test_t02_same_sign_large_tolerance_still_exact():
    left = Decimal("9" * 38)
    _assert_both_dirs(left, D0, "9" * 37, 1.0, _summary(**{"不一致": 1}))
    _assert_both_dirs(left, D0, "9" * 38, 1.0, _summary(**{"一致": 1}))
    _assert_both_dirs(left, D0, "9" * 37, 1e38, _summary(**{"一致": 1}))

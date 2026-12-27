# -*- coding: utf-8 -*-
"""Regression tests for the v1.0.9 retest report findings (S-01 / S-02 / S-03).

S-01: with a positive tolerance, opposite-signed values near +-1e38 were scaled to
      38-digit HUGEINT and subtracted directly, overflowing INT128 and aborting the
      whole comparison query. The distance check is now sign-aware: same-sign values
      subtract normally, opposite-sign distances are rearranged into sums that stay
      inside the HUGEINT range.
S-02: generated helper columns were named __h_<idx>_<tag>; when a user column happened
      to use the same name, DuckDB renamed the generated one and later nesting layers
      bound the user's column instead (wrong results or Binder/Conversion errors).
      Generated prefixes / flag names now avoid every source column name.
S-03: scientific notation beyond the expansion limit (|exp| > 330) fell back to DOUBLE,
      underflowed to 0.0 and matched numeric 0 at tolerance 0. Non-zero such values
      are now never considered equal to a numeric value (zero mantissas still match 0).
"""
from __future__ import annotations

from decimal import Decimal

import pyarrow as pa
import pytest

from app.core.compare import CompareSpec, run_compare
from app.core.engine import Engine

EMPTY = {"不一致": 0, "仅左表": 0, "仅右表": 0, "一致": 0}
D0 = pa.decimal128(38, 0)
D18 = pa.decimal128(38, 18)


def _summary(**kw) -> dict:
    d = dict(EMPTY)
    d.update(kw)
    return d


def _cmp_pair(left_tbl: pa.Table, right_tbl: pa.Table, tol: float = 0.0,
              null_as_zero: bool = False):
    eng = Engine()
    eng.put_arrow_table("L", left_tbl)
    eng.put_arrow_table("R", right_tbl)
    return run_compare(
        eng,
        CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")],
                    tolerance=tol, null_as_zero=null_as_zero),
    )


def _cmp_one(left_val, left_type, right_val, tol: float = 0.0, null_as_zero: bool = False,
             reverse: bool = False):
    if reverse:
        return _cmp_pair(
            pa.table({"k": ["k1"], "v": [right_val]}),
            pa.table({"k": ["k1"], "v": pa.array([left_val], type=left_type)}),
            tol, null_as_zero,
        )
    return _cmp_pair(
        pa.table({"k": ["k1"], "v": pa.array([left_val], type=left_type)}),
        pa.table({"k": ["k1"], "v": [right_val]}),
        tol, null_as_zero,
    )


# ---------------------------------------------------------------------------
# S-01: opposite-sign HUGEINT subtraction must not overflow
# ---------------------------------------------------------------------------
BIG = "9" + "0" * 37  # 9e37, scaled 38-digit integer fits HUGEINT on its own


@pytest.mark.parametrize(
    "left, right, tol, expected",
    [
        (BIG, "-" + BIG, 1.0, _summary(**{"不一致": 1})),
        (BIG, "-" + BIG, 1e30, _summary(**{"不一致": 1})),
        ("-" + BIG, BIG, 0.5, _summary(**{"不一致": 1})),
        (BIG, BIG, 1.0, _summary(**{"一致": 1})),
        ("-" + BIG, "-" + BIG, 1.5, _summary(**{"一致": 1})),
        (BIG, BIG + ".0001", 0.5, _summary(**{"一致": 1})),
        (BIG, BIG + ".0001", 0.0, _summary(**{"不一致": 1})),
        ("9" * 37, "-" + "9" * 37, 1.0, _summary(**{"不一致": 1})),
        ("9" * 38, "-" + "9" * 38, 1.0, _summary(**{"不一致": 1})),
        ("9" * 38, "-" + "9" * 38, 1e40, _summary(**{"一致": 1})),
    ],
)
def test_s01_opposite_sign_large_values(left, right, tol, expected):
    assert _cmp_one(Decimal(left), D0, right, tol).summary == expected
    assert _cmp_one(Decimal(left), D0, right, tol, reverse=True).summary == expected


def test_s01_opposite_sign_scaled_38_digits():
    a = Decimal("99999999999999999999.000000000000000000")
    b = "-99999999999999999999.000000000000000001"
    # Scaled magnitudes are 38 digits each; their distance (~2e38) exceeds HUGEINT,
    # but the comparison must stay exact and simply report a difference.
    assert _cmp_one(a, D18, b, 1e-18).summary == _summary(**{"不一致": 1})
    assert _cmp_one(a, D18, b, 1e30).summary == _summary(**{"一致": 1})
    assert _cmp_one(a, D18, str(a), 1e-18).summary == _summary(**{"一致": 1})


# ---------------------------------------------------------------------------
# S-02: generated helper / flag names must not collide with source columns
# ---------------------------------------------------------------------------
HELPER_TAGS = ["canon", "ceff", "clean", "blank", "dbl", "parse", "fl", "dg", "far"]


@pytest.mark.parametrize("colname", [f"__h_0_{t}" for t in HELPER_TAGS]
                         + ["__lp", "__rp", "__diff_0", "__h2_0_canon", "__h3_0_blank",
                            "__H_0_CANON"])
def test_s02_helper_name_collision_single_row(colname):
    cr = _cmp_pair(
        pa.table({"k": ["k1"], colname: ["FAKE"], "v": pa.array([1], type=pa.int64())}),
        pa.table({"k": ["k1"], colname: ["DIFF"], "v": pa.array(["1"], type=pa.string())}),
        0.0,
    )
    assert cr.summary == _summary(**{"一致": 1})


@pytest.mark.parametrize("colname", ["__h_0_canon", "__h_0_blank", "__h_0_dbl", "__h_0_parse",
                                     "__lp", "__h2_0_clean"])
def test_s02_helper_name_collision_multi_row(colname):
    cr = _cmp_pair(
        pa.table({"k": ["k1", "k2", "k3"], colname: ["a", "b", "c"],
                  "v": pa.array([1, 2, 3], type=pa.int64())}),
        pa.table({"k": ["k1", "k2", "k3"], colname: ["x", "y", "z"],
                  "v": pa.array(["1", "2.0", "3.000"], type=pa.string())}),
        0.5,
    )
    assert cr.summary == _summary(**{"一致": 3})


@pytest.mark.parametrize("colname", ["__lp", "__rp", "__diff_0"])
def test_s02_flag_columns_do_not_leak_into_diff_marker(colname):
    cr = _cmp_pair(
        pa.table({"k": ["k1"], colname: ["FAKE"], "v": pa.array([1], type=pa.int64())}),
        pa.table({"k": ["k1"], colname: ["DIFF"], "v": pa.array(["1"], type=pa.string())}),
        0.0,
    )
    assert cr.summary == _summary(**{"一致": 1})
    flag_col = cr.highlight["左_v"]
    assert flag_col in cr.hidden
    assert cr.table[flag_col].to_pylist() == [False]


def test_s02_default_helper_names_unchanged():
    cr = _cmp_pair(
        pa.table({"k": ["k1"], "v": pa.array([1], type=pa.int64())}),
        pa.table({"k": ["k1"], "v": ["1"]}),
        0.0,
    )
    assert "__h_0_canon" in cr.sql
    assert '"__diff_0"' in cr.sql


# ---------------------------------------------------------------------------
# S-03: scientific notation beyond the expansion limit must not match 0
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "left, right, tol, nz, expected",
    [
        (0, "1e-331", 0.0, False, _summary(**{"不一致": 1})),
        (0, "-1e-331", 0.0, False, _summary(**{"不一致": 1})),
        (0, "1e-400", 0.0, False, _summary(**{"不一致": 1})),
        (0, "1e331", 0.0, False, _summary(**{"不一致": 1})),
        (5, "1e-331", 0.0, False, _summary(**{"不一致": 1})),
        (0, "1e-330", 0.0, False, _summary(**{"不一致": 1})),
        (0, "1e-331", 0.0, True, _summary(**{"不一致": 1})),
        (0, "1e-331", 1e-300, False, _summary(**{"一致": 1})),
        (0, "0e-400", 0.0, False, _summary(**{"一致": 1})),
        (0, "0.000e-400", 0.0, False, _summary(**{"一致": 1})),
        (0, "-0.0e-999", 0.0, False, _summary(**{"一致": 1})),
        (0, "xyz", 0.0, False, _summary(**{"不一致": 1})),
    ],
)
def test_s03_unexpanded_scientific_text(left, right, tol, nz, expected):
    assert _cmp_one(left, pa.int64(), right, tol, nz).summary == expected
    assert _cmp_one(left, pa.int64(), right, tol, nz, reverse=True).summary == expected

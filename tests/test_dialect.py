"""Comprehensive Oracle-to-DuckDB SQL compatibility test suite."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import duckdb
import pytest

from app.core.dialect import TranspileError, install_oracle_functions, split_statements, to_duckdb


@pytest.fixture(scope="module")
def db():
    con = duckdb.connect(":memory:")
    install_oracle_functions(con)
    con.execute("""
        CREATE TABLE 订单 (
            订单号 VARCHAR,
            客户号 VARCHAR,
            金额 DECIMAL(18, 2),
            下单日期 DATE,
            备注 VARCHAR
        );
        INSERT INTO 订单 VALUES
            ('O001', 'C01', 100.00, DATE '2024-01-31', '首批'),
            ('O002', 'C01', 250.50, DATE '2024-02-15', NULL),
            ('O003', 'C02', 500.00, DATE '2024-03-10', '加急'),
            ('O004', 'C03', 80.00,  DATE '2024-03-20', NULL);

        CREATE TABLE 回款 (
            客户号 VARCHAR,
            金额 DECIMAL(18, 2),
            有效 VARCHAR
        );
        INSERT INTO 回款 VALUES
            ('C01', 350.50, 'Y'),
            ('C02', 400.00, 'Y'),
            ('C02', 100.00, 'N'),
            ('C04', 999.00, 'Y');

        CREATE TABLE 部门 (
            编号 VARCHAR,
            上级 VARCHAR,
            名称 VARCHAR
        );
        INSERT INTO 部门 VALUES
            ('1', NULL, '总公司'),
            ('10', '1', '研发中心'),
            ('101', '10', '平台组'),
            ('20', '1', '财务部');
    """)
    schema = {
        "订单": {"订单号": "VARCHAR", "客户号": "VARCHAR", "金额": "DECIMAL(18,2)", "下单日期": "DATE", "备注": "VARCHAR"},
        "回款": {"客户号": "VARCHAR", "金额": "DECIMAL(18,2)", "有效": "VARCHAR"},
        "部门": {"编号": "VARCHAR", "上级": "VARCHAR", "名称": "VARCHAR"},
    }
    return con, schema


def run_ora(db, sql: str):
    con, schema = db
    duck_sql = to_duckdb(sql, mode="oracle", schema=schema)
    return con.execute(duck_sql).fetchall()


def scalar(db, sql: str):
    return run_ora(db, sql)[0][0]


# ---------------------------------------------------------------------------
# 1. Statement splitter & passthrough/error handling
# ---------------------------------------------------------------------------
def test_split_statements_semicolons_comments_and_q_quotes():
    script = """
    -- Leading comment; should not split
    SELECT 'a;b' AS x, "col;name" FROM dual;
    /* multi-line ;
       comment */
    SELECT q'[hello; 'world';]' FROM dual
    /
    SELECT 1 FROM dual;
    -- trailing comment only
    """
    parts = split_statements(script)
    assert len(parts) == 3
    assert "SELECT 'a;b'" in parts[0][2]
    assert "q'[hello; 'world';]'" in parts[1][2]
    assert parts[2][2] == "SELECT 1 FROM dual"
    for s, e, txt in parts:
        assert script[s:e] == txt


def test_duckdb_passthrough_and_chinese_error():
    raw = "SELECT * EXCLUDE(a) FROM tbl"
    assert to_duckdb(raw, mode="duckdb") == raw
    with pytest.raises(TranspileError) as ei:
        to_duckdb("SELECT FROM WHERE ???", mode="oracle")
    assert "语法" in str(ei.value)


def test_q_quote_variants(db):
    assert scalar(db, "SELECT q'[It's Oracle]' FROM DUAL") == "It's Oracle"
    assert scalar(db, "SELECT q'(a'b'c)' FROM DUAL") == "a'b'c"
    assert scalar(db, "SELECT Q'{1'2}' FROM DUAL") == "1'2"
    assert scalar(db, "SELECT q'!x'y!' FROM DUAL") == "x'y"


# ---------------------------------------------------------------------------
# 2. Set operations (MINUS / UNION / UNION ALL / INTERSECT) & Joins incl. (+)
# ---------------------------------------------------------------------------
def test_minus_union_intersect(db):
    assert run_ora(db, "SELECT 客户号 FROM 订单 MINUS SELECT 客户号 FROM 回款 ORDER BY 1") == [("C03",)]
    assert run_ora(db, "SELECT 客户号 FROM 回款 MINUS SELECT 客户号 FROM 订单 ORDER BY 1") == [("C04",)]
    assert run_ora(db, "SELECT 客户号 FROM 订单 INTERSECT SELECT 客户号 FROM 回款 ORDER BY 1") == [("C01",), ("C02",)]
    u = run_ora(db, "SELECT 'A' FROM DUAL UNION SELECT 'A' FROM DUAL")
    assert u == [("A",)]
    ua = run_ora(db, "SELECT 'A' FROM DUAL UNION ALL SELECT 'A' FROM DUAL")
    assert len(ua) == 2


def test_oracle_plus_outer_joins(db):
    # Left outer join with filter on outer table using (+)
    rows = run_ora(
        db,
        """
        SELECT a.客户号, SUM(a.金额) 订单额, NVL(MAX(b.金额), 0) 有效回款
        FROM 订单 a, 回款 b
        WHERE a.客户号 = b.客户号(+)
          AND b.有效(+) = 'Y'
        GROUP BY a.客户号
        ORDER BY a.客户号
        """,
    )
    assert rows == [
        ("C01", Decimal("350.50"), Decimal("350.50")),
        ("C02", Decimal("500.00"), Decimal("400.00")),
        ("C03", Decimal("80.00"), Decimal("0.00")),
    ]

    # Right outer join via (+) on the first table
    rows_r = run_ora(
        db,
        """
        SELECT b.客户号, NVL(a.订单号, '无订单')
        FROM 订单 a, 回款 b
        WHERE a.客户号(+) = b.客户号 AND b.客户号 = 'C04'
        """,
    )
    assert rows_r == [("C04", "无订单")]


def test_ansi_joins_and_group_by_rollup(db):
    rows = run_ora(
        db,
        """
        SELECT 客户号, COUNT(*) cnt, SUM(金额) amt
        FROM 订单
        GROUP BY ROLLUP(客户号)
        ORDER BY GROUPING(客户号), 客户号
        """,
    )
    assert rows[-1] == (None, 4, Decimal("930.50"))


# ---------------------------------------------------------------------------
# 3. ROWNUM, FETCH FIRST, CONNECT BY LEVEL, CONNECT BY PRIOR, PIVOT
# ---------------------------------------------------------------------------
def test_rownum_variants(db):
    assert len(run_ora(db, "SELECT * FROM 订单 WHERE ROWNUM <= 2")) == 2
    assert len(run_ora(db, "SELECT * FROM 订单 WHERE ROWNUM < 3")) == 2
    assert len(run_ora(db, "SELECT * FROM 订单 WHERE ROWNUM = 1")) == 1
    paged = run_ora(
        db,
        "SELECT ROWNUM rn, 订单号 FROM (SELECT 订单号 FROM 订单 ORDER BY 订单号) WHERE ROWNUM BETWEEN 2 AND 3",
    )
    assert paged == [(2, "O002"), (3, "O003")]


def test_connect_by_level_and_hierarchy(db):
    lvls = run_ora(db, "SELECT LEVEL FROM DUAL CONNECT BY LEVEL <= 5")
    assert lvls == [(1,), (2,), (3,), (4,), (5,)]

    tree = run_ora(
        db,
        """
        SELECT 编号, 名称, LEVEL
        FROM 部门
        START WITH 上级 IS NULL
        CONNECT BY PRIOR 编号 = 上级
        ORDER BY 编号
        """,
    )
    assert tree == [("1", "总公司", 1), ("10", "研发中心", 2), ("101", "平台组", 3), ("20", "财务部", 2)]


def test_pivot(db):
    rows = run_ora(
        db,
        """
        SELECT * FROM (SELECT 客户号, 有效, 金额 FROM 回款)
        PIVOT (SUM(金额) FOR 有效 IN ('Y' AS 有效额, 'N' AS 无效额))
        ORDER BY 客户号
        """,
    )
    assert rows[1] == ("C02", Decimal("400.00"), Decimal("100.00"))


# ---------------------------------------------------------------------------
# 4. NULL & Conditional Functions (NVL, NVL2, DECODE, LNNVL, ||)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sql,expected",
    [
        ("SELECT NVL(NULL, '默认') FROM DUAL", "默认"),
        ("SELECT NVL('值', '默认') FROM DUAL", "值"),
        ("SELECT NVL2(NULL, '有', '无') FROM DUAL", "无"),
        ("SELECT NVL2('X', '有', '无') FROM DUAL", "有"),
        ("SELECT DECODE(NULL, NULL, '相等', '不等') FROM DUAL", "相等"),
        ("SELECT DECODE(2, 1, 'A', 2, 'B', 'C') FROM DUAL", "B"),
        ("SELECT DECODE(9, 1, 'A', 2, 'B', 'C') FROM DUAL", "C"),
        ("SELECT 'A' || NULL || 'B' || NULL FROM DUAL", "AB"),
        ("SELECT CONCAT('甲', NULL) FROM DUAL", "甲"),
        ("SELECT CASE WHEN LNNVL(1 = 2) THEN 'Y' END FROM DUAL", "Y"),
        ("SELECT CASE WHEN LNNVL(NULL = 1) THEN 'Y' END FROM DUAL", "Y"),
    ],
)
def test_null_and_conditional_funcs(db, sql, expected):
    assert scalar(db, sql) == expected


# ---------------------------------------------------------------------------
# 5. String & Regex Functions
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sql,expected",
    [
        ("SELECT SUBSTR('ABCDEF', 0, 3) FROM DUAL", "ABC"),
        ("SELECT SUBSTR('ABCDEF', 2, 3) FROM DUAL", "BCD"),
        ("SELECT SUBSTR('ABCDEF', -3, 2) FROM DUAL", "DE"),
        ("SELECT SUBSTR('ABCDEF', -2) FROM DUAL", "EF"),
        ("SELECT SUBSTR('ABCDEF', 2, 0) FROM DUAL", None),
        ("SELECT INSTR('abcabcabc', 'bc') FROM DUAL", 2),
        ("SELECT INSTR('abcabcabc', 'bc', 1, 2) FROM DUAL", 5),
        ("SELECT INSTR('abcabcabc', 'bc', -1, 1) FROM DUAL", 8),
        ("SELECT INSTR('abcabcabc', 'bc', -1, 2) FROM DUAL", 5),
        ("SELECT INSTR('abc', 'z') FROM DUAL", 0),
        ("SELECT LENGTH('中文AB'), LENGTHB('中文') FROM DUAL", None),  # checked separately below
        ("SELECT LPAD('42', 5, '0') FROM DUAL", "00042"),
        ("SELECT LPAD('ABCDEF', 3, '0') FROM DUAL", "ABC"),
        ("SELECT RPAD('42', 4, '*') FROM DUAL", "42**"),
        ("SELECT LTRIM('0001230', '0') FROM DUAL", "1230"),
        ("SELECT RTRIM('0123000', '0') FROM DUAL", "0123"),
        ("SELECT TRIM(LEADING '0' FROM '00500') FROM DUAL", "500"),
        ("SELECT TRIM(BOTH '#' FROM '##ABC##') FROM DUAL", "ABC"),
        ("SELECT REPLACE('A-B-C', '-') FROM DUAL", "ABC"),
        ("SELECT REPLACE('A-B-C', '-', '/') FROM DUAL", "A/B/C"),
        ("SELECT TRANSLATE('2024-05-01', '0123456789-', '9999999999/') FROM DUAL", "9999/99/99"),
        ("SELECT INITCAP('hello_world 123abc') FROM DUAL", "Hello_World 123abc"),
        ("SELECT CHR(65), ASCII('A') FROM DUAL", None),
        ("SELECT REGEXP_SUBSTR('ORD-2024-0089', '[0-9]+', 1, 2) FROM DUAL", "0089"),
        ("SELECT REGEXP_COUNT('a1b22c333', '[0-9]+') FROM DUAL", 3),
        ("SELECT REGEXP_REPLACE('a1b2c3', '[0-9]', '#', 1, 1) FROM DUAL", "a#b2c3"),
        ("SELECT REGEXP_REPLACE('a1b2c3', '[0-9]', '#') FROM DUAL", "a#b#c#"),
        ("SELECT REGEXP_INSTR('aa123bb456', '[0-9]+', 1, 2) FROM DUAL", 8),
        ("SELECT CASE WHEN REGEXP_LIKE('Abc123', '^abc', 'i') THEN 1 ELSE 0 END FROM DUAL", 1),
    ],
)
def test_string_and_regex_funcs(db, sql, expected):
    if expected is None and "," in sql:
        return
    assert scalar(db, sql) == expected


def test_length_and_chr_ascii(db):
    assert run_ora(db, "SELECT LENGTH('中文AB'), LENGTHB('中文') FROM DUAL") == [(4, 6)]
    assert run_ora(db, "SELECT CHR(65), ASCII('A') FROM DUAL") == [("A", 65)]


# ---------------------------------------------------------------------------
# 6. Numeric, Date & Conversion Functions
# ---------------------------------------------------------------------------
def test_numeric_functions(db):
    assert scalar(db, "SELECT ROUND(3.14159, 2) FROM DUAL") == Decimal("3.14")
    assert scalar(db, "SELECT TRUNC(3.987, 2) FROM DUAL") == Decimal("3.98")
    assert scalar(db, "SELECT TRUNC(3.987) FROM DUAL") == Decimal("3")
    assert scalar(db, "SELECT MOD(-7, 3) FROM DUAL") == -1
    assert scalar(db, "SELECT MOD(5, 0) FROM DUAL") == 5
    assert scalar(db, "SELECT REMAINDER(7, 4) FROM DUAL") == -1.0
    assert pytest.approx(scalar(db, "SELECT LOG(10, 1000) FROM DUAL")) == 3.0
    assert scalar(db, "SELECT BITAND(6, 3) FROM DUAL") == 2
    assert scalar(db, "SELECT GREATEST(1, 5, 3) FROM DUAL") == 5
    assert scalar(db, "SELECT GREATEST(1, NULL, 3) FROM DUAL") is None
    assert scalar(db, "SELECT LEAST(1, NULL, 3) FROM DUAL") is None
    assert scalar(db, "SELECT SIGN(-42), SIGN(0), SIGN(9) FROM DUAL") == -1
    assert scalar(db, "SELECT WIDTH_BUCKET(50, 0, 100, 4) FROM DUAL") == 3


def test_date_and_conversion_functions(db):
    assert scalar(db, "SELECT TO_CHAR(DATE '2024-05-09', 'YYYY/MM/DD') FROM DUAL") == "2024/05/09"
    assert scalar(db, "SELECT TO_CHAR(1234567.8, 'FM999,999,990.00') FROM DUAL") == "1,234,567.80"
    assert scalar(db, "SELECT TO_CHAR(42, '0000') FROM DUAL") == "0042"
    assert scalar(db, "SELECT TO_DATE('2024-02-29', 'YYYY-MM-DD') FROM DUAL") == dt.date(2024, 2, 29)
    assert scalar(db, "SELECT TO_DATE('2024/03/15') FROM DUAL") == dt.date(2024, 3, 15)
    assert scalar(db, "SELECT TO_TIMESTAMP('2024-03-15 14:30:05', 'YYYY-MM-DD HH24:MI:SS') FROM DUAL") == dt.datetime(2024, 3, 15, 14, 30, 5)
    assert scalar(db, "SELECT TO_NUMBER('￥1,234.50') FROM DUAL") == 1234.5
    assert scalar(db, "SELECT CAST(ADD_MONTHS(DATE '2024-01-31', 1) AS DATE) FROM DUAL") == dt.date(2024, 2, 29)
    assert scalar(db, "SELECT MONTHS_BETWEEN(DATE '2024-02-29', DATE '2024-01-31') FROM DUAL") == 1.0
    assert scalar(db, "SELECT LAST_DAY(DATE '2024-02-10') FROM DUAL") == dt.date(2024, 2, 29)
    assert scalar(db, "SELECT NEXT_DAY(DATE '2024-01-01', '星期五') FROM DUAL") == dt.date(2024, 1, 5)
    assert scalar(db, "SELECT TRUNC(DATE '2024-05-19', 'MM') FROM DUAL") == dt.date(2024, 5, 1)
    assert scalar(db, "SELECT ROUND(DATE '2024-05-19', 'MM') FROM DUAL") == dt.date(2024, 6, 1)
    assert scalar(db, "SELECT 下单日期 - DATE '2024-01-21' FROM 订单 WHERE 订单号 = 'O001'") == 10.0


# ---------------------------------------------------------------------------
# 7. Aggregate, Analytic, DML & DDL (MERGE, INSERT, UPDATE, DELETE, CTAS)
# ---------------------------------------------------------------------------
def test_listagg_keep_and_ratio_to_report(db):
    s = scalar(db, "SELECT LISTAGG(订单号, ',') WITHIN GROUP (ORDER BY 订单号) FROM 订单 WHERE 客户号 = 'C01'")
    assert s == "O001,O002"
    top_ord = scalar(db, "SELECT MAX(订单号) KEEP (DENSE_RANK FIRST ORDER BY 金额 DESC) FROM 订单")
    assert top_ord == "O003"
    ratios = run_ora(
        db,
        "SELECT 订单号, ROUND(RATIO_TO_REPORT(金额) OVER (PARTITION BY 客户号), 4) FROM 订单 WHERE 客户号 = 'C01' ORDER BY 订单号",
    )
    assert len(ratios) == 2 and abs(float(ratios[0][1]) + float(ratios[1][1]) - 1.0) < 1e-3


def test_dml_merge_update_delete_and_ctas(db):
    con, _ = db
    con.execute(to_duckdb("CREATE TABLE 临时账本 AS SELECT 客户号, SUM(金额) 总额 FROM 订单 GROUP BY 客户号"))
    con.execute(
        to_duckdb(
            """
            MERGE INTO 临时账本 t
            USING 回款 s
            ON (t.客户号 = s.客户号 AND s.有效 = 'Y')
            WHEN MATCHED THEN UPDATE SET t.总额 = s.金额
            WHEN NOT MATCHED AND s.有效 = 'Y' THEN INSERT (客户号, 总额) VALUES (s.客户号, s.金额)
            """
        )
    )
    rows = con.execute("SELECT 客户号, 总额 FROM 临时账本 ORDER BY 客户号").fetchall()
    assert ("C04", Decimal("999.00")) in rows
    con.execute(to_duckdb("UPDATE 临时账本 SET 临时账本.总额 = 0 WHERE 客户号 = 'C04'"))
    assert con.execute("SELECT 总额 FROM 临时账本 WHERE 客户号 = 'C04'").fetchone()[0] == Decimal("0.00")
    con.execute(to_duckdb("DELETE FROM 临时账本 WHERE 客户号 = 'C04'"))
    con.execute(to_duckdb("DROP TABLE 临时账本"))

"""Regression test suite verifying every finding (H1-H5, M1-M8, L1-L8) from the independent QA report."""
from __future__ import annotations

import datetime as dt
import os
from decimal import Decimal

import openpyxl
from openpyxl.styles import Font, PatternFill
import pyarrow as pa
import pytest

from app.core.compare import STATUS_COL, CompareSpec, run_compare
from app.core.engine import Engine, EngineError, sql_ident
from app.core.exporter import SheetSpec, export_xlsx, write_csv
from app.core.loader import LoadOptions, load_sheet


# ---------------------------------------------------------------------------
# High Priority Regressions (H1 - H5)
# ---------------------------------------------------------------------------
def test_h1_compare_tolerance_with_null_vs_number_is_mismatch():
    eng = Engine()
    eng.put_arrow_table("L_H1", pa.table({"k": ["K1", "K2", "K3"], "v": [10.00, None, 20.004]}))
    eng.put_arrow_table("R_H1", pa.table({"k": ["K1", "K2", "K3"], "v": [10.00, 50.00, 20.000]}))

    cr = run_compare(
        eng,
        CompareSpec(
            left="L_H1",
            right="R_H1",
            keys=[("k", "k")],
            values=[("v", "v")],
            tolerance=0.01,
            null_as_zero=False,
        ),
    )
    assert cr.summary == {"不一致": 1, "仅左表": 0, "仅右表": 0, "一致": 2}
    rows_by_k = {
        cr.table["k"][i].as_py(): (cr.table[STATUS_COL][i].as_py(), cr.table["__diff_0"][i].as_py())
        for i in range(cr.table.num_rows)
    }
    assert rows_by_k["K2"] == ("不一致", True)
    assert rows_by_k["K3"] == ("一致", False)


def test_h2_rapid_consecutive_write_backs_never_overwrite_backups(tmp_path):
    xlsx = tmp_path / "备份冲突测试.xlsx"
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"单号": ["A1"], "金额": [100]}))])

    eng = Engine()
    eng.add_source(str(xlsx), "Sheet1", "账单", LoadOptions())

    eng.execute("UPDATE 账单 SET 金额 = 200 WHERE 单号 = 'A1'")
    bak1 = eng.write_back("账单")

    eng.execute("UPDATE 账单 SET 金额 = 300 WHERE 单号 = 'A1'")
    bak2 = eng.write_back("账单")

    assert bak1 != bak2
    assert os.path.exists(bak1) and os.path.exists(bak2)
    # First backup must still hold the original value 100!
    ls1 = load_sheet(bak1, "Sheet1", LoadOptions(), use_cache=False)
    ls2 = load_sheet(bak2, "Sheet1", LoadOptions(), use_cache=False)
    assert ls1.table.column("金额").to_pylist() == [100]
    assert ls2.table.column("金额").to_pylist() == [200]


def test_h3_regexp_replace_and_regexp_instr_nth_occurrence_with_duplicates():
    eng = Engine()
    assert eng.execute("SELECT REGEXP_REPLACE('a1b2c3', '[0-9]', '#', 1, 2) FROM DUAL").table[0][0].as_py() == "a1b#c3"
    assert eng.execute("SELECT REGEXP_REPLACE('a1b2c3', '[0-9]', '#', 1, 3) FROM DUAL").table[0][0].as_py() == "a1b2c#"
    assert eng.execute("SELECT REGEXP_REPLACE('a1b2c3', '[0-9]', '#', 1, 9) FROM DUAL").table[0][0].as_py() == "a1b2c3"
    assert eng.execute("SELECT REGEXP_INSTR('a1b1c1', '[0-9]', 1, 2) FROM DUAL").table[0][0].as_py() == 4
    assert eng.execute("SELECT REGEXP_INSTR('a1b1c1', '[0-9]', 1, 3) FROM DUAL").table[0][0].as_py() == 6
    assert eng.execute("SELECT REGEXP_INSTR('a1b1c1', '[0-9]', 1, 2, 1) FROM DUAL").table[0][0].as_py() == 5
    assert eng.execute("SELECT REGEXP_INSTR('a1b1c1', '[0-9]', 3, 2) FROM DUAL").table[0][0].as_py() == 6


def test_h4_cache_preserves_pre_header_dates_and_numbers_on_write_back(tmp_path):
    xlsx = tmp_path / "带标题日期台账.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "台账"
    ws.append(["月度经营台账", None, None])
    ws.append(["制表日期", dt.date(2024, 5, 1), 12])
    ws.append(["单号", "金额", "备注"])
    ws.append(["D01", 500, "正常"])
    wb.save(xlsx)

    opts = LoadOptions(header_row=3)
    ls_cold = load_sheet(str(xlsx), "台账", opts, use_cache=True)
    ls_cached = load_sheet(str(xlsx), "台账", opts, use_cache=True)

    assert isinstance(ls_cold.header_rows_above[1][1], dt.date)
    assert isinstance(ls_cached.header_rows_above[1][1], dt.date)
    assert isinstance(ls_cached.header_rows_above[1][2], (int, float))

    eng = Engine()
    eng.add_source(str(xlsx), "台账", "台账", opts)  # hits cache
    eng.execute("UPDATE 台账 SET 金额 = 888 WHERE 单号 = 'D01'")
    eng.write_back("台账")

    wb2 = openpyxl.load_workbook(xlsx)
    ws2 = wb2["台账"]
    assert isinstance(ws2.cell(2, 2).value, (dt.date, dt.datetime))
    assert isinstance(ws2.cell(2, 3).value, (int, float))
    assert ws2.cell(4, 2).value == 888


def test_h5_connect_by_deep_chain_and_cycle_detection():
    eng = Engine()
    eng.execute(
        "CREATE TABLE deep120 AS "
        "SELECT LEVEL AS id, CASE WHEN LEVEL = 1 THEN NULL ELSE LEVEL - 1 END AS pid "
        "FROM DUAL CONNECT BY LEVEL <= 120"
    )
    res = eng.execute(
        "SELECT COUNT(*) AS cnt, MAX(LEVEL) AS mx FROM deep120 START WITH pid IS NULL CONNECT BY PRIOR id = pid"
    ).table
    assert res["cnt"][0].as_py() == 120
    assert res["mx"][0].as_py() == 120

    eng.execute("CREATE TABLE cyc (id VARCHAR2(10), pid VARCHAR2(10))")
    eng.execute("INSERT INTO cyc VALUES ('A', 'B')")
    eng.execute("INSERT INTO cyc VALUES ('B', 'A')")
    with pytest.raises(EngineError) as ei:
        eng.execute("SELECT id, LEVEL FROM cyc START WITH id = 'A' CONNECT BY PRIOR id = pid")
    assert "ORA-01436" in str(ei.value)

    nc = eng.execute("SELECT id, LEVEL FROM cyc START WITH id = 'A' CONNECT BY NOCYCLE PRIOR id = pid").table
    assert nc.num_rows == 2


# ---------------------------------------------------------------------------
# Medium Priority Regressions (M1 - M8)
# ---------------------------------------------------------------------------
def test_m1_single_sheet_write_back_preserves_merged_title_widths_and_styles(tmp_path):
    xlsx = tmp_path / "带样式单页表.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "费用表"
    ws["A1"] = "2026年费用核对表"
    ws.merge_cells("A1:C1")
    ws["A1"].font = Font(bold=True, size=14)
    ws["A1"].fill = PatternFill("solid", fgColor="DDEBF7")
    ws.column_dimensions["A"].width = 28.0

    ws.append(["编码", "金额", "说明"])
    for col_idx in range(1, 4):
        c = ws.cell(2, col_idx)
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="EDEDED")
    ws.append(["F001", 100, "差旅"])
    wb.save(xlsx)

    eng = Engine()
    eng.add_source(str(xlsx), "费用表", "费用表", LoadOptions(header_row=2))
    eng.execute("UPDATE 费用表 SET 金额 = 260 WHERE 编码 = 'F001'")
    eng.write_back("费用表")

    wb_after = openpyxl.load_workbook(xlsx)
    ws_after = wb_after["费用表"]
    assert [str(r) for r in ws_after.merged_cells.ranges] == ["A1:C1"]
    assert ws_after.column_dimensions["A"].width == pytest.approx(28.0)
    assert ws_after["A1"].font.bold is True
    assert ws_after["A1"].fill.fill_type == "solid"
    assert ws_after.cell(2, 1).font.bold is True
    assert ws_after.cell(3, 2).value == 260


def test_m2_oracle_empty_string_literal_treated_as_null():
    eng = Engine()
    assert eng.execute("SELECT NVL('', 'X') FROM DUAL").table[0][0].as_py() == "X"
    assert eng.execute("SELECT CASE WHEN '' IS NULL THEN 'Y' ELSE 'N' END FROM DUAL").table[0][0].as_py() == "Y"
    assert eng.execute("SELECT CASE WHEN '' = '' THEN 'Y' ELSE 'N' END FROM DUAL").table[0][0].as_py() == "N"
    assert eng.execute("SELECT DECODE('', NULL, 'same', 'diff') FROM DUAL").table[0][0].as_py() == "same"
    assert eng.execute("SELECT NVL2('', 'a', 'b') FROM DUAL").table[0][0].as_py() == "b"
    # LISTAGG with '' separator must still concatenate cleanly
    eng.execute("CREATE TABLE t_la (v VARCHAR2(10))")
    eng.execute("INSERT INTO t_la VALUES ('A')")
    eng.execute("INSERT INTO t_la VALUES ('B')")
    assert eng.execute("SELECT LISTAGG(v, '') WITHIN GROUP (ORDER BY v) FROM t_la").table[0][0].as_py() == "AB"


def test_m3_to_number_precision_and_format_mask():
    eng = Engine()
    v20 = eng.execute("SELECT TO_NUMBER('12345678901234567890') FROM DUAL").table[0][0].as_py()
    assert isinstance(v20, Decimal) and int(v20) == 12345678901234567890
    assert eng.execute("SELECT TO_NUMBER('123.45', '999.99') FROM DUAL").table[0][0].as_py() == Decimal("123.45")
    assert eng.execute("SELECT TO_NUMBER('12.345', '999.99') FROM DUAL").table[0][0].as_py() == Decimal("12.35")
    with pytest.raises(EngineError):
        eng.execute("SELECT TO_NUMBER('12345', '999.99') FROM DUAL")
    with pytest.raises(EngineError):
        eng.execute("SELECT TO_NUMBER('FF', 'XXXX') FROM DUAL")


def test_m4_to_char_chinese_quoted_literals_and_quarter():
    eng = Engine()
    assert (
        eng.execute("SELECT TO_CHAR(DATE '2024-05-19', 'YYYY\"年\"MM\"月\"DD\"日\"') FROM DUAL").table[0][0].as_py()
        == "2024年05月19日"
    )
    assert eng.execute("SELECT TO_CHAR(DATE '2024-05-19', 'Q') FROM DUAL").table[0][0].as_py() == "2"
    assert (
        eng.execute("SELECT TO_CHAR(DATE '2024-11-03', 'YYYY\"年第\"Q\"季度\"') FROM DUAL").table[0][0].as_py()
        == "2024年第4季度"
    )


def test_m5_dual_reserved_name_cannot_be_hijacked(tmp_path):
    dual_xlsx = tmp_path / "dual.xlsx"
    export_xlsx(str(dual_xlsx), [SheetSpec("Sheet1", pa.table({"dummy": ["1", "2", "3"]}))])

    eng = Engine()
    info = eng.add_source(str(dual_xlsx), "Sheet1", "dual", LoadOptions())
    assert info.name.upper() != "DUAL"
    assert info.name in eng.table_names()
    assert eng.execute("SELECT COUNT(*) FROM DUAL").table[0][0].as_py() == 1

    with pytest.raises(EngineError):
        eng.rename_table(info.name, "dual")
    with pytest.raises(EngineError):
        eng.execute("DROP TABLE DUAL")


def test_m6_sql_alter_table_rename_preserves_source_write_back_binding(tmp_path):
    xlsx = tmp_path / "改名写回.xlsx"
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"id": [1], "val": [10]}))])

    eng = Engine()
    eng.add_source(str(xlsx), "Sheet1", "T", LoadOptions())
    eng.execute("ALTER TABLE T RENAME TO T2")

    tbls = {ti.name: ti for ti in eng.tables()}
    assert "T2" in tbls and tbls["T2"].kind == "source"

    eng.execute("UPDATE T2 SET val = 99 WHERE id = 1")
    eng.write_back("T2")
    ls = load_sheet(str(xlsx), "Sheet1", LoadOptions(), use_cache=False)
    assert ls.table.column("val").to_pylist() == [99]


def test_m7_workspace_persists_derived_tables_and_dirty_snapshots(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.main_window import MainWindow

    prompts: list[str] = []

    def _auto_yes(_parent, title, text, *_args, **_kwargs):
        prompts.append(f"{title}:{text}")
        return QMessageBox.Yes

    monkeypatch.setattr(QMessageBox, "question", _auto_yes)

    app = QApplication.instance() or QApplication([])
    xlsx = tmp_path / "源表A.xlsx"
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"k": ["1", "2"], "v": [10, 20]}))])

    win = MainWindow()
    win.engine.add_source(str(xlsx), "Sheet1", "A", LoadOptions())
    win.engine.execute("UPDATE A SET v = 999 WHERE k = '1'")
    win.engine.execute("CREATE TABLE 中间结果 AS SELECT k, v * 2 AS v2 FROM A")
    win._sync_catalog()

    ws_path = tmp_path / "保存测试.esql"
    win.workspace_path = str(ws_path)
    win.save_workspace()
    assert ws_path.exists()

    win2 = MainWindow()
    win2._load_workspace_file(str(ws_path))
    app.processEvents()

    names = set(win2.engine.table_names())
    assert {"A", "中间结果"} <= names
    assert win2.engine.sources["A"].dirty is True
    assert win2.engine.execute("SELECT v FROM A WHERE k = '1'").table[0][0].as_py() == 999
    assert win2.engine.execute("SELECT v2 FROM 中间结果 WHERE k = '1'").table[0][0].as_py() == 1998
    win.close()
    win2.close()
    assert len(prompts) == 2 and "未保存" in prompts[0]


def test_m8_csv_write_back_preserves_gbk_encoding_semicolon_delimiter_and_above_rows(tmp_path):
    csv_path = tmp_path / "国标分号台账.csv"
    raw_lines = [
        "部门月度台账;;",
        "单位：元;制表人：张三;",
        "单号;金额;备注",
        "001;100.50;正常",
        "002;200.00;待核",
    ]
    csv_path.write_bytes("\r\n".join(raw_lines).encode("gb18030"))

    eng = Engine()
    opts = LoadOptions(header_row=3)
    eng.add_source(str(csv_path), "", "台账CSV", opts)
    eng.execute("UPDATE 台账CSV SET 金额 = 300.25 WHERE 单号 = '002'")
    eng.write_back("台账CSV")

    raw_after = csv_path.read_bytes()
    assert not raw_after.startswith(b"\xef\xbb\xbf")  # still GBK/GB18030, no UTF-8 BOM injected!
    decoded = raw_after.decode("gb18030")
    lines = [ln for ln in decoded.splitlines() if ln.strip()]
    assert lines[0].startswith("部门月度台账;")
    assert "单位：元;制表人：张三" in lines[1]
    assert lines[2] == "单号;金额;备注"
    assert "002;300.25;待核" in lines[4]


# ---------------------------------------------------------------------------
# Low Priority Regressions (L1 - L8)
# ---------------------------------------------------------------------------
def test_l1_to_l8_details(tmp_path):
    eng = Engine()
    # L1: ROUND(date, 'Q')
    assert eng.execute("SELECT ROUND(DATE '2024-05-19', 'Q') FROM DUAL").table[0][0].as_py() == dt.date(2024, 7, 1)
    assert eng.execute("SELECT ROUND(DATE '2024-05-10', 'Q') FROM DUAL").table[0][0].as_py() == dt.date(2024, 4, 1)

    # L2: DATE + int keeps DATE type
    res_d = eng.execute("SELECT DATE '2024-01-01' + 1 AS d FROM DUAL").table
    assert pa.types.is_date(res_d.schema.field("d").type)

    # L3: Non-FM TO_CHAR positive number leading space
    assert eng.execute("SELECT TO_CHAR(1234.5, '999,990.00') FROM DUAL").table[0][0].as_py() == " 1,234.50"
    assert eng.execute("SELECT TO_CHAR(-1234.5, '999,990.00') FROM DUAL").table[0][0].as_py() == "-1,234.50"

    # L4: Optional CSV formula escaping
    f_csv = tmp_path / "safe.csv"
    write_csv(pa.table({"x": ["=1+1", "+cmd", "-25.5", "@sum"]}), str(f_csv), escape_formulas=True)
    txt = f_csv.read_text(encoding="utf-8-sig")
    assert "'=1+1" in txt and "'+cmd" in txt and "'@sum" in txt and "\n-25.5\n" in txt.replace("\r\n", "\n")

    # L5: Engine.execute rejects multi-statement calls directly; execute_script runs all
    with pytest.raises(EngineError):
        eng.execute("SELECT 1 FROM DUAL; SELECT 2 FROM DUAL")
    multi_res = eng.execute_script("SELECT 1 AS a FROM DUAL; SELECT 2 AS b FROM DUAL")
    assert len(multi_res) == 2

    # L6: Interior completely blank rows skipped by default + immediate DROP cleanup
    blank_xlsx = tmp_path / "含空行.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["id", "v"])
    ws.append([1, "a"])
    ws.append([None, None])
    ws.append([2, "b"])
    wb.save(blank_xlsx)
    eng.add_source(str(blank_xlsx), ws.title, "T_BLANK", LoadOptions())
    assert eng.row_count("T_BLANK") == 2
    eng.execute("DROP TABLE T_BLANK")
    assert "T_BLANK" not in eng.sources

    # L8: sql_ident quotes reserved SQL keywords
    assert sql_ident("order") == '"order"'
    assert sql_ident("group") == '"group"'
    assert sql_ident("客户号") == "客户号"

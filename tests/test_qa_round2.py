"""Regression test suite for Round-2 QA audit findings (L4 UI wiring, R1-R9)."""
from __future__ import annotations

import builtins
import io
import os
import zipfile

import openpyxl
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Font
import PIL.Image
import pyarrow as pa
import pytest

from app.core.engine import Engine, EngineError
from app.core.exporter import FAST_WRITEBACK_THRESHOLD, SheetSpec, export_xlsx, save_table
from app.core.loader import LoadOptions, load_sheet


def test_r1_and_r6_connect_by_with_table_alias_and_prior_expressions():
    eng = Engine()
    eng.execute("CREATE TABLE cyc (id VARCHAR2(10), pid VARCHAR2(10))")
    eng.execute("INSERT INTO cyc VALUES ('A', 'B')")
    eng.execute("INSERT INTO cyc VALUES ('B', 'A')")

    # R1: Table alias in FROM, START WITH, CONNECT BY NOCYCLE, and SELECT list
    res_nc = eng.execute(
        "SELECT c.id, LEVEL AS lvl FROM cyc c START WITH c.id = 'A' CONNECT BY NOCYCLE PRIOR c.id = c.pid ORDER BY LEVEL"
    ).table
    assert res_nc["id"].to_pylist() == ["A", "B"]
    assert res_nc["lvl"].to_pylist() == [1, 2]

    # Cycle detection still raises ORA-01436 when using table aliases
    with pytest.raises(EngineError) as ei:
        eng.execute("SELECT c.id, LEVEL FROM cyc c START WITH c.id = 'A' CONNECT BY PRIOR c.id = c.pid")
    assert "ORA-01436" in str(ei.value)

    # R6: PRIOR applied to arithmetic / compound expressions
    eng.execute("CREATE TABLE tree_num (id NUMBER(10), pid NUMBER(10), name VARCHAR2(20))")
    eng.execute("INSERT INTO tree_num VALUES (1, NULL, 'root')")
    eng.execute("INSERT INTO tree_num VALUES (2, 1, 'child1')")
    eng.execute("INSERT INTO tree_num VALUES (3, 2, 'grand1')")

    res_expr = eng.execute(
        "SELECT t.id, t.name, LEVEL AS lvl FROM tree_num t "
        "START WITH t.pid IS NULL CONNECT BY PRIOR t.id + 0 = t.pid ORDER BY LEVEL"
    ).table
    assert res_expr["id"].to_pylist() == [1, 2, 3]
    assert res_expr["lvl"].to_pylist() == [1, 2, 3]

    res_paren = eng.execute(
        "SELECT id, LEVEL AS lvl FROM tree_num "
        "START WITH id = 1 CONNECT BY PRIOR (id + 1) = id AND LEVEL <= 3 ORDER BY LEVEL"
    ).table
    assert res_paren["id"].to_pylist() == [1, 2, 3]


def test_r2_and_r5_truncate_and_create_or_replace_mark_source_dirty(tmp_path):
    xlsx = tmp_path / "脏标记测试.xlsx"
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "v": [10, 20]}))])

    # R2: TRUNCATE TABLE marks source dirty
    eng = Engine()
    eng.add_source(str(xlsx), "Sheet1", "T", LoadOptions())
    assert eng.sources["T"].dirty is False
    eng.execute("TRUNCATE TABLE T")
    assert eng.row_count("T") == 0
    assert eng.sources["T"].dirty is True

    # R5: CREATE OR REPLACE TABLE <source> AS SELECT ... marks source dirty
    eng2 = Engine()
    eng2.add_source(str(xlsx), "Sheet1", "T", LoadOptions())
    assert eng2.sources["T"].dirty is False
    eng2.execute("CREATE OR REPLACE TABLE T AS SELECT 99 AS id, 888 AS v FROM DUAL")
    assert eng2.row_count("T") == 1
    assert eng2.sources["T"].dirty is True


def test_r3_stray_cells_outside_header_ignored_and_empty_interior_header_not_written_as_col_n(tmp_path):
    xlsx = tmp_path / "残留单元格台账.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "台账"
    ws.cell(1, 1, "单号")
    ws.cell(1, 2, "金额")
    # Stray remark far to the right (E2) and far below + right (E8)
    ws.cell(2, 1, "A01")
    ws.cell(2, 2, 100)
    ws.cell(2, 5, "右侧临时备注")
    ws.cell(3, 1, "A02")
    ws.cell(3, 2, 200)
    ws.cell(8, 5, 99999)
    wb.save(xlsx)

    eng = Engine()
    eng.add_source(str(xlsx), "台账", "台账", LoadOptions())
    tbl = eng.query_arrow('SELECT * FROM "台账"')
    assert tbl.column_names == ["单号", "金额"]
    assert tbl.num_rows == 2

    # When ignore_nameless_trailing_cols=False (or an interior column has blank header), write-back keeps header cell blank
    xlsx_mid = tmp_path / "中间空表头.xlsx"
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    ws2.title = "Sheet1"
    ws2.append(["单号", None, "金额"])
    ws2.append(["B01", "内部注记", 300])
    wb2.save(xlsx_mid)

    eng.add_source(str(xlsx_mid), "Sheet1", "T_MID", LoadOptions())
    assert eng.query_arrow('SELECT * FROM "T_MID"').column_names == ["单号", "COL_2", "金额"]
    eng.execute("UPDATE T_MID SET 金额 = 350 WHERE 单号 = 'B01'")
    eng.write_back("T_MID")

    wb_after = openpyxl.load_workbook(xlsx_mid)
    ws_after = wb_after["Sheet1"]
    assert ws_after.cell(1, 1).value == "单号"
    assert ws_after.cell(1, 2).value is None  # Never writes synthetic 'COL_2' into blank Excel header!
    assert ws_after.cell(1, 3).value == "金额"
    assert ws_after.cell(2, 3).value == 350


def test_r4_large_single_sheet_write_back_warning_and_fast_fallback(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    n = FAST_WRITEBACK_THRESHOLD + 5
    xlsx = tmp_path / "超十万行单页.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "大表标题"
    ws.merge_cells("A1:B1")
    ws["A1"].font = Font(bold=True)
    ws.append(["id", "v"])
    ws.append([1, 10])
    wb.save(xlsx)

    win = MainWindow()
    win.engine.add_source(str(xlsx), "Sheet1", "BIGT", LoadOptions(header_row=2))
    # Replace in-memory content with 100,005 rows
    big_arrow = pa.table({"id": list(range(n)), "v": list(range(n))})
    win.engine.put_arrow_table("BIGT", big_arrow)
    win.engine.sources["BIGT"].dirty = True

    captured_prompts: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _p, title, text, *_a, **_kw: (captured_prompts.append(f"{title}:{text}"), QMessageBox.Yes)[1],
    )
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_kw: QMessageBox.Ok)

    win.source_panel.write_back_to_source("BIGT")
    app.processEvents()
    assert any("大表高速写回提示" in p and "100,000" in p for p in captured_prompts)
    ls = load_sheet(str(xlsx), "Sheet1", LoadOptions(header_row=2), use_cache=False)
    assert ls.table.num_rows == n
    assert ls.header_rows_above[0][0] == "大表标题"
    win.close()


def test_l4_ui_export_and_save_as_escape_csv_formulas_by_default(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
    from app.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_kw: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.Yes)

    # 1. Programmatic save_table default escapes CSV formulas
    p1 = tmp_path / "default_save.csv"
    tbl = pa.table({"cmd": ["=1+1", "+SUM(A1)", "-42.5", "@evil"]})
    save_table(tbl, str(p1))
    txt1 = p1.read_text(encoding="utf-8-sig")
    assert "'=1+1" in txt1 and "'+SUM(A1)" in txt1 and "'@evil" in txt1 and "\n-42.5\n" in txt1.replace("\r\n", "\n")

    # 2. ResultGridWidget UI export to CSV uses chk_csv_safe (True by default, toggleable)
    win = MainWindow()
    win.engine.put_arrow_table("INJ", tbl)
    res = win.engine.execute("SELECT * FROM INJ")
    grid = win.result_area.add_query_result("测试", res.table, res.sql, res.duck_sql, res.elapsed)
    assert grid.chk_csv_safe.isChecked() is True

    out_escaped = tmp_path / "ui_result_escaped.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_kw: (str(out_escaped), "CSV (*.csv)"))
    grid.export_to_file()
    assert "'=1+1" in out_escaped.read_text(encoding="utf-8-sig")

    # Unchecking chk_csv_safe exports raw unescaped text when user explicitly opts out
    grid.chk_csv_safe.setChecked(False)
    out_raw = tmp_path / "ui_result_raw.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_kw: (str(out_raw), "CSV (*.csv)"))
    grid.export_to_file()
    assert "'=1+1" not in out_raw.read_text(encoding="utf-8-sig")

    # 3. SourcePanel save_table_as_new_file escapes CSV formulas by default
    out_panel = tmp_path / "panel_save_as.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_kw: (str(out_panel), "CSV (*.csv)"))
    win.source_panel.save_table_as_new_file("INJ")
    assert "'=1+1" in out_panel.read_text(encoding="utf-8-sig")
    app.processEvents()
    win.close()


def test_r7_workspace_persists_sql_views(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.Yes)

    xlsx = tmp_path / "基础表.xlsx"
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"k": ["A", "B"], "v": [10, 25]}))])

    win1 = MainWindow()
    win1.engine.add_source(str(xlsx), "Sheet1", "BASE", LoadOptions())
    win1.engine.execute("CREATE VIEW V_HIGH AS SELECT k, v * 10 AS v10 FROM BASE WHERE v > 15")
    win1.engine.execute("CREATE VIEW V_CHAIN AS SELECT k, v10 + 1 AS final_v FROM V_HIGH")
    win1._sync_catalog()

    ws_file = tmp_path / "含视图工作区.esql"
    win1.workspace_path = str(ws_file)
    win1.save_workspace()

    win2 = MainWindow()
    win2._load_workspace_file(str(ws_file))
    app.processEvents()

    view_names = {v for v, _ in win2.engine.user_views()}
    assert {"V_HIGH", "V_CHAIN"} <= view_names
    out = win2.engine.execute("SELECT k, final_v FROM V_CHAIN").table
    assert out.to_pydict() == {"k": ["B"], "final_v": [251]}

    win1.close()
    win2.close()


def test_r8_high_precision_floats_over_10_decimals_not_rounded_to_10(tmp_path):
    xlsx = tmp_path / "高精度小数.xlsx"
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"x": [1.23456789012, 2.345678901234]}))])

    ls = load_sheet(str(xlsx), "Sheet1", LoadOptions(), use_cache=False)
    vals = ls.table["x"].to_pylist()
    assert vals[0] == pytest.approx(1.23456789012, rel=1e-14)
    assert vals[1] == pytest.approx(2.345678901234, rel=1e-14)


def test_r9_write_back_preserves_embedded_image_with_pillow_and_refuses_silent_drop_without_pillow(tmp_path, monkeypatch):
    xlsx = tmp_path / "含图片台账.xlsx"
    img_buf = io.BytesIO()
    PIL.Image.new("RGBA", (24, 24), (30, 120, 220, 255)).save(img_buf, format="PNG")
    img_buf.seek(0)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "台账"
    ws.append(["单号", "金额"])
    ws.append(["P01", 100])
    ws.add_image(XLImage(img_buf), "D2")
    wb.save(xlsx)

    with zipfile.ZipFile(xlsx, "r") as z0:
        assert any(n.startswith("xl/media/") for n in z0.namelist())

    eng = Engine()
    eng.add_source(str(xlsx), "台账", "台账", LoadOptions())
    eng.execute("UPDATE 台账 SET 金额 = 555 WHERE 单号 = 'P01'")
    eng.write_back("台账")

    # With Pillow bundled, xl/media/ image is preserved intact!
    with zipfile.ZipFile(xlsx, "r") as z1:
        assert any(n.startswith("xl/media/") for n in z1.namelist())
    ls = load_sheet(str(xlsx), "台账", LoadOptions(), use_cache=False)
    assert ls.table["金额"].to_pylist() == [555]

    # Simulate missing Pillow: write_back must raise an error rather than silently stripping xl/media/
    real_import = builtins.__import__

    def _block_pil(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("Simulated missing PIL")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_pil)
    eng.execute("UPDATE 台账 SET 金额 = 777 WHERE 单号 = 'P01'")
    with pytest.raises(RuntimeError, match="Pillow"):
        eng.write_back("台账")
    # Original image is still untouched on disk
    with zipfile.ZipFile(xlsx, "r") as z2:
        assert any(n.startswith("xl/media/") for n in z2.namelist())

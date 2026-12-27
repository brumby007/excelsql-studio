"""Regression test suite for Round-4 QA audit findings (4.1 - 4.6)."""
from __future__ import annotations

import os
import time

import openpyxl
import pyarrow as pa

from app.core.engine import Engine
from app.core.exporter import save_table, write_csv
from app.core.loader import LoadOptions, load_sheet, rows_to_table


def test_r4_4_1_named_empty_column_after_blank_separator_preserved_and_header_intact_on_write_back(tmp_path):
    """4.1: Template ledger with A1='单号', B1='金额', C blank separator, D1='备注' (currently no data)
    must keep '备注' column and preserve D1='备注' (with C1=None) after UPDATE + write_back."""
    xlsx = tmp_path / "带空分隔列的预留备注模板.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "台账"
    ws.cell(1, 1, "单号")
    ws.cell(1, 2, "金额")
    ws.cell(1, 4, "备注")
    ws.cell(2, 1, "A01")
    ws.cell(2, 2, 100)
    ws.cell(3, 1, "A02")
    ws.cell(3, 2, 200)
    wb.save(xlsx)

    ls = load_sheet(str(xlsx), "台账", LoadOptions(), use_cache=False)
    assert ls.table.column_names == ["单号", "金额", "COL_3", "备注"]
    assert ls.ignored_trailing_cols == 0

    eng = Engine()
    eng.add_source(str(xlsx), "台账", "台账", LoadOptions())
    eng.execute("UPDATE 台账 SET 金额 = 180, 备注 = '已复核' WHERE 单号 = 'A01'")
    eng.write_back("台账")

    wb_after = openpyxl.load_workbook(xlsx)
    ws_after = wb_after["台账"]
    assert ws_after.cell(1, 1).value == "单号"
    assert ws_after.cell(1, 2).value == "金额"
    assert ws_after.cell(1, 3).value is None
    assert ws_after.cell(1, 4).value == "备注"
    assert ws_after.cell(2, 2).value == 180
    assert ws_after.cell(2, 4).value == "已复核"


def test_r4_4_2_and_4_5_main_schema_qualified_views_and_self_named_cte_views_survive_table_rename():
    """4.2 (V10.1) & 4.5 (V8.1): Views referencing `main.B` and `WITH B AS (SELECT * FROM B) SELECT * FROM B`
    must both rewrite cleanly when table B is renamed via API or SQL."""
    eng = Engine()
    eng.put_arrow_table("B", pa.table({"id": [1, 2], "val": [10, 20]}))

    # 4.2: main.B schema-qualified table and column references
    eng.execute("CREATE VIEW V_MAIN AS SELECT main.B.id, B.val FROM main.B WHERE main.B.id >= 1")
    # 4.5: Non-recursive CTE with the same name as base table B
    eng.execute("CREATE VIEW V_CTE_SELF AS WITH B AS (SELECT B.id, val * 3 AS v3 FROM B) SELECT B.id, B.v3 FROM B")

    # Rename via API: B -> B2
    eng.rename_table("B", "B2")
    assert eng.last_view_sync_warnings == []
    assert eng.execute("SELECT id, val FROM V_MAIN ORDER BY id").table.to_pydict() == {"id": [1, 2], "val": [10, 20]}
    assert eng.execute("SELECT id, v3 FROM V_CTE_SELF ORDER BY id").table.to_pydict() == {"id": [1, 2], "v3": [30, 60]}

    # Rename via SQL: B2 -> "order" (reserved keyword)
    res = eng.execute('ALTER TABLE B2 RENAME TO "order"')
    assert eng.last_view_sync_warnings == []
    assert "未能自动更新" not in res.message
    assert eng.execute("SELECT id, val FROM V_MAIN ORDER BY id").table.to_pydict() == {"id": [1, 2], "val": [10, 20]}
    assert eng.execute("SELECT id, v3 FROM V_CTE_SELF ORDER BY id").table.to_pydict() == {"id": [1, 2], "v3": [30, 60]}


def test_r4_4_3_and_4_4_csv_leading_lf_escaped_and_ui_prompts_show_escape_and_stray_status(tmp_path, monkeypatch):
    """4.3 (C1.7, U8.4, U10.3) & 4.4: Leading LF (\n) is escaped in CSV; UI tooltips/menus/dialogs reflect new rules."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.import_dialog import ImportDialog
    from app.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])

    # C1.7: Leading '\n' escaped
    csv_p = tmp_path / "lf_formula.csv"
    tbl = pa.table({"=col": ["\n=cmd", "\t=1+1", "\r=run", "-9.5"]})
    write_csv(tbl, str(csv_p), escape_formulas=True)
    raw = csv_p.read_bytes().decode("utf-8-sig")
    assert "'\n=cmd" in raw
    assert "'\t=1+1" in raw
    assert "'\r=run" in raw
    assert "'=col" in raw
    assert "\n-9.5" in raw.replace("\r\n", "\n")

    save_p = tmp_path / "lf_save.csv"
    save_table(tbl, str(save_p))
    assert "'\n=cmd" in save_p.read_bytes().decode("utf-8-sig")

    # U8.4 & U10.3: Check updated UI tooltip, menu texts, ImportDialog skipped-row preview, and write-back confirmation notes
    win = MainWindow()
    res = win.engine.execute("SELECT 1 AS a FROM DUAL")
    grid = win.result_area.add_query_result("t", res.table, res.sql, res.duck_sql, res.elapsed)
    assert "制表符" in grid.chk_csv_safe.toolTip() and "表头" in grid.chk_csv_safe.toolTip()

    win._populate_save_table_menu()
    menu_texts = [a.text() for a in win._save_tbl_menu.actions() if a.text()]
    assert any("制表符" in t and "表头" in t for t in menu_texts)

    # CSV write-back dialog mentions current escape state
    src_csv = tmp_path / "src.csv"
    src_csv.write_text("k,v\n1,10\n", encoding="utf-8")
    win.engine.add_source(str(src_csv), "", "T_CSV", LoadOptions())
    prompts: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _p, title, text, *_a, **_kw: (prompts.append(f"{title}:{text}"), QMessageBox.No)[1],
    )
    win.source_panel.write_back_to_source("T_CSV")
    assert any("当前 CSV 防公式注入转义：未开启" in p for p in prompts)
    prompts.clear()
    win.source_panel.escape_csv_on_write_back = True
    win.source_panel.write_back_to_source("T_CSV")
    assert any("当前 CSV 防公式注入转义：已开启" in p for p in prompts)

    # Excel with stray col + stray row shows skipped counts in ImportDialog preview and write-back prompt
    stray_xlsx = tmp_path / "含残留.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.cell(1, 1, "单号")
    ws.cell(1, 2, "金额")
    ws.cell(2, 1, "S1")
    ws.cell(2, 2, 10)
    ws.cell(2, 4, "右侧无名残留")
    ws.cell(4, 1, "S2")  # row 3 is interior blank row
    ws.cell(4, 2, 20)
    ws.cell(9, 1, "底部孤立残留")
    wb.save(stray_xlsx)

    dlg = ImportDialog([str(stray_xlsx)])
    lbl = dlg.preview_label.text()
    assert "忽略 2 列表外残留" in lbl
    assert "忽略 1 行尾部孤立残留" in lbl
    assert "跳过 1 行内部空行" in lbl
    dlg.close()

    win.engine.add_source(str(stray_xlsx), "Sheet1", "T_STRAY", LoadOptions())
    prompts.clear()
    win.source_panel.write_back_to_source("T_STRAY")
    assert any("右侧无名残留" in p and "尾部孤立残留" in p for p in prompts)

    app.processEvents()
    win.close()


def test_r4_4_6_wide_1000_col_far_stray_cell_scan_is_fast():
    """4.6: 20,000 rows padded out to 1,000 columns due to a distant stray cell completes in well under 2.0s."""
    header = ["单号", "金额"] + [None] * 998
    base_tail = [None] * 998
    data = [[f"A{i}", i] + base_tail for i in range(20_000)]
    data[0] = ["A0", 0] + [None] * 997 + ["第1000列残留"]

    t0 = time.perf_counter()
    ls = rows_to_table([header] + data, LoadOptions())
    elapsed = time.perf_counter() - t0

    assert ls.table.column_names == ["单号", "金额"]
    assert ls.table.num_rows == 20_000
    assert ls.ignored_trailing_cols == 998
    assert elapsed < 2.0

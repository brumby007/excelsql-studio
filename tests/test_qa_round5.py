"""Regression test suite for Round-5 QA audit findings (4.1, 4.2, 4.3)."""
from __future__ import annotations

import os

import openpyxl
import pyarrow as pa

from app.core.engine import Engine
from app.core.exporter import SheetSpec, export_xlsx
from app.core.loader import LoadOptions, load_sheet


def test_r5_4_1_preserve_named_empty_cols_default_true_and_optional_false_toggle(tmp_path):
    """4.1: By default (`preserve_named_empty_cols=True`), named empty columns after a blank separator are
    preserved; opting out (`preserve_named_empty_cols=False` or unchecking in ImportDialog) strips isolated
    floating header notes that have zero data."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from app.ui.import_dialog import ImportDialog

    _app = QApplication.instance() or QApplication([])

    xlsx = tmp_path / "右侧游离表头或预留备注.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.cell(1, 1, "单号")
    ws.cell(1, 2, "金额")
    ws.cell(1, 5, "备注")
    ws.cell(2, 1, "A01")
    ws.cell(2, 2, 100)
    ws.cell(3, 1, "A02")
    ws.cell(3, 2, 200)
    wb.save(xlsx)

    # Default: preserve named columns safely
    ls_default = load_sheet(str(xlsx), "Sheet1", LoadOptions(), use_cache=True)
    assert ls_default.table.column_names == ["单号", "金额", "COL_3", "COL_4", "备注"]
    assert ls_default.ignored_trailing_cols == 0

    # Opt-out: strip floating isolated header text after blank columns when column has zero data
    ls_strip = load_sheet(str(xlsx), "Sheet1", LoadOptions(preserve_named_empty_cols=False), use_cache=True)
    assert ls_strip.table.column_names == ["单号", "金额"]
    assert ls_strip.ignored_trailing_cols == 3

    # UI ImportDialog checkbox toggles live preview cleanly
    dlg = ImportDialog([str(xlsx)])
    assert dlg.chk_keep_named_empty.isChecked() is True
    assert "5 列" in dlg.preview_label.text()
    dlg.chk_keep_named_empty.setChecked(False)
    assert "2 列" in dlg.preview_label.text() and "已自动忽略 3 列表外残留" in dlg.preview_label.text()
    dlg.close()


def test_r5_4_2_drop_table_and_remove_table_warn_about_invalidated_dependent_views(tmp_path, monkeypatch):
    """4.2 (B10.1): Dropping a table (or upstream view) via SQL or UI populates last_view_sync_warnings
    and surfaces explicit warnings in ExecResult.message and UI dialogs without affecting unrelated views."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])

    # 1. SQL DROP TABLE warns about direct & chained dependent views, ignores unrelated views
    eng = Engine()
    eng.put_arrow_table("B", pa.table({"id": [1, 2]}))
    eng.put_arrow_table("OTHER", pa.table({"id": [9]}))
    eng.execute("CREATE VIEW V_D AS SELECT id FROM B")
    eng.execute("CREATE VIEW V_CHAIN AS SELECT id + 10 AS x FROM V_D")
    eng.execute("CREATE VIEW V_OK AS SELECT id FROM OTHER")

    res = eng.execute("DROP TABLE B")
    assert set(eng.last_view_sync_warnings) == {"V_D", "V_CHAIN"}
    assert "V_OK" not in eng.last_view_sync_warnings
    assert "依赖视图" in res.message and "V_D" in res.message and "V_CHAIN" in res.message

    # Dropping an unrelated table afterwards does NOT re-warn about already-broken V_D / V_CHAIN
    eng.put_arrow_table("TEMP_T", pa.table({"id": [1]}))
    res2 = eng.execute("DROP TABLE TEMP_T")
    assert eng.last_view_sync_warnings == []
    assert "依赖视图" not in res2.message

    # 2. UI SourcePanel remove_table_dialog pops warning listing invalidated views
    xlsx = tmp_path / "源B.xlsx"
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"id": [1], "v": [10]}))])
    win = MainWindow()
    win.engine.add_source(str(xlsx), "Sheet1", "SRC_B", LoadOptions())
    win.engine.execute("CREATE VIEW V_UI AS SELECT id, v FROM SRC_B")

    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.Yes)
    ui_warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _p, title, text, *_a, **_kw: ui_warnings.append(f"{title}:{text}"),
    )

    win.source_panel.remove_table_dialog("SRC_B")
    app.processEvents()
    assert any("依赖视图失效提示" in w and "V_UI" in w for w in ui_warnings)
    win.close()


def test_r5_4_3_write_back_stray_prompt_has_clean_spacing(tmp_path, monkeypatch):
    """4.3: Write-back confirmation prompt includes space between '自动忽略' and column/row count."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.main_window import MainWindow

    _app = QApplication.instance() or QApplication([])
    xlsx = tmp_path / "空格文案测试.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.cell(1, 1, "单号")
    ws.cell(1, 2, "金额")
    ws.cell(2, 1, "A1")
    ws.cell(2, 2, 10)
    ws.cell(2, 4, "右侧残留")
    wb.save(xlsx)

    win = MainWindow()
    win.engine.add_source(str(xlsx), "Sheet1", "T_SP", LoadOptions())
    prompts: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _p, title, text, *_a, **_kw: (prompts.append(f"{title}:{text}"), QMessageBox.No)[1],
    )
    win.source_panel.write_back_to_source("T_SP")
    assert any("导入时曾自动忽略 2 列右侧无名残留" in p for p in prompts)
    win.close()

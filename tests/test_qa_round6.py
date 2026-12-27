"""Regression test suite for Round-6 QA audit findings (5.1, 5.2).

5.1: Replacing operations that change a table/view shape (CREATE OR REPLACE TABLE / VIEW,
     add_source(replace=True), reload_source, put_arrow_table) must detect newly broken
     dependent views and populate Engine.last_view_sync_warnings (and ExecResult.message).
5.2: UI paths that replace/reload/reconfigure a source (reload_source_table,
     reconfigure_source with or without rename) must surface those warnings in a dialog.
"""
from __future__ import annotations

import os

import pyarrow as pa

from app.core.engine import Engine
from app.core.exporter import SheetSpec, export_xlsx
from app.core.loader import LoadOptions


def test_r6_5_1_replace_table_and_view_operations_warn_about_broken_views(tmp_path):
    """5.1: Replacing DDL / source tables with a changed column layout reports newly broken views."""
    # 1. CREATE OR REPLACE TABLE drops a referenced column -> V_VAL breaks, V_ID stays healthy
    eng = Engine()
    eng.put_arrow_table("B", pa.table({"id": [1, 2], "val": [10, 20]}))
    eng.execute("CREATE VIEW V_VAL AS SELECT val FROM B")
    eng.execute("CREATE VIEW V_ID AS SELECT id FROM B")

    res = eng.execute("CREATE OR REPLACE TABLE B AS SELECT id, val * 2 AS val2 FROM B")
    assert eng.last_view_sync_warnings == ["V_VAL"]
    assert "依赖视图" in res.message and "被替换" in res.message and "V_VAL" in res.message
    assert eng.execute("SELECT * FROM V_ID ORDER BY id").table.to_pydict() == {"id": [1, 2]}

    # 2. CREATE OR REPLACE TABLE keeping the same shape -> no warning, message stays clean
    eng2 = Engine()
    eng2.put_arrow_table("B", pa.table({"id": [1, 2], "val": [10, 20]}))
    eng2.execute("CREATE VIEW V_VAL AS SELECT val FROM B")
    res2 = eng2.execute("CREATE OR REPLACE TABLE B AS SELECT id, val FROM B")
    assert eng2.last_view_sync_warnings == []
    assert "依赖视图" not in res2.message

    # 3. CREATE OR REPLACE VIEW changing columns breaks downstream view V2 only
    eng3 = Engine()
    eng3.put_arrow_table("B", pa.table({"id": [1], "val": [5]}))
    eng3.execute("CREATE VIEW V1 AS SELECT id, val FROM B")
    eng3.execute("CREATE VIEW V2 AS SELECT val FROM V1")
    res3 = eng3.execute("CREATE OR REPLACE VIEW V1 AS SELECT id FROM B")
    assert eng3.last_view_sync_warnings == ["V2"]
    assert "依赖视图" in res3.message and "V2" in res3.message

    # 4. add_source(replace=True) with a changed column layout reports the broken view
    src_a = tmp_path / "src_a.xlsx"
    src_b = tmp_path / "src_b.xlsx"
    export_xlsx(str(src_a), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "val": [10, 20]}))])
    export_xlsx(str(src_b), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "other": ["x", "y"]}))])
    eng4 = Engine()
    eng4.add_source(str(src_a), "Sheet1", "B", LoadOptions())
    eng4.execute("CREATE VIEW V_VAL AS SELECT val FROM B")
    eng4.add_source(str(src_b), "Sheet1", "B", LoadOptions(), replace=True)
    assert eng4.last_view_sync_warnings == ["V_VAL"]

    # Adding a brand-new table does not produce stale or spurious warnings
    eng4.add_source(str(src_a), "Sheet1", "OTHER", LoadOptions())
    assert eng4.last_view_sync_warnings == []

    # 5. reload_source() when the file columns changed reports the broken view
    src_c = tmp_path / "src_c.xlsx"
    export_xlsx(str(src_c), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "val": [10, 20]}))])
    eng5 = Engine()
    eng5.add_source(str(src_c), "Sheet1", "SRC", LoadOptions())
    eng5.execute("CREATE VIEW V_S AS SELECT val FROM SRC")
    export_xlsx(str(src_c), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "other": ["y", "z"]}))])
    eng5.reload_source("SRC")
    assert eng5.last_view_sync_warnings == ["V_S"]
    assert eng5._broken_views() == ["V_S"]

    # 6. Already-broken views are not re-reported by an unrelated replace; a same-shape reload is silent
    eng5.put_arrow_table("UNRELATED", pa.table({"id": [1]}))
    assert eng5.last_view_sync_warnings == []
    export_xlsx(str(src_c), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "other": ["q", "r"]}))])
    eng5.reload_source("SRC")
    assert eng5.last_view_sync_warnings == []  # V_S was already broken before this reload


def test_r6_5_2_ui_reload_and_reconfigure_surface_view_warnings(tmp_path, monkeypatch):
    """5.2: SourcePanel reload / reconfigure (rename and same-name) pop dialogs when dependent views break."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.import_dialog import ImportDialog, ImportItem
    from app.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])

    warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _p, title, text, *_a, **_kw: (warnings.append(f"{title}:{text}"), QMessageBox.Ok)[1],
    )

    # 1. reload_source_table pops a warning listing the invalidated view
    xlsx = tmp_path / "reload_src.xlsx"
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "val": [10, 20]}))])
    win = MainWindow()
    win.engine.add_source(str(xlsx), "Sheet1", "SRC", LoadOptions())
    win.engine.execute("CREATE VIEW V_UI AS SELECT val FROM SRC")
    win._sync_catalog()
    app.processEvents()
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "other": ["x", "y"]}))])
    warnings.clear()
    win.source_panel.reload_source_table("SRC")
    app.processEvents()
    assert len(warnings) == 1
    assert "依赖视图失效提示" in warnings[0] and "V_UI" in warnings[0] and "重新加载" in warnings[0]

    # 2. reconfigure_source renaming the table pops a warning (warning survives remove_table + add_source)
    xlsx_r = tmp_path / "recfg_rename.xlsx"
    export_xlsx(str(xlsx_r), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "val": [10, 20]}))])
    win2 = MainWindow()
    win2.engine.add_source(str(xlsx_r), "Sheet1", "SRC", LoadOptions())
    win2.engine.execute("CREATE VIEW V_ON_SRC AS SELECT val FROM SRC")
    win2._sync_catalog()
    app.processEvents()
    monkeypatch.setattr(ImportDialog, "exec", lambda self: ImportDialog.Accepted)
    monkeypatch.setattr(
        ImportDialog,
        "selected_items",
        lambda self: [ImportItem(path=str(xlsx_r), sheet="Sheet1", table_name="SRC_NEW", options=LoadOptions())],
    )
    warnings.clear()
    win2.source_panel.reconfigure_source("SRC")
    app.processEvents()
    assert any("依赖视图失效提示" in w and "V_ON_SRC" in w for w in warnings)
    assert win2.engine._broken_views() == ["V_ON_SRC"]

    # 3. reconfigure_source without breaking any view does not pop a warning
    xlsx_ok = tmp_path / "recfg_ok.xlsx"
    export_xlsx(str(xlsx_ok), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "val": [10, 20]}))])
    win3 = MainWindow()
    win3.engine.add_source(str(xlsx_ok), "Sheet1", "SRC", LoadOptions())
    win3.engine.execute("CREATE VIEW V_OK AS SELECT id FROM SRC")
    win3._sync_catalog()
    app.processEvents()
    monkeypatch.setattr(
        ImportDialog,
        "selected_items",
        lambda self: [ImportItem(path=str(xlsx_ok), sheet="Sheet1", table_name="SRC", options=LoadOptions())],
    )
    warnings.clear()
    win3.source_panel.reconfigure_source("SRC")
    app.processEvents()
    assert warnings == []

    win.close()
    win2.close()
    win3.close()

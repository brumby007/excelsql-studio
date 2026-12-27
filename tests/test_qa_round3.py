"""Regression test suite for Round-3 QA audit findings (4.1 - 4.6)."""
from __future__ import annotations

import builtins
import hashlib
import io
import os
import zipfile

import openpyxl
from openpyxl.drawing.image import Image as XLImage
import PIL.Image
import pyarrow as pa
import pytest

import app.core.exporter as exporter_mod
from app.core.compare import CompareSpec, run_compare
from app.core.engine import Engine
from app.core.exporter import SheetSpec, export_xlsx, save_table, write_csv
from app.core.loader import LoadOptions, load_sheet


def test_4_1_trailing_blank_header_column_with_real_data_is_preserved_not_dropped(tmp_path):
    """4.1 (S3.5 / S3.6): Contiguous trailing column with blank header but real multi-row data must NOT be dropped."""
    xlsx = tmp_path / "末列无表头有数据.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["单号", None])
    ws.append(["001", "备注一"])
    ws.append(["002", "备注二"])
    ws.append(["003", "备注三"])
    wb.save(xlsx)

    ls = load_sheet(str(xlsx), "Sheet1", LoadOptions(), use_cache=False)
    assert ls.table.column_names == ["单号", "COL_2"]
    assert ls.table["COL_2"].to_pylist() == ["备注一", "备注二", "备注三"]
    assert ls.ignored_trailing_cols == 0

    # Write-back still leaves B1 blank instead of writing synthetic 'COL_2'
    eng = Engine()
    eng.add_source(str(xlsx), "Sheet1", "T_REM", LoadOptions())
    eng.execute("UPDATE T_REM SET COL_2 = '备注一(已核)' WHERE 单号 = '001'")
    eng.write_back("T_REM")
    wb_after = openpyxl.load_workbook(xlsx)
    ws_after = wb_after["Sheet1"]
    assert ws_after.cell(1, 1).value == "单号"
    assert ws_after.cell(1, 2).value is None
    assert ws_after.cell(2, 2).value == "备注一(已核)"


def test_4_2_isolated_right_stray_cell_and_distant_bottom_single_cell_stray_stripped(tmp_path):
    """4.2: Nameless stray cells separated by empty column(s), and distant single-cell stray notes
    separated by blank rows below the table, are stripped (while named columns are preserved per Round-4 4.1)."""
    xlsx = tmp_path / "右侧无名残留与下方滞留格.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "台账"
    ws.cell(1, 1, "单号")
    ws.cell(1, 2, "金额")
    ws.cell(2, 1, "A01")
    ws.cell(2, 2, 100)
    ws.cell(2, 5, "右侧零星注记")  # Nameless stray cell after blank columns C, D
    ws.cell(3, 1, "A02")
    ws.cell(3, 2, 200)
    # S3.4: Distant single stray cell in A10 after 6 blank rows
    ws.cell(10, 1, "滞留备注")
    wb.save(xlsx)

    ls = load_sheet(str(xlsx), "台账", LoadOptions(), use_cache=False)
    assert ls.table.column_names == ["单号", "金额"]
    assert ls.table["单号"].to_pylist() == ["A01", "A02"]
    assert ls.table["金额"].to_pylist() == [100, 200]
    assert ls.ignored_trailing_cols == 3  # C, D, E ignored
    assert ls.ignored_stray_rows == 1     # A10 ignored

    # Contiguous empty named column (no gap, e.g. C1='备注') MUST still be preserved!
    xlsx_contig = tmp_path / "紧邻空备注列.xlsx"
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    ws2.append(["单号", "金额", "备注"])
    ws2.append(["A01", 100, None])
    ws2.append(["A02", 200, None])
    wb2.save(xlsx_contig)
    ls2 = load_sheet(str(xlsx_contig), ws2.title, LoadOptions(), use_cache=False)
    assert ls2.table.column_names == ["单号", "金额", "备注"]


def test_4_3_fast_write_back_path_still_enforces_pillow_media_guard(tmp_path, monkeypatch):
    """4.3 (S6.5): Even when row count exceeds FAST_WRITEBACK_THRESHOLD on a single-sheet .xlsx,
    missing Pillow on a workbook with embedded images must abort before overwriting xl/media/."""
    xlsx = tmp_path / "超阈值含图单页.xlsx"
    img_buf = io.BytesIO()
    PIL.Image.new("RGBA", (16, 16), (200, 60, 60, 255)).save(img_buf, format="PNG")
    img_buf.seek(0)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["id", "val"])
    for i in range(6):
        ws.append([i + 1, (i + 1) * 10])
    ws.add_image(XLImage(img_buf), "D2")
    wb.save(xlsx)

    sha_before = hashlib.sha256(xlsx.read_bytes()).hexdigest()

    eng = Engine()
    eng.add_source(str(xlsx), "Sheet1", "T_IMG_FAST", LoadOptions())
    eng.execute("UPDATE T_IMG_FAST SET val = 999 WHERE id = 1")
    assert eng.sources["T_IMG_FAST"].dirty is True

    # Lower FAST_WRITEBACK_THRESHOLD to 3 so 6 rows trigger the fast path, and block PIL
    monkeypatch.setattr(exporter_mod, "FAST_WRITEBACK_THRESHOLD", 3)
    real_import = builtins.__import__

    def _block_pil(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("Simulated missing PIL")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_pil)

    with pytest.raises(RuntimeError, match="Pillow"):
        eng.write_back("T_IMG_FAST")

    # File hash unchanged, image intact, dirty flag retained!
    assert hashlib.sha256(xlsx.read_bytes()).hexdigest() == sha_before
    assert eng.sources["T_IMG_FAST"].dirty is True
    with zipfile.ZipFile(xlsx, "r") as zf:
        assert any(n.startswith("xl/media/") for n in zf.namelist())


def test_4_4_csv_formula_escaping_covers_tab_cr_prefixes_and_headers_and_above_rows(tmp_path):
    """4.4 (S7.4 & S7.6): Tab/CR leading characters and dangerous header/above cells are escaped when enabled."""
    csv_out = tmp_path / "owasp_csv.csv"
    tbl = pa.table({"=hdr": ["\t=1+1", "\r=cmd", "-12.5", "ok"]})
    write_csv(tbl, str(csv_out), above=[["@pre_title"]], escape_formulas=True)

    raw = csv_out.read_bytes().decode("utf-8-sig")
    assert "'@pre_title" in raw
    assert "'=hdr" in raw
    assert "'\t=1+1" in raw
    assert "'\r=cmd" in raw
    assert "-12.5" in raw and "'-12.5" not in raw

    # save_table (default escape_csv_formulas=True) also escapes '=hdr' and '\t=1+1'
    csv_save = tmp_path / "save_tbl.csv"
    save_table(tbl, str(csv_save))
    raw2 = csv_save.read_text(encoding="utf-8-sig")
    assert "'=hdr" in raw2 and "'\t=1+1" in raw2


def test_4_5_renaming_table_via_api_or_sql_automatically_updates_dependent_views(tmp_path, monkeypatch):
    """4.5: Both engine.rename_table() and SQL ALTER TABLE ... RENAME TO ... keep dependent views valid."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.Yes)
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, title, text, *_a, **_kw: warnings.append(f"{title}:{text}"))

    xlsx = tmp_path / "表B.xlsx"
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "val": [10, 20]}))])

    win = MainWindow()
    win.engine.add_source(str(xlsx), "Sheet1", "B", LoadOptions())
    win.engine.execute("CREATE VIEW V1 AS SELECT B.id, B.val * 2 AS v2 FROM B")
    win.engine.execute("CREATE VIEW V2 AS SELECT x.id, x.val + 5 AS v5 FROM B x")

    # 1. API rename_table: B -> B2
    win.engine.rename_table("B", "B2")
    assert win.engine.execute("SELECT v2 FROM V1 ORDER BY id").table["v2"].to_pylist() == [20, 40]
    assert win.engine.execute("SELECT v5 FROM V2 ORDER BY id").table["v5"].to_pylist() == [15, 25]

    # 2. SQL ALTER TABLE RENAME: B2 -> 业务表
    win.engine.execute("ALTER TABLE B2 RENAME TO 业务表")
    assert win.engine.execute("SELECT v2 FROM V1 ORDER BY id").table["v2"].to_pylist() == [20, 40]
    assert win.engine.execute("SELECT v5 FROM V2 ORDER BY id").table["v5"].to_pylist() == [15, 25]

    # 3. Workspace save & reload succeeds with zero missing-view warnings
    ws_path = tmp_path / "改名后工作区.esql"
    win.workspace_path = str(ws_path)
    win.save_workspace()

    win2 = MainWindow()
    win2._load_workspace_file(str(ws_path))
    app.processEvents()
    assert not warnings
    assert win2.engine.execute("SELECT v2 FROM V1 ORDER BY id").table["v2"].to_pylist() == [20, 40]

    win.close()
    win2.close()


def test_4_6_compare_wizard_populates_and_compares_views_even_without_base_tables():
    """4.6 (T3.15): CompareWizardDialog lists SQL views in left/right dropdowns and compares them directly."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from app.ui.compare_wizard import CompareWizardDialog

    _app = QApplication.instance() or QApplication([])
    eng = Engine()
    eng.execute("CREATE VIEW V_LEFT AS SELECT 'K1' AS k, 100 AS amt FROM DUAL")
    eng.execute("CREATE VIEW V_RIGHT AS SELECT 'K1' AS k, 120 AS amt FROM DUAL")

    dlg = CompareWizardDialog(eng)
    assert dlg.left_sel.combo_table.count() == 2
    assert dlg.right_sel.combo_table.count() == 2
    assert dlg.left_sel.combo_table.currentText() == "V_LEFT"
    assert dlg.right_sel.combo_table.currentText() == "V_RIGHT"

    spec = dlg.build_spec()
    cr = run_compare(eng, spec)
    assert cr.summary["不一致"] == 1
    dlg.close()

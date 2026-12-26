"""End-to-end tests for Excel loader, write-back & save-as, comparison engine, workspace, performance & headless PySide6 UI."""
from __future__ import annotations

import datetime as dt
import os
import shutil
import time
from decimal import Decimal

import openpyxl
import pyarrow as pa
import pytest

from app.core.compare import CompareSpec, run_compare
from app.core.engine import Engine
from app.core.exporter import SheetSpec, export_xlsx, save_table
from app.core.loader import LoadOptions, load_sheet
from app.core.workspace import Workspace, WorkspaceSource


def test_loader_leading_zeros_exact_decimals_and_cache(tmp_path):
    xlsx = tmp_path / "编码与金额.xlsx"
    tbl = pa.table({
        "工号": ["00123", "00456", "00789"],
        "金额": [0.1, 0.2, 1200.55],
        "日期": [dt.date(2026, 3, 1), dt.date(2026, 3, 2), dt.date(2026, 3, 3)],
    })
    export_xlsx(str(xlsx), [SheetSpec("明细", tbl)])

    # Auto mode: string codes keep leading zero, decimals are exact (0.1 + 0.2 == 0.3)
    ls = load_sheet(str(xlsx), "明细", LoadOptions(type_mode="auto"), use_cache=True)
    assert ls.table.column("工号").to_pylist() == ["00123", "00456", "00789"]
    vals = ls.table.column("金额").to_pylist()
    assert vals[0] + vals[1] == Decimal("0.3")

    # Text mode: all columns as VARCHAR
    ls_txt = load_sheet(str(xlsx), "明细", LoadOptions(type_mode="text"), use_cache=True)
    assert all(pa.types.is_string(f.type) for f in ls_txt.table.schema)


def test_user_scenarios_abc_vs_d_and_groupby_compare_and_colored_export(tmp_path):
    eng = Engine()
    for name, rows in [
        ("A", {"客户号": ["C1", "C1", "C2"], "金额": [100.10, 200.20, 500.00]}),
        ("B", {"客户号": ["C1", "C3"], "金额": [50.00, 300.00]}),
        ("C", {"客户号": ["C2"], "金额": [100.00]}),
        ("D", {"客户号": ["C1", "C2", "C4"], "金额": [350.30, 580.00, 99.00]}),
    ]:
        p = tmp_path / f"{name}.xlsx"
        export_xlsx(str(p), [SheetSpec("Sheet1", pa.table(rows))])
        eng.add_source(str(p), "Sheet1", name, LoadOptions())

    # Visual CompareSpec with custom Oracle SQL on Left (A + B + C grouped) vs Table D on Right
    spec = CompareSpec(
        left="SELECT 客户号, SUM(金额) AS 金额 FROM (SELECT 客户号, 金额 FROM A UNION ALL SELECT 客户号, 金额 FROM B UNION ALL SELECT 客户号, 金额 FROM C) GROUP BY 客户号",
        right="D",
        left_is_sql=True,
        right_is_sql=False,
        keys=[("客户号", "客户号")],
        values=[("金额", "金额")],
        tolerance=0.0,
        title="ABC合计对账D",
    )
    cr = run_compare(eng, spec)
    assert cr.summary["一致"] == 1        # C1: 100.10 + 200.20 + 50.00 == 350.30
    assert cr.summary["不一致"] == 1      # C2: 600.00 vs 580.00 (diff +20)
    assert cr.summary["仅左表"] == 1      # C3: 300.00
    assert cr.summary["仅右表"] == 1      # C4: 99.00

    report_path = tmp_path / "比对报告.xlsx"
    export_xlsx(
        str(report_path),
        [SheetSpec("差异报告", cr.table, highlight=cr.highlight, hidden=cr.hidden, status_col="比对结果")],
    )
    assert report_path.exists() and report_path.stat().st_size > 1000


def test_write_back_preserves_other_sheets_with_backup_and_save_as_new(tmp_path):
    # Create a multi-sheet workbook to verify write-back keeps untouched sheets intact!
    wb_path = tmp_path / "多页台账.xlsx"
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "主账单"
    ws1.append(["单号", "金额"])
    ws1.append(["S01", 100])
    ws1.append(["S02", 200])
    ws2 = wb.create_sheet("说明页")
    ws2.append(["备注说明"])
    ws2.append(["切勿丢失此页"])
    wb.save(wb_path)

    eng = Engine()
    eng.add_source(str(wb_path), "主账单", "主账单", LoadOptions())

    # Perform Oracle DML (UPDATE + INSERT + DELETE) in memory
    eng.execute("UPDATE 主账单 SET 金额 = 金额 + 50 WHERE 单号 = 'S01'")
    eng.execute("INSERT INTO 主账单 (单号, 金额) VALUES ('S03', 300)")
    eng.execute("DELETE FROM 主账单 WHERE 单号 = 'S02'")
    assert eng.sources["主账单"].dirty is True

    # Option A: Save as new Excel file (original file untouched!)
    new_path = tmp_path / "另存新表.xlsx"
    save_table(eng.query_arrow('SELECT * FROM "主账单" ORDER BY 单号'), str(new_path))
    ls_new = load_sheet(str(new_path), "Sheet1", LoadOptions(), use_cache=False)
    assert ls_new.table.to_pydict() == {"单号": ["S01", "S03"], "金额": [150, 300]}

    # Verify original file was NOT modified yet
    ls_orig_before = load_sheet(str(wb_path), "主账单", LoadOptions(), use_cache=False)
    assert ls_orig_before.table.to_pydict() == {"单号": ["S01", "S02"], "金额": [100, 200]}

    # Option B: Write back to source file (creates backup + preserves "说明页")
    backup_path = eng.write_back("主账单")
    assert os.path.exists(backup_path)
    assert eng.sources["主账单"].dirty is False

    ls_after = load_sheet(str(wb_path), "主账单", LoadOptions(), use_cache=False)
    assert ls_after.table.column("单号").to_pylist() == ["S01", "S03"]
    ls_other_sheet = load_sheet(str(wb_path), "说明页", LoadOptions(), use_cache=False)
    assert ls_other_sheet.table.to_pydict() == {"备注说明": ["切勿丢失此页"]}


def test_workspace_relative_path_portability(tmp_path):
    folder1 = tmp_path / "proj_v1"
    folder1.mkdir()
    xlsx = folder1 / "数据.xlsx"
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", pa.table({"id": [1, 2]}))])
    ws_file = folder1 / "对账.esql"
    ws = Workspace(
        sources=[WorkspaceSource(path=str(xlsx), sheet="Sheet1", name="T1", options=LoadOptions().to_dict())],
        scripts=[{"title": "脚本1", "text": "SELECT * FROM T1;"}],
    )
    ws.save(str(ws_file))

    # Move entire folder to a new path (simulating copying USB drive to offline intranet PC)
    folder2 = tmp_path / "proj_intranet_pc"
    shutil.move(str(folder1), str(folder2))
    loaded = Workspace.load(str(folder2 / "对账.esql"))
    assert os.path.exists(loaded.sources[0].path)
    assert loaded.sources[0].path == str(folder2 / "数据.xlsx")


def test_100k_rows_performance_benchmark(tmp_path):
    n = 100_000
    xlsx = tmp_path / "十万行测试.xlsx"
    tbl = pa.table({
        "客户号": [f"C{i % 5000:05d}" for i in range(n)],
        "金额": [float((i % 97) * 10.25) for i in range(n)],
    })
    export_xlsx(str(xlsx), [SheetSpec("Sheet1", tbl)])

    eng = Engine()
    t0 = time.perf_counter()
    eng.add_source(str(xlsx), "Sheet1", "大表A", LoadOptions())
    load_sec = time.perf_counter() - t0

    t1 = time.perf_counter()
    res = eng.execute("SELECT 客户号, COUNT(*) 笔数, SUM(金额) 总额 FROM 大表A GROUP BY 客户号 ORDER BY 总额 DESC")
    query_sec = time.perf_counter() - t1

    assert res.table.num_rows == 5000
    assert load_sec < 4.0
    assert query_sec < 1.0


def test_headless_pyside6_main_window(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from app.ui.main_window import MainWindow
    from app.ui.theme import apply_theme

    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    win = MainWindow()
    win.load_demo_dataset()
    # Wait for background _QueryWorker to complete
    if win._worker is not None:
        win._worker.wait(5000)
    app.processEvents()

    assert set(win.engine.table_names()) >= {"A", "B", "C", "D"}
    grid = win.result_area.current_result_grid()
    assert grid is not None
    assert grid.model.rowCount() == 6  # C001..C006 across A+B+C FULL OUTER JOIN D
    win.close()

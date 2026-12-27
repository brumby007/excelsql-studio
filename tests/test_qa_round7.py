# -*- coding: utf-8 -*-
"""Regression tests for the independent v1.0.6 QA report findings (D-01 .. D-15).

Covers: DUAL write protection for quoted/schema-qualified names (D-01), comparison value
false-equality & key precision (D-02/D-03), atomic workspace load + drag-drop dirty confirm (D-04),
dirty tracking for quoted DML (D-05), TIMESTAMP literals without fractional seconds (D-06),
unqualified NUMBER precision (D-07), BOM-less UTF-16 CSV (D-08), atomic CSV write-back (D-09),
original header text preservation (D-10), ROWNUM pseudo-pagination documented behavior (D-11),
.xls write-back menu disabled (D-12), external-modification warning on write-back (D-13),
UTF-8 ZIP filenames (D-14), locked CI dependencies (D-15).
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import time
import zipfile
from decimal import Decimal
from pathlib import Path

import openpyxl
import pyarrow as pa
import pytest

from app.core.compare import STATUS_COL, CompareSpec, run_compare
from app.core.engine import Engine, EngineError, SourceInfo
from app.core.exporter import SheetSpec, export_xlsx
from app.core.loader import LoadOptions, load_sheet
from app.core.workspace import Workspace

REPO = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# D-01: DUAL protection cannot be bypassed with quoted / schema-qualified names
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sql",
    [
        'CREATE OR REPLACE TABLE "main"."DUAL" AS SELECT 999 AS dummy',
        'DROP TABLE "main"."DUAL"',
        'DELETE FROM "main"."DUAL"',
        'TRUNCATE TABLE "main"."DUAL"',
        "INSERT INTO \"main\".\"DUAL\" VALUES ('HACK')",
        'UPDATE "main"."DUAL" SET dummy = \'X\'',
        'DROP TABLE main."DUAL"',
        'DROP TABLE "DUAL"',
    ],
)
def test_d01_dual_protection_quoted_and_schema_qualified(sql):
    eng = Engine()
    with pytest.raises(EngineError):
        eng.execute(sql)
    # DUAL is intact
    assert eng.execute("SELECT dummy FROM DUAL").table.to_pylist() == [{"dummy": "X"}]


def test_d01_dual_rename_target_still_blocked():
    eng = Engine()
    eng.put_arrow_table("T", pa.table({"id": [1]}))
    with pytest.raises(EngineError):
        eng.execute('ALTER TABLE T RENAME TO "main"."DUAL"')
    with pytest.raises(EngineError):
        eng.execute('ALTER TABLE "main"."DUAL" RENAME TO DUAL2')
    assert eng.execute("SELECT dummy FROM DUAL").table.to_pylist() == [{"dummy": "X"}]


# ---------------------------------------------------------------------------
# D-02: comparison must not report false equality
# ---------------------------------------------------------------------------
def test_d02_tiny_tolerance_not_swamped_by_fixed_epsilon():
    eng = Engine()
    eng.put_arrow_table("L", pa.table({"k": ["k1"], "v": [1.0]}))
    eng.put_arrow_table("R", pa.table({"k": ["k1"], "v": [1.0 + 5e-10]}))
    cr = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")], tolerance=1e-12))
    assert cr.summary == {"不一致": 1, "仅左表": 0, "仅右表": 0, "一致": 0}
    # within tolerance still matches
    cr2 = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")], tolerance=1e-9))
    assert cr2.summary["一致"] == 1


def test_d02_unparseable_text_never_equals_null_or_zero():
    eng = Engine()
    eng.put_arrow_table("L", pa.table({"k": ["k1"], "v": pa.array([None], type=pa.float64())}))
    eng.put_arrow_table("R", pa.table({"k": ["k1"], "v": ["xyz"]}))
    cr = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")], null_as_zero=False))
    assert cr.summary == {"不一致": 1, "仅左表": 0, "仅右表": 0, "一致": 0}

    eng2 = Engine()
    eng2.put_arrow_table("L", pa.table({"k": ["k1"], "v": [0.0]}))
    eng2.put_arrow_table("R", pa.table({"k": ["k1"], "v": ["abc"]}))
    cr2 = run_compare(eng2, CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")], null_as_zero=True))
    assert cr2.summary == {"不一致": 1, "仅左表": 0, "仅右表": 0, "一致": 0}


def test_d02_numeric_text_cross_type_still_matches_when_parseable():
    eng = Engine()
    eng.put_arrow_table("L", pa.table({"k": ["k1", "k2"], "v": [100.0, 12.5]}))
    eng.put_arrow_table("R", pa.table({"k": ["k1", "k2"], "v": [" 100 ", "12.50"]}))
    cr = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")]))
    assert cr.summary["一致"] == 2


def test_d02_large_decimal_tolerance_keeps_precision():
    eng = Engine()
    eng.put_arrow_table(
        "L", pa.table({"k": ["k1"], "v": pa.array([Decimal("10000000000000000")], type=pa.decimal128(38, 0))})
    )
    eng.put_arrow_table(
        "R", pa.table({"k": ["k1"], "v": pa.array([Decimal("10000000000000001")], type=pa.decimal128(38, 0))})
    )
    cr = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")], tolerance=0.1))
    assert cr.summary == {"不一致": 1, "仅左表": 0, "仅右表": 0, "一致": 0}
    # same values still equal with tolerance
    eng.put_arrow_table(
        "R", pa.table({"k": ["k1"], "v": pa.array([Decimal("10000000000000000")], type=pa.decimal128(38, 0))})
    )
    cr2 = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")], tolerance=0.1))
    assert cr2.summary["一致"] == 1


# ---------------------------------------------------------------------------
# D-03: comparison keys keep exact precision
# ---------------------------------------------------------------------------
def test_d03_20digit_integer_keys_do_not_collide():
    eng = Engine()
    eng.put_arrow_table(
        "L", pa.table({"k": pa.array([Decimal("10000000000000000000")], type=pa.decimal128(38, 0)), "v": [1]})
    )
    eng.put_arrow_table(
        "R", pa.table({"k": pa.array([Decimal("10000000000000000001")], type=pa.decimal128(38, 0)), "v": [1]})
    )
    cr = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")]))
    assert cr.summary == {"不一致": 0, "仅左表": 1, "仅右表": 1, "一致": 0}


def test_d03_microsecond_timestamp_keys_do_not_collide():
    eng = Engine()
    eng.put_arrow_table(
        "L",
        pa.table({"k": pa.array([dt.datetime(2026, 1, 1, 12, 0, 0, 100000)], type=pa.timestamp("us")), "v": [1]}),
    )
    eng.put_arrow_table(
        "R",
        pa.table({"k": pa.array([dt.datetime(2026, 1, 1, 12, 0, 0, 900000)], type=pa.timestamp("us")), "v": [1]}),
    )
    cr = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")]))
    assert cr.summary == {"不一致": 0, "仅左表": 1, "仅右表": 1, "一致": 0}


def test_d03_date_and_midnight_timestamp_keys_still_match():
    eng = Engine()
    eng.put_arrow_table("L", pa.table({"k": pa.array([dt.date(2026, 1, 1)], type=pa.date32()), "v": [1]}))
    eng.put_arrow_table(
        "R", pa.table({"k": pa.array([dt.datetime(2026, 1, 1, 0, 0, 0)], type=pa.timestamp("us")), "v": [1]})
    )
    cr = run_compare(eng, CompareSpec(left="L", right="R", keys=[("k", "k")], values=[("v", "v")]))
    assert cr.summary["一致"] == 1


# ---------------------------------------------------------------------------
# D-04: workspace loading is validated up-front & drag-drop asks before discarding
# ---------------------------------------------------------------------------
def test_d04_workspace_load_validates_before_mutating(tmp_path):
    bad = tmp_path / "bad.esql"
    bad.write_text(json.dumps({"version": 2, "sources": [], "views": ["not_a_dict"]}), encoding="utf-8")
    with pytest.raises(ValueError):
        Workspace.load(str(bad))

    bad2 = tmp_path / "bad2.esql"
    bad2.write_text(json.dumps({"version": 2, "sources": [{"path": 1}]}), encoding="utf-8")
    with pytest.raises(ValueError):
        Workspace.load(str(bad2))

    truncated = tmp_path / "trunc.esql"
    truncated.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        Workspace.load(str(truncated))


def test_d04_drag_drop_esql_confirms_unsaved_and_bad_esql_is_atomic(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    prompts: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda _p, t, x, *_a, **_kw: (prompts.append(("question", t, x)), QMessageBox.No)[1],
    )
    monkeypatch.setattr(
        QMessageBox, "critical",
        lambda _p, t, x, *_a, **_kw: (prompts.append(("critical", t, x)), QMessageBox.Ok)[1],
    )

    src = tmp_path / "d04.xlsx"
    export_xlsx(str(src), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "v": [10, 20]}))])
    good = tmp_path / "good.esql"
    good.write_text(json.dumps({
        "version": 2, "mode": "oracle",
        "sources": [{"path": str(src), "sheet": "Sheet1", "name": "NEW", "options": {}}],
        "scripts": [], "compares": [], "derived_tables": [], "dirty_overrides": {}, "views": [],
    }, ensure_ascii=False), encoding="utf-8")

    class _Url:
        def __init__(self, f): self._f = f
        def toLocalFile(self): return self._f

    class _Mime:
        def __init__(self, f): self._f = f
        def hasUrls(self): return True
        def urls(self): return [_Url(self._f)]

    class _Ev:
        def __init__(self, f): self._f = f
        def mimeData(self): return _Mime(self._f)
        def acceptProposedAction(self): pass

    win = MainWindow()
    try:
        win.engine.add_source(str(src), "Sheet1", "OLD_T", LoadOptions())
        win.engine.execute("UPDATE OLD_T SET v = 99 WHERE id = 1")
        win._sync_catalog()
        app.processEvents()

        prompts.clear()
        win.dropEvent(_Ev(str(good)))
        app.processEvents()
        # asked and user said No -> workspace NOT replaced
        assert any(t == "question" and ("未保存" in x or "未写回" in x) for t, _, x in prompts)
        assert "OLD_T" in win.engine.table_names() and "NEW" not in win.engine.table_names()

        # corrupted workspace: dialog + original table preserved, no uncaught exception
        bad = tmp_path / "bad.esql"
        bad.write_text(json.dumps({"version": 2, "sources": [], "views": ["not_a_dict"]}), encoding="utf-8")
        prompts.clear()
        win._load_workspace_file(str(bad))
        app.processEvents()
        assert any(t == "critical" for t, _, _ in prompts)
        assert "OLD_T" in win.engine.table_names()
    finally:
        win.close()


# ---------------------------------------------------------------------------
# D-05: quoted / schema-qualified DML marks the source table dirty
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sql",
    [
        'UPDATE main."T" SET V = 99 WHERE ID = 1',
        'UPDATE "main".T SET V = 99 WHERE ID = 1',
        'INSERT INTO main."T" VALUES (2, 5)',
        'DELETE FROM "main".T WHERE ID = 1',
        'TRUNCATE TABLE "main"."T"',
    ],
)
def test_d05_dirty_flag_for_quoted_schema_qualified_dml(tmp_path, sql):
    eng = Engine()
    eng.put_arrow_table("T", pa.table({"id": [1], "v": [10]}))
    eng.sources["T"] = SourceInfo(name="T", path=str(tmp_path / "t.xlsx"), sheet="Sheet1", options=LoadOptions())
    eng.execute(sql)
    assert eng.sources["T"].dirty is True


def test_d05_plain_dml_and_rename_still_work():
    eng = Engine()
    eng.put_arrow_table("T", pa.table({"id": [1], "v": [10]}))
    eng.sources["T"] = SourceInfo(name="T", path="x.xlsx", sheet="Sheet1", options=LoadOptions())
    eng.execute('ALTER TABLE "main"."T" RENAME TO "T2"')
    assert "T2" in eng.sources and eng.sources["T2"].name == "T2"
    eng.execute('UPDATE "main"."T2" SET v = 5')
    assert eng.sources["T2"].dirty is True
    eng.execute('DROP TABLE "main"."T2"')
    assert "T2" not in eng.sources


# ---------------------------------------------------------------------------
# D-06: TIMESTAMP literals with or without fractional seconds
# ---------------------------------------------------------------------------
def test_d06_timestamp_literal_optional_fraction():
    eng = Engine()
    r = eng.execute("SELECT TIMESTAMP '2024-01-02 12:00:00' AS ts").table.to_pydict()
    assert r["ts"] == [dt.datetime(2024, 1, 2, 12, 0, 0)]
    r2 = eng.execute("SELECT TIMESTAMP '2024-01-02 12:00:00.5' AS ts").table.to_pydict()
    assert r2["ts"] == [dt.datetime(2024, 1, 2, 12, 0, 0, 500000)]
    # explicit format masks keep working, fraction optional
    assert eng.execute("SELECT TO_TIMESTAMP('2024-03-15 14:30:05', 'YYYY-MM-DD HH24:MI:SS') FROM DUAL").table.column(0)[0].as_py() \
        == dt.datetime(2024, 3, 15, 14, 30, 5)
    assert eng.execute("SELECT TO_DATE('2024-02-29', 'YYYY-MM-DD') FROM DUAL").table.column(0)[0].as_py() == dt.date(2024, 2, 29)


# ---------------------------------------------------------------------------
# D-07: unqualified NUMBER keeps 28 integer digits
# ---------------------------------------------------------------------------
def test_d07_unqualified_number_precision():
    eng = Engine()
    val = eng.execute("SELECT CAST('12345678901234567890123456' AS NUMBER) AS v").table.column(0)[0].as_py()
    assert Decimal(str(val)) == Decimal("12345678901234567890123456")
    # qualified NUMBER(p, s) unchanged
    val2 = eng.execute("SELECT CAST('12.345' AS NUMBER(10, 3)) AS v").table.column(0)[0].as_py()
    assert val2 == Decimal("12.345")


# ---------------------------------------------------------------------------
# D-08: BOM-less UTF-16 CSV detection
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("hdr", [["编码", "名称"], ["ID", "AMT"]])
def test_d08_csv_utf16le_without_bom(tmp_path, hdr):
    fp = tmp_path / "u16le.csv"
    fp.write_bytes((",".join(hdr) + "\r\n" + "A1,100\r\n").encode("utf-16-le"))
    ls = load_sheet(str(fp), "", LoadOptions(), use_cache=False)
    assert list(ls.table.column_names) == hdr
    assert ls.csv_encoding == "utf-16-le"


def test_d08_csv_utf16be_without_bom(tmp_path):
    fp = tmp_path / "u16be.csv"
    fp.write_bytes(("编号,金额\r\nA1,100\r\n").encode("utf-16-be"))
    ls = load_sheet(str(fp), "", LoadOptions(), use_cache=False)
    assert list(ls.table.column_names) == ["编号", "金额"]
    assert ls.csv_encoding == "utf-16-be"


def test_d08_utf8_bom_utf16_bom_and_gbk_still_detected(tmp_path):
    p1 = tmp_path / "u8bom.csv"
    p1.write_bytes(("编码,名称\r\nA1,甲\r\n").encode("utf-8-sig"))
    assert load_sheet(str(p1), "", LoadOptions(), use_cache=False).csv_encoding == "utf-8-sig"
    p2 = tmp_path / "u16bom.csv"
    p2.write_bytes(("编码,名称\r\nA1,甲\r\n").encode("utf-16"))
    ls2 = load_sheet(str(p2), "", LoadOptions(), use_cache=False)
    assert ls2.csv_encoding == "utf-16" and list(ls2.table.column_names) == ["编码", "名称"]
    p3 = tmp_path / "gbk.csv"
    p3.write_bytes(("编码,名称\r\nA1,甲\r\n").encode("gb18030"))
    ls3 = load_sheet(str(p3), "", LoadOptions(), use_cache=False)
    assert ls3.csv_encoding == "gb18030" and list(ls3.table.column_names) == ["编码", "名称"]


# ---------------------------------------------------------------------------
# D-09: CSV write-back is atomic
# ---------------------------------------------------------------------------
def test_d09_csv_write_back_atomic_on_failure(tmp_path, monkeypatch):
    csvp = tmp_path / "t.csv"
    csvp.write_text("id,v\n1,10\n2,20\n", encoding="utf-8-sig", newline="")
    eng = Engine()
    eng.add_source(str(csvp), "", "CSV_T", LoadOptions())
    eng.execute("UPDATE CSV_T SET v = 99 WHERE id = 1")

    import app.core.exporter as exp_mod
    orig = exp_mod._csv_val
    calls = {"n": 0}

    def faulty(v, escape_formulas=False):
        calls["n"] += 1
        if calls["n"] > 3:
            raise OSError("injected write failure")
        return orig(v, escape_formulas=escape_formulas)

    monkeypatch.setattr(exp_mod, "_csv_val", faulty)
    with pytest.raises(OSError):
        eng.write_back("CSV_T")
    monkeypatch.setattr(exp_mod, "_csv_val", orig)

    assert csvp.read_text(encoding="utf-8-sig") == "id,v\n1,10\n2,20\n"
    assert not os.path.exists(str(csvp) + ".~tmp")
    # subsequent normal write-back succeeds and updates the file
    eng.write_back("CSV_T")
    assert "99" in csvp.read_text(encoding="utf-8-sig")


# ---------------------------------------------------------------------------
# D-10: original header text preserved (incl. leading/trailing spaces & newline)
# ---------------------------------------------------------------------------
def test_d10_write_back_preserves_exact_header_text(tmp_path):
    xp = tmp_path / "hdr.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = " 客户\n名称 "
    ws["B1"] = "金额"
    ws["A2"] = "甲"
    ws["B2"] = 10
    wb.save(str(xp))

    ls = load_sheet(str(xp), "Sheet1", LoadOptions(), use_cache=False)
    assert ls.original_names[0] == " 客户\n名称 "

    eng = Engine()
    eng.add_source(str(xp), "Sheet1", "H", LoadOptions())
    eng.execute("UPDATE H SET 金额 = 20 WHERE 客户_名称 = '甲'")
    eng.write_back("H")
    wb2 = openpyxl.load_workbook(str(xp))
    assert wb2["Sheet1"]["A1"].value == " 客户\n名称 "
    wb2.close()


# ---------------------------------------------------------------------------
# D-11: ROWNUM pseudo-pagination is an intentional, documented extension
# ---------------------------------------------------------------------------
def test_d11_rownum_pagination_extension_is_documented():
    eng = Engine()
    eng.put_arrow_table("R5", pa.table({"x": [1, 2, 3, 4, 5]}))
    assert eng.execute("SELECT * FROM R5 WHERE ROWNUM <= 2").table.num_rows == 2
    assert eng.execute("SELECT * FROM R5 WHERE ROWNUM > 2").table.to_pydict() == {"x": [3, 4, 5]}
    assert eng.execute("SELECT * FROM R5 WHERE ROWNUM = 2").table.to_pydict() == {"x": [2]}
    doc = (REPO / "docs" / "oracle_compat.md").read_text(encoding="utf-8")
    assert "伪分页" in doc and "ROWNUM > N" in doc


# ---------------------------------------------------------------------------
# D-12 / D-13: write-back menu & external modification warning
# ---------------------------------------------------------------------------
def test_d12_d13_writeback_menu_and_external_change_hint(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    prompts: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda _p, t, x, *_a, **_kw: (prompts.append(("question", t, x)), QMessageBox.No)[1],
    )

    xp = tmp_path / "d12.xlsx"
    export_xlsx(str(xp), [SheetSpec("Sheet1", pa.table({"id": [1, 2], "v": [10, 20]}))])
    win = MainWindow()
    try:
        win.engine.add_source(str(xp), "Sheet1", "X_T", LoadOptions())
        src = win.engine.sources["X_T"]

        # .xls source: write-back action disabled with explanation
        real_path = src.path
        src.path = str(tmp_path / "legacy.xls")
        win._populate_save_table_menu()
        states = []
        for act in win._save_tbl_menu.actions():
            if act.menu():
                for sub in act.menu().actions():
                    if "写回原文件" in sub.text():
                        states.append((sub.isEnabled(), sub.toolTip()))
        assert states and all(not en for en, _ in states)
        assert any("不支持原地写回" in tip for _, tip in states)
        src.path = real_path

        # .xlsx source: write-back action enabled
        win._populate_save_table_menu()
        enabled = [
            sub.isEnabled()
            for act in win._save_tbl_menu.actions() if act.menu()
            for sub in act.menu().actions() if sub.text().startswith("📝 写回原文件")
        ]
        assert enabled == [True]

        # external modification -> confirmation text carries the warning (user declines)
        os.utime(real_path, (time.time() + 100, time.time() + 100))
        assert src.file_changed() is True
        prompts.clear()
        win.source_panel.write_back_to_source("X_T")
        app.processEvents()
        texts = [x for t, _, x in prompts if t == "question"]
        assert len(texts) == 1 and "外部修改" in texts[0] and "自动备份" in texts[0]
    finally:
        win.close()


# ---------------------------------------------------------------------------
# D-14: ZIP archive sets the UTF-8 filename flag for non-ASCII names
# ---------------------------------------------------------------------------
def test_d14_make_zip_sets_utf8_filename_flag(tmp_path):
    spec = importlib.util.spec_from_file_location("make_zip", REPO / "build" / "make_zip.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    src_dir = tmp_path / "ExcelSQL_Studio_Win11"
    (src_dir / "_internal").mkdir(parents=True)
    (src_dir / "ExcelSQL_Studio.exe").write_bytes(b"MZ")
    (src_dir / "内网离线版_使用说明.txt").write_text("说明", encoding="utf-8")
    out = tmp_path / "pkg.zip"
    mod.make_zip(str(src_dir), str(out))
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        assert "ExcelSQL_Studio_Win11/内网离线版_使用说明.txt" in names
        info = z.getinfo("ExcelSQL_Studio_Win11/内网离线版_使用说明.txt")
        assert info.flag_bits & 0x800  # UTF-8 filename flag


# ---------------------------------------------------------------------------
# D-15: CI uses a locked dependency set
# ---------------------------------------------------------------------------
def test_d15_ci_dependencies_are_locked():
    lock = (REPO / "requirements-lock.txt").read_text(encoding="utf-8")
    for pkg in ("duckdb", "sqlglot", "pyarrow", "PySide6", "openpyxl", "pillow", "pytest", "pyinstaller"):
        assert f"{pkg}==" in lock
    wf = (REPO / ".github" / "workflows" / "build-win11-release.yml").read_text(encoding="utf-8")
    assert "pip install -r requirements-lock.txt" in wf
    assert "build/make_zip.py" in wf and "Compress-Archive" not in wf

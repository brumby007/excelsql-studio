"""Feature tests: changing column types (text -> number/date/boolean...) in the engine and UI.

Excel often stores numeric columns as text, which makes ``SELECT SUM(col)`` fail with a
DuckDB binder error.  Users can now change a column's type from the source-panel
context menu or the batch "字段类型管理" dialog; the chosen type is remembered in
SourceInfo.col_overrides (survives reload / reconfigure / .esql workspace reopen).
"""
from __future__ import annotations

import datetime as _dt
import os
from decimal import Decimal

import pyarrow as pa
import pytest

from app.core import coltypes
from app.core.engine import Engine, EngineError
from app.core.exporter import SheetSpec, export_xlsx
from app.core.loader import LoadOptions
from app.core.workspace import Workspace, WorkspaceSource


def _text_engine(tmp_path, data: dict, name: str = "T"):
    p = tmp_path / "src.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table(data))])
    eng = Engine()
    eng.add_source(str(p), "Sheet1", name, LoadOptions(type_mode="text"))
    return eng, str(p)


# --------------------------------------------------------------------------- engine
def test_sum_on_text_column_fails_and_succeeds_after_type_change(tmp_path):
    eng, _ = _text_engine(tmp_path, {"id": ["a", "b", "c"], "amt": ["10", "20", "30"]})
    assert dict(eng.tables()[0].columns)["amt"] == "VARCHAR"
    with pytest.raises(EngineError) as ei:
        eng.execute("SELECT SUM(amt) FROM T")
    assert "绑定错误" in str(ei.value)

    rep = eng.change_column_type("T", "amt", "INTEGER")
    assert (rep.old_type, rep.new_type) == ("VARCHAR", "BIGINT")
    assert (rep.total, rep.non_null, rep.converted, rep.failed) == (3, 3, 3, 0)
    assert dict(eng.tables()[0].columns)["amt"] == "BIGINT"
    assert eng.execute("SELECT SUM(amt) AS s FROM T").table.to_pydict()["s"] == [Decimal("60")]
    assert eng.sources["T"].col_overrides == {"AMT": "INTEGER"}
    assert eng.sources["T"].dirty is True


def test_text_to_decimal_cleans_common_formats_and_reports_failures(tmp_path):
    eng, _ = _text_engine(
        tmp_path,
        {"amt": ["1,234.50", " 88 ", "¥1,000", "N/A", "", "１２３．４５", "12.5元"]},
    )
    rep = eng.analyze_column_type("T", "amt", "DECIMAL")
    assert rep.new_type == "DECIMAL(38,2)"
    # the interior all-blank row is skipped by the loader, so 6 data rows remain
    assert (rep.total, rep.non_null, rep.converted, rep.failed) == (6, 6, 5, 1)
    assert rep.samples == ["N/A"]

    rep = eng.change_column_type("T", "amt", "DECIMAL")
    vals = eng.execute("SELECT amt FROM T").table.to_pydict()["amt"]
    assert vals == [Decimal("1234.50"), Decimal("88.00"), Decimal("1000.00"), None, Decimal("123.45"), Decimal("12.50")]
    assert eng.execute("SELECT SUM(amt) AS s FROM T").table.to_pydict()["s"] == [Decimal("2458.45")]


def test_text_to_integer_rejects_non_integral_and_warns_leading_zero(tmp_path):
    eng, _ = _text_engine(tmp_path, {"code": ["00123", "00456", "7", "12.5", "1e3", "12.0"]})
    rep = eng.analyze_column_type("T", "code", "INTEGER")
    assert rep.failed == 1 and rep.samples == ["12.5"]
    assert rep.leading_zero == 2 and rep.leading_zero_sample == "00123"
    assert rep.converted == 5

    eng.change_column_type("T", "code", "INTEGER")
    assert eng.execute("SELECT code FROM T").table.to_pydict()["code"] == [123, 456, 7, None, 1000, 12]


def test_text_to_date_and_timestamp_formats(tmp_path):
    eng, _ = _text_engine(
        tmp_path,
        {
            "d": ["2024-01-05", "2024/2/6", "20240307", "2024年4月8日", "bad", ""],
            "ts": ["2024-01-05 08:30:00", "2024/2/6", "20240307123045", "2024-02-03", "", None],
        },
    )
    rep = eng.change_column_type("T", "d", "DATE")
    assert rep.new_type == "DATE" and rep.failed == 1 and rep.samples == ["bad"]
    assert eng.execute("SELECT d FROM T").table.to_pydict()["d"] == [
        _dt.date(2024, 1, 5),
        _dt.date(2024, 2, 6),
        _dt.date(2024, 3, 7),
        _dt.date(2024, 4, 8),
        None,
    ]
    rep_ts = eng.change_column_type("T", "ts", "TIMESTAMP")
    assert rep_ts.new_type == "TIMESTAMP" and rep_ts.failed == 0
    assert eng.execute("SELECT ts FROM T").table.to_pydict()["ts"] == [
        _dt.datetime(2024, 1, 5, 8, 30),
        _dt.datetime(2024, 2, 6, 0, 0),
        _dt.datetime(2024, 3, 7, 12, 30, 45),
        _dt.datetime(2024, 2, 3, 0, 0),
        None,
    ]


def test_text_to_boolean_values(tmp_path):
    eng, _ = _text_engine(tmp_path, {"flag": ["是", "否", "1", "0", "Y", "N", "maybe", ""]})
    rep = eng.change_column_type("T", "flag", "BOOLEAN")
    assert rep.new_type == "BOOLEAN" and rep.failed == 1 and rep.samples == ["maybe"]
    assert eng.execute("SELECT flag FROM T").table.to_pydict()["flag"] == [
        True, False, True, False, True, False, None,
    ]


def test_numeric_to_text_and_noop_same_type(tmp_path):
    p = tmp_path / "num.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table({"n": [1, 2, 3]}))])
    eng = Engine()
    eng.add_source(str(p), "Sheet1", "N", LoadOptions())
    assert dict(eng.tables()[0].columns)["n"] == "BIGINT"

    # same-type request is a no-op: no rebuild, not dirty, no override
    rep0 = eng.change_column_type("N", "n", "INTEGER")
    assert rep0.old_type == rep0.new_type == "BIGINT"
    assert eng.sources["N"].dirty is False and eng.sources["N"].col_overrides == {}

    rep = eng.change_column_type("N", "n", "TEXT")
    assert rep.new_type == "VARCHAR"
    assert eng.execute("SELECT n FROM N").table.to_pydict()["n"] == ["1", "2", "3"]
    assert eng.sources["N"].dirty is True and eng.sources["N"].col_overrides == {"N": "TEXT"}


def test_decimal_scale_resolution_and_double_fallback(tmp_path):
    eng, _ = _text_engine(tmp_path, {"a": ["1.5", "2.25", "3"], "b": ["0." + "1" * 20, "0.5", "0.25"]})
    rep_a = eng.analyze_column_type("T", "a", "DECIMAL")
    assert rep_a.new_type == "DECIMAL(38,2)"

    rep_b = eng.analyze_column_type("T", "b", "DECIMAL")
    assert rep_b.new_type == "DOUBLE"
    assert any("DOUBLE" in n for n in rep_b.notes)
    eng.change_column_type("T", "b", "DECIMAL")
    assert dict(eng.tables()[0].columns)["b"] == "DOUBLE"
    assert eng.sources["T"].col_overrides["B"] == "DECIMAL"
    assert eng.execute("SELECT SUM(b) AS s FROM T").table.to_pydict()["s"][0] == pytest.approx(
        float("0." + "1" * 20) + 0.75, rel=1e-9
    )

    # all-blank text column converts to DECIMAL(38,0) with zero failures
    p2 = tmp_path / "blank.xlsx"
    export_xlsx(str(p2), [SheetSpec("Sheet1", pa.table({"x": [None, None]}))])
    eng2 = Engine()
    eng2.add_source(str(p2), "Sheet1", "T", LoadOptions(type_mode="text"))
    rep2 = eng2.change_column_type("T", "x", "DECIMAL")
    assert rep2.new_type == "DECIMAL(38,0)" and rep2.converted == 0 and rep2.failed == 0


def test_change_column_type_validation_errors(tmp_path):
    eng, _ = _text_engine(tmp_path, {"a": ["1"]})
    with pytest.raises(EngineError):
        eng.change_column_type("T", "a", "FOO")
    with pytest.raises(EngineError) as ei:
        eng.change_column_type("T", "nope", "INTEGER")
    assert "列名无效" in str(ei.value)
    with pytest.raises(EngineError) as ei2:
        eng.change_column_type("MISSING", "a", "INTEGER")
    assert "不存在" in str(ei2.value)


def test_override_persists_across_reload_and_workspace_roundtrip(tmp_path):
    eng, path = _text_engine(tmp_path, {"amt": ["10", "20", "N/A"]})
    eng.change_column_type("T", "amt", "INTEGER")
    assert eng.sources["T"].dirty is True

    eng.reload_source("T")
    assert dict(eng.tables()[0].columns)["amt"] == "BIGINT"
    assert eng.sources["T"].col_overrides == {"AMT": "INTEGER"}
    assert eng.sources["T"].dirty is False
    assert eng.execute("SELECT SUM(amt) FROM T").table.to_pydict()["sum(amt)"] == [Decimal("30")]

    # workspace roundtrip keeps the override
    ws_path = tmp_path / "ws.esql"
    ws = Workspace(
        sources=[WorkspaceSource(path=path, sheet="Sheet1", name="T", options=LoadOptions(type_mode="text").to_dict(), col_overrides={"AMT": "INTEGER"})]
    )
    ws.save(str(ws_path))
    ws2 = Workspace.load(str(ws_path))
    assert ws2.sources[0].col_overrides == {"AMT": "INTEGER"}

    eng2 = Engine()
    info = eng2.add_source(ws2.sources[0].path, "Sheet1", "T", LoadOptions.from_dict(ws2.sources[0].options), col_overrides=ws2.sources[0].col_overrides)
    assert dict(eng2.tables()[0].columns)["amt"] == "BIGINT"
    assert info.col_overrides == {"AMT": "INTEGER"} and info.dirty is False
    assert eng2.execute("SELECT SUM(amt) FROM T").table.to_pydict()["sum(amt)"] == [Decimal("30")]

    # legacy workspace without col_overrides still loads
    import json

    raw = json.loads(ws_path.read_text(encoding="utf-8"))
    for s in raw["sources"]:
        s.pop("col_overrides", None)
    ws_path.write_text(json.dumps(raw), encoding="utf-8")
    assert Workspace.load(str(ws_path)).sources[0].col_overrides == {}

    # invalid col_overrides type is rejected
    raw["sources"][0]["col_overrides"] = ["AMT"]
    ws_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError):
        Workspace.load(str(ws_path))


def test_derived_table_type_change_and_views_survive(tmp_path):
    eng, _ = _text_engine(tmp_path, {"id": ["a", "b"], "amt": ["10", "20"]})
    eng.execute("CREATE VIEW V AS SELECT id, amt FROM T")
    eng.put_arrow_table("D", pa.table({"x": ["1", "2", "3"]}))

    rep = eng.change_column_type("D", "x", "INTEGER")
    assert rep.new_type == "BIGINT"
    assert "D" not in eng.sources  # derived tables do not record overrides
    assert eng.execute("SELECT SUM(x) AS s FROM D").table.to_pydict()["s"] == [Decimal("6")]

    eng.change_column_type("T", "amt", "INTEGER")
    assert eng.last_view_sync_warnings == []
    assert eng.execute("SELECT SUM(amt) AS s FROM V").table.to_pydict()["s"] == [Decimal("30")]


def test_write_back_after_type_change_writes_numbers(tmp_path):
    import openpyxl

    eng, path = _text_engine(tmp_path, {"id": ["a", "b"], "amt": ["10", "20"]})
    eng.change_column_type("T", "amt", "INTEGER")
    eng.write_back("T")
    ws = openpyxl.load_workbook(path).active
    assert [[c.value for c in row] for row in ws.iter_rows()] == [["id", "amt"], ["a", 10], ["b", 20]]
    assert eng.sources["T"].dirty is False
    eng.reload_source("T")
    assert dict(eng.tables()[0].columns)["amt"] == "BIGINT"


def test_coltypes_helpers():
    assert coltypes.kind_of_duck_type("VARCHAR") == "TEXT"
    assert coltypes.kind_of_duck_type("DECIMAL(38,2)") == "DECIMAL"
    assert coltypes.kind_of_duck_type("BIGINT") == "INTEGER"
    assert coltypes.kind_of_duck_type("TIMESTAMP") == "TIMESTAMP"
    assert coltypes.kind_of_duck_type("BOOLEAN") == "BOOLEAN"
    assert coltypes.friendly_type("BIGINT") == "整数 (BIGINT)"
    assert coltypes.same_type("DECIMAL(38, 2)", "DECIMAL(38,2)")
    with pytest.raises(ValueError):
        coltypes.convert_sql('"x"', True, "UNKNOWN")


# --------------------------------------------------------------------------- UI
def _qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_ui_quick_action_apply_column_type(tmp_path, monkeypatch):
    app = _qapp()
    from PySide6.QtWidgets import QMessageBox

    from app.ui.main_window import MainWindow

    questions: list[str] = []
    warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _p, title, text, *_a, **_kw: (questions.append(f"{title}:{text}"), QMessageBox.Yes)[1],
    )
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _p, title, text, *_a, **_kw: (warnings.append(f"{title}:{text}"), QMessageBox.Ok)[1],
    )
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_kw: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda _p, title, text, *_a, **_kw: (warnings.append(f"{title}:{text}"), QMessageBox.Ok)[1])

    p = tmp_path / "ui.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table({"id": ["a", "b"], "amt": ["10", "N/A"]}))])
    win = MainWindow()
    win.engine.add_source(str(p), "Sheet1", "T", LoadOptions(type_mode="text"))
    win._sync_catalog()
    app.processEvents()

    # column with an unconvertible value -> asks for confirmation first
    assert win.source_panel.apply_column_type("T", "amt", "INTEGER") is True
    app.processEvents()
    assert len(questions) == 1 and "N/A" in questions[0] and "无法转换" in questions[0]
    assert dict(win.engine.tables()[0].columns)["amt"] == "BIGINT"
    assert "已改为" in win.status_msg.text() and "置 NULL" in win.status_msg.text()
    assert warnings == []

    # clean column: applied without confirmation; status bar updated
    questions.clear()
    assert win.source_panel.apply_column_type("T", "id", "TEXT") is False  # already text -> no-op
    assert questions == [] and "无需更改" in win.status_msg.text()

    # same type via menu is disabled in UI; direct call is a safe no-op
    assert win.source_panel.apply_column_type("T", "amt", "INTEGER") is False
    assert questions == []

    win.close()


def test_ui_column_type_dialog_preview_and_apply(tmp_path, monkeypatch):
    app = _qapp()
    from PySide6.QtWidgets import QMessageBox

    from app.ui.column_type_dialog import ColumnTypeDialog
    from app.ui.main_window import MainWindow

    questions: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _p, title, text, *_a, **_kw: (questions.append(f"{title}:{text}"), QMessageBox.Yes)[1],
    )
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_kw: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_kw: QMessageBox.Ok)

    p = tmp_path / "dlg.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table({"id": ["001", "002"], "amt": ["1,000.50", "20"], "dt": ["2024-01-05", "2024/2/6"]}))])
    win = MainWindow()
    win.engine.add_source(str(p), "Sheet1", "T", LoadOptions(type_mode="text"))
    win._sync_catalog()
    app.processEvents()

    dlg = ColumnTypeDialog(win.engine, "T", win)
    rows = {dlg._col_names[i]: i for i in range(len(dlg._col_names))}
    # sample values are shown
    assert "1,000.50" in dlg.grid.item(rows["amt"], 3).text()
    # preview updates when a target type is picked
    dlg._combos[rows["amt"]].setCurrentIndex(dlg._combos[rows["amt"]].findData("DECIMAL"))
    prev = dlg.grid.item(rows["amt"], 4).text()
    assert "2 行可转换" in prev and "DECIMAL(38,2)" not in prev
    dlg._combos[rows["dt"]].setCurrentIndex(dlg._combos[rows["dt"]].findData("DATE"))
    assert "2 行可转换" in dlg.grid.item(rows["dt"], 4).text()
    dlg._combos[rows["id"]].setCurrentIndex(dlg._combos[rows["id"]].findData("INTEGER"))
    assert "前导 0" in dlg.grid.item(rows["id"], 4).text()

    # accept applies all selected changes (leading-zero warning triggers a confirm)
    dlg._on_accept()
    assert len(questions) == 1 and "前导 0" in questions[0]
    assert dlg.result() == ColumnTypeDialog.Accepted
    assert {r.column: r.new_type for r in dlg.reports} == {"amt": "DECIMAL(38,2)", "dt": "DATE", "id": "BIGINT"}
    cols = dict(win.engine.tables()[0].columns)
    assert cols["amt"] == "DECIMAL(38,2)" and cols["dt"] == "DATE" and cols["id"] == "BIGINT"

    # manage_column_types(): dialog accepted -> catalog refresh + status message
    def fake_exec(self):
        r = {self._col_names[i]: i for i in range(len(self._col_names))}
        self._combos[r["amt"]].setCurrentIndex(self._combos[r["amt"]].findData("TEXT"))
        self._on_accept()
        return ColumnTypeDialog.Accepted

    monkeypatch.setattr(ColumnTypeDialog, "exec", fake_exec)
    questions.clear()
    win.source_panel.manage_column_types("T")
    app.processEvents()
    assert dict(win.engine.tables()[0].columns)["amt"] == "VARCHAR"
    assert "已更改 1 个字段类型" in win.status_msg.text() and "amt" in win.status_msg.text()
    assert win.engine.sources["T"].col_overrides["AMT"] == "TEXT"
    win.close()

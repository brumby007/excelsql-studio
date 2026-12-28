"""Regression tests for the v1.0.12 feature report (CT-01 ~ CT-08)."""
from __future__ import annotations

import os

import pyarrow as pa
import pytest

from app.core.engine import Engine, EngineError
from app.core.exporter import SheetSpec, export_xlsx
from app.core.loader import LoadOptions


def _text_engine(tmp_path, data: dict, name: str = "T", tag: str = "src"):
    d = tmp_path / tag
    d.mkdir(parents=True, exist_ok=True)
    p = d / "src.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table(data))])
    eng = Engine()
    eng.add_source(str(p), "Sheet1", name, LoadOptions(type_mode="text"))
    return eng, str(p)


def _auto_engine(tmp_path, data: dict, name: str = "T", tag: str = "auto"):
    d = tmp_path / tag
    d.mkdir(parents=True, exist_ok=True)
    p = d / "src.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table(data))])
    eng = Engine()
    eng.add_source(str(p), "Sheet1", name, LoadOptions())
    return eng, str(p)


def _qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


# --------------------------------------------------------------------------- CT-01
def test_ct01_analyze_then_query_arrow_no_cursor_leak(tmp_path):
    eng, _ = _text_engine(tmp_path, {"amt": ["10", "20"]})
    rep = eng.analyze_column_type("T", "amt", "INTEGER")
    assert rep.converted == 2
    # query_arrow uses con.sql(); an unfinished result would raise ResourceInUseException
    assert eng.query_arrow("SELECT * FROM T").num_rows == 2
    assert eng.query_on_arrow(eng.query_arrow("SELECT * FROM T"), "ORDER BY 1").num_rows == 2


def test_ct01_noop_change_and_decimal_analyze_keep_connection_clean(tmp_path):
    eng, _ = _text_engine(tmp_path, {"amt": ["1.5", "2.25"]})
    eng.analyze_column_type("T", "amt", "DECIMAL")
    assert eng.query_arrow("SELECT * FROM T").num_rows == 2

    eng.change_column_type("T", "amt", "DECIMAL")
    eng.change_column_type("T", "amt", "DECIMAL")  # same type -> early return
    assert eng.query_arrow("SELECT * FROM T").num_rows == 2

    # analyze followed directly by write_back (query_arrow is its first step)
    eng2, path = _text_engine(tmp_path, {"amt": ["10", "20"]}, tag="wb")
    eng2.analyze_column_type("T", "amt", "INTEGER")
    eng2.write_back("T")
    assert os.path.exists(path)


# --------------------------------------------------------------------------- CT-02
def test_ct02_batch_dialog_accumulates_view_warnings(tmp_path, monkeypatch):
    app = _qapp()
    from PySide6.QtWidgets import QMessageBox

    from app.ui.column_type_dialog import ColumnTypeDialog
    from app.ui.main_window import MainWindow

    questions: list[str] = []
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "question", lambda _p, t, x, *_a, **_k: (questions.append(x), QMessageBox.Yes)[1])
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, t, x, *_a, **_k: (warnings.append(x), QMessageBox.Ok)[1])
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_k: QMessageBox.Ok)

    p = tmp_path / "ct02.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table({"a": ["1x", "2y"], "b": ["3", "4"]}))])
    win = MainWindow()
    win.engine.add_source(str(p), "Sheet1", "T", LoadOptions(type_mode="text"))
    win.engine.execute("CREATE VIEW V1 AS SELECT regexp_matches(a, 'x') AS m FROM T")
    win._sync_catalog()
    app.processEvents()

    def fake_exec(self):
        rows = {self._col_names[i]: i for i in range(len(self._col_names))}
        self._combos[rows["a"]].setCurrentIndex(self._combos[rows["a"]].findData("INTEGER"))
        self._combos[rows["b"]].setCurrentIndex(self._combos[rows["b"]].findData("INTEGER"))
        self._on_accept()
        return ColumnTypeDialog.Accepted

    monkeypatch.setattr(ColumnTypeDialog, "exec", fake_exec)
    win.source_panel.manage_column_types("T")
    app.processEvents()
    assert win.engine.last_view_sync_warnings == ["V1"]
    assert "V1" in win.engine._broken_views()
    assert warnings and "V1" in warnings[0]
    win.close()


# --------------------------------------------------------------------------- CT-03
def test_ct03_mid_string_currency_is_not_glued(tmp_path):
    eng, _ = _text_engine(tmp_path, {"v": ["10", "1元2", "2圆3", "1¥2", "1$2"]})
    rep = eng.change_column_type("T", "v", "INTEGER")
    assert rep.failed == 4 and rep.converted == 1
    assert set(rep.samples) == {"1元2", "2圆3", "1¥2", "1$2"}
    assert eng.execute("SELECT v FROM T").table.to_pydict()["v"] == [10, None, None, None, None]


def test_ct03_legit_cleaning_formats_preserved(tmp_path):
    eng, _ = _text_engine(
        tmp_path,
        {"v": ["1,234.50", "¥1,000", "￥２，０００元", "12.5元", " 88 ", "１２３．４５", "1 234", "1,234,567.89"]},
    )
    rep = eng.change_column_type("T", "v", "DECIMAL")
    assert rep.failed == 0, rep.samples
    vals = eng.execute("SELECT v FROM T").table.to_pydict()["v"]
    assert [str(x) for x in vals] == [
        "1234.50", "1000.00", "2000.00", "12.50", "88.00", "123.45", "1234.00", "1234567.89",
    ]


def test_ct03_invalid_grouping_rejected(tmp_path):
    eng, _ = _text_engine(tmp_path, {"v": ["1,23", "1234,567", "1,000", "1,234,567"]})
    rep = eng.analyze_column_type("T", "v", "INTEGER")
    assert rep.failed == 2 and set(rep.samples) == {"1,23", "1234,567"}
    assert rep.converted == 2


# --------------------------------------------------------------------------- CT-04
def test_ct04_sci_notation_scale_and_double_fallback(tmp_path):
    eng, _ = _text_engine(tmp_path, {"v": ["1", "1e-19"]})
    rep = eng.analyze_column_type("T", "v", "DECIMAL")
    assert rep.new_type == "DOUBLE" and any("DOUBLE" in n for n in rep.notes)
    eng.change_column_type("T", "v", "DECIMAL")
    vals = eng.execute("SELECT v FROM T").table.to_pydict()["v"]
    assert vals[0] == 1.0 and vals[1] != 0 and abs(vals[1] - 1e-19) < 1e-30


def test_ct04_sci_notation_exact_scales(tmp_path):
    eng, _ = _text_engine(tmp_path, {"v": ["1.5e-3", "2"]})
    rep = eng.change_column_type("T", "v", "DECIMAL")
    assert rep.new_type == "DECIMAL(38,4)"
    assert [str(x) for x in eng.execute("SELECT v FROM T").table.to_pydict()["v"]] == ["0.0015", "2.0000"]

    eng2, _ = _text_engine(tmp_path, {"v": ["1e-18", "2"]}, tag="e18")
    rep2 = eng2.change_column_type("T", "v", "DECIMAL")
    assert rep2.new_type == "DECIMAL(38,18)" and rep2.notes == []

    # scientific notation and plain decimal behave identically
    eng3, _ = _text_engine(tmp_path, {"v": ["1", "1.50e-3"]}, tag="e3")
    assert eng3.analyze_column_type("T", "v", "DECIMAL").new_type == "DECIMAL(38,4)"
    eng4, _ = _text_engine(tmp_path, {"v": ["1", "1e5"]}, tag="e5")
    assert eng4.change_column_type("T", "v", "DECIMAL").new_type == "DECIMAL(38,0)"


# --------------------------------------------------------------------------- CT-05
def test_ct05_numeric_to_integer_adds_rounding_note(tmp_path):
    eng, _ = _auto_engine(tmp_path, {"v": [3.7, -2.5, 1.0]})
    assert dict(eng.tables()[0].columns)["v"].startswith("DECIMAL")
    rep = eng.analyze_column_type("T", "v", "INTEGER")
    assert any("四舍五入" in n and "→" in n for n in rep.notes), rep.notes

    # clean integral values carry no note
    eng2, _ = _auto_engine(tmp_path, {"v": [1.0, 2.0]}, tag="clean")
    assert eng2.analyze_column_type("T", "v", "INTEGER").notes == []


def test_ct05_numeric_to_boolean_adds_truthiness_note(tmp_path):
    eng, _ = _auto_engine(tmp_path, {"b": [1.0, 0.0, 1.5]})
    rep = eng.analyze_column_type("T", "b", "BOOLEAN")
    assert any("非零为真" in n and "1.5" in n for n in rep.notes), rep.notes


def test_ct05_ui_quick_action_asks_confirmation_for_rounding(tmp_path, monkeypatch):
    app = _qapp()
    from PySide6.QtWidgets import QMessageBox

    from app.ui.main_window import MainWindow

    questions: list[str] = []
    monkeypatch.setattr(QMessageBox, "question", lambda _p, t, x, *_a, **_k: (questions.append(x), QMessageBox.Yes)[1])
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_a, **_k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_k: QMessageBox.Ok)

    p = tmp_path / "ct05_ui.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table({"v": [3.7, 1.0]}))])
    win = MainWindow()
    win.engine.add_source(str(p), "Sheet1", "T", LoadOptions())
    win._sync_catalog()
    assert win.source_panel.apply_column_type("T", "v", "INTEGER") is True
    app.processEvents()
    assert len(questions) == 1 and "四舍五入" in questions[0]
    assert eng_values(win) == [1, 4]
    win.close()


def eng_values(win) -> list:
    return win.engine.execute("SELECT v FROM T ORDER BY v").table.to_pydict()["v"]


def test_text_numeric_change_avoids_helper_column_collision():
    eng = Engine()
    eng.put_arrow_table("D", pa.table({"__esql_clean": ["a", "b"], "v": ["1,000", "2,000"]}))
    rep = eng.change_column_type("D", "v", "INTEGER")
    assert rep.new_type == "BIGINT" and rep.failed == 0
    cols = dict(eng.tables()[0].columns)
    assert cols["__esql_clean"] == "VARCHAR" and cols["v"] == "BIGINT"
    assert eng.execute("SELECT * FROM D").table.to_pydict() == {"__esql_clean": ["a", "b"], "v": [1000, 2000]}


# --------------------------------------------------------------------------- CT-06
def test_ct06_runtime_broken_view_is_detected(tmp_path):
    eng, _ = _text_engine(tmp_path, {"a": ["x", "1"]})
    eng.execute("CREATE VIEW V2 AS SELECT * FROM T WHERE a = 'x'")
    assert eng._broken_views() == []
    eng.change_column_type("T", "a", "INTEGER")
    assert eng._broken_views() == ["V2"]
    assert eng.last_view_sync_warnings == ["V2"]


def test_ct06_valid_views_not_flagged(tmp_path):
    eng, _ = _text_engine(tmp_path, {"a": ["1", "2"], "b": ["10", "20"]})
    eng.execute("CREATE VIEW V AS SELECT a, b FROM T")
    eng.change_column_type("T", "b", "INTEGER")
    assert eng.last_view_sync_warnings == []
    assert eng._broken_views() == []


# --------------------------------------------------------------------------- CT-07
def test_ct07_engine_rejects_view_column_change(tmp_path):
    eng, _ = _text_engine(tmp_path, {"a": ["1", "2"]})
    eng.execute("CREATE VIEW V AS SELECT * FROM T")
    with pytest.raises(EngineError) as ei:
        eng.change_column_type("V", "a", "TEXT")
    assert "视图" in str(ei.value) and "不支持" in str(ei.value)
    assert "Catalog Error" not in str(ei.value)
    with pytest.raises(EngineError):
        eng.analyze_column_type("V", "a", "INTEGER")
    # the view itself is untouched
    assert eng.execute("SELECT * FROM V").table.num_rows == 2


def test_ct07_view_column_menu_hides_type_actions(tmp_path, monkeypatch):
    app = _qapp()
    from unittest import mock

    from PySide6.QtWidgets import QMessageBox

    from app.ui import source_panel as spmod
    from app.ui.main_window import MainWindow

    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_a, **_k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_k: QMessageBox.Ok)

    class FakeAction:
        def __init__(self, text):
            self._text = text

        def text(self):
            return self._text

        def setEnabled(self, v):
            pass

    class FakeMenu:
        def __init__(self, *a, **k):
            self.items = []

        def addAction(self, text, *a, **k):
            self.items.append(("action", text, None))
            return FakeAction(text)

        def addMenu(self, text):
            sub = FakeMenu()
            self.items.append(("menu", text, sub))
            return sub

        def addSeparator(self):
            self.items.append(("sep", "", None))

        def exec(self, *a, **k):
            return None

    def flatten(items):
        out = []
        for kind, text, sub in items:
            if text:
                out.append(text)
            if kind == "menu" and sub is not None:
                out.extend(flatten(sub.items))
        return out

    p = tmp_path / "ct07_ui.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table({"a": ["1", "2"]}))])
    win = MainWindow()
    win.engine.add_source(str(p), "Sheet1", "T", LoadOptions(type_mode="text"))
    win.engine.execute("CREATE VIEW V AS SELECT * FROM T")
    win._sync_catalog()
    win.show()
    app.processEvents()
    sp = win.source_panel
    items = {}
    for i in range(sp.tree.topLevelItemCount()):
        grp = sp.tree.topLevelItem(i)
        for j in range(grp.childCount()):
            tbl = grp.child(j)
            name = tbl.data(0, 257)
            if name in ("T", "V") and tbl.childCount():
                items[name] = tbl.child(0)

    captured: list[FakeMenu] = []

    class RecordingMenu(FakeMenu):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            captured.append(self)

    monkeypatch.setattr(spmod, "QMenu", RecordingMenu)
    with mock.patch.object(type(sp.tree), "itemAt", return_value=items["V"]):
        sp._on_context_menu(sp.tree.visualItemRect(items["V"]).center())
    view_menu = flatten(captured[-1].items)
    assert not any("更改字段类型" in t or "字段类型管理" in t for t in view_menu), view_menu

    with mock.patch.object(type(sp.tree), "itemAt", return_value=items["T"]):
        sp._on_context_menu(sp.tree.visualItemRect(items["T"]).center())
    table_menu = flatten(captured[-1].items)
    assert any("更改字段类型" in t for t in table_menu), table_menu
    win.close()


# --------------------------------------------------------------------------- CT-08
def test_ct08_override_replay_failures_are_reported(tmp_path, monkeypatch):
    import openpyxl
    from PySide6.QtWidgets import QMessageBox

    app = _qapp()
    from app.ui.main_window import MainWindow

    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, t, x, *_a, **_k: (warnings.append(x), QMessageBox.Ok)[1])
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_k: QMessageBox.Ok)

    p = tmp_path / "ct08.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table({"amt": ["10", "20"]}))])
    win = MainWindow()
    win.engine.add_source(str(p), "Sheet1", "T", LoadOptions(type_mode="text"))
    win._sync_catalog()
    win.engine.change_column_type("T", "amt", "INTEGER")
    win.engine.reload_source("T")
    assert win.engine.last_override_warnings == []

    wb = openpyxl.load_workbook(p)
    wb.active.append(["abc"])
    wb.save(p)
    win.engine.reload_source("T")
    assert dict(win.engine.tables()[0].columns)["amt"] == "BIGINT"
    assert win.engine.execute("SELECT amt FROM T").table.to_pydict()["amt"] == [10, 20, None]
    warns = win.engine.last_override_warnings
    assert len(warns) == 1 and "T.amt" in warns[0] and "1 个值" in warns[0] and "'abc'" in warns[0]

    # reload through the UI shows a warning box
    win.engine.sources["T"].dirty = True
    win.source_panel.reload_source_table("T")
    app.processEvents()
    assert warnings and "abc" in warnings[0] and "NULL" in warnings[0]
    win.close()


def test_ct08_workspace_reopen_reports_override_failures(tmp_path, monkeypatch):
    import openpyxl
    from PySide6.QtWidgets import QMessageBox

    app = _qapp()
    from app.core.workspace import Workspace, WorkspaceSource
    from app.ui.main_window import MainWindow

    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, t, x, *_a, **_k: (warnings.append(x), QMessageBox.Ok)[1])
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_k: QMessageBox.Ok)

    p = tmp_path / "ws_src.xlsx"
    export_xlsx(str(p), [SheetSpec("Sheet1", pa.table({"amt": ["10", "20"]}))])
    ws_path = tmp_path / "ws.esql"
    ws = Workspace(
        sources=[WorkspaceSource(path=str(p), sheet="Sheet1", name="T", options=LoadOptions(type_mode="text").to_dict(), col_overrides={"AMT": "INTEGER"})]
    )
    ws.save(str(ws_path))
    wb = openpyxl.load_workbook(p)
    wb.active.append(["oops"])
    wb.save(p)

    win = MainWindow()
    win._load_workspace_file(str(ws_path))
    app.processEvents()
    assert any("oops" in w and "NULL" in w for w in warnings), warnings
    win.close()

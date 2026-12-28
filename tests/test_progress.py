"""Tests for progress reporting / cancellation and the modal progress dialog."""
from __future__ import annotations

import os
import time

import pyarrow as pa
import pytest

from app.core.compare import CompareSpec, run_compare
from app.core.engine import Engine
from app.core.exporter import SheetSpec, export_xlsx, save_table
from app.core.loader import LoadOptions, load_sheet
from app.core.progress import OperationCancelled, Progress, SlicedProgress


class RecordingProgress(Progress):
    """Collects (fraction, text) events and optionally requests cancellation at a fraction."""

    def __init__(self, cancel_at: float | None = None) -> None:
        self.events: list[tuple[float | None, str]] = []
        self._cancelled = False
        self._cancel_at = cancel_at

    def report(self, frac: float | None, text: str = "") -> None:
        self.events.append((frac, text))
        if self._cancel_at is not None and frac is not None and frac >= self._cancel_at:
            self._cancelled = True

    def check(self) -> None:
        if self._cancelled:
            raise OperationCancelled()

    @property
    def cancelled(self) -> bool:
        return self._cancelled


def _make_xlsx(path, data: dict, sheet: str = "Sheet1") -> str:
    export_xlsx(str(path), [SheetSpec(sheet, pa.table(data))])
    return str(path)


def _qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


# --------------------------------------------------------------------------- core: progress
def test_sliced_progress_maps_fraction_and_prefix():
    rec = RecordingProgress()
    sub = rec.slice(0.2, 0.6, prefix="[1/2] ")
    sub.report(0.5, "正在处理")
    sub.report(None, "忙碌")
    sub.report(2.0, "超界")
    assert rec.events[0] == (pytest.approx(0.4), "[1/2] 正在处理")
    assert rec.events[1] == (None, "[1/2] 忙碌")
    assert rec.events[2][0] == pytest.approx(0.6)
    assert isinstance(sub, SlicedProgress)


def test_load_sheet_reports_monotonic_progress_for_excel_and_csv(tmp_path):
    xp = _make_xlsx(tmp_path / "t.xlsx", {"编号": [f"{i:05d}" for i in range(300)], "金额": [i * 1.5 for i in range(300)]})
    rec = RecordingProgress()
    ls = load_sheet(xp, "Sheet1", LoadOptions(type_mode="text"), use_cache=False, progress=rec)
    assert ls.table.num_rows == 300
    texts = " ".join(t for _, t in rec.events)
    assert "calamine" in texts and "推断列类型" in texts
    fracs = [f for f, _ in rec.events if f is not None]
    assert fracs[0] >= 0.0 and fracs[-1] == 1.0
    assert all(fracs[i] <= fracs[i + 1] + 1e-9 for i in range(len(fracs) - 1))
    # a blocking phase reports an indeterminate step so the bar animates instead of freezing
    assert any(f is None for f, _ in rec.events)

    cp = tmp_path / "t.csv"
    cp.write_text("id,amt\n" + "\n".join(f"{i},{i}.5" for i in range(200)), encoding="utf-8")
    rec2 = RecordingProgress()
    ls2 = load_sheet(str(cp), "", LoadOptions(), use_cache=False, progress=rec2)
    assert ls2.table.num_rows == 200
    t2 = " ".join(t for _, t in rec2.events)
    assert "CSV" in t2 and "推断列类型" in t2
    assert [f for f, _ in rec2.events if f is not None][-1] == 1.0


def test_add_source_progress_includes_duckdb_write(tmp_path):
    p = _make_xlsx(tmp_path / "t.xlsx", {"a": ["1", "2", "3"]})
    eng = Engine()
    rec = RecordingProgress()
    eng.add_source(p, "Sheet1", "T", LoadOptions(type_mode="text"), progress=rec)
    texts = [t for _, t in rec.events]
    assert any("DuckDB" in t for t in texts)
    assert any("正在写入 DuckDB 表「T」" in t for t in texts)
    fracs = [f for f, _ in rec.events if f is not None]
    assert all(fracs[i] <= fracs[i + 1] + 1e-9 for i in range(len(fracs) - 1))
    assert fracs[-1] == 1.0


def test_add_source_cancel_before_duckdb_write_leaves_no_table(tmp_path):
    p = _make_xlsx(tmp_path / "t.xlsx", {"a": ["1", "2", "3"]})
    eng = Engine()
    rec = RecordingProgress(cancel_at=0.5)
    with pytest.raises(OperationCancelled):
        eng.add_source(p, "Sheet1", "T", LoadOptions(type_mode="text"), progress=rec)
    assert eng.table_names() == []
    assert "T" not in eng.sources


def test_change_column_type_progress_and_cancel(tmp_path):
    p = _make_xlsx(tmp_path / "t.xlsx", {"amt": [f"{i:,}" for i in range(6000)]})
    eng = Engine()
    eng.add_source(p, "Sheet1", "T", LoadOptions(type_mode="text"))
    rec = RecordingProgress()
    rep = eng.change_column_type("T", "amt", "INTEGER", progress=rec)
    assert rep.new_type == "BIGINT" and rep.failed == 0
    assert any("正在转换字段「amt」" in t for _, t in rec.events)
    assert rec.events[-1][0] == 1.0
    assert eng.execute("SELECT SUM(amt) FROM T").table.to_pydict()["sum(amt)"][0] == sum(range(6000))

    # cancel requested at the very start -> raises before the table is rewritten
    p2 = _make_xlsx(tmp_path / "t2.xlsx", {"amt": ["10", "20"]}, sheet="Sheet1")
    eng2 = Engine()
    eng2.add_source(p2, "Sheet1", "T", LoadOptions(type_mode="text"))
    rec2 = RecordingProgress(cancel_at=0.01)
    with pytest.raises(OperationCancelled):
        eng2.change_column_type("T", "amt", "INTEGER", progress=rec2)
    assert eng2.tables()[0].columns == [("amt", "VARCHAR")]
    assert "AMT" not in eng2.sources["T"].col_overrides


def test_write_back_cancel_keeps_original_and_removes_backup(tmp_path):
    p = _make_xlsx(tmp_path / "t.xlsx", {"amt": ["1", "2", "3"]})
    eng = Engine()
    eng.add_source(p, "Sheet1", "T", LoadOptions(type_mode="text"))
    with open(p, "rb") as f:
        original = f.read()

    # cancel after the backup step, before the workbook is written
    rec = RecordingProgress(cancel_at=0.1)
    with pytest.raises(OperationCancelled):
        eng.write_back("T", progress=rec)
    with open(p, "rb") as f:
        assert f.read() == original
    backup_dir = os.path.join(os.path.dirname(p), "ExcelSQL_备份")
    assert not os.path.exists(backup_dir) or os.listdir(backup_dir) == []

    # normal run reports write progress and completes
    rec2 = RecordingProgress()
    backup = eng.write_back("T", progress=rec2)
    assert os.path.exists(backup)
    assert rec2.events[-1][0] == 1.0


def test_export_cancel_removes_partial_file(tmp_path):
    out = str(tmp_path / "out.xlsx")
    tbl = pa.table({"x": list(range(20000))})

    def cancel_first(done, total):
        raise OperationCancelled()

    with pytest.raises(OperationCancelled):
        save_table(tbl, out, progress=cancel_first)
    assert not os.path.exists(out)

    # csv path writes to a temp file and replaces atomically
    csv_out = str(tmp_path / "out.csv")
    with pytest.raises(OperationCancelled):
        save_table(tbl, csv_out, progress=cancel_first)
    assert not os.path.exists(csv_out)
    assert not any(f.endswith(".~tmp") for f in os.listdir(tmp_path))


def test_compare_progress_events(tmp_path):
    p = _make_xlsx(tmp_path / "t.xlsx", {"k": ["a", "b"], "v": [1, 2]})
    eng = Engine()
    eng.add_source(p, "Sheet1", "T", LoadOptions())
    rec = RecordingProgress()
    cr = run_compare(eng, CompareSpec(left="T", right="T", keys=[("k", "k")], values=[("v", "v")]), progress=rec)
    assert cr.summary["一致"] == 2
    texts = " ".join(t for _, t in rec.events)
    assert "关联键" in texts and "比对查询" in texts and "统计比对结果" in texts
    assert rec.events[-1][0] == 1.0


# --------------------------------------------------------------------------- UI: progress dialog
def test_progress_dialog_updates_bar_percent_text_and_cancel():
    app = _qapp()
    from app.ui.progress_dialog import ProgressDialog

    dlg = ProgressDialog("正在导入 Excel", None)
    dlg.progressReported.emit(0.5, "正在推断列类型（2/4）：金额")
    app.processEvents()
    assert dlg.bar.value() == 500
    assert dlg.percent_label.text() == "50%"
    assert dlg.step_label.text() == "正在推断列类型（2/4）：金额"

    dlg.progressReported.emit(None, "正在写入 DuckDB 表「T」…")
    app.processEvents()
    assert dlg.bar.maximum() == 0            # indeterminate busy animation
    assert dlg.percent_label.text() == "处理中…"
    assert dlg.step_label.text() == "正在写入 DuckDB 表「T」…"

    dlg.progressReported.emit(1.0, "完成")
    app.processEvents()
    assert dlg.bar.maximum() == 1000 and dlg.bar.value() == 1000
    assert dlg.percent_label.text() == "100%"

    assert not dlg.cancelled
    dlg.request_cancel()
    assert dlg.cancelled
    assert not dlg.btn_cancel.isEnabled()
    assert "正在取消" in dlg.step_label.text()
    # a second cancel request is a no-op
    dlg.request_cancel()
    assert dlg.cancelled

    dlg2 = ProgressDialog("不可取消的任务", None, cancellable=False)
    dlg2.request_cancel()
    assert not dlg2.cancelled
    assert dlg2.btn_cancel.isHidden()


def test_run_task_success_and_error():
    _qapp()
    from app.ui.progress_dialog import run_task

    seen: list[tuple[float | None, str]] = []

    def fn(prog):
        prog.report(0.3, "第一步")
        seen.append((0.3, "第一步"))
        prog.report(1.0, "完成")
        return 42

    res = run_task(None, "测试任务", fn, grace_ms=0)
    assert res.ok and res.value == 42 and not res.cancelled and res.error is None

    res2 = run_task(None, "出错任务", lambda prog: 1 / 0, grace_ms=0)
    assert not res2.ok and isinstance(res2.error, ZeroDivisionError)
    assert res2.value is None


def test_run_task_cancel_from_dialog():
    app = _qapp()
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from app.ui.progress_dialog import run_task

    def fn(prog):
        for i in range(300):
            prog.report(i / 300, f"步骤 {i}")
            prog.check()
            time.sleep(0.01)
        return "done"

    def click_cancel():
        w = QApplication.activeModalWidget()
        if w is not None and hasattr(w, "request_cancel"):
            w.request_cancel()

    QTimer.singleShot(150, click_cancel)
    t0 = time.perf_counter()
    res = run_task(None, "可取消任务", fn, grace_ms=0)
    assert res.cancelled and not res.ok and res.value is None
    assert time.perf_counter() - t0 < 2.5    # stopped early instead of running all 3 seconds


def test_run_task_cancel_hook_invoked_and_error_after_cancel_is_cancelled():
    app = _qapp()
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from app.ui.progress_dialog import run_task

    hook_calls: list[int] = []

    def on_cancel():
        hook_calls.append(1)

    def fn(prog):
        prog.report(0.1, "阻塞中…")
        time.sleep(0.6)
        # simulate an operation that failed because it was interrupted after cancel
        raise RuntimeError("interrupted")

    def click_cancel():
        w = QApplication.activeModalWidget()
        if w is not None and hasattr(w, "request_cancel"):
            w.request_cancel()

    QTimer.singleShot(120, click_cancel)
    res = run_task(None, "取消钩子", fn, on_cancel=on_cancel, grace_ms=0)
    assert res.cancelled and res.error is None
    assert hook_calls == [1]


def test_run_task_short_operation_skips_dialog():
    _qapp()
    from app.ui.progress_dialog import run_task

    t0 = time.perf_counter()
    res = run_task(None, "快速任务", lambda prog: "ok", grace_ms=200)
    assert res.ok and res.value == "ok"
    assert time.perf_counter() - t0 < 1.0


# --------------------------------------------------------------------------- UI integration
def test_mainwindow_import_runs_with_progress_and_loads_tables(tmp_path, monkeypatch):
    _qapp()
    from app.ui import main_window as mw
    from app.ui.import_dialog import ImportItem
    from app.ui.main_window import MainWindow

    p = _make_xlsx(tmp_path / "工资.xlsx", {"amt": ["1,000", "2,000", "3,000"]})

    class FakeImportDialog:
        Accepted = 1

        def __init__(self, paths, parent=None):
            self.paths = paths

        def exec(self):
            return 1

        def selected_items(self):
            return [ImportItem(p, "Sheet1", "工资", LoadOptions(type_mode="text"))]

    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(mw, "ImportDialog", FakeImportDialog)
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.Ok))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: QMessageBox.Ok))
    win = MainWindow()
    try:
        win.import_paths_with_dialog([p])
        assert "工资" in win.engine.table_names()
        assert "成功导入 1 张表" in win.status_msg.text()
        win.source_panel.apply_column_type("工资", "amt", "INTEGER")
        assert win.engine.execute("SELECT SUM(amt) FROM 工资").table.to_pydict()["sum(amt)"] == [6000]
        assert "已改为 整数" in win.status_msg.text()
    finally:
        win.close()


def test_mainwindow_query_progress_bar_toggles():
    _qapp()
    from app.ui.main_window import MainWindow

    win = MainWindow()
    try:
        assert win.run_bar.isHidden()
        win._set_running_ui(True)
        assert not win.run_bar.isHidden()
        assert win.run_bar.minimum() == 0 and win.run_bar.maximum() == 0   # busy animation
        win._set_running_ui(False)
        assert win.run_bar.isHidden()
    finally:
        win.close()


# --------------------------------------------------------------------------- PG-01 ~ PG-06 regressions
class _FakeRunner:
    """Synchronous replacement for run_task that injects a RecordingProgress cancel."""

    def __init__(self, cancel_at: float | None = None, only_title: str | None = None) -> None:
        self.cancel_at = cancel_at
        self.only_title = only_title
        self.calls: list[dict] = []

    def __call__(self, parent, title, fn, *, cancellable=True, on_cancel=None, grace_ms=120):
        from app.ui.progress_dialog import TaskResult

        self.calls.append({"title": title, "on_cancel": on_cancel, "fn": fn})
        ca = self.cancel_at if (self.only_title is None or self.only_title in title) else None
        rec = RecordingProgress(cancel_at=ca)
        try:
            return TaskResult(True, value=fn(rec))
        except OperationCancelled:
            return TaskResult(False, cancelled=True)


def test_pg01_export_xlsx_cancel_or_error_keeps_existing_file(tmp_path):
    target = str(tmp_path / "report.xlsx")
    export_xlsx(target, [SheetSpec("Sheet1", pa.table({"keep": ["KEEP_ME_1"]}))])
    with open(target, "rb") as f:
        before = f.read()

    def boom(done, total):
        raise RuntimeError("disk full")

    with pytest.raises(RuntimeError):
        save_table(pa.table({"x": list(range(20000))}), target, progress=boom)
    assert os.path.exists(target)
    with open(target, "rb") as f:
        assert f.read() == before
    assert not any(n.endswith(".~tmp.xlsx") for n in os.listdir(tmp_path))

    def cancel(done, total):
        raise OperationCancelled()

    with pytest.raises(OperationCancelled):
        save_table(pa.table({"x": list(range(20000))}), target, progress=cancel)
    assert os.path.exists(target)
    with open(target, "rb") as f:
        assert f.read() == before
    assert not any(n.endswith(".~tmp.xlsx") for n in os.listdir(tmp_path))

    # brand-new path cancelled: no partial file and no temp file left behind
    fresh = str(tmp_path / "fresh.xlsx")
    with pytest.raises(OperationCancelled):
        save_table(pa.table({"x": list(range(20000))}), fresh, progress=cancel)
    assert not os.path.exists(fresh)
    assert not any(n.endswith(".~tmp.xlsx") for n in os.listdir(tmp_path))


def test_pg02_reconfigure_cancel_before_new_table_keeps_old_table(tmp_path, monkeypatch):
    _qapp()
    from app.ui import source_panel as sp
    from app.ui.import_dialog import ImportItem

    xp = _make_xlsx(tmp_path / "t.xlsx", {"a": ["1", "2", "3"]})
    eng = Engine()
    eng.add_source(xp, "Sheet1", "OLD_T", LoadOptions(type_mode="text"))
    panel = sp.SourcePanel(eng)
    msgs: list[str] = []
    panel.statusMessage.connect(msgs.append)

    class FakeDlg:
        Accepted = 1

        def __init__(self, *a, **k):
            pass

        def exec(self):
            return 1

        def selected_items(self):
            return [ImportItem(xp, "Sheet1", "NEW_T", LoadOptions(type_mode="text"))]

    monkeypatch.setattr(sp, "ImportDialog", FakeDlg)
    monkeypatch.setattr(sp, "run_task", _FakeRunner(cancel_at=0.5))
    panel.reconfigure_source("OLD_T")
    assert eng.table_names() == ["OLD_T"]
    assert "OLD_T" in eng.sources
    assert "NEW_T" not in eng.sources
    assert "原表未改动" in msgs[-1]


def test_pg03_reload_cancel_during_override_replay_is_atomic(tmp_path):
    xp = str(tmp_path / "t.xlsx")
    export_xlsx(xp, [SheetSpec("Sheet1", pa.table({"code": ["001", "002"], "amt": ["10", "20"]}))])
    eng = Engine()
    eng.add_source(xp, "Sheet1", "T", LoadOptions(type_mode="text"))
    eng.change_column_type("T", "code", "INTEGER")
    eng.change_column_type("T", "amt", "INTEGER")
    eng.execute("INSERT INTO T VALUES (99, 99)")
    assert eng.sources["T"].dirty is True
    assert eng.sources["T"].col_overrides == {"CODE": "INTEGER", "AMT": "INTEGER"}

    # file changes externally: a new row is appended
    export_xlsx(xp, [SheetSpec("Sheet1", pa.table({"code": ["001", "002", "555"], "amt": ["10", "20", "555"]}))])

    # cancel right after the first override column finished, before the second starts
    rec = RecordingProgress(cancel_at=0.948)
    with pytest.raises(OperationCancelled):
        eng.reload_source("T", progress=rec)

    data = eng.execute("SELECT code, amt FROM T ORDER BY code").table.to_pydict()
    assert data == {"code": [1, 2, 99], "amt": [10, 20, 99]}
    cols = dict(eng.tables()[0].columns)
    assert cols["code"] == "BIGINT" and cols["amt"] == "BIGINT"
    assert eng.sources["T"].col_overrides == {"CODE": "INTEGER", "AMT": "INTEGER"}
    assert eng.sources["T"].dirty is True
    assert eng.table_names() == ["T"]          # no staging table left behind

    # a full reload (no cancel) applies both overrides and loads the new row
    eng.reload_source("T")
    data2 = eng.execute("SELECT code, amt FROM T ORDER BY code").table.to_pydict()
    assert data2 == {"code": [1, 2, 555], "amt": [10, 20, 555]}
    cols2 = dict(eng.tables()[0].columns)
    assert cols2["code"] == "BIGINT" and cols2["amt"] == "BIGINT"
    assert eng.sources["T"].col_overrides == {"CODE": "INTEGER", "AMT": "INTEGER"}
    assert eng.table_names() == ["T"]


def test_pg04_workspace_open_cancel_does_not_bind_original_path(tmp_path, monkeypatch):
    _qapp()
    from PySide6.QtWidgets import QMessageBox

    from app.core.workspace import Workspace, WorkspaceSource, encode_arrow_table
    from app.ui import main_window as mw
    from app.ui.main_window import MainWindow

    a = _make_xlsx(tmp_path / "a.xlsx", {"id": ["1", "2"], "v": ["10", "20"]})
    b = _make_xlsx(tmp_path / "b.xlsx", {"id": ["1"], "v": ["5"]})
    ws_path = str(tmp_path / "proj.esql")
    ws = Workspace(
        sources=[
            WorkspaceSource(a, "Sheet1", "A", LoadOptions(type_mode="text").to_dict()),
            WorkspaceSource(b, "Sheet1", "B", LoadOptions(type_mode="text").to_dict()),
        ],
        scripts=[{"title": "脚本1", "text": "SELECT 1 FROM A;"}],
        derived_tables=[{"name": "MID", "parquet_b64": encode_arrow_table(pa.table({"x": [1]}))}],
        views=[{"name": "V_A", "sql": "CREATE VIEW V_A AS SELECT * FROM A"}],
    )
    ws.save(ws_path)
    with open(ws_path, "rb") as f:
        before = f.read()

    monkeypatch.setattr(mw, "run_task", _FakeRunner(cancel_at=0.4))
    warnings: list = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: warnings.append(a)))
    win = MainWindow()
    try:
        win._load_workspace_file(ws_path)
        assert win.workspace_path is None
        assert "未与原文件关联" in win.status_msg.text()
        with open(ws_path, "rb") as f:
            assert f.read() == before
        assert len(warnings) == 1
        assert "V_A" not in dict(win.engine.user_views())
    finally:
        win.close()


def test_pg05_run_task_cancel_wins_even_if_worker_ignores_it():
    app = _qapp()
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from app.ui.progress_dialog import run_task

    def fn(prog):
        prog.report(0.1, "不可中断阶段")
        time.sleep(0.6)
        return "late value"

    def click_cancel():
        w = QApplication.activeModalWidget()
        if w is not None and hasattr(w, "request_cancel"):
            w.request_cancel()

    QTimer.singleShot(100, click_cancel)
    res = run_task(None, "忽略取消的任务", fn, grace_ms=0)
    assert res.cancelled and not res.ok and res.value is None


def test_pg05_preview_table_cancel_is_honoured(tmp_path, monkeypatch):
    _qapp()
    from app.ui import main_window as mw
    from app.ui.main_window import MainWindow

    p = _make_xlsx(tmp_path / "t.xlsx", {"a": ["1", "2"]})
    win = MainWindow()
    try:
        win.engine.add_source(p, "Sheet1", "T", LoadOptions(type_mode="text"))
        seen: dict = {}

        def fake_run_task(parent, title, fn, *, cancellable=True, on_cancel=None, grace_ms=120):
            from app.ui.progress_dialog import TaskResult

            seen["on_cancel"] = on_cancel
            return TaskResult(False, cancelled=True)

        monkeypatch.setattr(mw, "run_task", fake_run_task)
        tabs_before = win.result_area.count()
        win.preview_table("T")
        assert seen["on_cancel"] == win.engine.interrupt
        assert "已取消预览" in win.status_msg.text()
        assert win.result_area.count() == tabs_before
    finally:
        win.close()


def test_pg06_batch_column_type_cancel_reports_partial(tmp_path, monkeypatch):
    _qapp()
    from PySide6.QtWidgets import QMessageBox

    from app.ui import column_type_dialog as ctd

    p = _make_xlsx(tmp_path / "t.xlsx", {"c1": ["1", "2"], "c2": ["3", "4"]})
    eng = Engine()
    eng.add_source(p, "Sheet1", "T", LoadOptions(type_mode="text"))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.Ok))
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: QMessageBox.Ok))

    monkeypatch.setattr(ctd, "run_task", _FakeRunner(cancel_at=0.5, only_title="正在转换"))
    dlg = ctd.ColumnTypeDialog(eng, "T")
    for combo in dlg._combos:
        combo.setCurrentIndex(combo.findData("INTEGER"))
    dlg._on_accept()
    assert dlg.accepted_with_cancel is True
    assert len(dlg.reports) == 1
    assert dlg.reports[0].column.upper() == "C1"
    cols = dict(eng.tables()[0].columns)
    assert cols["c1"] == "BIGINT" and cols["c2"] == "VARCHAR"


def test_pg06_manage_column_types_announces_partial_cancel(tmp_path, monkeypatch):
    _qapp()
    from app.core.engine import ColumnTypeReport
    from app.ui import source_panel as sp

    p = _make_xlsx(tmp_path / "t.xlsx", {"c1": ["1"]})
    eng = Engine()
    eng.add_source(p, "Sheet1", "T", LoadOptions(type_mode="text"))
    panel = sp.SourcePanel(eng)
    msgs: list[str] = []
    panel.statusMessage.connect(msgs.append)
    rep = ColumnTypeReport(
        table="T", column="c1", old_type="VARCHAR", new_type="BIGINT", target="INTEGER",
        total=1, non_null=1, converted=1, failed=0,
    )

    class FakeDlg:
        Accepted = 1

        def __init__(self, *a, **k):
            self.reports = [rep]
            self.accepted_with_cancel = True

        def exec(self):
            return 1

    monkeypatch.setattr(sp, "ColumnTypeDialog", FakeDlg)
    panel.manage_column_types("T")
    assert "已部分更改" in msgs[-1] and "其余字段因取消未处理" in msgs[-1]
